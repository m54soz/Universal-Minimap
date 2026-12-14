"""Link the minimap to a Relay account using Relay's browser approval."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import dataclass, field
from http.client import HTTPException, HTTPSConnection
import json
import math
from queue import Empty, SimpleQueue
from re import escape, fullmatch
from secrets import token_hex
from threading import Event
from time import monotonic
import tkinter as tk
from urllib.parse import urlencode
import webbrowser

from relay_upload import (RELAY_HOST, RelayAccount, SyncKey, read_sync_key, retry_delay, save_linked_account,
                          save_sync_key, set_offline_mode, sync_key_path)
from tooltips import tooltip
import ui_theme as theme


LINK_PATH = "/api/minimap-link"
VERIFY_URL = f"https://{RELAY_HOST}/minimap/link"
NICKNAME_URL = f"https://{RELAY_HOST}/account/nickname"
SCOPES = {"routes.read", "routes.write", "maps.read", "maps.write"}
PRESENCE = "/api/minimap-presence/heartbeat"
LIVE = "/api/minimap-live"
PLAYERS = LIVE + "/players"
LIVE_HEARTBEAT = LIVE + "/heartbeat"
LIVE_CLEAR = LIVE + "/clear"
OFFLINE_NOTICE = "Offline mode sends an anonymous usage signal when Relay is reachable."
LIVE_NOTICE = "Online players on your map can see your nickname and in-game position."


class LinkError(ValueError):
    def __init__(self, message, retry_after=None, *, status=None, verification_uri=None):
        super().__init__(message)
        self.retry_after = retry_after
        self.status = status
        self.verification_uri = verification_uri


def online_review_url(payload):
    if isinstance(payload, dict) and payload.get("code") == "live_access_required":
        uri = payload.get("verification_uri")
        if isinstance(uri, str) and fullmatch(
                rf"https://{escape(RELAY_HOST)}/minimap/connections[?]live=[a-f0-9]{{32}}", uri):
            return uri
    return None


def request_live(path, *, token=None, body=None, query=None):
    headers = {"Accept": "application/json", "Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if query:
        path += "?" + urlencode(query)
    data = json.dumps(body, allow_nan=False, separators=(",", ":")) if body is not None else None
    try:
        with closing(HTTPSConnection(RELAY_HOST, timeout=4)) as connection:
            connection.request("POST" if data is not None else "GET", path, data, headers)
            response = connection.getresponse()
            if response.status == 429:
                raise LinkError("Relay asked the minimap to wait.", max(5, retry_delay(response)), status=429)
            if response.status == 403:
                raw = response.read(4097)
                try:
                    uri = online_review_url(json.loads(raw)) if len(raw) <= 4096 else None
                except ValueError:
                    uri = None
                raise LinkError("Review the Online connection on Relay." if uri else "Relay denied live access.",
                                status=403, verification_uri=uri)
            if response.status != 200:
                message = {401: "Link your Relay account again.", 409: "The live player session changed."}.get(
                    response.status, "Relay live services are unavailable.")
                raise LinkError(message, status=response.status)
            raw = response.read(96 * 1024 + 1)
        payload = json.loads(raw) if len(raw) <= 96 * 1024 else None
        if isinstance(payload, dict):
            return payload
    except LinkError:
        raise
    except (OSError, HTTPException, ValueError) as error:
        raise LinkError("Could not reach Relay’s live services.") from error
    raise LinkError("Relay returned an invalid live response.")


def live_positions(payload):
    players = payload.get("players")
    if not isinstance(players, list) or len(players) > 250:
        raise LinkError("Relay returned an invalid player list.")
    points = []
    for player in players:
        if not isinstance(player, dict):
            continue
        key, name = player.get("player_id"), player.get("nickname")
        if not isinstance(key, str) or not fullmatch(r"[a-f0-9]{32}", key):
            continue
        if not isinstance(name, str) or not name.isprintable() or len(name) > 80:
            continue
        if fullmatch(r"(?i:guest)[ _-]?[0-9]{6,}", name.strip()):
            name = "Guest"
        x, y = player.get("x"), player.get("y")
        if all(type(value) in (int, float) and abs(value) <= 1_000_000 for value in (x, y)):
            points.append((key, name, x, y))
    return tuple(points)


def exchange_locations(token, scope, pose, session, stopped, authorized):
    if stopped.is_set():
        return (), False
    level, fingerprint = scope
    query = {"map": level}
    if fingerprint:
        query["fingerprint"] = fingerprint
    if not authorized:
        # Check the policy before the first upload. Relay only returns players after a matching heartbeat.
        live_positions(request_live(PLAYERS, token=token, query=query))
        if stopped.is_set():
            return (), False
    payload = {"session_id": session, "map_id": level, "fingerprint": fingerprint,
               "x": round(pose.x, 2), "y": round(pose.y, 2), "heading": round(math.degrees(pose.heading) % 360, 3) % 360}
    if request_live(LIVE_HEARTBEAT, token=token, body=payload).get("ok") is not True:
        raise LinkError("Relay did not confirm the live position.")
    return live_positions(request_live(PLAYERS, token=token, query=query)), True


class RelayLive:
    """Maintain expiring positions for linked online players on the same map version."""

    def __init__(self):
        self.worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="relay-live")
        self.presence_id = token_hex(16)
        self.token = self.scope = self.pose = None
        self.session = self.stopped = self.list_job = self.presence_job = None
        self.generation = self.next_presence = self.next_location = 0
        self.locations = ()
        self.locations_until = 0
        self.review_uri = None
        self.authorized = self.published = False

    def account_changed(self, account, online):
        token = account.token if account and online else None
        if self.token != token:
            self.clear_position()
            if self.list_job:
                self.list_job[2].cancel()
            self.token = token
            self.authorized = False
            self.review_uri = None
            self.presence_id = token_hex(16)
            self.locations = ()
            self.generation += 1
            self.next_presence = self.next_location = 0

    def set_map(self, scope, pose):
        if scope != self.scope or (pose is None and self.pose is not None):
            self.clear_position()
            if self.list_job:
                self.list_job[2].cancel()
            self.scope = scope
            self.locations = ()
            self.generation += 1
            self.next_location = 0
        self.pose = pose

    def clear_position(self):
        if self.session:
            self.stopped.set()
            self.worker.submit(request_live, LIVE_CLEAR, token=self.token, body={"session_id": self.session})
            self.session = self.stopped = None
        self.published = False

    def tick(self, now):
        if now >= self.locations_until:
            self.locations = ()
            self.published = False
        if self.presence_job and self.presence_job.done():
            try:
                self.presence_job.result()
            except LinkError as error:
                self.next_presence = max(self.next_presence, now + (error.retry_after or 30))
            self.presence_job = None
        if self.presence_job is None and now >= self.next_presence:
            self.next_presence = now + 30
            body = {"session_id": self.presence_id, "mode": "linked" if self.token else "offline"}
            self.presence_job = self.worker.submit(request_live, PRESENCE, token=self.token, body=body)
        if self.list_job and self.list_job[2].done():
            generation, session, job = self.list_job
            self.list_job = None
            if self.generation == generation:
                self.apply_locations(now, session, job)
        if self.token and self.scope and self.pose and self.list_job is None and now >= self.next_location:
            self.next_location = now + 5
            if self.session is None:
                self.session = token_hex(16)
                self.stopped = Event()
            job = self.worker.submit(exchange_locations, self.token, self.scope, self.pose,
                                     self.session, self.stopped, self.authorized)
            self.list_job = self.generation, self.session, job

    def apply_locations(self, now, session, job):
        try:
            self.locations, published = job.result()
        except LinkError as error:
            self.locations = ()
            self.published = False
            if error.verification_uri:
                self.review_uri = error.verification_uri
            if error.status in (401, 403):
                self.authorized = False
            self.next_location = max(self.next_location, now + (error.retry_after or (15 if self.review_uri else 5)))
            if error.status == 409 and session == self.session:
                self.clear_position()
        else:
            self.authorized = published
            self.published = published and session == self.session
            self.locations_until = now + 12
            self.review_uri = None

    def close(self):
        self.clear_position()
        self.worker.shutdown(wait=False)

@dataclass(frozen=True)
class DeviceLink:
    proof: str = field(repr=False)
    code: str
    url: str
    expires: float
    interval: int


def request_link(action, body=None, *, token=None, success=200):
    headers = {"Content-Type": "application/json", "Accept": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    try:
        with closing(HTTPSConnection(RELAY_HOST, timeout=5)) as connection:
            encoded = json.dumps(body, separators=(",", ":")) if body is not None else None
            connection.request("GET" if body is None else "POST", f"{LINK_PATH}/{action}", encoded, headers)
            response = connection.getresponse()
            if response.status == 429:
                raise LinkError("Relay is asking the minimap to wait.", max(5, retry_delay(response)))
            if response.status != success:
                if response.status == 409 and action == "sync-key":
                    raise LinkError("Set your Relay nickname or ask the Relay admin if your key was revoked.",
                                    status=response.status)
                raise LinkError("Relay account linking is unavailable. Try again.", status=response.status)
            raw = response.read(16 * 1024 + 1)
    except (OSError, HTTPException) as error:
        raise LinkError("Could not reach Relay. Check your connection and try again.") from error
    try:
        data = json.loads(raw) if len(raw) <= 16 * 1024 else None
    except ValueError:
        data = None
    if not isinstance(data, dict):
        raise LinkError("Relay sent an invalid account-link response.")
    return data


def start_link(legacy_code=None, sync_ids=()):
    body = {"legacy_invite": legacy_code, "legacy_sync_ids": list(sync_ids)} if legacy_code else {}
    try:
        payload = request_link("start", body, success=201)
    except LinkError as error:
        if not legacy_code or error.status != 401:
            raise
        payload = request_link("start", {}, success=201)
    proof, code = payload.get("device_code"), payload.get("user_code")
    duration, interval = payload.get("expires_in"), payload.get("interval")
    if (not isinstance(proof, str) or not fullmatch(r"rld1_[a-f0-9]{32}_[a-f0-9]{64}", proof)
            or not isinstance(code, str) or not fullmatch(r"[A-F0-9]{5}-[A-F0-9]{5}", code)
            or type(duration) is not int or not 1 <= duration <= 600
            or type(interval) is not int or not 5 <= interval <= 60):
        raise LinkError("Relay sent an invalid authorization request.")
    url = f"{VERIFY_URL}?{urlencode({'code': code})}"
    if payload.get("verification_uri") != VERIFY_URL or payload.get("verification_uri_complete") != url:
        raise LinkError("Relay sent an invalid authorization address.")
    return DeviceLink(proof, code, url, monotonic() + duration, interval)


def wait_for_approval(device, stopped):
    delay = device.interval
    while monotonic() < device.expires and not stopped.wait(min(delay, max(0, device.expires - monotonic()))):
        if monotonic() >= device.expires:
            break
        try:
            payload = request_link("poll", {"device_code": device.proof})
        except LinkError as error:
            if error.retry_after is None:
                raise
            delay = max(device.interval, error.retry_after)
            continue
        status = payload.get("status")
        if status == "authorized":
            if payload.get("token_type") != "Bearer":
                raise LinkError("Relay did not return a valid account link.")
            return RelayAccount.decode(payload)
        if status == "denied":
            raise LinkError("Relay authorization was declined. You can try again.")
        if status == "expired":
            break
        if status != "pending":
            raise LinkError("Relay sent an invalid authorization status.")
        delay = device.interval
    if stopped.is_set():
        return None
    raise LinkError("The authorization code expired. Link your account again.")


@dataclass(frozen=True)
class RelayAccess:
    account: RelayAccount | None = None
    online: bool = False
    can_remove_routes: bool = False


@dataclass(frozen=True)
class AccountStatus:
    account: RelayAccount
    key_state: str
    nickname_required: bool
    can_remove_routes: bool


def confirmed_account(account, payload):
    if (payload.get("account_id"), payload.get("email")) != (account.account_id, account.email):
        raise LinkError("Relay returned details for a different account.")
    return RelayAccount.decode({**payload, "access_token": account.token})


def inspect_account(code_path, account):
    payload = request_link("me", token=account.token)
    before = account
    account = confirmed_account(account, payload)
    state, identifier = payload.get("sync_key_state"), payload.get("sync_key_id")
    if (state not in ("available", "required", "revoked")
            or (state == "available" and (not isinstance(identifier, str) or not fullmatch(r"[a-f0-9]{32}", identifier)))):
        raise LinkError("Relay upload keys are unavailable. You can use offline mode.")
    key = read_sync_key(code_path, account)
    if key and (state != "available" or identifier != key.id) and read_sync_key(code_path, account) == key:
        sync_key_path(code_path).unlink(missing_ok=True)
    if account != before:
        save_linked_account(code_path, account)
    return AccountStatus(account, state, payload.get("nickname_required") is True or not account.nickname,
                         payload.get("can_remove_routes") is True)


def fetch_sync_key(code_path, account):
    if read_sync_key(code_path, account):
        return inspect_account(code_path, account)
    payload = request_link("sync-key", {}, token=account.token)
    account = confirmed_account(account, payload)
    scopes = payload.get("scopes")
    if (payload.get("token_type") != "Bearer" or not account.nickname or not isinstance(scopes, list)
            or not all(isinstance(scope, str) for scope in scopes) or not SCOPES.issubset(scopes)):
        raise LinkError("Relay did not grant the required minimap permissions.")
    key = SyncKey.decode({**payload, "device_id": account.device_id})
    save_linked_account(code_path, account)
    save_sync_key(code_path, key)
    return AccountStatus(account, "available", False, payload.get("can_remove_routes") is True)


class LinkWindow:
    def __init__(self, window, sync, on_link, *, account=None, startup=False):
        self.window, self.sync, self.account = window, sync, account
        self.on_link = on_link
        self.startup = startup
        self.worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="relay-account")
        self.stopped = Event()
        self.results = SimpleQueue()
        self.device = self.job = self.verified = None
        self.transition = None
        self.key = self.saved_key()
        self.closed = False
        window.title("Universal Minimap · Relay account")
        window.configure(bg=theme.BG, padx=12, pady=12)
        window.minsize(420, 0)
        window.resizable(False, False)
        window.protocol("WM_DELETE_WINDOW", self.close)
        window.after_idle(lambda: theme.dark_caption(window))
        if not startup:
            window.bind("<Escape>", lambda event: self.close())
        card = tk.Frame(window, bg=theme.SURFACE, highlightbackground=theme.DIVIDER, highlightthickness=1,
                        padx=20, pady=18)
        card.pack(fill="both", expand=True)
        tk.Frame(card, width=30, height=2, bg=theme.ACCENT).pack(anchor="w", pady=(0, 10))
        tk.Label(card, text="Relay account", anchor="w", bg=theme.SURFACE, fg=theme.TEXT,
                 font=(theme.FONT, 19, "bold")).pack(fill="x")
        self.description = tk.Label(card, text="Link Relay and fetch an upload key to go online.\n"
                                    + LIVE_NOTICE + "\n" + OFFLINE_NOTICE,
                                    bg=theme.SURFACE, fg=theme.MUTED, anchor="w", justify="left", wraplength=365,
                                    font=(theme.FONT, 10))
        self.description.pack(fill="x", pady=(4, 16))
        self.code = tk.Label(card, bg=theme.BG, fg=theme.ACCENT, font=("Consolas", 18, "bold"),
                             anchor="w", padx=10, pady=7, highlightbackground=theme.DIVIDER, highlightthickness=1)
        self.controls = tk.Frame(card, bg=theme.SURFACE)
        self.actions = tk.Frame(card, bg=theme.SURFACE)
        self.actions.pack(fill="x")
        self.link = self.button(card, "Link Relay account", self.start,
                                "Sign in and approve this install in Relay. Fetch an upload key to use online features.")
        self.open_browser = self.button(self.controls, "Open Relay", self.open_relay, "Reopen the browser approval page.")
        self.nickname = self.button(self.controls, "Set nickname", self.open_nickname,
                                    "Set the public name Relay uses for your maps, routes, and edits.")
        self.fetch = self.button(self.actions, "Fetch upload key", self.fetch_key,
                                 "Get this install’s private key. It enables sharing and downloading Relay maps and routes.",
                                 role="primary")
        self.online = self.button(self.actions, "Open minimap" if startup else "Go online", self.go_online,
                                  "Enable Relay sync and live player markers with the saved upload key.", role="primary")
        self.offline = self.button(self.actions, "Use offline mode", self.go_offline,
                                   "Use local maps and routes. An anonymous usage signal can reach Relay.")
        self.offline.pack(side="right")
        self.status = tk.Label(card, text="", bg=theme.SURFACE, fg=theme.MUTED, anchor="w", justify="left",
                               wraplength=365, font=(theme.FONT, 9))
        self.status.pack(fill="x", pady=(8, 0))
        self.timer = window.after(100, self.poll)
        self.update_controls()
        if self.account and self.startup and not self.sync.offline:
            self.start()

    @staticmethod
    def button(parent, title, command, hint, *, role="default"):
        button = theme.button(parent, title, command, role=role, large=True)
        tooltip(button, hint)
        return button

    def saved_key(self):
        try:
            return read_sync_key(self.sync.code_path, self.account)
        except (OSError, ValueError):
            return None

    def update_controls(self):
        for button in (self.link, self.open_browser, self.nickname, self.fetch, self.online):
            button.pack_forget()
        busy = self.job is not None
        self.link.configure(text="Check Relay account" if self.account else "Link Relay account",
                            state="disabled" if busy else "normal")
        show_controls = bool(self.account or self.device)
        theme.style_button(self.link, "default" if show_controls else "primary")
        if show_controls and not self.controls.winfo_manager():
            self.controls.pack(fill="x", before=self.actions, pady=(0, 8))
        elif not show_controls:
            self.controls.pack_forget()
        self.link.pack(in_=self.controls if show_controls else self.actions, side="left")
        if self.device and busy:
            self.open_browser.pack(side="left", padx=6)
        starts_online = self.key and self.verified and not self.verified.nickname_required
        can_fetch = self.verified and not self.verified.nickname_required and self.verified.key_state != "revoked"
        if self.verified and self.verified.nickname_required:
            self.nickname.pack(side="left", padx=6)
        if self.account and not self.key:
            self.fetch.configure(state="normal" if can_fetch and not busy else "disabled")
            self.fetch.pack(side="left")
        if starts_online:
            self.online.configure(state="disabled" if busy else "normal")
            self.online.pack(side="left")
        if self.account:
            notice = "Upload key saved." if self.key else "Fetch an upload key to unlock online features."
            self.description.configure(text=notice + "\n" + LIVE_NOTICE + "\n" + OFFLINE_NOTICE)

    def start(self):
        if self.job:
            return
        self.status.configure(text="Contacting Relay…")
        if self.account:
            self.job = "status", self.worker.submit(inspect_account, self.sync.code_path, self.account)
        else:
            self.job = "link", self.worker.submit(self.authorize)
        self.update_controls()

    def authorize(self):
        code, sync_ids = self.sync.legacy_migration()
        device = start_link(code, sync_ids)
        if self.stopped.is_set():
            return None
        self.results.put(device)
        account = wait_for_approval(device, self.stopped)
        if account and not self.stopped.is_set():
            save_linked_account(self.sync.code_path, account)
        return account

    def open_url(self, url):
        try:
            opened = webbrowser.open(url, new=2)
        except (OSError, webbrowser.Error):
            opened = False
        if not opened:
            self.window.clipboard_clear()
            self.window.clipboard_append(url)
            self.status.configure(text="Relay address copied. Open it in your browser.")

    def open_relay(self):
        if self.device:
            self.open_url(self.device.url)

    def open_nickname(self):
        self.status.configure(text="Save your nickname on Relay, then click Check Relay account.")
        self.open_url(NICKNAME_URL)

    def fetch_key(self):
        if (self.job or self.saved_key() or not self.verified or self.verified.nickname_required
                or self.verified.key_state == "revoked"):
            return
        self.job = "fetch", self.worker.submit(fetch_sync_key, self.sync.code_path, self.account)
        self.status.configure(text="Fetching an upload key…")
        self.update_controls()

    def go_online(self):
        if self.job or not self.saved_key() or not self.verified or self.verified.nickname_required:
            return
        try:
            set_offline_mode(self.sync.code_path, False)
        except OSError:
            self.status.configure(text="Could not save the online mode setting.")
            return
        self.on_link(RelayAccess(self.account, True, self.verified.can_remove_routes))
        self.close()

    def go_offline(self):
        try:
            set_offline_mode(self.sync.code_path, True)
        except OSError:
            self.status.configure(text="Could not save the offline mode setting.")
            return
        self.on_link(RelayAccess(self.account))
        self.close()

    def poll(self):
        self.timer = self.window.after(100, self.poll)
        try:
            self.device = self.results.get_nowait()
        except Empty:
            pass
        else:
            self.code.configure(text=self.device.code)
            self.code.pack(fill="x", before=self.actions, pady=(0, 10))
            self.status.configure(text="Confirm this code on Relay and approve the connection.")
            self.update_controls()
            self.open_relay()
        if self.job and self.job[1].done():
            (kind, job), self.job = self.job, None
            self.device = None
            self.code.configure(text="")
            self.code.pack_forget()
            try:
                result = job.result()
            except (OSError, ValueError) as error:
                self.verified = None
                if isinstance(error, LinkError) and error.status == 401:
                    self.key = self.account = None
                self.status.configure(text=str(error) if isinstance(error, LinkError) else "Could not save the Relay link.")
            else:
                if kind == "link" and result:
                    self.account = result
                    self.start()
                    return
                if result:
                    self.account, self.verified = result.account, result
                    self.key = self.saved_key()
                    if result.nickname_required:
                        message = "Set your Relay nickname before fetching your upload key."
                    elif result.key_state == "revoked":
                        message = "The upload key was revoked. Ask the Relay admin for a replacement."
                    elif kind == "fetch" and self.key:
                        message = "Upload key fetched. Sync enabled."
                        self.transition = self.window.after(1200, self.go_online)
                    elif self.key:
                        message = "Upload key saved. You can go online."
                    else:
                        message = "Fetch your upload key to enable Relay sync."
                    self.status.configure(text=message)
            self.update_controls()

    def close(self):
        if self.closed:
            return
        self.closed = True
        self.stopped.set()
        self.window.after_cancel(self.timer)
        if self.transition is not None:
            self.window.after_cancel(self.transition)
        self.worker.shutdown(wait=False, cancel_futures=True)
        if self.startup:
            self.window.quit()
        else:
            self.window.destroy()

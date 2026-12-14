"""Link the minimap to a Relay account using Relay's browser approval."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import dataclass, field
from http.client import HTTPException, HTTPSConnection
import json
import math
from queue import Empty, SimpleQueue
from re import fullmatch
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
FRIENDS = "/api/minimap-friends"
LOCATION = FRIENDS + "/location"
LOCATIONS = FRIENDS + "/locations"
OFFLINE_NOTICE = "Offline mode sends an anonymous usage signal when Relay is reachable."


class LinkError(ValueError):
    def __init__(self, message, retry_after=None, *, status=None):
        super().__init__(message)
        self.retry_after = retry_after
        self.status = status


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
            if response.status != 200:
                message = {401: "Link your Relay account again.", 404: "Relay could not find that friend or feature.",
                           409: "This request changed. Refresh friends and try again."}.get(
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


def friend_code(value):
    return isinstance(value, str) and fullmatch(r"[a-f0-9]{32}", value) is not None


def friend_rows(payload, field):
    rows = payload.get(field)
    if not isinstance(rows, list) or len(rows) > 250:
        raise LinkError("Relay returned an invalid friends list.")
    result = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        code, name = row.get("friend_code"), row.get("nickname")
        if friend_code(code) and isinstance(name, str) and 0 < len(name) <= 80 and name.isprintable():
            result.append((code, name, row))
    return result


def live_locations(payload):
    points = []
    for code, name, row in friend_rows(payload, "locations"):
        x, y = row.get("x"), row.get("y")
        if all(type(value) in (int, float) and abs(value) <= 1e8 for value in (x, y)):
            points.append((code, name, x, y))
    return tuple(points)


def exchange_locations(token, session, scope, pose, stopped=None):
    issue = None
    if session and pose and not (stopped and stopped.is_set()):
        level, fingerprint = scope
        try:
            payload = {"action": "update", "session_id": session, "map_id": level, "fingerprint": fingerprint,
                       "x": round(pose.x, 2), "y": round(pose.y, 2), "heading": round(math.degrees(pose.heading) % 360, 3) % 360}
            request_live(LOCATION, token=token, body=payload)
        except LinkError as error:
            if error.status not in (401, 409):
                raise
            issue = str(error)
    query = {"map": scope[0]}
    if scope[1]:
        query["fingerprint"] = scope[1]
    try:
        return live_locations(request_live(LOCATIONS, token=token, query=query)), issue
    except LinkError:
        if issue is not None:
            return (), issue
        raise


class RelayLive:
    """Track presence independently of map sync and publish positions only after consent."""

    def __init__(self):
        self.worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="relay-live")
        self.presence_id = token_hex(16)
        self.token = self.scope = self.pose = None
        self.sharing = self.enable_job = self.list_job = self.presence_job = None
        self.stopped = None
        self.next_presence = self.next_location = 0
        self.locations = ()
        self.locations_until = 0
        self.status = ""

    def account_changed(self, account, online):
        token = account.token if account and online else None
        if self.token != token:
            self.stop_sharing()
            self.token = token
            self.presence_id = token_hex(16)
            self.locations = ()
            self.next_presence = self.next_location = 0

    def set_map(self, scope, pose):
        if scope != self.scope:
            self.stop_sharing()
            self.scope = scope
            self.locations = ()
            self.next_location = 0
        self.pose = pose

    def start_sharing(self):
        if not self.token or not self.scope or not self.pose or self.sharing:
            return
        self.status = "Enabling location sharing…"
        self.sharing = token_hex(16)
        self.stopped = Event()
        body = {"action": "enable", "session_id": self.sharing}
        self.enable_job = self.worker.submit(request_live, LOCATION, token=self.token, body=body)

    def stop_sharing(self):
        if self.sharing:
            self.stopped.set()
            if self.enable_job:
                self.enable_job.cancel()
            body = {"action": "clear", "session_id": self.sharing}
            self.worker.submit(request_live, LOCATION, token=self.token, body=body)
            self.sharing = self.enable_job = self.stopped = None
            self.status = "Location sharing is off."

    def tick(self, now):
        if self.locations and now >= self.locations_until:
            self.locations = ()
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
        if self.enable_job and self.enable_job.done():
            try:
                if self.enable_job.result().get("ok") is not True:
                    raise LinkError("Relay did not enable location sharing.")
            except LinkError as error:
                self.stop_sharing()
                self.status = str(error)
            else:
                self.next_location = 0
                self.status = "Sharing with accepted friends on this map."
            self.enable_job = None
        if self.list_job and self.list_job[3].done():
            token, scope, sharing, job = self.list_job
            self.list_job = None
            if self.token == token and self.scope == scope:
                try:
                    self.locations, issue = job.result()
                    self.locations_until = now + 12
                    if issue and sharing == self.sharing:
                        self.stop_sharing()
                        self.status = issue
                except LinkError as error:
                    self.locations = ()
                    self.next_location = max(self.next_location, now + (error.retry_after or 5))
        if self.token and self.scope and self.list_job is None and now >= self.next_location and not self.enable_job:
            self.next_location = now + 5
            if self.sharing and not self.pose:
                self.stop_sharing()
            job = self.worker.submit(exchange_locations, self.token, self.sharing, self.scope, self.pose, self.stopped)
            self.list_job = self.token, self.scope, self.sharing, job

    def close(self):
        self.stop_sharing()
        self.worker.shutdown(wait=False)


class FriendWindow:
    SECTIONS = {"friends": "Friend", "incoming": "Incoming", "outgoing": "Outgoing", "blocked": "Blocked"}
    ACTIONS = {"friends": ("Remove", "Block"), "incoming": ("Accept", "Decline", "Block"),
               "outgoing": ("Cancel request",), "blocked": ("Unblock",)}

    def __init__(self, overlay):
        self.overlay, self.live = overlay, overlay.relay_live
        self.token = self.live.token
        self.job = self.timer = None
        self.rows = []
        self.account_code = ""
        self.window = tk.Toplevel(overlay.root)
        self.window.title("Relay friends")
        self.window.configure(bg=theme.PANEL, padx=14, pady=12)
        self.window.protocol("WM_DELETE_WINDOW", self.close)
        header = tk.Frame(self.window, bg=theme.PANEL)
        header.pack(fill="x")
        self.copy = overlay.button(header, "Copy my friend code", self.copy_code)
        self.copy.configure(state="disabled")
        self.copy.pack(side="left")
        self.share = overlay.button(header, "Share my location", self.toggle_sharing)
        self.share.pack(side="left", padx=6)
        tooltip(self.share, "Share your current vehicle position with accepted Relay friends on this map.")
        overlay.button(header, "Refresh", self.refresh).pack(side="right")
        request = tk.Frame(self.window, bg=theme.PANEL)
        request.pack(fill="x", pady=8)
        tk.Label(request, text="Friend code", bg=theme.PANEL, fg=theme.TEXT).pack(side="left", padx=(0, 5))
        self.code = theme.entry(request, width=33)
        self.code.pack(side="left", fill="x", expand=True)
        self.code.bind("<Return>", lambda _event: self.send_request())
        overlay.button(request, "Send request", self.send_request).pack(side="right", padx=(5, 0))
        self.list = tk.Listbox(self.window, width=50, height=10, bg=theme.BG, fg=theme.TEXT,
                               selectbackground=theme.SELECTION, exportselection=False)
        self.list.pack(fill="both", expand=True)
        self.list.bind("<<ListboxSelect>>", lambda _event: self.show_actions())
        self.actions = tk.Frame(self.window, bg=theme.PANEL)
        self.actions.pack(fill="x", pady=(6, 0))
        self.message = tk.Label(self.window, bg=theme.PANEL, fg=theme.MUTED, anchor="w")
        self.message.pack(fill="x")
        self.share_message = tk.Label(self.window, bg=theme.PANEL, fg=theme.MUTED, anchor="w")
        self.share_message.pack(fill="x")
        self.refresh()
        self.check_job()

    def close(self):
        if self.timer is not None:
            self.window.after_cancel(self.timer)
        self.overlay.friend_window = None
        self.window.destroy()

    def copy_code(self):
        if self.account_code:
            self.window.clipboard_clear()
            self.window.clipboard_append(self.account_code)
            self.message.configure(text="Friend code copied.")

    def toggle_sharing(self):
        if self.live.sharing:
            self.live.stop_sharing()
        else:
            self.live.start_sharing()

    def send_request(self):
        code = self.code.get().strip()
        if not friend_code(code) or code == self.account_code:
            self.message.configure(text="Paste another user’s 32-character Relay friend code.")
            return
        self.act("request", code)

    def act(self, action, code):
        if self.job is None:
            body = {"action": action, "friend_code": code}
            self.job = "action", self.live.worker.submit(request_live, FRIENDS, token=self.token, body=body)
            self.message.configure(text="Updating friends…")

    def refresh(self):
        if self.job is None:
            self.job = "list", self.live.worker.submit(request_live, FRIENDS, token=self.token)
            self.message.configure(text="Loading Relay friends…")

    def check_job(self):
        if self.token != self.live.token:
            self.close()
            return
        self.share.configure(text="Stop sharing" if self.live.sharing else "Share my location",
                             state="normal" if self.live.sharing or (self.live.scope and self.live.pose) else "disabled")
        self.share_message.configure(text=self.live.status or "Location sharing starts off.")
        if self.job and self.job[1].done():
            kind, job = self.job
            self.job = None
            try:
                result = job.result()
                if kind == "list":
                    self.show_friends(result)
                elif result.get("ok") is True:
                    self.code.delete(0, "end")
                    self.refresh()
                else:
                    raise LinkError("Relay did not confirm the change.")
            except LinkError as error:
                self.message.configure(text=str(error))
        self.timer = self.window.after(150, self.check_job)

    def show_friends(self, result):
        rows = [(section, code, name) for section in self.SECTIONS for code, name, _ in friend_rows(result, section)]
        self.rows = rows
        self.list.delete(0, "end")
        for section, _, name in rows:
            self.list.insert("end", f"{self.SECTIONS[section]} · {name}")
        code = result.get("friend_code")
        self.account_code = code if friend_code(code) else ""
        self.copy.configure(state="normal" if self.account_code else "disabled")
        self.message.configure(text="" if rows else "Share your code to add a friend.")
        self.show_actions()

    def show_actions(self):
        for button in self.actions.winfo_children():
            button.destroy()
        selected = self.list.curselection()
        if selected:
            section, code, _ = self.rows[selected[0]]
            for label in self.ACTIONS[section]:
                action = "remove" if label in ("Decline", "Cancel request") else label.lower()
                self.overlay.button(self.actions, label, lambda action=action: self.act(action, code)).pack(
                    side="left", padx=(0, 4))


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
        self.description = tk.Label(card, text="Link Relay and fetch an upload key to use online features.\n"
                                    + OFFLINE_NOTICE,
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
                                  "Enable Relay map and route sync with the saved upload key.", role="primary")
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
            self.description.configure(text=notice + "\n" + OFFLINE_NOTICE)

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

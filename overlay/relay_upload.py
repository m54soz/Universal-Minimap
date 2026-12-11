"""Windows credential storage and Relay's invite-only submission API."""

from base64 import urlsafe_b64encode
import ctypes as c
from ctypes import wintypes as w
from dataclasses import dataclass, field
from hashlib import sha256
from http.client import HTTPSConnection, HTTPException
import json
import re
import sys
from urllib.parse import urlencode

from map_cache import write_bytes


INVITE = re.compile(r"rmi1_([a-f0-9]{32})_[a-f0-9]{64}")
LINKED_TOKEN = re.compile(r"rml1_[a-f0-9]{32}_[a-f0-9]{64}")
SYNC_TOKEN = re.compile(r"rms1_([a-f0-9]{32})_[a-f0-9]{64}")
RELAY_HOST = "gptrelay.tech"
UPLOAD_PATHS = {"route": "/api/minimap-contributions/routes", "map": "/api/minimap-contributions/maps"}
MAP_CACHE_PATH = "/api/minimap-catalog/map-cache"


def retry_delay(response):
    delay = response.getheader("Retry-After", "").strip()[:8]
    return max(1, min(600, int(delay))) if delay.isdecimal() else 30


class MapCacheRateLimit(OSError):
    def __init__(self, response):
        super().__init__("Relay is limiting map downloads.")
        self.retry_after = retry_delay(response)


class DataBlob(c.Structure):
    _fields_ = [("size", w.DWORD), ("data", c.POINTER(c.c_ubyte))]


def windows_secret(data, *, decrypt):
    if sys.platform != "win32":
        raise OSError("Invite storage requires Windows.")
    crypt32 = c.WinDLL("crypt32", use_last_error=True)
    kernel32 = c.WinDLL("kernel32", use_last_error=True)
    protect = crypt32.CryptUnprotectData if decrypt else crypt32.CryptProtectData
    protect.argtypes = [c.POINTER(DataBlob), c.c_void_p, c.POINTER(DataBlob), c.c_void_p,
                        c.c_void_p, w.DWORD, c.POINTER(DataBlob)]
    protect.restype = w.BOOL
    kernel32.LocalFree.argtypes = [c.c_void_p]
    kernel32.LocalFree.restype = c.c_void_p
    buffer = (c.c_ubyte * len(data)).from_buffer_copy(data)
    source, result = DataBlob(len(data), buffer), DataBlob()
    if not protect(c.byref(source), None, None, None, None, 1, c.byref(result)):
        raise OSError("Windows could not open the local upload code.")
    try:
        return c.string_at(result.data, result.size)
    finally:
        kernel32.LocalFree(result.data)


def read_secret(path):
    try:
        with path.open("rb") as stream:
            saved = stream.read(8193)
    except FileNotFoundError:
        return None
    if not saved or len(saved) > 8192:
        raise ValueError("The saved Relay connection is invalid.")
    return windows_secret(saved, decrypt=True)


def read_legacy_code(path):
    saved = read_secret(path)
    if saved is None:
        return None
    code = saved.decode("ascii")
    if INVITE.fullmatch(code) is None:
        raise ValueError("The stored upload code is invalid.")
    return code


@dataclass(frozen=True)
class RelayAccount:
    token: str = field(repr=False)
    email: str
    account_id: str
    nickname: str = ""

    @property
    def device_id(self):
        return self.token.split("_")[1]

    @classmethod
    def decode(cls, payload):
        token, email, account_id = (payload.get(key) for key in ("access_token", "email", "account_id"))
        if (not isinstance(token, str) or not LINKED_TOKEN.fullmatch(token)
                or not isinstance(email, str) or len(email) > 254 or not email.isprintable()
                or any(char.isspace() for char in email) or not re.fullmatch(r"[^@]+@[^@]+", email)
                or not isinstance(account_id, str) or not re.fullmatch(r"[a-f0-9]{32}", account_id)):
            raise ValueError("Relay returned invalid account details.")
        nickname = payload.get("nickname")
        return cls(token, email, account_id, nickname if isinstance(nickname, str) and nickname.isprintable()
                   and 1 <= len(nickname) <= 80 else "")


def account_path(code_path):
    return code_path.with_name("relay-account.dat")


def read_linked_account(code_path):
    saved = read_secret(account_path(code_path))
    if saved is None:
        return None
    payload = json.loads(saved)
    if not isinstance(payload, dict):
        raise ValueError("The saved Relay connection is invalid.")
    return RelayAccount.decode(payload)


def save_linked_account(code_path, account):
    payload = {"access_token": account.token, "email": account.email, "account_id": account.account_id,
               "nickname": account.nickname}
    encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode()
    write_bytes(account_path(code_path), windows_secret(encoded, decrypt=False))


@dataclass(frozen=True)
class SyncKey:
    token: str = field(repr=False)
    account_id: str
    device_id: str

    @property
    def id(self):
        return SYNC_TOKEN.fullmatch(self.token)[1]

    @classmethod
    def decode(cls, payload):
        token, account, device = (payload.get(name) for name in ("access_token", "account_id", "device_id"))
        if (not isinstance(token, str) or not SYNC_TOKEN.fullmatch(token)
                or any(not isinstance(value, str) or not re.fullmatch(r"[a-f0-9]{32}", value)
                       for value in (account, device))):
            raise ValueError("The saved Relay sync key is invalid.")
        return cls(token, account, device)


def sync_key_path(code_path):
    return code_path.with_name("relay-sync-key.dat")


def read_sync_key(code_path, account):
    if not account:
        return None
    raw = read_secret(sync_key_path(code_path))
    if raw is None:
        return None
    payload = json.loads(raw)
    if not isinstance(payload, dict):
        raise ValueError("The saved Relay sync key is invalid.")
    key = SyncKey.decode(payload)
    return key if (key.account_id, key.device_id) == (account.account_id, account.device_id) else None


def save_sync_key(code_path, key):
    payload = {"access_token": key.token, "account_id": key.account_id, "device_id": key.device_id}
    raw = json.dumps(payload, separators=(",", ":")).encode()
    write_bytes(sync_key_path(code_path), windows_secret(raw, decrypt=False))


def offline_path(code_path):
    return code_path.with_name("relay-offline.mode")


def set_offline_mode(code_path, offline):
    path = offline_path(code_path)
    if offline:
        write_bytes(path, b"offline\n")
    else:
        path.unlink(missing_ok=True)


def read_upload_code(path):
    if offline_path(path).is_file():
        return None
    account = read_linked_account(path)
    if account:
        key = read_sync_key(path, account)
        return key.token if key else None
    return read_legacy_code(path)


def save_upload_code(path, code):
    code = code.strip()
    if not code:
        path.unlink(missing_ok=True)
    elif INVITE.fullmatch(code) is None:
        raise ValueError("Enter the complete Relay upload code.")
    else:
        write_bytes(path, windows_secret(code.encode("ascii"), decrypt=False))


def contributor_name(value):
    name = value.strip()
    return name if 1 <= len(name) <= 80 and name.isprintable() else ""


def contributor_header(contributor):
    return urlsafe_b64encode(contributor.encode("utf-8")).rstrip(b"=").decode("ascii")


def read_contributor_name(path):
    try:
        with path.open("rb") as source:
            return contributor_name(source.read(321).decode("utf-8"))
    except (OSError, ValueError):
        return ""


def save_contributor_name(path, value):
    name = contributor_name(value)
    if not name:
        raise ValueError("Enter an uploader name of up to 80 printable characters.")
    write_bytes(path, name.encode("utf-8"))


@dataclass(frozen=True)
class UploadResult:
    status: str
    message: str = ""
    retry_after: int = 30
    rate_limited: bool = False


def upload(kind, encoded, code, contributor):
    # The HTTP client sends exactly one HTTPS request and does not follow redirects.
    connection = HTTPSConnection(RELAY_HOST, timeout=4)
    try:
        headers = {
            "Authorization": f"Bearer {code}", "Content-Type": "application/json",
            "Accept": "application/json",
        }
        linked = bool(SYNC_TOKEN.fullmatch(code) or LINKED_TOKEN.fullmatch(code))
        if not linked:
            headers["X-Relay-Contributor"] = contributor_header(contributor)
        connection.request("POST", UPLOAD_PATHS[kind], encoded, headers)
        response = connection.getresponse()
        if response.status == 200:
            body = response.read(4097)
            data = json.loads(body) if len(body) <= 4096 else None
            if isinstance(data, dict) and data.get("status") == "accepted":
                return UploadResult("accepted")
        elif response.status in (401, 403):
            message = ("Relay no longer accepts this upload key. Check Relay account." if linked
                       else "Upload code is invalid or revoked.")
            return UploadResult("wait", message, 60)
        elif response.status in (400, 413, 415, 422):
            if response.status == 400 and kind == "map" and b'"origin":' in encoded:
                body = response.read(4097)
                try:
                    failure = json.loads(body) if len(body) <= 4096 else None
                except ValueError:
                    failure = None
                if isinstance(failure, dict) and failure.get("error") == "Minimap cache must contain exactly its supported fields.":
                    return UploadResult("wait", "Relay has not enabled map source labels yet. The queue will retry.", 60)
            return UploadResult("rejected", "Relay rejected this package.")
        elif response.status == 429:
            return UploadResult("wait", "Relay is limiting uploads. The queue will retry.",
                                max(5, retry_delay(response)), rate_limited=True)
    except (OSError, HTTPException, ValueError):
        pass
    finally:
        connection.close()
    return UploadResult("wait", "Relay could not confirm the upload. The queue will retry.")


def download_map_cache(code, level, fingerprint, limit):
    connection = HTTPSConnection(RELAY_HOST, timeout=4)
    try:
        query = urlencode({"map": level, "fingerprint": fingerprint, "version": 1})
        connection.request("GET", f"{MAP_CACHE_PATH}?{query}", headers={
            "Authorization": f"Bearer {code}", "Accept": "application/json",
        })
        response = connection.getresponse()
        if response.status in (401, 403, 404):
            return None
        if response.status == 429:
            raise MapCacheRateLimit(response)
        if response.status != 200:
            raise OSError("Relay map cache is temporarily unavailable.")
        encoded = response.read(limit + 1)
        checksum = response.getheader("X-Content-SHA256", "")
        if len(encoded) > limit or checksum != sha256(encoded).hexdigest():
            raise ValueError("Relay returned an invalid map cache checksum.")
        return encoded
    except HTTPException as error:
        raise OSError("Relay map cache is temporarily unavailable.") from error
    finally:
        connection.close()

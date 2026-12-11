"""Read app-only updates from the official public GitHub release."""

from dataclasses import dataclass
from hashlib import sha256
from io import BytesIO
import json
from pathlib import Path
import re
from tempfile import NamedTemporaryFile
from urllib.error import URLError
from urllib.parse import quote, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener
from zipfile import BadZipFile, ZipFile


REPOSITORY = "m54soz/Universal-Minimap"
LATEST_RELEASE = f"https://github.com/{REPOSITORY}/releases/latest"
RELEASE_API = f"https://api.github.com/repos/{REPOSITORY}/releases/latest"
RELEASE_FILE = "app-build.json"
ACTIVE_BUNDLE = ".app-update.zip"
CORE_MODULES = {"app_updates.py", "install_overlay.py", "live_reload.py"}
MAX_BUNDLE = 4 * 1024 * 1024
RELEASE_ASSET = re.compile(r"Universal-Minimap-App-([0-9a-f]{64})-([1-9][0-9]{0,13})\.zip")
APP_MODULE = re.compile(r"[a-z][a-z0-9_]{0,79}\.py")
ALLOWED_HOSTS = {"api.github.com", "github.com", "release-assets.githubusercontent.com", "objects.githubusercontent.com"}


@dataclass(frozen=True)
class AppBuild:
    core: str
    version: int

    @classmethod
    def parse(cls, value):
        if isinstance(value, dict):
            core, version = value.get("core"), value.get("version")
            if isinstance(core, str) and re.fullmatch(r"[0-9a-f]{64}", core) and type(version) is int and version > 0:
                return cls(core, version)
        raise ValueError("Invalid minimap release information.")


@dataclass(frozen=True)
class UpdateAsset:
    build: AppBuild
    url: str
    size: int
    digest: str


def read_build(path):
    with path.open("rb") as stream:
        return AppBuild.parse(json.loads(stream.read(1024)))


def get_bytes(url, maximum):
    def valid(candidate):
        target = urlsplit(candidate)
        return (target.scheme == "https" and target.netloc in ALLOWED_HOSTS and not target.fragment)

    class GitHubRedirect(HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, headers, newurl):
            if not valid(newurl):
                raise ValueError("GitHub returned an unexpected update destination.")
            return super().redirect_request(req, fp, code, msg, headers, newurl)

    if not valid(url):
        raise ValueError("Invalid GitHub update address.")
    request = Request(url, headers={"User-Agent": "Universal-Minimap", "Accept": "application/json, application/octet-stream"})
    try:
        with build_opener(GitHubRedirect).open(request, timeout=8) as response:
            data = response.read(maximum + 1)
    except URLError as exc:
        raise OSError("Could not connect to the official GitHub release.") from exc
    if len(data) > maximum:
        raise ValueError("The GitHub update exceeded its size limit.")
    return data


def find_update(current):
    release = json.loads(get_bytes(RELEASE_API, 512 * 1024))
    if not isinstance(release, dict) or release.get("draft") or release.get("prerelease"):
        raise ValueError("GitHub did not return a public stable release.")
    tag, assets = release.get("tag_name"), release.get("assets")
    if not isinstance(tag, str) or not re.fullmatch(r"windows-[0-9-]+(?:-r[1-9][0-9]*)?", tag) or not isinstance(assets, list):
        raise ValueError("GitHub did not return a Windows release.")
    for asset in assets:
        if not isinstance(asset, dict):
            continue
        name = asset.get("name")
        match = RELEASE_ASSET.fullmatch(name) if isinstance(name, str) else None
        if match is None:
            continue
        build = AppBuild(match[1], int(match[2]))
        if build.version <= current.version:
            continue
        url = f"https://github.com/{REPOSITORY}/releases/download/{quote(tag, safe='')}/{name}"
        size, digest = asset.get("size"), asset.get("digest")
        if (asset.get("browser_download_url") != url or type(size) is not int or not 0 < size <= MAX_BUNDLE or
                not isinstance(digest, str) or not re.fullmatch(r"sha256:[0-9a-f]{64}", digest)):
            raise ValueError("GitHub did not provide verified update metadata.")
        return UpdateAsset(build, url, size, digest.removeprefix("sha256:"))
    return None


def read_bundle(source):
    try:
        with ZipFile(source) as archive:
            entries = archive.infolist()
            if len(entries) > 100 or sum(entry.file_size for entry in entries) > MAX_BUNDLE:
                raise ValueError("The app update exceeds its size limit.")
            files = {}
            for entry in entries:
                name = entry.filename
                if name in files or (name != RELEASE_FILE and
                                     (not APP_MODULE.fullmatch(name) or name in CORE_MODULES or name.startswith("test_"))):
                    raise ValueError("The update includes an unexpected file.")
                files[name] = archive.read(entry)
    except (BadZipFile, RuntimeError, NotImplementedError) as exc:
        raise ValueError("The app update is not a readable ZIP file.") from exc
    if RELEASE_FILE not in files or "minimap_overlay.py" not in files:
        raise ValueError("The update is missing required files.")
    return AppBuild.parse(json.loads(files.pop(RELEASE_FILE))), files


def download_update(asset, current, destination):
    if asset.build.core != current.core or asset.build.version <= current.version:
        raise ValueError("This release requires the new Setup installer.")
    data = get_bytes(asset.url, asset.size)
    if len(data) != asset.size or sha256(data).hexdigest() != asset.digest:
        raise ValueError("The downloaded update failed its SHA-256 check.")
    build, _ = read_bundle(BytesIO(data))
    if build != asset.build:
        raise ValueError("The update version does not match the GitHub release.")
    with NamedTemporaryFile(dir=destination.parent, delete=False) as output:
        temporary = Path(output.name)
        try:
            output.write(data)
            output.close()
            temporary.replace(destination)
        finally:
            temporary.unlink(missing_ok=True)

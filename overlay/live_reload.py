"""Apply updates to the local overlay files and carry the running session forward."""

import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import time

from app_updates import ACTIVE_BUNDLE, CORE_MODULES, RELEASE_FILE, read_build, read_bundle


RELOAD_EXIT = 75
SCAN_SECONDS = 0.5
BOOT_SECONDS = 10
APP_ICON = "Universal Minimap.ico"
SHORTCUT_MARKER = ".desktop-shortcut-created"
SHORTCUT_VERSION = "icon-1"

SHORTCUT_SCRIPT = r"""
$ErrorActionPreference = 'Stop'
$folder = $env:UNIVERSAL_MINIMAP_FOLDER
$icon = [IO.Path]::Combine($folder, 'Universal Minimap.ico') + ',0'
$shell = New-Object -ComObject WScript.Shell
function Set-MinimapShortcut($directory, $name, $command, $description) {
    $target = [IO.Path]::Combine($folder, $command)
    if (-not [IO.File]::Exists($target)) { return }
    $path = [IO.Path]::Combine($directory, $name + '.lnk')
    if ([IO.File]::Exists($path)) {
        $link = $shell.CreateShortcut($path)
        if ($link.TargetPath -eq $target -and $link.IconLocation -in @('', ',0')) {
            $link.IconLocation = $icon
            $link.Save()
        }
        return
    }
    $temporary = [IO.Path]::Combine($directory, [Guid]::NewGuid().ToString() + '.lnk')
    try {
        $link = $shell.CreateShortcut($temporary)
        $link.TargetPath = $target
        $link.WorkingDirectory = $folder
        $link.Description = $description
        $link.IconLocation = $icon
        $link.WindowStyle = 7
        $link.Save()
        try { [IO.File]::Move($temporary, $path) } catch {
            if (-not [IO.File]::Exists($path)) { throw }
        }
    } finally {
        [IO.File]::Delete($temporary)
    }
}
Set-MinimapShortcut $folder 'Universal Minimap' 'Start Universal Minimap.cmd' 'Start Universal Minimap for BeamNG.drive'
Set-MinimapShortcut $folder 'Universal Minimap Offline Demo' 'Try Offline Demo.cmd' 'Try the offline minimap demo'
Set-MinimapShortcut $folder 'Universal Minimap Installer' 'Install Universal Minimap.cmd' 'Run the Universal Minimap installer'
$desktop = if ($env:UNIVERSAL_MINIMAP_DESKTOP) { $env:UNIVERSAL_MINIMAP_DESKTOP } else {
    $shell.SpecialFolders.Item('Desktop')
}
if (-not [IO.Directory]::Exists($desktop)) { exit 1 }
Set-MinimapShortcut $desktop 'Universal Minimap' 'Start Universal Minimap.cmd' 'Start Universal Minimap for BeamNG.drive'
[IO.File]::WriteAllText([IO.Path]::Combine($folder, $env:UNIVERSAL_MINIMAP_SHORTCUT_MARKER),
                       $env:UNIVERSAL_MINIMAP_SHORTCUT_VERSION)
"""


def read_sources(folder):
    return {path.name: path.read_bytes() for path in sorted(folder.glob("*.py"))
            if not path.name.startswith("test_")}


def stage(sources, workspace):
    for name, contents in sources.items():
        compile(contents, name, "exec")
    if "minimap_overlay.py" not in sources:
        raise ValueError("The minimap entry point is missing.")
    snapshot = TemporaryDirectory(dir=workspace)
    try:
        for name, contents in sources.items():
            (Path(snapshot.name) / name).write_bytes(contents)
        return snapshot
    except OSError:
        snapshot.cleanup()
        raise


def background_process_options():
    if sys.platform != "win32":
        return {}
    startup = subprocess.STARTUPINFO()
    startup.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    startup.wShowWindow = subprocess.SW_HIDE
    return {"startupinfo": startup, "creationflags": subprocess.CREATE_NO_WINDOW}


def create_desktop_shortcut(folder, *, desktop=None):
    """Install branded launcher shortcuts without blocking startup."""
    try:
        if (sys.platform != "win32" or not (folder / "Start Universal Minimap.cmd").is_file()
                or not (folder / APP_ICON).is_file()):
            return None
        marker = folder / SHORTCUT_MARKER
        if marker.is_file() and marker.read_text(encoding="ascii") == SHORTCUT_VERSION:
            return None
        shell = Path(os.environ.get("SystemRoot", "C:/Windows")) / "System32/WindowsPowerShell/v1.0/powershell.exe"
        environment = dict(os.environ, UNIVERSAL_MINIMAP_FOLDER=str(folder),
                           UNIVERSAL_MINIMAP_SHORTCUT_MARKER=SHORTCUT_MARKER,
                           UNIVERSAL_MINIMAP_SHORTCUT_VERSION=SHORTCUT_VERSION,
                           UNIVERSAL_MINIMAP_DESKTOP=str(desktop) if desktop is not None else "")
        return subprocess.Popen([str(shell), "-NoProfile", "-NonInteractive", "-Command", SHORTCUT_SCRIPT],
                                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                env=environment, **background_process_options())
    except (OSError, UnicodeError):
        return None  # Starting the overlay still works when shortcut creation is unavailable.


def validate(snapshot):
    check = subprocess.run(
        [sys.executable, "-B", "-c", "import minimap_overlay, render; from PIL import ImageTk"],
        cwd=snapshot.name, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=BOOT_SECONDS,
        **background_process_options(),
    )
    if check.returncode:
        raise ValueError(check.stderr.decode("utf-8", errors="replace").strip() or "Import check failed.")


class ReloadSession:
    """Files shared only by this launcher and its current overlay process."""

    def __init__(self, directory):
        self.directory = Path(directory)
        self.request = self.directory / "reload"
        self.ready = self.directory / "ready"
        self.state = self.directory / "state.json"
        self.snapshot_request = self.directory / "capture-session"
        self.snapshot = self.directory / "captured-session.json"
        self.build = self.directory / RELEASE_FILE
        self.app_update = self.directory / "app-update.zip"
        self.update_error = self.directory / "app-update-error"

    def read(self):
        try:
            return read_saved_state(self.state)
        except (OSError, ValueError):
            return {}

    def write(self, state, *, snapshot=False):
        target = self.snapshot if snapshot else self.state
        temporary = target.with_suffix(".tmp")
        temporary.write_text(json.dumps(state, allow_nan=False), encoding="utf-8")
        temporary.replace(target)

    def start(self, snapshot, arguments, build=None):
        self.ready.unlink(missing_ok=True)
        if build is not None:
            self.build.write_text(json.dumps(vars(build)), encoding="ascii")
        script = Path(snapshot.name) / "minimap_overlay.py"
        return subprocess.Popen([sys.executable, "-B", str(script), *arguments,
                                 "--reload-session", str(self.directory)], **background_process_options())

    def ready_within(self, child):
        deadline = time.monotonic() + BOOT_SECONDS
        while child.poll() is None and time.monotonic() < deadline:
            if self.ready.exists():
                return True
            time.sleep(0.1)
        return False


def read_saved_state(path):
    with path.open("rb") as stream:
        value = json.loads(stream.read(4 * 1024 * 1024 + 1))
    if not isinstance(value, dict):
        raise ValueError("Invalid saved minimap session.")
    return value


def supervise(folder, arguments, initial_state=None):
    arguments = ("--install-folder", str(folder), *arguments)
    with TemporaryDirectory(prefix="beamng-minimap-") as workspace:
        session = ReloadSession(workspace)
        baseline = observed = read_sources(folder)
        build, app_sources = None, None
        installed_bundle = folder / ACTIVE_BUNDLE
        try:
            build = read_build(folder / RELEASE_FILE)
            if installed_bundle.is_file():
                installed, files = read_bundle(installed_bundle)
                if installed.core == build.core and installed.version > build.version:
                    app_sources = files
        except (OSError, ValueError):
            pass  # The installer copy remains available when a saved update cannot be read.
        reload_args = tuple(arg for arg in arguments if arg not in ("--replace-overlay", "--show-relay-setup"))
        active = stage(baseline, workspace)
        if initial_state is not None:
            session.write(initial_state)
        if app_sources is not None:
            cached = None
            try:
                cached = stage(updated_sources(baseline, baseline, app_sources), workspace)
                validate(cached)
                active.cleanup()
                active, build = cached, installed
            except (OSError, SyntaxError, ValueError, subprocess.TimeoutExpired):
                if cached:
                    cached.cleanup()
                app_sources = None
        child = session.start(active, arguments, build)
        pending = None
        while child.poll() is None:
            time.sleep(SCAN_SECONDS)
            try:
                sources = read_sources(folder)
            except OSError:
                continue  # An editor or extractor may have a source file locked.
            remote = build is not None and session.app_update.is_file()
            if not remote and sources == observed:
                pending = None
                continue
            if not remote and sources != pending:
                pending = sources
                continue

            observed, pending = sources, None
            candidate = None
            next_build, next_app = build, app_sources
            try:
                if remote:
                    next_build, next_app = read_bundle(session.app_update)
                    if next_build.core != build.core or next_build.version <= build.version:
                        raise ValueError("The app update is for another installation or already applied.")
                candidate = stage(updated_sources(baseline, sources, next_app), workspace)
                validate(candidate)
            except (OSError, SyntaxError, ValueError, subprocess.TimeoutExpired) as exc:
                if candidate:
                    candidate.cleanup()
                if remote:
                    reject_update(session, "Could not validate the app update.")
                print(f"Minimap update skipped: {exc}", file=sys.stderr)
                continue

            session.request.touch()
            try:
                exit_code = child.wait(timeout=BOOT_SECONDS)
            except subprocess.TimeoutExpired:
                try:
                    session.request.unlink()
                except FileNotFoundError:
                    # The overlay already accepted the request and is releasing its resources.
                    exit_code = child.wait()
                else:
                    candidate.cleanup()
                    if remote:
                        reject_update(session, "The minimap was busy. Try the update again.")
                    continue
            session.request.unlink(missing_ok=True)
            if exit_code != RELOAD_EXIT:
                candidate.cleanup()
                break

            child = session.start(candidate, reload_args, next_build)
            ready = session.ready_within(child)
            if ready and remote:
                try:
                    session.app_update.replace(installed_bundle)
                except OSError:
                    ready = False
            if ready:
                active.cleanup()
                active = candidate
                build, app_sources = next_build, next_app
            else:
                if child.poll() is None:
                    child.terminate()
                    child.wait()
                candidate.cleanup()
                if remote:
                    reject_update(session, "Update could not start. Restored the previous version.")
                print("Minimap update could not start. Restoring the previous version.", file=sys.stderr)
                child = session.start(active, reload_args, build)
                if not session.ready_within(child):
                    if child.poll() is None:
                        child.terminate()
                        child.wait()
                    break
            session.state.unlink(missing_ok=True)
        active.cleanup()
        return child.wait()


def updated_sources(baseline, local, app_sources):
    if app_sources is None:
        return local
    core = {name: data for name, data in local.items() if name in CORE_MODULES}
    # Keep watching files the user edits in the current session.
    edits = {name: data for name, data in local.items() if name not in CORE_MODULES and baseline.get(name) != data}
    return core | app_sources | edits


def reject_update(session, reason):
    session.app_update.unlink(missing_ok=True)
    session.update_error.write_text(reason, encoding="utf-8")


def main():
    folder = Path(__file__).resolve().parent
    arguments = sys.argv[1:]
    if any(arg in ("--check", "--help", "-h", "--import-map-cache", "--archive-installed-maps", "--link-relay") or arg.startswith("--import-map-cache=")
           for arg in arguments):
        return subprocess.call([sys.executable, str(folder / "minimap_overlay.py"), *arguments])
    try:
        initial_state = None
        if "--restore-session" in arguments:
            index = arguments.index("--restore-session")
            if index + 1 == len(arguments):
                raise ValueError("--restore-session needs a saved minimap session file.")
            initial_state = read_saved_state(Path(arguments[index + 1]))
            del arguments[index:index + 2]
        if "--demo" not in arguments:
            create_desktop_shortcut(folder)
        return supervise(folder, arguments, initial_state)
    except (OSError, SyntaxError, ValueError) as exc:
        # The launcher uses pythonw, so the initial error needs a visible surface.
        from tkinter import messagebox
        messagebox.showerror("Universal Minimap Overlay", str(exc))
        return 1


if __name__ == "__main__":
    sys.exit(main())

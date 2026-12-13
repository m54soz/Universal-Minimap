"""Install the Windows minimap under the current user's Documents folder."""

from pathlib import Path
from re import fullmatch
from shutil import copy2, copytree
import subprocess
from tempfile import TemporaryDirectory
import sys
from time import monotonic

from app_updates import RELEASE_FILE


INSTALL_FILES = (
    "Install Universal Minimap.cmd", "Start Universal Minimap.cmd", "Try Offline Demo.cmd", "READ ME.txt",
    "README.md", "Universal Minimap.ico", "install_overlay.py",
    "minimap_overlay.py", "animated_hud.py", "app_updates.py", "beamng_data.py", "beammp_servers.py", "drift.py", "drift_arrows.py", "drift_editor.py", "live_reload.py",
    "map_cache.py", "map_library.py", "map_preview.py", "native_raster.py", "present_lane.py", "preview_composition.py", "relay_browser.py", "relay_catalog.py", "relay_link.py", "relay_maps.py", "relay_routes.py", "relay_sync.py",
    "relay_upload.py", "region_motion_bounds.py", "render.py", "road_arrow_renderer.py", "route_worker.py", "tooltips.py", "ui_theme.py", "windows.py",
)
SYNC_FOLDER = "relay sync"


def documents_install():
    return Path.home() / "Documents" / "universal-minimap"


def can_start_runtime(runtime):
    interpreters = [runtime / name for name in ("python.exe", "pythonw.exe")]
    arguments = ["-E", "-s", "-B", "-c", "import ssl, tkinter; from PIL import ImageTk"]
    try:
        return all(executable.is_file() and subprocess.run(
            [str(executable), *arguments], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), timeout=10
        ).returncode == 0 for executable in interpreters)
    except (OSError, subprocess.TimeoutExpired):
        return False


def runtime_install_target(root, name):
    existing = sorted((p for p in root.glob(f"{name}*") if p.name == name or p.name.removeprefix(name + "-").isdigit()),
                      reverse=True)
    if not existing:
        return root / name
    if can_start_runtime(existing[0]):
        return None
    repair = max((int(p.name.removeprefix(name + "-")) for p in existing if p.name != name), default=0) + 1
    return root / f"{name}-{repair:06}"


def install(source, destination, report=None):
    source, destination = source.resolve(), destination.resolve()
    if source == destination:
        (destination / SYNC_FOLDER).mkdir(parents=True, exist_ok=True)
        return
    files = {name: (source / name).read_bytes() for name in INSTALL_FILES}
    if (source / RELEASE_FILE).is_file():
        files[RELEASE_FILE] = (source / RELEASE_FILE).read_bytes()
    for name, contents in files.items():
        if name.endswith(".py"):
            compile(contents, name, "exec")
    destination.mkdir(parents=True, exist_ok=True)
    (destination / SYNC_FOLDER).mkdir(exist_ok=True)
    with TemporaryDirectory(prefix=".install-", dir=destination) as temporary:
        stage = Path(temporary)
        for name, contents in files.items():
            (stage / name).write_bytes(contents)
        for runtime in (source / "runtimes").glob("win-x64-*"):
            if not fullmatch(r"win-x64-[0-9]{8}(?:-[0-9]+)?", runtime.name) or not (runtime / "python.exe").is_file():
                continue
            target_runtime = runtime_install_target(destination / "runtimes", runtime.name)
            if target_runtime is None:
                continue
            target_runtime.parent.mkdir(exist_ok=True)
            staged_runtime = stage / runtime.name
            if report is None:
                copytree(runtime, staged_runtime)
            else:
                report("Copying the bundled Windows runtime...")
                last_report = monotonic()

                def copy_runtime_file(original, target):
                    nonlocal last_report
                    copied = copy2(original, target)
                    now = monotonic()
                    if now - last_report >= 15:
                        report("Still copying the bundled Windows runtime...")
                        last_report = now
                    return copied

                copytree(runtime, staged_runtime, copy_function=copy_runtime_file)
            if not can_start_runtime(staged_runtime):
                raise OSError("The bundled runtime could not start. Extract the full ZIP again and rerun the installer.")
            staged_runtime.replace(target_runtime)
        for name in files:
            (stage / name).replace(destination / name)
    try:
        (destination / "START HERE.txt").unlink(missing_ok=True)
    except OSError:
        pass  # A previous copy can be open in a text editor during an update.


def copy_legacy_sync(legacy, destination):
    if not legacy.is_dir() or legacy.resolve() == destination.resolve():
        return
    packages = {
        "outbox": r"(map|route)-[a-f0-9]{64}\.relay-\1\.json",
        "receipts": r"(map|route)-[a-f0-9]{64}\.relay-\1\.json",
        "inbox": r"(?:map-[a-f0-9]{64}\.relay-map|route-[a-f0-9]{32}\.relay-route)\.json",
    }
    for folder in legacy.iterdir():
        if (not folder.is_dir() or folder.is_symlink()
                or (fullmatch(r"Relay Sync [a-f0-9]{12}", folder.name) is None and folder.name.casefold() != SYNC_FOLDER)):
            continue
        for name, pattern in packages.items():
            source = folder / name
            if not source.is_dir() or source.is_symlink():
                continue
            target = destination / SYNC_FOLDER / name
            target.mkdir(parents=True, exist_ok=True)
            for file in source.iterdir():
                copy = target / file.name
                if not copy.exists() and file.is_file() and not file.is_symlink() and fullmatch(pattern, file.name):
                    try:
                        copy2(file, copy)
                    except FileNotFoundError:
                        pass  # A connected minimap may have just removed a delivered package.


def main():
    destination = documents_install()
    try:
        install(Path(__file__).resolve().parent, destination, report=lambda text: print(text, flush=True))
        copy_legacy_sync(destination.with_name("Universal Minimap"), destination)
    except (OSError, SyntaxError) as error:
        print(f"Installation failed: {error}", file=sys.stderr)
        return 1
    print(f"Installed in {destination}")
    print("Open Start Universal Minimap.cmd in that folder. The first launch creates a desktop shortcut.")
    return 0


if __name__ == "__main__":
    sys.exit(main())

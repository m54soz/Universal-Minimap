"""Build the single-file Windows installer from a prepared x64 runtime archive."""

from argparse import ArgumentParser
from ast import Assign, Name, literal_eval, parse
from contextlib import nullcontext
from dataclasses import asdict
from hashlib import sha256
import json
import os
from pathlib import Path
import re
from shutil import copyfile
import subprocess
import sys
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo


ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / "overlay"
RUNTIME_DIR = re.compile(r"runtimes/(win-x64-[0-9]{8})/(.+)")
SETUP_TAG = re.compile(r"windows-[0-9]{4}-[0-9]{2}-[0-9]{2}(?:-r[1-9][0-9]*)?")
SETUP_PAYLOAD = "Universal-Minimap-Setup-payload.zip"
sys.path.insert(0, str(SOURCE))
from app_updates import AppBuild, CORE_MODULES, MAX_BUNDLE, RELEASE_FILE, REPOSITORY, parse_update_index


def install_files():
    tree = parse((SOURCE / "install_overlay.py").read_text(encoding="utf-8"))
    return next(literal_eval(node.value) for node in tree.body
                if isinstance(node, Assign) and any(isinstance(target, Name) and target.id == "INSTALL_FILES"
                                                   for target in node.targets))


def store(archive, name, data):
    # Fixed metadata makes both archives reproducible for the same inputs.
    entry = ZipInfo(name, (2020, 1, 1, 0, 0, 0))
    entry.compress_type = ZIP_DEFLATED
    archive.writestr(entry, data, compresslevel=9)


def write_payload(runtime_zip, target, release=None, update_dir=None, active=None):
    core = sha256()
    app_sources = {}

    def add_core(name, data):
        core.update(name.encode("utf-8") + b"\0" + sha256(data).digest())

    for name in ("WindowsSetup.cs", "WindowsSetup.manifest"):
        add_core(name, (Path(__file__).with_name(name)).read_bytes().replace(b"\r\n", b"\n"))

    setup_archive = ZipFile(target, "w") if target is not None else nullcontext()
    with setup_archive as archive, ZipFile(runtime_zip) as source:
        runtimes = []
        for entry in source.infolist():
            expected = RUNTIME_DIR.fullmatch(entry.filename)
            if expected is None or entry.is_dir():
                continue
            parts = entry.filename.split("/")
            if any(part in ("", ".", "..") or ":" in part or "\\" in part for part in parts):
                raise ValueError("The supplied runtime archive contains an invalid file path.")
            if "__pycache__" in parts or entry.filename.endswith((".pyc", ".pyo")):
                continue
            runtimes.append(entry.filename)
        versions = {entry.split("/")[1] for entry in runtimes}
        if len(versions) != 1:
            raise ValueError("Supply exactly one prepared Windows x64 runtime.")
        version = versions.pop()
        required = {f"runtimes/{version}/{name}" for name in ("python.exe", "pythonw.exe", "LICENSE.txt")}
        if not required.issubset(runtimes):
            raise ValueError("The runtime must include python.exe, pythonw.exe, and its license.")
        for filename in sorted(install_files()):
            content = (SOURCE / filename).read_bytes()
            if filename.endswith((".py", ".cmd", ".txt", ".md")):
                content = content.replace(b"\r\n", b"\n")
            if filename.endswith(".cmd"):
                content = content.replace(b"\n", b"\r\n")
            if filename.endswith(".py"):
                compile(content, filename, "exec")
                if filename not in CORE_MODULES:
                    app_sources[filename] = content
            if filename in CORE_MODULES or filename.endswith((".cmd", ".ico")):
                add_core(filename, content)
            if archive is not None:
                store(archive, filename, content)
        for filename in sorted(runtimes):
            content = source.read(filename)
            add_core(filename, content)
            if archive is not None:
                store(archive, filename, content)
        if release is not None:
            build = AppBuild(core.hexdigest(), release)
            build_json = json.dumps(asdict(build)).encode("ascii")
            if archive is not None:
                store(archive, RELEASE_FILE, build_json)
    if update_dir is not None:
        if active is not None and (build.core != active.core or build.version <= active.version):
            raise ValueError("An app-only update requires the current Setup core and a newer app build number.")
        update_dir.mkdir(parents=True, exist_ok=True)
        bundle = update_dir / build.bundle_name
        with ZipFile(bundle, "w") as archive:
            store(archive, RELEASE_FILE, build_json)
            for filename, content in app_sources.items():
                store(archive, filename, content)
        data = bundle.read_bytes()
        if len(data) > MAX_BUNDLE:
            raise ValueError("The app bundle exceeds the download limit.")
        index = {"schema": 1, "app": {**asdict(build), "size": len(data), "sha256": sha256(data).hexdigest()}}
        (update_dir / "windows-x64.json").write_text(json.dumps(index, indent=2) + "\n", encoding="utf-8")
    return version


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--runtime-zip", type=Path, required=True,
                        help="Trusted Windows ZIP containing a prepared runtimes/win-x64-YYYYMMDD directory")
    parser.add_argument("--output", type=Path, default=ROOT / "dist/Universal-Minimap-Setup.exe")
    delivery = parser.add_mutually_exclusive_group()
    delivery.add_argument("--setup-tag", help="Public versioned Windows Setup release tag")
    delivery.add_argument("--payload-url", help="Explicit HTTPS address for a test download installer")
    delivery.add_argument("--embedded", action="store_true", help="Embed the payload in an unversioned local test installer")
    delivery.add_argument("--app-only", action="store_true", help="Generate a compatible app bundle and index without compiling Setup")
    parser.add_argument("--payload-output", type=Path, help="Write the exact ZIP that the download installer will verify")
    parser.add_argument("--release", type=int, help="Increasing public release number for in-app updates")
    parser.add_argument("--app-output-dir", type=Path, help="Write the app bundle ZIP and update index")
    parser.add_argument("--active-index", type=Path, help="Published index to check before building an app-only update")
    options = parser.parse_args()
    if options.release is not None and not 0 < options.release < 10 ** 14:
        parser.error("Release number must be positive and at most 14 digits.")
    if options.app_output_dir and options.release is None:
        parser.error("--app-output-dir requires --release.")
    if options.app_only:
        if not options.app_output_dir or not options.active_index or options.payload_output:
            parser.error("--app-only requires --release, --app-output-dir, and --active-index.")
        try:
            active = parse_update_index(json.loads(options.active_index.read_bytes())).build
            write_payload(options.runtime_zip, None, options.release, options.app_output_dir, active)
        except (ValueError, OSError) as error:
            parser.error(str(error))
        return 0
    if options.active_index:
        parser.error("--active-index is only used with --app-only.")
    if options.setup_tag:
        if not SETUP_TAG.fullmatch(options.setup_tag) or options.release is None:
            parser.error("Use a windows-YYYY-MM-DD or windows-YYYY-MM-DD-rN tag and a --release number.")
        options.payload_url = f"https://github.com/{REPOSITORY}/releases/download/{options.setup_tag}/{SETUP_PAYLOAD}"
        options.payload_output = options.payload_output or options.output.parent / SETUP_PAYLOAD
        if options.payload_output.name != SETUP_PAYLOAD:
            parser.error(f"The public Setup payload must be named {SETUP_PAYLOAD}.")
    elif options.release is not None:
        parser.error("A versioned Setup build requires --setup-tag. Use --app-only for routine app updates.")
    elif not options.payload_url and not options.embedded:
        parser.error("Choose --setup-tag for a release, --payload-url for a test download or --embedded for a local-only test.")
    if options.payload_url:
        url = urlsplit(options.payload_url)
        if url.scheme != "https" or not url.hostname or url.username or url.password or url.fragment or url.query:
            parser.error("Use a public HTTPS payload URL without credentials, a query, or a fragment.")
        if options.payload_output is None:
            parser.error("--payload-url requires --payload-output.")
    if options.output.suffix.lower() != ".exe":
        parser.error("Choose an .exe output name.")
    framework = Path(os.environ.get("SystemRoot", "C:/Windows")) / "Microsoft.NET/Framework64/v4.0.30319"
    compiler = framework / "csc.exe"
    if not compiler.is_file():
        parser.error("Build the Windows installer on Windows x64 with .NET Framework 4 installed.")
    output = options.output.resolve()
    output.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix=".windows-setup-", dir=output.parent) as temporary:
        stage = Path(temporary)
        payload = stage / "payload.zip"
        version = write_payload(options.runtime_zip, payload, options.release, options.app_output_dir)
        digest = sha256(payload.read_bytes()).hexdigest()
        config = stage / "setup.config"
        config.write_text(f"{digest}\n{options.payload_url or ''}\n{version}\n", encoding="utf-8")
        program = stage / output.name
        arguments = [str(compiler), "/nologo", "/target:winexe", "/platform:x64", "/optimize+",
                     f"/out:{program}", f"/reference:{framework / 'System.IO.Compression.dll'}",
                     f"/win32manifest:{Path(__file__).with_name('WindowsSetup.manifest')}",
                     f"/win32icon:{SOURCE / 'Universal Minimap.ico'}",
                     f"/resource:{config},setup.config"]
        if options.embedded:
            arguments.append(f"/resource:{payload},setup.payload")
        subprocess.run([*arguments, str(Path(__file__).with_name("WindowsSetup.cs"))], check=True)
        program.replace(output)
        if options.payload_output:
            options.payload_output.parent.mkdir(parents=True, exist_ok=True)
            copyfile(payload, options.payload_output)
    print(f"{output.name}  {output.stat().st_size:,} bytes")
    print(f"Payload SHA-256  {digest}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

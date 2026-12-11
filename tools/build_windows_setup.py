"""Build the single-file Windows installer from a prepared x64 runtime archive."""

from argparse import ArgumentParser
from ast import Assign, Name, literal_eval, parse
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
sys.path.insert(0, str(SOURCE))
from app_updates import CORE_MODULES, RELEASE_FILE


def install_files():
    tree = parse((SOURCE / "install_overlay.py").read_text(encoding="utf-8"))
    return next(literal_eval(node.value) for node in tree.body
                if isinstance(node, Assign) and any(isinstance(target, Name) and target.id == "INSTALL_FILES"
                                                   for target in node.targets))


def write_payload(runtime_zip, target, release=None, update_dir=None):
    def store(name, data):
        # Fixed metadata makes the release payload reproducible for the same inputs.
        entry = ZipInfo(name, (2020, 1, 1, 0, 0, 0))
        entry.compress_type = ZIP_DEFLATED
        archive.writestr(entry, data, compresslevel=9)

    core = sha256()
    app_sources = {}

    def add_core(name, data):
        core.update(name.encode("utf-8") + b"\0" + sha256(data).digest())

    for name in ("WindowsSetup.cs", "WindowsSetup.manifest"):
        add_core(name, (Path(__file__).with_name(name)).read_bytes())

    with ZipFile(runtime_zip) as source, ZipFile(target, "w") as archive:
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
            if filename.endswith(".py"):
                compile(content, filename, "exec")
                if filename not in CORE_MODULES:
                    app_sources[filename] = content
            if filename in CORE_MODULES or filename.endswith((".cmd", ".ico")):
                add_core(filename, content)
            store(filename, content)
        for filename in sorted(runtimes):
            content = source.read(filename)
            add_core(filename, content)
            store(filename, content)
        if release is not None:
            build = json.dumps({"core": core.hexdigest(), "version": release}).encode("ascii")
            store(RELEASE_FILE, build)
    if update_dir is not None:
        update_dir.mkdir(parents=True, exist_ok=True)
        with ZipFile(update_dir / f"Universal-Minimap-App-{core.hexdigest()}-{release}.zip", "w") as archive:
            store(RELEASE_FILE, build)
            for filename, content in app_sources.items():
                store(filename, content)
    return version


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--runtime-zip", type=Path, required=True,
                        help="Trusted Windows ZIP containing a prepared runtimes/win-x64-YYYYMMDD directory")
    parser.add_argument("--output", type=Path, default=ROOT / "dist/Universal-Minimap-Setup.exe")
    parser.add_argument("--payload-url", help="Optional public HTTPS URL for the separately published payload ZIP")
    parser.add_argument("--payload-output", type=Path, help="Write the exact ZIP that the download installer will verify")
    parser.add_argument("--release", type=int, help="Increasing public release number for in-app updates")
    parser.add_argument("--app-output-dir", type=Path, help="Write the app-only update ZIP for the same release")
    options = parser.parse_args()
    if options.release is not None and not 0 < options.release < 10 ** 14:
        parser.error("Release number must be positive and at most 14 digits.")
    if options.app_output_dir and options.release is None:
        parser.error("--app-output-dir requires --release.")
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
        if not options.payload_url:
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

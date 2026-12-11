"""Build the single-file Windows installer from a prepared x64 runtime archive."""

from argparse import ArgumentParser
from ast import Assign, Name, literal_eval, parse
from hashlib import sha256
import os
from pathlib import Path
import re
from shutil import copyfile
import subprocess
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo


ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / "overlay"
RUNTIME_DIR = re.compile(r"runtimes/(win-x64-[0-9]{8})/(.+)")


def install_files():
    tree = parse((SOURCE / "install_overlay.py").read_text(encoding="utf-8"))
    return next(literal_eval(node.value) for node in tree.body
                if isinstance(node, Assign) and any(isinstance(target, Name) and target.id == "INSTALL_FILES"
                                                   for target in node.targets))


def write_payload(runtime_zip, target):
    def store(name, data):
        # Fixed metadata makes the release payload reproducible for the same inputs.
        entry = ZipInfo(name, (2020, 1, 1, 0, 0, 0))
        entry.compress_type = ZIP_DEFLATED
        archive.writestr(entry, data, compresslevel=9)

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
        for filename in install_files():
            content = (SOURCE / filename).read_bytes()
            if filename.endswith(".py"):
                compile(content, filename, "exec")
            store(filename, content)
        for filename in sorted(runtimes):
            store(filename, source.read(filename))
    return version


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--runtime-zip", type=Path, required=True,
                        help="Trusted Windows ZIP containing a prepared runtimes/win-x64-YYYYMMDD directory")
    parser.add_argument("--output", type=Path, default=ROOT / "dist/Universal-Minimap-Setup.exe")
    parser.add_argument("--payload-url", help="Optional public HTTPS URL for the separately published payload ZIP")
    parser.add_argument("--payload-output", type=Path, help="Write the exact ZIP that the download installer will verify")
    options = parser.parse_args()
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
        version = write_payload(options.runtime_zip, payload)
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

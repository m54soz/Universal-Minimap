"""Check a Windows update bundle or numbered Setup release against the release log."""

from argparse import ArgumentParser
from hashlib import sha256
import json
import os
from pathlib import Path
import re
from tempfile import TemporaryDirectory
from urllib.request import urlretrieve
from zipfile import BadZipFile, ZipFile

from build_windows_setup import (
    AppBuild, CORE_MODULES, RELEASE_FILE, REPOSITORY, RUNTIME_DIR, SETUP_PAYLOAD, SETUP_TAG, SOURCE,
    install_files, parse_update_index,
)
from app_updates import read_bundle

INSTALLER = "Universal-Minimap-Setup.exe"
ROOT = Path(__file__).resolve().parents[1]


def release_record(build, changelog):
    if not re.search(rf"^## {build.version}(?:\s|$)", changelog.read_text(encoding="utf-8"), re.MULTILINE):
        raise ValueError(f"Add build {build.version} to CHANGELOG.md before publication.")


def verify_app(updates, changelog, *, check_source=False):
    index = parse_update_index(json.loads((updates / "windows-x64.json").read_bytes()))
    bundle = updates / index.build.bundle_name
    if bundle.stat().st_size != index.size or sha256(bundle.read_bytes()).hexdigest() != index.digest:
        raise ValueError("The update archive does not match its size and SHA-256 in the index.")
    build, files = read_bundle(bundle)
    if build != index.build:
        raise ValueError("The update archive and index identify different builds.")
    release_record(build, changelog)
    if check_source:
        expected = {name: (SOURCE / name).read_bytes().replace(b"\r\n", b"\n") for name in install_files()
                    if name.endswith(".py") and name not in CORE_MODULES}
        if files != expected:
            raise ValueError("The app bundle does not match the published Python sources.")
    return f"Verified app update **{build.version}** with SHA-256 `{index.digest}`."


def verify_setup(assets, changelog, tag):
    binary = (assets / INSTALLER).read_bytes()
    payload = assets / SETUP_PAYLOAD
    with payload.open("rb") as stream:
        digest = sha256()
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    expected = digest.hexdigest()
    if not binary.startswith(b"MZ") or expected.encode("ascii") not in binary:
        raise ValueError("The Windows installer does not contain the expected payload SHA-256.")
    with ZipFile(payload) as archive:
        entries = archive.namelist()
        runtimes = {match[1] for path in entries if (match := RUNTIME_DIR.fullmatch(path))}
        allowed = set(install_files()) | {RELEASE_FILE}
        if (len(runtimes) != 1 or len(entries) != len(set(entries))
                or any(path not in allowed and not RUNTIME_DIR.fullmatch(path) for path in entries)
                or any(part in ("", ".", "..") or ":" in part or "\\" in part
                       for path in entries for part in path.split("/"))):
            raise ValueError("The Setup payload contains unexpected files or runtime paths.")
        runtime = next(iter(runtimes))
        expected_entries = allowed | {f"runtimes/{runtime}/{name}" for name in ("python.exe", "pythonw.exe", "LICENSE.txt")}
        if not expected_entries.issubset(entries) or archive.testzip() is not None:
            raise ValueError("The Setup payload is missing required files or failed its ZIP check.")
        build = AppBuild.parse(json.loads(archive.read(RELEASE_FILE)))
    release_record(build, changelog)
    return f"Verified Setup **{tag}** for build **{build.version}** with payload SHA-256 `{expected}`."


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--changelog", type=Path, default=ROOT / "CHANGELOG.md")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--updates", type=Path)
    mode.add_argument("--setup-tag")
    parser.add_argument("--check-app-source", action="store_true", help="Compare app update modules with this checkout.")
    parser.add_argument("--setup-assets", type=Path, help="Use existing Setup assets instead of downloading them.")
    args = parser.parse_args()
    try:
        if args.updates is not None:
            result = verify_app(args.updates, args.changelog, check_source=args.check_app_source)
        elif not SETUP_TAG.fullmatch(args.setup_tag) or "-r" not in args.setup_tag:
            raise ValueError("Use a numbered Setup tag such as windows-2026-12-13-r15.")
        elif args.setup_assets is not None:
            result = verify_setup(args.setup_assets, args.changelog, args.setup_tag)
        else:
            with TemporaryDirectory() as directory:
                assets = Path(directory)
                for filename in (INSTALLER, SETUP_PAYLOAD):
                    urlretrieve(f"https://github.com/{REPOSITORY}/releases/download/{args.setup_tag}/{filename}",
                                assets / filename)
                result = verify_setup(assets, args.changelog, args.setup_tag)
    except (BadZipFile, OSError, ValueError) as exc:
        parser.exit(1, f"{exc}\n")
    print(result)
    if summary := os.environ.get("GITHUB_STEP_SUMMARY"):
        with Path(summary).open("a", encoding="utf-8") as stream:
            stream.write(result + "\n")


if __name__ == "__main__":
    main()

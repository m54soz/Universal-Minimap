#!/usr/bin/env python3
"""Validate and package the Universal Minimap as a BeamNG user mod.

Run from any directory: python tools/build_mod.py
Use --check to validate the source tree without writing an archive.
Only the files below mod/ are included, with no extra wrapper directory.
"""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path, PurePosixPath
import sys
import zipfile


ROOT = Path(__file__).resolve().parent.parent
APP_PATH = "ui/modules/apps/UniversalMinimap"
REQUIRED_FILES = tuple(f"{APP_PATH}/{name}" for name in (
    "app.json", "app.js", "core.js", "drift.js", "app.css", "app.png",
)) + ("lua/ge/extensions/universalMinimap.lua", "lua/ge/extensions/universalMinimapDetails.lua",
      "lua/ge/extensions/universalMinimapControls.lua", "lua/ge/extensions/universalMinimapDrift.lua",
      "lua/ge/extensions/core/input/actions/universalMinimap.json",
      "settings/inputmaps/keyboard_universal_minimap.json", "settings/inputmaps/mouse_universal_minimap.json")
ARCHIVE_TIME = (1980, 1, 1, 0, 0, 0)


def source_files(source: Path) -> list[tuple[str, bytes]]:
    """Return validated archive members, in deterministic order."""
    source = source.resolve(strict=True)
    if not source.is_dir():
        raise ValueError(f"Mod source is not a directory: {source}")
    members: list[tuple[str, bytes]] = []
    seen: set[str] = set()
    for path in sorted(source.rglob("*")):
        # Do not let a linked file or directory introduce files outside mod/.
        if path.is_symlink() or (hasattr(path, "is_junction") and path.is_junction()):
            raise ValueError(f"Linked paths are not allowed in the mod: {path}")
        if not path.is_file():
            continue
        name = path.relative_to(source).as_posix()
        parts = PurePosixPath(name).parts
        if "\\" in name or ":" in name or any(p in ("", ".", "..") or p.startswith(".") for p in parts):
            raise ValueError(f"Unsafe or hidden package path: {name}")
        if name.casefold() in seen:
            raise ValueError(f"Duplicate package path (ignoring case): {name}")
        seen.add(name.casefold())
        payload = path.read_bytes()
        if path.suffix.lower() in (".json", ".js", ".css", ".lua", ".html", ".svg"):
            try:
                decoded = payload.decode("utf-8")
            except UnicodeDecodeError as exc:
                raise ValueError(f"Text file is not UTF-8: {name}") from exc
            if path.suffix.lower() == ".json":
                try:
                    parsed = json.loads(decoded)
                except json.JSONDecodeError as exc:
                    raise ValueError(f"Invalid JSON in {name}: {exc}") from exc
                if name == f"{APP_PATH}/app.json" and not isinstance(parsed, dict):
                    raise ValueError("The BeamNG app.json must contain a JSON object")
        members.append((name, payload))
    names = {name for name, _ in members}
    missing = sorted(set(REQUIRED_FILES) - names)
    if missing:
        raise ValueError("Missing required mod files: " + ", ".join(missing))
    return members


def build(source: Path, output: Path) -> dict[str, object]:
    members = source_files(source)
    output = output.resolve()
    if output.is_relative_to(source.resolve()):
        raise ValueError("Archive output must be outside the mod source directory")
    output.parent.mkdir(parents=True, exist_ok=True)
    temporary = output.with_name(output.name + ".tmp")
    try:
        with zipfile.ZipFile(temporary, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as archive:
            for name, payload in members:
                info = zipfile.ZipInfo(name, date_time=ARCHIVE_TIME)
                info.compress_type = zipfile.ZIP_DEFLATED
                info.create_system = 3
                info.external_attr = 0o100644 << 16
                archive.writestr(info, payload, compress_type=zipfile.ZIP_DEFLATED, compresslevel=9)
        # Check CRCs before replacing a previously built package.
        with zipfile.ZipFile(temporary) as archive:
            bad_member = archive.testzip()
            if bad_member:
                raise ValueError(f"Archive verification failed: {bad_member}")
        temporary.replace(output)
    finally:
        temporary.unlink(missing_ok=True)
    return {
        "archive": str(output),
        "files": len(members),
        "bytes": output.stat().st_size,
        "sha256": hashlib.sha256(output.read_bytes()).hexdigest(),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, default=ROOT / "mod")
    parser.add_argument("--output", type=Path, default=ROOT / "dist" / "universal-minimap.zip")
    parser.add_argument("--check", action="store_true", help="Validate mod files without creating a ZIP")
    args = parser.parse_args()
    try:
        if args.check:
            members = source_files(args.source)
            print(json.dumps({"valid": True, "files": len(members)}, indent=2))
        else:
            print(json.dumps(build(args.source, args.output), indent=2))
    except (OSError, ValueError, zipfile.BadZipFile) as exc:
        print(f"Build failed: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

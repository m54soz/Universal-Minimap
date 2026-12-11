"""Packaging contract checks; no game/profile files are changed."""
import importlib.util
import base64
import json
from pathlib import Path
import tempfile
import unittest
import zipfile


SCRIPT = Path(__file__).resolve().parents[1] / "tools" / "build_mod.py"
SPEC = importlib.util.spec_from_file_location("build_mod", SCRIPT)
build_mod = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(build_mod)


class PackageTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.source = self.root / "mod"
        self.app = self.source / build_mod.APP_PATH
        self.app.mkdir(parents=True)
        for name in ("app.js", "core.js", "drift.js", "app.css"):
            (self.app / name).write_text("/* fixture */\n", encoding="utf-8")
        (self.app / "app.json").write_text(json.dumps({"name": "Universal Minimap"}), encoding="utf-8")
        (self.app / "app.png").write_bytes(base64.b64decode(
            "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
        ))
        extension = self.source / "lua/ge/extensions/universalMinimap.lua"
        extension.parent.mkdir(parents=True)
        extension.write_text("return {}\n", encoding="utf-8")
        extension.with_name("universalMinimapDetails.lua").write_text("return {}\n", encoding="utf-8")
        extension.with_name("universalMinimapControls.lua").write_text("return {}\n", encoding="utf-8")
        extension.with_name("universalMinimapDrift.lua").write_text("return {}\n", encoding="utf-8")
        for path in ("lua/ge/extensions/core/input/actions/universalMinimap.json", "settings/inputmaps/keyboard_universal_minimap.json", "settings/inputmaps/mouse_universal_minimap.json"):
            target = self.source / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text("{}\n", encoding="utf-8")

    def test_archive_is_directly_installable_and_reproducible(self):
        first = self.root / "first.zip"
        second = self.root / "second.zip"
        result = build_mod.build(self.source, first)
        build_mod.build(self.source, second)
        self.assertEqual(first.read_bytes(), second.read_bytes())
        with zipfile.ZipFile(first) as archive:
            self.assertEqual(set(archive.namelist()), set(build_mod.REQUIRED_FILES))
            self.assertIsNone(archive.testzip())
        self.assertEqual(result["files"], len(build_mod.REQUIRED_FILES))

    def test_missing_app_file_rejected(self):
        (self.app / "app.js").unlink()
        with self.assertRaisesRegex(ValueError, "Missing required"):
            build_mod.build(self.source, self.root / "bad.zip")

    def test_missing_engine_extension_rejected(self):
        (self.source / "lua/ge/extensions/universalMinimap.lua").unlink()
        with self.assertRaisesRegex(ValueError, "universalMinimap.lua"):
            build_mod.build(self.source, self.root / "bad.zip")

    def test_missing_details_module_rejected(self):
        (self.source / "lua/ge/extensions/universalMinimapDetails.lua").unlink()
        with self.assertRaisesRegex(ValueError, "universalMinimapDetails.lua"):
            build_mod.build(self.source, self.root / "bad.zip")

    def test_missing_thumbnail_rejected(self):
        (self.app / "app.png").unlink()
        with self.assertRaisesRegex(ValueError, "app.png"):
            build_mod.build(self.source, self.root / "bad.zip")

    def test_invalid_metadata_rejected_before_replacing_package(self):
        output = self.root / "existing.zip"
        output.write_bytes(b"keep existing package")
        (self.app / "app.json").write_text("{broken", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "Invalid JSON"):
            build_mod.build(self.source, output)
        self.assertEqual(output.read_bytes(), b"keep existing package")

    def test_non_utf8_code_rejected(self):
        (self.app / "app.js").write_bytes(b"\xff\xfe")
        with self.assertRaisesRegex(ValueError, "not UTF-8"):
            build_mod.source_files(self.source)

    def test_archive_cannot_be_written_into_source(self):
        with self.assertRaisesRegex(ValueError, "outside"):
            build_mod.build(self.source, self.source / "recursive.zip")


if __name__ == "__main__":
    unittest.main()

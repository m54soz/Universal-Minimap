"""Package the runtime from a clean, complete Windows x64 Python installation."""

from argparse import ArgumentParser
from datetime import date
from pathlib import Path
import re
from zipfile import ZIP_DEFLATED, ZipFile


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--python-home", type=Path, required=True,
                        help="Complete CPython folder with Tcl/Tk and Pillow installed")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--revision", default=date.today().strftime("%Y%m%d"))
    parser.add_argument("--native-dir", type=Path,
                        help="Folder with the four DLLs built by build_windows_native.cmd")
    args = parser.parse_args()
    native_libraries = ()
    if args.native_dir is not None:
        native_libraries = tuple(args.native_dir / name for name in (
            "UniversalMinimapRaster.dll", "UniversalMinimapGpuRoute.dll",
            "MinimapMotionReceiver.dll", "UniversalMinimapPreview.dll",
        ))
        if not all(path.is_file() for path in native_libraries):
            parser.error("--native-dir must contain all four minimap DLLs.")
    if not re.fullmatch(r"[0-9]{8}", args.revision):
        parser.error("--revision must have the form YYYYMMDD.")
    python = args.python_home.resolve()
    library = python / "Lib"
    packages = library / "site-packages"
    pillow_metadata = list(packages.glob("pillow-*.dist-info"))
    required = [python / "python.exe", python / "pythonw.exe", python / "LICENSE.txt",
                python / "DLLs/_tkinter.pyd", packages / "PIL/__init__.py"]
    if not all(path.is_file() for path in required) or len(pillow_metadata) != 1 or not (python / "tcl").is_dir():
        parser.error("Supply a complete Windows Python installation with Tcl/Tk, its license, and one Pillow install.")
    top = (path for path in python.iterdir() if path.name in ("python.exe", "pythonw.exe", "LICENSE.txt")
           or re.fullmatch(r"(?:python\d*|vcruntime\d+(?:_\d+)?)\.dll", path.name, re.IGNORECASE))
    libraries = [python / "DLLs", python / "tcl", packages / "PIL", pillow_metadata[0]]
    if (packages / "pillow.libs").is_dir():
        libraries.append(packages / "pillow.libs")
    output = args.output.resolve()
    output.parent.mkdir(parents=True, exist_ok=True)
    prefix = f"runtimes/win-x64-{args.revision}/"
    with ZipFile(output, "w", compression=ZIP_DEFLATED, compresslevel=9) as archive:
        for path in native_libraries:
            archive.write(path, prefix + path.name)
        for path in sorted(top):
            archive.write(path, prefix + path.name)
        for path in sorted(library.iterdir()):
            if path.name == "site-packages":
                continue
            libraries.append(path)
        for folder in libraries:
            for path in sorted(folder.rglob("*")) if folder.is_dir() else (folder,):
                relative = path.relative_to(python)
                if (path.is_file() and not path.is_symlink() and "__pycache__" not in relative.parts
                        and path.suffix not in (".pyc", ".pyo")):
                    archive.write(path, prefix + relative.as_posix())
    print(output)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

# Build and test on Windows x64

Use the .NET Framework C# compiler and a CPython installation with Tcl/Tk and Pillow. Reuse a prepared runtime ZIP containing `runtimes/win-x64-YYYYMMDD` or use the commands below to create one. For the native renderer, run them from a Visual Studio x64 Native Tools Command Prompt with the Windows SDK installed. Keep the Python and Pillow license notices in the runtime.

```powershell
tools\build_windows_native.cmd
python tools/prepare_windows_runtime.py --python-home C:\Path\To\Python --native-dir dist\native --output dist\windows-runtime.zip
python tools/build_windows_setup.py --runtime-zip dist\windows-runtime.zip
python -m unittest discover -s overlay -p "test_overlay.py"
```

The default build creates an offline installer. Omit the native build command and `--native-dir` to build a compatibility installer with the software renderer. For a small download installer, also pass `--payload-url` with the public HTTPS release URL and `--payload-output` with a local ZIP path. Publish that exact ZIP at the URL so setup can verify its checksum before installing.

For a public Windows release, also pass `--release` with a number higher than the previous release and `--app-output-dir dist`. Attach both `Universal-Minimap-Setup.exe` and the generated `Universal-Minimap-App-*.zip` to the same GitHub `windows-YYYY-MM-DD` release (or a `-rN` revision tag). The app checks GitHub's SHA-256 digest before applying the ZIP. Use a new runtime folder version when bundled runtime files change so Setup installs the new runtime alongside the previous copy.

# Build and test on Windows x64

Use the .NET Framework C# compiler and a CPython installation with Tcl/Tk and Pillow. Reuse a prepared runtime ZIP containing `runtimes/win-x64-YYYYMMDD` or run the first command below to create one. Keep the Python and Pillow license notices in the runtime.

```powershell
python tools/prepare_windows_runtime.py --python-home C:\Path\To\Python --output dist\windows-runtime.zip
python tools/build_windows_setup.py --runtime-zip dist\windows-runtime.zip
python -m unittest discover -s overlay -p "test_overlay.py"
```

The default build creates an offline installer. For a small download installer, also pass `--payload-url` with the public HTTPS release URL and `--payload-output` with a local ZIP path. Publish that exact ZIP at the URL so setup can verify its checksum before installing.

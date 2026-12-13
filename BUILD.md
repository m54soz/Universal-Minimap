# Build and test on Windows x64

Use the .NET Framework C# compiler and a CPython installation with Tcl/Tk and Pillow. Reuse a prepared runtime ZIP containing `runtimes/win-x64-YYYYMMDD` or use the commands below to create one. For the native renderer, run them from a Visual Studio x64 Native Tools Command Prompt with the Windows SDK installed. Keep the Python and Pillow license notices in the runtime.

```powershell
tools\build_windows_native.cmd
python tools/prepare_windows_runtime.py --python-home C:\Path\To\Python --native-dir dist\native --output dist\windows-runtime.zip
python tools/build_windows_setup.py --runtime-zip dist\windows-runtime.zip
python -m unittest discover -s overlay -p "test_overlay.py"
```

The default build embeds the app and runtime for offline testing. Omit the native build command and `--native-dir` if you need a software-renderer test build.

## Publish a Setup update

Create a numbered GitHub Release only when a core Setup file changes or Setup adds or removes a required file. Use the tag format `windows-YYYY-MM-DD-rN`. Increase the numeric build passed to `--release` and include it in the release notes. Use a new runtime folder version when runtime files change so Setup can install it alongside the previous runtime.

Use the download installer for distribution. Pass `--payload-url` with the public HTTPS URL of the payload and `--payload-output` with a local ZIP path. Publish the ZIP at that exact URL. Setup verifies its SHA-256 before installing the app and runtime. Setup should contain the bootstrap and its required resources. The app fetches or generates additional data locally.

Use `--app-output-dir dist` to generate the versioned app archive. The installed updater currently discovers it in the latest GitHub Setup release and checks GitHub's SHA-256 digest before applying it. A separate update feed for ordinary app changes is tracked in [issue #1](https://github.com/m54soz/Universal-Minimap/issues/1). Until the installed updater can use that feed, keep app-only changes out of new Setup releases.

Review the repository guides and update relevant issues when working on GitHub. Keep issues about confirmed failures and planned changes current, and close them when the fix is verified.

# Build and test on Windows x64

Use CPython with Tcl/Tk and Pillow to run the tests. Windows Setup also needs the .NET Framework C# compiler. Use the Visual Studio x64 Native Tools Command Prompt with the Windows SDK to rebuild changed native DLLs. Reuse the exact prepared runtime when its files have not changed.

```powershell
python -m unittest discover -s overlay -p "test_overlay.py"
tools\build_windows_native.cmd
python tools/prepare_windows_runtime.py --python-home C:\Path\To\Python --native-dir dist\native --revision YYYYMMDD --output dist\windows-runtime.zip
```

## Routine app update

Save the public `updates/windows-x64.json` from `windows-app-updates` as `dist/active-index.json`. Pass the next build number and the exact runtime used by the current Setup. The builder checks that the core matches the active feed.

```powershell
python tools/build_windows_setup.py --app-only --runtime-zip dist\windows-runtime.zip --release BUILD_NUMBER --active-index dist\active-index.json --app-output-dir dist\app
python tools/verify_windows_publication.py --updates dist\app
```

Commit the ZIP and `windows-x64.json` together under `updates/` on `windows-app-updates`. Keep previous ZIPs available for clients with a cached index. The client checks size, SHA-256 and build metadata before applying a bundle. Verify **Updates** and the launcher against an older build on the same core.

## Numbered Windows Setup release

Create a numbered Setup release when the installer, its required files, or the Windows runtime change. Increment the runtime directory revision when its files change. Retain the Python and Pillow license notices in the runtime.

```powershell
python tools/build_windows_setup.py --runtime-zip dist\windows-runtime.zip --setup-tag windows-YYYY-MM-DD-rN --release BUILD_NUMBER --app-output-dir dist\app
python tools/verify_windows_publication.py --setup-tag windows-YYYY-MM-DD-rN --setup-assets dist
```

Attach `Universal-Minimap-Setup.exe` and the exact `Universal-Minimap-Setup-payload.zip` to the matching GitHub release. Setup embeds the SHA-256 expected for that download. For the first release migrating older installs, also attach the matching `Universal-Minimap-App-*.zip` so the previous updater can show that new Setup is required. Publish the app bundle and index on `windows-app-updates` as well. Verify a fresh install and upgrade in isolated profiles. For offline installer development, `--embedded` builds an unversioned local test installer.

## Release record and GitHub Actions

Record fixes, verification and outstanding work under **Unreleased** in `CHANGELOG.md` as you go. Before publishing an app update or Setup release, move the shipped entries into a heading with its numeric build, such as `## 2026121315`. Include the test evidence and link relevant issues or Setup releases. Review the guides and update or close issues when the evidence changes.

Keep `.github/workflows/windows.yml` synchronized on `main` and `windows-app-updates` when the verification workflow changes. GitHub Actions runs the source tests on `main` and pull requests, verifies the app manifest and ZIP when the feed branch updates, and checks the payload and installer published with a numbered Setup release. Open **Actions → Windows build and release checks** to see the job results and the published build numbers and checksums. To check an existing Setup release, run the workflow from `main` with its Setup tag. Record the live BeamMP test separately for gameplay changes.

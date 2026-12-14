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
python tools/verify_windows_publication.py --updates dist\app --check-app-source
```

Commit the ZIP, `windows-x64.json`, and a `windows-source.txt` containing the exact `main` source commit together under `updates/` on `windows-app-updates`. Keep previous ZIPs available for clients with a cached index. The client checks size, SHA-256 and build metadata before applying a bundle. Verify **Updates** and the launcher against an older build on the same core.

## Numbered Windows Setup release

Create a numbered Setup release when the installer, its required files, or the Windows runtime change. Increment the runtime directory revision when its files change. Retain the Python and Pillow license notices in the runtime.

```powershell
python tools/build_windows_setup.py --runtime-zip dist\windows-runtime.zip --setup-tag windows-YYYY-MM-DD-rN --release BUILD_NUMBER --app-output-dir dist\app
python tools/verify_windows_publication.py --setup-tag windows-YYYY-MM-DD-rN --setup-assets dist
```

Attach `Universal-Minimap-Setup.exe` and the exact `Universal-Minimap-Setup-payload.zip` to the matching GitHub release. Setup embeds the SHA-256 expected for that download. For the first release migrating older installs, also attach the matching `Universal-Minimap-App-*.zip` so the previous updater can show that new Setup is required. Publish the app bundle and index on `windows-app-updates` as well. Verify a fresh install and upgrade in isolated profiles. For offline installer development, `--embedded` builds an unversioned local test installer.

## Release record and GitHub Actions

Record changes, test outcomes, experiments set aside, and open issues under **Unreleased** in `CHANGELOG.md` between uploads. Before publishing an app update or Setup release, move the shipped entries into a heading with its numeric build, such as `## 2026121315`. Include test evidence and link relevant issues or Setup releases. Review the guides and update or close issues as the evidence changes.

Review `.github/workflows/windows.yml` for each version and update its checks when the build, tests, or publication files change. Commit workflow changes to both `main` and `windows-app-updates` together. The feed job checks that the workflows match and verifies the manifest and ZIP against the recorded source commit. GitHub Actions also runs the Windows source tests and checks the payload and installer for numbered Setup releases. Open **Actions → Windows build and release checks** after publishing and confirm the relevant jobs passed for that build. Run the workflow from `main` with a Setup tag to recheck that release. Record live BeamMP results in the changelog for gameplay changes.

# Universal Minimap for BeamNG.drive

A standalone Windows overlay for single-player and BeamMP. The minimap uses MotionSim telemetry for your vehicle and reads roads and terrain from the level. A BeamMP server owner can run their server as usual.

## Install

Download [Universal-Minimap-Setup.exe](https://github.com/m54soz/Universal-Minimap/releases/latest/download/Universal-Minimap-Setup.exe) from the current release.

1. Run **Universal-Minimap-Setup.exe**. It puts the minimap and its Windows runtime in `%USERPROFILE%\Documents\universal-minimap`.
2. Click **Start Universal Minimap** when setup finishes. The first launch creates a **Universal Minimap** desktop shortcut.
3. In BeamNG, set the display to **Borderless** or **Windowed**. Enable **MotionSim UDP protocol** in **Options → Other → Protocols** and use **127.0.0.1** on port **4444**.
4. Enter a vehicle. Use **[** and **]** to zoom, or hold **2** and scroll. Use **Preview** for the large map and **Drift Route** to create or edit a route.

[Quick-start guide](overlay/READ%20ME.txt) · [Full controls, route editing, Relay and troubleshooting](overlay/README.md)

## Features

- Vehicle-up and north-up maps, with optional Camera Up in single-player.
- Roads, terrain, landmarks, mph, and an accurate scale. Map geometry is cached for reuse. The overlay hides behind other windows and while the BeamNG pause menu is open.
- A large pannable map, route editing with up to 50 waypoints, and saved versions you can restore. Saved routes retain their name, coordinates and exact path.
- Single-player road chevrons and **Go to start** through BeamNG's optional MCP server. Choose route arrows, drift-line arrows or both.
- Local use in **Use offline mode**. Link Relay and fetch an upload key for the shared route and map libraries. You can browse, preview and save routes for other maps, and edit them when the required map data is available.
- Automatic sync for eligible stock maps and maps from a recognized live BeamMP server. Disk-only mods remain local. Routes and map uploads queue locally during outages.

Minimap preferences, route saves, caches and account credentials live in the user's local profile. Windows protects the saved account credentials. The source and installer contain no user saves or keys.

## Build and test on Windows x64

The installer compiles with the Windows .NET Framework C# compiler. Supply an existing trusted runtime ZIP containing `runtimes/win-x64-YYYYMMDD`, or prepare one from a clean, complete CPython installation with Tcl/Tk and Pillow. Keep the Python and Pillow license notices in the runtime.

```powershell
python tools/prepare_windows_runtime.py --python-home C:\Path\To\Python --output dist\windows-runtime.zip
python tools/build_windows_setup.py --runtime-zip dist\windows-runtime.zip
python -m unittest discover -s overlay -p "test_overlay.py"
```

The default build produces a single offline executable. For a public download build, pass `--payload-url` and `--payload-output` to create a smaller setup and a separate release ZIP. Publish the generated payload at the exact HTTPS URL in the setup. Setup checks the SHA-256 before extracting it.

The [legacy BeamNG HUD app](LEGACY-HUD.md) remains available as source. The standalone Windows installer is the version intended for BeamMP users.


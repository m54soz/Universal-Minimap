# Universal Minimap for BeamNG.drive

A standalone Windows overlay for single-player and BeamMP. The minimap uses MotionSim telemetry for your vehicle and reads roads and terrain from the level. A BeamMP server owner can run their server as usual.

## Install

Download [Universal-Minimap-Setup.exe](https://github.com/m54soz/Universal-Minimap/releases/latest/download/Universal-Minimap-Setup.exe) from the current release.

1. Run **Universal-Minimap-Setup.exe** while online. Setup downloads and verifies the minimap and its Windows runtime, then installs them into `%USERPROFILE%\Documents\universal-minimap`.
2. Click **Launch Universal Minimap** when setup finishes. Setup closes and opens the Relay account screen. The first launch creates a **Universal Minimap** desktop shortcut.
3. In BeamNG, set the display to **Borderless** or **Windowed**. Enable **MotionSim UDP protocol** in **Options → Other → Protocols** and use **127.0.0.1** on port **4444**.
4. Enter a vehicle. Use **[** and **]** to zoom, or hold **2** and scroll. Use **Preview** for the large map and **Drift Route** to create or edit a route.

[Quick-start guide](overlay/READ%20ME.txt) · [Full controls, route editing, Relay and troubleshooting](overlay/README.md)

## Features

- Vehicle-up and north-up maps, with optional Camera Up in single-player.
- Vehicle Up uses MotionSim yaw and heading history to follow quick drift transitions. The driving HUD keeps the detailed road and route layers visible as it moves.
- Roads, terrain, landmarks, mph, and an accurate scale. Map geometry is cached for reuse. The overlay hides behind other windows and while the BeamNG pause menu is open.
- A large pannable map, route editing with up to 50 waypoints, and saved versions you can restore. Move, insert or remove a selected waypoint.
- Single-player road chevrons, **Go to start**, and named **Teleports** through BeamNG's optional MCP server. Choose route arrows, drift-line arrows or both.
- Local use in **Use offline mode**. Link Relay and fetch an upload key for the shared route and map libraries. You can browse, preview and save routes for other maps, and edit them when the required map data is available.
- Automatic sync for eligible stock maps and maps from a recognized live BeamMP server. Disk-only mods remain local. Routes and map uploads queue locally during outages.
- Live player markers appear automatically for linked Online users on the same map version. Older links can use **Review Online** to approve the updated connection once. Relay shows admins active session counts and linked nicknames. Offline sessions send an anonymous usage signal.

Minimap preferences, route saves, caches and account credentials live in the user's local profile. Windows protects the saved account credentials. The source and installer contain no user saves or keys.

## Legacy HUD app

The [legacy HUD app](LEGACY-HUD.md) installs inside BeamNG as a mod. Its drift editor and road chevrons are single-player features. The standalone Windows overlay supports the map and route editor on BeamMP.

## Updates and issues

Open **Updates** in the minimap to check for a compatible app update. Routine app builds use the separate Windows update feed. A numbered Setup release is issued when the installer, Windows runtime, or required setup files change. Install the current Setup once to move an older installation onto the new update feed.

[Changelog](CHANGELOG.md) · [GitHub Actions](https://github.com/m54soz/Universal-Minimap/actions) · [Known issues](https://github.com/m54soz/Universal-Minimap/issues)

## Build from source

The [Windows build guide](BUILD.md) has the commands to build the installer and run the tests.


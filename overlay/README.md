# Universal Minimap for Windows

This companion window displays your own vehicle's position while you play BeamNG.drive, including BeamMP. It runs outside the game's HUD and uses BeamNG's built-in MotionSim output. The server does not need the Universal Minimap ZIP for this version.

**Universal-Minimap-Setup.exe** downloads and verifies the Windows x64 overlay and its runtime before installing them. Keep an internet connection during Setup. See **READ ME.txt** for first-run setup.

1. In BeamNG, open **Options → Other → Protocols** and enable **MotionSim UDP protocol**. Use address **127.0.0.1** and leave the port at **4444** for a default setup. The minimap reads the saved port when it opens. After changing the port in BeamNG, close the minimap with **×** and reopen it. Use `--udp-port` to override detection.
2. Use **Borderless** or **Windowed** display mode so Windows can place the overlay over the game. The overlay hides while BeamNG’s Escape menu is open or another app has focus. It returns when you resume driving with BeamNG in front.
3. Run **Universal-Minimap-Setup.exe** and click **Launch Universal Minimap** when setup finishes. Setup closes and opens the Relay account screen. The files are installed under `%USERPROFILE%\Documents\universal-minimap`. The first launch creates a **Universal Minimap** desktop shortcut and matching shortcuts for the installed launchers. Get into your vehicle, drag the top bar to move the map or drag the lower-right corner to resize it. Use the **×** to close it.

The minimap saves its window size and position locally as you move or resize it, and restores them on launch. Each BeamNG profile has its own placement.

The minimap checks GitHub at startup and every five minutes while it runs. Click **Updates** in the footer to check immediately. Compatible app updates apply automatically with a brief reload. Your window position, size, zoom, orientation, active route and open route draft are restored. **Get new Setup** appears when a release changes the launcher, installer, or bundled runtime. The launcher also watches local Python changes and restores the previous version if an update cannot start.

**[** and **]** zoom out and in. Hold **2** and scroll to zoom while BeamNG is in front. The overlay reads those controls without consuming them, so BeamNG's own bindings for the same inputs can also respond. The map buttons and scrolling directly over the overlay also zoom. The distance label at the lower left shows the ground distance covered by the scale bar at the current zoom.

The overlay starts in **Vehicle Up**. Use the top-right button to cycle orientations. For **Camera Up** in single-player, turn on **Enable MCP server** in **Options → Other → Advanced**. **Camera Wait** indicates the overlay is waiting for a usable camera angle. The installed BeamMP client pauses MCP while connected, so the overlay shows **Camera Off** and keeps the map north-up if you selected camera mode. **Vehicle Up** and **North Up** work with MotionSim alone. A vehicle must be seated and the simulation running for MotionSim to send packets.

The overlay identifies each level from BeamNG's local log and reads authored roads, terrain and spawn markers from installed maps, including downloaded BeamMP maps. The map filename can differ from the level name. When the local MCP endpoint is available, the overlay can also read the current level's live navigation graph if it can't read authored roads. Road corners and widths from files are reconstructed from authored control points. If a level exposes neither readable roads nor terrain, the overlay shows a compass, position grid and trail.

The driving HUD keeps antialiased road imagery and the active route in separate layers. On supported Windows renderers, the compositor pans and rotates those layers between MotionSim packets. Nearby detailed road tiles are prepared in the background. The large preview and route editor use retained map layers for panning and zooming and show your live position and heading on the loaded map.

If the overlay has no movement in BeamMP, try driving a stock map in single-player first. Offline mode works for this test. If the marker moves and the overlay says the BeamNG log is missing, open **Manage User Folder → Open in Explorer** in the BeamNG launcher. If you start BeamNG with a separate user-folder override, pass that exact folder to `Start Universal Minimap.cmd` using `--profile "path to user folder"`.

## Custom routes

1. Get into your vehicle and click **Drift Route** on the minimap to open the editor in the large preview. Place a waypoint at each bend in the order you want to drive them. At a fork, place a waypoint on your chosen branch after it splits. Each blue leg favors roads that follow the line between the two waypoints. The planner can follow a continuous road around a bend when the drive is short. Drag to pan.
   - Short gaps between aligned road ends at the same height connect automatically. If a longer piece of road is missing from the map, **Shift-click** to add a straight link of up to 50 metres. Place these points along the road you intend to drive. **Shift-click** on the mapped road where it resumes, then keep placing waypoints normally.
2. Click **Save** to keep the route and archive the preceding version if it changed. The editor stays open so you can keep working. Click **Close preview** to return to the driving view, where the active route appears as a solid purple line. Use **New** to start another route or **‹** and **›** to browse saved routes. Select a route and click **Show** to activate it. **Loop** applies the same routing rules to the leg back to the first waypoint. **Off** clears the active route and keeps it in your library.
3. In single-player, the gold line on the minimap suggests an outside–inside–outside path based on the road shape and width. With **Enable MCP server** turned on, solid chevrons appear on nearby road surfaces. The route changes from blue on standard sections through amber and orange to red for the tightest corners. Purple chevrons show the drift line. BeamMP keeps the waypoint editor and the purple route available on the overlay. The extra guidance and in-world chevrons are single-player features.

   In **Drift Route**, click **Arrows** to cycle through **Both**, **Drift line**, and **Drift route**. The minimap saves this choice locally for your BeamNG profile and applies it whenever single-player road arrows are available. A respawn that moves the vehicle recentres the minimap and clears the old driving trail.
4. In single-player, select a saved route and click **Go to start**. With BeamNG’s **Enable MCP server** setting on, it moves your current vehicle to waypoint 1 facing along the opening stretch of the saved route. BeamNG’s position tool also resets and repairs the vehicle. Use **Show** to display the route for the drive.
5. To move an existing point, click **Move waypoint**, click the numbered pin, then click its new position. Only the legs touching that waypoint are rerouted. Use **Undo** to restore the previous position and **Save** to keep the edit.
6. To add a point between existing pins, click **Insert waypoint**, choose the pin that comes before it, then click its new position. **Remove waypoint** removes just the selected pin and keeps the existing path. Use **Undo** to restore an edit or **Save** to archive it as a new version.

Saved routes are kept in a library for each map. Enter a **Route name** before saving. Waypoints stay where you place them, and the path is stored with the route. Browsing, showing, and reloading use the same saved coordinates. To remove a route, select it with **‹** or **›**, click **Delete**, then **Confirm**. Later route numbers move down one, and deleting the last save returns the editor to **New route**. When you load a map, routes stay off until you choose one. The overlay names generated map caches from the loaded level and rebuilds them if the source changes. The default storage is `%LOCALAPPDATA%\BeamNG\BeamNG.drive\current\settings\universalMinimapOverlay`. The `routes` folder contains your saved work and the `maps` folder contains data that can be rebuilt.

## Link a Relay account

On first launch, choose **Use offline mode** for installed maps, previously cached maps and local drift routes. Map and route sync pauses. If Relay is reachable, the app sends a random session ID and the word “offline” for the administrator’s anonymous active-session count. The ID expires after the app stops reporting. Use **Relay** on the minimap to switch modes.

To go online, select **Link Relay account**, sign in if needed, and approve the matching code in your browser. Set a Relay nickname if prompted. Click **Fetch upload key** to unlock all online features. The minimap saves the key privately in Windows and remembers it for later launches. Relay uses your nickname for uploads, edits and displayed ownership.

## Saved teleports and live players

- Open **Preview → Teleports → New teleport**, click a road, enter a name and select **Save**. Choose the name under **Saved teleports** to move your vehicle there in single-player. Enable BeamNG’s MCP server to use a saved destination. Teleports are stored locally for the loaded map.
- In linked Online mode, live player markers display automatically on the driving HUD and the large preview. Relay shares your nickname and in-game vehicle position with other linked users on the same map version. Numbered guest names appear as **Guest**. The minimap omits a name if it would cover a marker or another name. Previously linked installs may show **Review Online**. Approve the updated connection once on Relay. The same device stays linked and markers appear automatically when driving. Relay keeps only the latest live point, which expires within 25 seconds after the last update. General Offline mode keeps in-game positions local.

In online mode, stock maps with usable authored roads are shared automatically. The minimap can also share a map downloaded and loaded through an active BeamMP session when it can resolve the server’s display name. Relay receives that name with the generated map geometry and exact map version. Mods found only on this PC remain local. From the install folder, run `"Start Universal Minimap.cmd" --archive-installed-maps` to scan and share eligible stock maps without opening them in BeamNG.

Saved routes and prepared map caches go directly to Relay while the minimap is running. An outage leaves your files queued on disk. The launcher creates a local `relay sync` folder under your installation.

In **Drift Route → Find routes**, select a route and click **Use route** to save it locally and display it while you drive. Linked clients can use the workspace’s route and map library with the Relay page closed.

Published name and waypoint edits sync automatically while the corresponding map is loaded. The minimap updates shared saves in place, including the displayed route, and keeps unsaved drafts. Relay links the uploader’s original by its saved upload ID and publishing account.

Select a published route and choose **Edit route** or **Edit local copy** to open the large editor on that route’s map. For local routes, open **Drift Route → Saved maps** to choose another map. Waypoint editing uses the map’s installed road data or a full compatible Relay cache. Saving an edit to your linked upload queues a new version for the same Relay publication. Editing someone else’s route saves a separate copy with its own history.

**Find routes** opens with results for the loaded map. Select **All maps** to browse routes grouped by map, then **Current map** to return. The route-name search and **My uploads** work in either view. Preview and edit a route without loading its map in BeamNG. Load the matching map when you want to apply the route and drive it.

Open **Maps** on the minimap for **Stock maps** and **Modded maps**. Modded entries show either **Local only** or the BeamMP server where the map was collected. **Fetch all maps** downloads the shared road maps for offline reuse. Select a map and click **New route** to open it in the large editor, even while driving on another map. Name the route, place waypoints and click **Save**. Relay sync queues the route for that exact map version.

Open a saved route in **Drift Route → Previous versions** to roll back to the last local save or choose an older one. A restore keeps the outgoing version in history. A local restore of a downloaded route updates your copy. A restore of your original local upload queues a new revision for Relay. From **Find routes → My uploads → Previous Route Versions**, the publishing account can restore a version directly on Relay, including versions this PC never downloaded.

Click **Preview** on the minimap to open a larger view of the loaded map. When a Relay route is selected, a local route is active, or a route is being edited, the window fits and draws that route over the map. Scroll to zoom, drag to pan, and click **Close preview** to return to the same selection or draft. Use **Map cache → Download cache** to request and install an exact matching cache directly in the minimap.

Choose **My uploads** to see routes published by your linked account. In the minimap, the Relay administrator can select a published route and choose **Remove from Relay → Confirm removal**. The removal affects the shared library. Local saves remain available.

A saved route retains its identity when you change its name or path. Relay compares the saved revision and content before updating it and shows the date it received the published version. A late queued revision cannot replace a newer one. Relay attributes each route to the signed-in uploader. Local deletion changes your minimap library. Use Relay’s **Delete** control to remove a published copy.

Relay looks up prepared maps using the exact installed map ID and source fingerprint. The first valid cache for that match stays available, and changes to the source map get a separate fingerprint. Downloaded caches are kept for later loads. The automatic archive can omit terrain samples to fit Relay’s 2 MiB limit while keeping the full road geometry. Maps whose road data alone exceeds that limit stay local. In a route preview, use **Send to minimap** to import that named route as a local save. Use **Show** in the overlay when you want to activate it.

## Manual Relay sharing

Select a saved route and choose **Export for Relay**. In the Relay Drift routes page, sign in and upload that JSON file to share it with the workspace. The export contains the exact waypoints and path, map ID and name, loop and gap information, and creation and update times when recorded.

Open **Map cache** to find the exact map version in Relay, export its prepared geometry for upload, or install a downloaded cache. The overlay checks the installed map's fingerprint before using the download. A downloaded cache is kept locally for future loads. To import it before driving that map, run the launcher with `--import-map-cache <file> --level <map-id>`. If multiple players launch with `--shared-maps <shared-folder>` pointing to the same shared drive, processed maps are saved and reused there automatically. Shared caches contain minimap roads, points of interest and sampled terrain.

When running the source files directly, install Python 3.10 or later with Tk support and Pillow 10.1 or later. Use `--game` or `--profile` for custom BeamNG locations. `--level jungle_rock_island` selects that map manually. `--demo` uses simulated motion, and `--camera-port 0` disables the optional camera and live navigation connection.

To remove the program, close the minimap and remove its installation folder. Saved routes and preferences are stored separately in the BeamNG profile path described above.

Windows tests exercised focus changes, repair of window stacking after focus returns, waiting for camera data, camera rotation with simulated telemetry, an automatic switch between two test levels, and a road graph supplied by a local fixture. Asset checks covered Jungle Rock Island, West Coast USA, Italy and Gridmap V2. MotionSim and map loading were observed on BeamMP. The installed BeamMP client's MCP update handler pauses during multiplayer, explaining why initialization and camera requests timed out online.

[BeamNG's MotionSim protocol documentation](https://documentation.beamng.com/modding/protocols/#motionsim-udp-protocol)

# Universal Minimap changelog

Record fixes, testing and outstanding issues here between uploads. Move the verified changes into their numbered build section when they ship. The [GitHub Actions runs](https://github.com/m54soz/Universal-Minimap/actions) record automated checks for the source, app-update feed and numbered Setup releases.

## Unreleased

- Added GitHub Actions checks for Windows native builds, the overlay tests, the legacy HUD tests, and published Setup and app-update assets.
- Tested two fixes for the driving HUD after delays in preparing or submitting a frame. A two-CPU replay at 97–114 mph with a 24,001-point route halved the worst sampled heading holds and kept full road detail. High-speed live BeamMP verification and the remaining timing investigation are pending. [Motion forecast issue](https://github.com/m54soz/Universal-Minimap/issues/3)

- Compared two native MotionSim readers at 101–119 mph in both test orders. The experimental reader shortened the longest receive gaps, but overlay CPU time rose and the heading results were mixed. The native runtime remains under evaluation. [Motion forecast issue](https://github.com/m54soz/Universal-Minimap/issues/3)

- The app-feed check now verifies that `main` and `windows-app-updates` use the same workflow before checking the published bundle.
- Tested waking the map on fresh MotionSim packets, skipping duplicate paints, and coalescing high-rate telemetry. The two-CPU 60 Hz replay cut p95 packet-to-submission time from 17.15 to 3.05 ms at 101–119 mph. A lower cap reduced CPU use at 200 Hz but delayed some turns, so it was set aside.
- Compared the candidate with build `2026121315` on the same live BeamMP runway maneuver at 35–58 mph with an active 23,997-point route. The longest observed map change gap fell from 25.03 to 16.69 ms, which tracked capture cadence in both runs. Estimated expired forecasts fell from one to zero. Both runs kept every sampled road and route state at full detail. The candidate passed 228 Windows tests and still needs higher-speed live validation. [Motion forecast issue](https://github.com/m54soz/Universal-Minimap/issues/3)

## 2026121401

**Windows app update.** Insert or remove a selected waypoint in the large route editor. Insertion replans the selected section. Removing a pin preserves the remaining path and waypoint order. Save named teleport destinations in the map preview and return to them with BeamNG's single-player MCP tools.

Relay shows active-session counts and linked nicknames to admins. Offline presence uses a new anonymous identifier each launch. Add Relay friends by code and opt in to sharing your vehicle position with accepted friends on the same map version.

Verification covered 228 Windows overlay tests, 90 legacy HUD tests, the exact released launcher’s update staging and validation, an isolated Windows control smoke, and a read-only production Friends request. The app-feed workflow verifies each ZIP against its recorded source commit.

## 2026121315

**Windows Setup r15 and app feed migration.** Rapid drift turns use verified MotionSim yaw with short heading history. The smaller Setup downloads and verifies separate payload files. Routine app updates now use an independent feed. Fresh and upgrade installs were verified in isolated Windows profiles, and the Windows suite passed 222 tests. [Setup r15 and release notes](https://github.com/m54soz/Universal-Minimap/releases/tag/windows-2026-12-13-r15)

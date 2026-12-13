# Universal Minimap changelog

Record fixes, testing and outstanding issues here between uploads. Move the verified changes into their numbered build section when they ship. The [GitHub Actions runs](https://github.com/m54soz/Universal-Minimap/actions) record automated checks for the source, app-update feed and numbered Setup releases.

## Unreleased

- Added GitHub Actions checks for Windows native builds, the overlay tests, the legacy HUD tests, and published Setup and app-update assets.
- Tested two fixes for the driving HUD after delays in preparing or submitting a frame. A two-CPU replay at 97–114 mph with a 24,001-point route halved the worst sampled heading holds and kept full road detail. High-speed live BeamMP verification and the remaining timing investigation are pending. [Motion forecast issue](https://github.com/m54soz/Universal-Minimap/issues/3)

- Compared two native MotionSim readers at 101–119 mph in both test orders. The experimental reader shortened the longest receive gaps, but overlay CPU time rose and the heading results were mixed. The native runtime remains under evaluation. [Motion forecast issue](https://github.com/m54soz/Universal-Minimap/issues/3)

## 2026121315

**Windows Setup r15 and app feed migration.** Rapid drift turns use verified MotionSim yaw with short heading history. The smaller Setup downloads and verifies separate payload files. Routine app updates now use an independent feed. Fresh and upgrade installs were verified in isolated Windows profiles, and the Windows suite passed 222 tests. [Setup r15 and release notes](https://github.com/m54soz/Universal-Minimap/releases/tag/windows-2026-12-13-r15)

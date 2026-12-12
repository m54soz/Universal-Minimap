"""Regression checks for changing maps and external telemetry."""

from base64 import urlsafe_b64encode
from concurrent.futures import Future
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from dataclasses import asdict, replace
from hashlib import sha256
from io import BytesIO
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
from threading import Event, Thread
from time import monotonic, sleep
from types import SimpleNamespace
from unittest.mock import Mock, call, patch
from zipfile import ZipFile
import json
import math
import os
import socket
import sys
import unittest

from app_updates import AppBuild, RELEASE_FILE, UpdateAsset, download_update, find_update, read_bundle
from beamng_data import (Archive, CameraReader, LevelData, LevelLog, LOG_CHUNK, MOTION_PACKET, MotionPortError,
                         MotionReceiver, Pose, decode_motion, load_level, read_motion_settings)
from beammp_servers import endpoint_key, match_server, server_label
from drift import ROAD_COLOR, GUIDE_COLOR, SAVED_COLOR, Leg, Plan, RoadGraph, Route, RouteStore, markers_for, move_waypoint, plan_route, read_route, route_start_pose
from drift_arrows import ARROW_MODES, DRIFT_COLOR, ROUTE_COLORS, RoadArrows, marker_color
from drift_editor import DriftEditor
from install_overlay import INSTALL_FILES, copy_legacy_sync, documents_install, install
from live_reload import ReloadSession, background_process_options, read_saved_state
from map_cache import encode_portable, map_fingerprint, read_cache, write_bytes
from map_library import LibraryData, LibraryMap, MapLibrary, folder_cache_bytes, map_page
from map_preview import MapPreview, MapViewport, PreviewRoadCache, draw_preview, fitted_view
from minimap_overlay import (APP_UPDATE_INTERVAL, Overlay, default_profile, detect_sync_folder, find_game, main, read_arrow_mode,
                             relay_sync_folder, show_overlay_window, startup_relay_account)
from relay_browser import RelayRouteBrowser
from relay_catalog import (BRIDGE_FORMAT, CatalogError, CatalogRoute, FolderCatalog, find_routes, map_label,
                           follow_route, preview_route, preview_viewport, published_history, remove_upload,
                           restore_published_route, route_backdrop)
from relay_routes import export_route, relay_url
from relay_maps import encode_archive_map, export_map_cache, import_map_cache
from relay_link import LinkError, RelayAccess, fetch_sync_key, inspect_account, start_link, wait_for_approval
from relay_sync import RelaySync
from relay_upload import (RelayAccount, SyncKey, UploadResult, account_path, download_map_cache, read_linked_account,
                          read_sync_key, read_upload_code, save_contributor_name, save_linked_account, save_sync_key,
                          set_offline_mode, sync_key_path, upload)
from PIL import Image, ImageChops, ImageColor, ImageDraw
from render import (DrivingViewport, Layer, MapLayers, draw_backdrop, draw_map, draw_route, draw_trail, map_projection,
                    paint_grid, terrain_layer)
from windows import HWND_BOTTOM, HWND_TOPMOST, SW_SHOWNOACTIVATE, WS_EX_NOACTIVATE, WS_EX_TOPMOST, WindowPlacement, ZoomKeys
import ui_theme as theme


class OverlayTests(unittest.TestCase):
    def test_driving_frames_keep_one_job_and_discard_a_frame_after_the_view_changes(self):
        overlay = Overlay.__new__(Overlay)
        overlay.args = SimpleNamespace(demo=True)
        overlay.orientation = "vehicle"
        overlay.camera = overlay.camera_yaw = overlay.scene = overlay.roads = overlay.catalog = None
        overlay.camera_available = overlay.camera_online_block = overlay.drift_guidance = False
        overlay.arrow_status = None
        overlay.motion_settings = None
        overlay.drift = SimpleNamespace(allowed=False)
        overlay.trail = ()
        overlay.level = "fixture"
        overlay.pose = Pose(0, 0, 0, 100, 0)
        overlay.map_viewport = Mock(return_value=(None, 160))
        overlay.frame_job = overlay.frame_key = overlay.hud_chrome = None
        overlay.driving_frame = None
        overlay.image_position = (0, 0)
        overlay.navigation = Mock()
        overlay.redraw = True
        overlay.next_render = overlay.last_render = 0
        overlay.draw_map = Mock()
        overlay.root = object()
        overlay.photo_type = Mock()
        overlay.photos = overlay.back_photo = None
        overlay.canvas = Mock()
        overlay.image, overlay.message = 9, 10
        overlay.direction, overlay.title, overlay.dot, overlay.status = (Mock() for _ in range(4))
        first, second = Future(), Future()
        overlay.hud_worker = Mock()
        overlay.hud_worker.submit.side_effect = (first, second)
        overlay.render(350, 300, 1)
        overlay.pose = Pose(11, 0, 0, 100, 0)
        overlay.render(350, 300, 1.04)
        self.assertEqual(overlay.hud_worker.submit.call_count, 1)

        first.set_result("first frame")
        overlay.render(350, 300, 1.05)
        overlay.photo_type.assert_called_once_with("first frame", master=overlay.root)
        self.assertEqual(overlay.hud_worker.submit.call_count, 1)
        self.assertEqual(overlay.image_position, (-46, -36))
        self.assertIs(overlay.navigation.draw.call_args.args[2], overlay.pose)

        overlay.pose = Pose(21, 0, 0, 100, 0)
        overlay.render(350, 300, 1.10)
        self.assertEqual(overlay.hud_worker.submit.call_count, 2)
        self.assertEqual(overlay.hud_worker.submit.call_args.kwargs["center"], (21, 0))
        overlay.roads = object()  # A new tile region must not interrupt motion of the displayed frame.
        overlay.pose = Pose(23, 0, 0, 100, 0)
        overlay.render(350, 300, 1.13)
        self.assertEqual(overlay.hud_worker.submit.call_count, 2)
        self.assertEqual(overlay.image_position, (-58, -36))

        second.set_result("frame from old zoom")
        overlay.map_viewport.return_value = (None, 120)
        overlay.hud_worker.submit.side_effect = None
        overlay.render(350, 300, 1.15)
        self.assertEqual(overlay.photo_type.call_count, 1)
        self.assertEqual(overlay.hud_worker.submit.call_args.args[4], 148.8)

    def test_scrolling_hud_keeps_car_aligned_with_the_map_when_the_margin_runs_out(self):
        view = DrivingViewport((300, 250), (10, 20), 2, math.pi / 2)
        project = map_projection(view.raster_size, *view.center, view.scale, view.rotation)
        for pose in (Pose(11, 25, 0, 40, 0), Pose(30, 65, 0, 40, 0)):
            image, player = view.placement(view.player_offset(pose))
            self.assertLessEqual(image[0], 0)
            self.assertGreaterEqual(image[0] + view.raster_size[0], view.size[0])
            self.assertLessEqual(image[1], 0)
            self.assertGreaterEqual(image[1] + view.raster_size[1], view.size[1])
            self.assertEqual(player, tuple(a + b for a, b in zip(image, project(pose.x, pose.y))))

    def test_driving_backdrop_and_marker_keep_window_resolution(self):
        pose = Pose(40, -12, 0, 90, 0)
        with patch("render.draw_backdrop", wraps=draw_backdrop) as backdrop:
            frame = draw_map((700, 500), pose, 0, 160, None, None, (), opaque=True)
        self.assertEqual(backdrop.call_args.args[0], (700, 500))
        self.assertEqual(frame.size, (700, 500))
        self.assertEqual(frame.getpixel((350, 245)), ImageColor.getrgb(theme.ACCENT))

    def test_saved_line_projects_visible_chunks_once_across_multiple_legs(self):
        points = tuple((i, 0, 0, 8) for i in range(1201))
        route = Plan([], [Leg(list(points[:401]), 400, True, None), Leg(list(points[400:]), 800, True, None)],
                     1200, line=points)
        project = Mock(side_effect=lambda x, y: (x, y))
        draw = Mock()
        draw_route(draw, route, project, 350, 350, False, True, None, bounds=(500, -20, 560, 20))
        self.assertEqual(project.call_count, 129)  # Two adjacent chunks overlap at one exact vertex.
        self.assertEqual(draw.line.call_count, 2)  # One route stroke and its outline.
        self.assertEqual(draw.line.call_args.args[0][0], (448, 0))
        self.assertEqual(draw.line.call_args.args[0][-1], (576, 0))

    def test_long_route_reuses_stroke_and_skips_offscreen_guidance_without_changing_pixels(self):
        size = 360, 180
        points = tuple((i * 0.31 - 520, 22 * math.sin(i / 90), 120, 7) for i in range(3800))
        legs = [Leg(list(points[i:i + 201]), 60, True,
                    [(x, y + 1.5, z, width) for x, y, z, width in points[i:i + 201]])
                for i in range(0, len(points) - 1, 200)]
        route = Plan([], legs, 1200, line=points)
        scale, rotation = 2.1, 0.24
        project = map_projection(size, 0, 0, scale, rotation)
        view_bounds = (-98, -66, 98, 66)
        original_bounds = (-100, -100, 100, 100)
        args = (route, project, *size, True, True, None)
        actual = Image.new("RGB", size)
        draw_route(ImageDraw.Draw(actual), *args, bounds=original_bounds, view_bounds=view_bounds,
                   scale=scale, compact=True)
        self.assertNotIn("guide_strokes", legs[0].__dict__)
        first, last = next(route.centerline.visible_ranges(original_bounds))
        prepared = route.driving_stroke(first, last, scale)
        self.assertIsNotNone(prepared)
        self.assertIs(route.driving_stroke(first, last, scale), prepared)
        reference = Image.new("RGB", size)
        draw_route(ImageDraw.Draw(reference), *args, bounds=original_bounds, compact=True)
        self.assertEqual(actual.tobytes(), reference.tobytes())

    def test_large_preview_player_marker_tracks_the_displayed_map_and_hides_off_map(self):
        preview = MapPreview.__new__(MapPreview)
        preview.canvas = Mock()
        preview.player_marker = 9
        preview.last_player_points = None
        preview.library = None
        preview.map_id = "current_map"
        preview.view = SimpleNamespace(level="current_map", pose=Pose(1020, 1010, 0, 10, math.pi / 2))
        preview.presented = MapViewport((300, 200), (1000, 1000), 100), None

        preview.draw_player_marker()
        self.assertEqual(preview.canvas.coords.call_args.args[:3], (9, 183.0, 90.0))
        preview.canvas.itemconfigure.assert_called_once_with(9, state="normal")
        preview.draw_player_marker()
        self.assertEqual(preview.canvas.coords.call_count, 1)

        preview.view.pose = Pose(1015, 1020, 0, 10, 0)
        preview.presented = MapViewport((300, 200), (1000, 1000), 50), None
        preview.draw_player_marker()
        self.assertEqual(preview.canvas.coords.call_args.args[:3], (9, 180.0, 47.0))

        preview.map_id = "different_map"
        preview.draw_player_marker()
        preview.canvas.itemconfigure.assert_called_with(9, state="hidden")
        self.assertIsNone(preview.last_player_points)

    def test_rotated_map_layer_preserves_filtered_pixels_without_recaching_the_source(self):
        image = Image.new("RGBA", (12, 12))
        ImageDraw.Draw(image).rectangle((2, 3, 9, 11), fill=(119, 169, 188, 177))
        layer = Layer(image, -6, 6, 1)
        size = (8, 8)
        angle = 0.4
        c, s = math.cos(angle), math.sin(angle)
        expected = image.transform(size, Image.Transform.AFFINE,
                                   (c, -s, 6 - 4 * c + 4 * s, s, c, 6 - 4 * s - 4 * c),
                                   Image.Resampling.BILINEAR)
        self.assertEqual(layer.image.mode, "RGBa")
        self.assertEqual(layer.project(size, 0, 0, 1, angle).tobytes(), expected.tobytes())

    def test_opaque_projection_preserves_atlas_pixels_and_leaves_edge_fades_to_compositing(self):
        atlas = Image.new("RGBA", (55, 65))
        draw = ImageDraw.Draw(atlas)
        draw.rectangle((4, 4, 49, 60), fill=(181, 62, 12, 255))
        draw.line((7, 7, 48, 56), fill=(30, 170, 60, 255), width=3)
        layer = Layer(atlas, -25, 30, 1.5)
        for angle in (0.23, -1.7, math.pi):
            args = ((48, 35), -7, 8, 4.5, angle)
            projected = layer.project_opaque(*args)
            original = layer.project(*args).convert("RGB")
            self.assertIsNotNone(projected)
            error = ImageChops.difference(projected, original)
            self.assertLessEqual(max(high for _, high in error.getextrema()), 1)
        self.assertIsNone(layer.project_opaque((48, 35), -20, 25, 4.5, 0.4))

    def test_opaque_terrain_resize_preserves_colors_and_checks_filter_neighbours(self):
        image = Image.new("RGBA", (24, 24), (32, 78, 99, 255))
        ImageDraw.Draw(image).rectangle((9, 6, 19, 16), fill=(73, 92, 108, 255))
        image.putpixel((4, 7), (30, 65, 80, 120))
        layer = Layer(image, 0, 24, 1)
        size = (8, 9)
        box = (7, 5, 19, 17)
        expected = layer.image.resize(size, Image.Resampling.BILINEAR, box=box).convert("RGBA").convert("RGB")
        self.assertEqual(layer.resize_opaque(size, box).tobytes(), expected.tobytes())
        self.assertIsNone(layer.resize_opaque(size, (5, 5, 17, 17)))

    def test_batched_trail_and_guidance_match_the_individual_strokes(self):
        trail = ((-100, -35, True), (10, 25, False), (20, -11, False), (30, 19, True), (8, 55, False))
        guide = [(x, y, 0) for x, y, _ in trail]
        points = [(x, y + offset, 0) for (x, y, _), offset in zip(guide, (0, 4, 0, 0, 1))]
        route = Plan([], [Leg(points, 160, True, guide)], 160, line=tuple(points))
        size = (150, 150)
        project = map_projection(size, 0, 0, 1.5, 0.34)
        expected = Image.new("RGB", size)
        expected_draw = ImageDraw.Draw(expected)
        draw_route(expected_draw, route, project, *size, False, True, None)
        for a, b in zip(guide, guide[1:]):
            if a != guide[2]:  # The two endpoints of this segment are unshifted.
                expected_draw.line((project(*a[:2]), project(*b[:2])), fill=GUIDE_COLOR, width=2)
        for a, b in zip(trail, trail[1:]):
            if not b[2]:
                expected_draw.line((project(*a[:2]), project(*b[:2])), fill="#58a3aa", width=2)

        actual = Image.new("RGB", size)
        actual_draw = ImageDraw.Draw(actual)
        draw_route(actual_draw, route, project, *size, True, True, None)
        draw_trail(actual_draw, trail, project)
        self.assertEqual(actual.tobytes(), expected.tobytes())

    def test_driving_raster_projects_terrain_only_once_and_falls_back_outside_its_tile(self):
        sample = ((-300, -300, 300, 300), 13, [20] * (13 * 13), None)
        data = LevelData("Fixture", [([[-10, 0, 0, 6], [10, 0, 0, 6]], 1)], [], [sample])
        scene = MapLayers(data)
        size, zoom = (160, 160), 80
        raster = scene.roads(0, 0, 1, math.hypot(*size) / 2, include_terrain=True)
        self.assertTrue(raster.includes_terrain)
        terrain = scene.terrain[0]
        with patch.object(terrain, "project", wraps=terrain.project) as draw_terrain:
            draw_map(size, Pose(0, 0, 0, 30, 0.5), 0.5, zoom, scene, raster, ())
            draw_terrain.assert_not_called()
            draw_map(size, Pose(250, 0, 0, 30, 0.5), 0.5, zoom, scene, raster, ())
            draw_terrain.assert_called_once()

    def test_driving_view_pans_across_one_prerendered_map_without_scheduling_new_tiles(self):
        roads = [([[-900, 0, 0, 9], [-600, 0, 0, 9]], 1),
                 ([[700, 0, 0, 9], [900, 0, 0, 9]], 1)]
        scene = MapLayers(LevelData("Fixture", roads, [], []))
        scene.prepare_driving()
        layer = scene.driving_layer
        self.assertLessEqual(max(layer.image.size), scene.DRIVING_SIDE)
        overlay = Overlay.__new__(Overlay)
        overlay.scene, overlay.worker = scene, Mock()
        overlay.level_job = overlay.graph_job = overlay.road_job = overlay.map_preview = None
        overlay.camera_available = False
        overlay.next_road_request = 0
        overlay.keys = SimpleNamespace(visible=True)
        overlay.map_viewport = Mock(return_value=(None, 80))
        for x in (-750, 800):
            overlay.pose = Pose(x, 0, 0, 30, 0.5)
            overlay.update_assets(1.0, 1.0, 160, 160)
            self.assertIsNotNone(layer.project((160, 160), x, 0, 1, 0.5).getbbox())
        scene.prepare_driving()
        self.assertIs(scene.driving_layer, layer)
        overlay.worker.submit.assert_not_called()
        overlay.roads = None
        overlay.update_assets(2.0, 3.0, 160, 160)
        self.assertIsNotNone(overlay.worker.submit.call_args.kwargs["grid_spacing"])

    def test_detailed_driving_tile_draws_thin_roads_at_native_resolution_and_avoids_repainting_grid(self):
        size, zoom = (922, 802), 66
        scale = min(size) / (2 * zoom)
        radius = math.hypot(*size) / (2 * scale)
        data = LevelData("Fixture", [
            ([(-6000, 20, 0, 2), (6000, 20, 0, 2)], 1),
        ], [], [])
        scene = MapLayers(data)
        scene.prepare_driving()
        roads = scene.roads(0, 0, scale, radius, include_terrain=True, grid_spacing=10)
        self.assertLess(scene.driving_layer.pixels_per_metre, scale)
        self.assertGreaterEqual(roads.layer.pixels_per_metre, scale)
        with patch("render.paint_grid", wraps=paint_grid) as grid:
            sharp = draw_backdrop(size, 0, 0, 0.3, zoom, scene, roads, False, True)
            grid.assert_not_called()
            fallback = draw_backdrop(size, 0, 0, 0.3, zoom, scene, None, False, True)
            grid.assert_called_once()
        pavement = ImageColor.getrgb("#a6b8bb")
        sharp_colors = {color: count for count, color in sharp.getcolors(50_000)}
        fallback_colors = {color: count for count, color in fallback.getcolors(50_000)}
        self.assertEqual(sharp.size, size)
        self.assertGreater(sharp_colors[pavement], 4000)
        self.assertGreater(sharp_colors[pavement], fallback_colors.get(pavement, 0))
        after = scene.roads(1, 0, scale, radius, include_terrain=True, grid_spacing=10)
        dx = round((after.layer.left - roads.layer.left) * roads.layer.pixels_per_metre)
        side = roads.layer.image.width
        self.assertEqual(roads.layer.image.crop((dx, 0, side, side)).tobytes(),
                         after.layer.image.crop((0, 0, side - dx, side)).tobytes())

    def test_map_cache_reads_in_chunks_and_rejects_oversized_data(self):
        obj = {"name": "Fixture", "roads": [[[], 1]], "points": [], "terrain": [], "runtime_roads": False}
        payload = json.dumps({"signature": "fixture", "data": obj}).encode()
        with patch("map_cache.gzip.open") as open_cache:
            source = open_cache.return_value.__enter__.return_value
            source.read1.side_effect = BytesIO(payload).read
            self.assertEqual(read_cache(Path("unused"), "fixture"), obj)
            self.assertTrue(all(args[0][0] <= 64 * 1024 for args in source.read1.call_args_list))
            source.read1.side_effect = BytesIO(payload).read
            with patch("map_cache.MAX_BYTES", len(payload) - 1):
                self.assertIsNone(read_cache(Path("unused"), "fixture"))

    def test_startup_automatically_stages_app_updates_and_only_prompts_for_setup(self):
        build = AppBuild("a" * 64, 10)
        scenarios = (
            (UpdateAsset(AppBuild(build.core, 11), "", 1, ""), True, False),
            (UpdateAsset(AppBuild("b" * 64, 11), "", 1, ""), False, True),
            (None, False, False),
            (OSError("Offline"), False, False),
        )
        for release, expect_download, expect_prompt in scenarios:
            with self.subTest(release=release), TemporaryDirectory() as directory:
                session = ReloadSession(directory)
                overlay = Overlay.__new__(Overlay)
                overlay.app_build, overlay.update_session = build, session
                overlay.update_worker = overlay.update_job = None
                overlay.next_update_check = 0
                overlay.manual_update_check = overlay.setup_required = False
                overlay.update_feedback_until = 0
                overlay.update_button = Mock()
                with patch("minimap_overlay.find_update") as check, patch("minimap_overlay.download_update") as download:
                    if isinstance(release, Exception):
                        check.side_effect = release
                    else:
                        check.return_value = release
                    overlay.start_app_update()
                    overlay.update_worker.shutdown(wait=True)
                    overlay.refresh_app_update(overlay.next_update_check - 1)
                    overlay.start_app_update()  # Live reload or rollback stays in this session.
                    check.assert_called_once_with(build)
                    if expect_download:
                        download.assert_called_once_with(release, build, session.app_update)
                    else:
                        download.assert_not_called()
                    self.assertEqual(overlay.setup_required, expect_prompt)
                    if expect_prompt:
                        overlay.update_button.configure.assert_called_once_with(text="Get new Setup")

    def test_running_minimap_checks_again_and_skips_a_failed_build_until_the_next_release(self):
        build = AppBuild("a" * 64, 10)
        update = UpdateAsset(AppBuild(build.core, 11), "", 1, "")
        newer = UpdateAsset(AppBuild(build.core, 12), "", 1, "")
        with TemporaryDirectory() as directory:
            session = ReloadSession(directory)
            overlay = Overlay.__new__(Overlay)
            overlay.app_build, overlay.update_session = build, session
            overlay.update_worker = overlay.update_job = None
            overlay.next_update_check = 0
            overlay.manual_update_check = overlay.setup_required = False
            overlay.update_feedback_until = 0
            overlay.update_button = Mock()
            with patch("minimap_overlay.time.monotonic", return_value=1), \
                    patch("minimap_overlay.find_update", side_effect=(None, update, update, newer)) as check, \
                    patch("minimap_overlay.download_update") as download:
                overlay.start_app_update()
                try:
                    overlay.update_job.result(timeout=5)
                    overlay.refresh_app_update(APP_UPDATE_INTERVAL)
                    check.assert_called_once_with(build)
                    for elapsed in (1, 2, 3):
                        now = 1 + elapsed * APP_UPDATE_INTERVAL
                        overlay.refresh_app_update(now)
                        overlay.update_job.result(timeout=5)
                        overlay.refresh_app_update(now + 1)
                        if elapsed == 1:
                            session.update_error.write_text("Could not start", encoding="utf-8")
                    self.assertEqual(check.call_count, 4)
                    self.assertEqual(download.call_args_list,
                                     [call(update, build, session.app_update), call(newer, build, session.app_update)])
                    self.assertFalse(overlay.setup_required)
                finally:
                    overlay.update_worker.shutdown(wait=True)

    def test_updates_button_checks_immediately_without_duplicating_an_in_progress_check(self):
        with TemporaryDirectory() as directory:
            overlay = Overlay.__new__(Overlay)
            overlay.update_session = ReloadSession(directory)
            overlay.app_build = AppBuild("a" * 64, 10)
            overlay.update_job = None
            overlay.update_worker = Mock()
            overlay.update_worker.submit.return_value = future = Future()
            overlay.update_button = Mock()
            overlay.manual_update_check = overlay.setup_required = False
            overlay.update_feedback_until = 0
            overlay.next_update_check = 300
            with patch("minimap_overlay.time.monotonic", return_value=20):
                overlay.check_for_updates()
                overlay.check_for_updates()
            overlay.update_worker.submit.assert_called_once()
            overlay.update_button.configure.assert_called_with(text="Checking…")
            future.set_result(False)
            overlay.refresh_app_update(21)
            overlay.update_button.configure.assert_called_with(text="Up to date")
            overlay.refresh_app_update(25)
            overlay.update_button.configure.assert_called_with(text="Updates")

    def test_app_release_rejects_modified_packages_and_keeps_core_files_out(self):
        base = AppBuild("a" * 64, 1)
        update = AppBuild(base.core, 2)
        buffer = BytesIO()
        with ZipFile(buffer, "w") as archive:
            archive.writestr(RELEASE_FILE, json.dumps(asdict(update)))
            archive.writestr("minimap_overlay.py", "pass\n")
        payload = buffer.getvalue()
        name = f"Universal-Minimap-App-{base.core}-2.zip"
        url = "https://github.com/m54soz/Universal-Minimap/releases/download/windows-2026-12-11-r4/" + name
        digest = sha256(payload).hexdigest()
        release = {"tag_name": "windows-2026-12-11-r4", "assets": [
            {"name": name, "size": len(payload), "digest": "sha256:" + digest, "browser_download_url": url}]}
        with TemporaryDirectory() as directory:
            pending = Path(directory) / "pending.zip"
            with patch("app_updates.get_bytes", return_value=json.dumps(release).encode()):
                asset = find_update(base)
                self.assertEqual(asset, UpdateAsset(update, url, len(payload), digest))
                self.assertIsNone(find_update(update))
            with patch("app_updates.get_bytes", return_value=payload):
                download_update(asset, base, pending)
                self.assertEqual(read_bundle(pending), (update, {"minimap_overlay.py": b"pass\n"}))
                with self.assertRaisesRegex(ValueError, "new Setup"):
                    download_update(asset, AppBuild("b" * 64, 1), pending)
            with patch("app_updates.get_bytes", return_value=bytes(len(payload))):
                with self.assertRaisesRegex(ValueError, "SHA-256"):
                    download_update(asset, base, pending)
            self.assertEqual(pending.read_bytes(), payload)
        with ZipFile(buffer, "a") as archive:
            archive.writestr("live_reload.py", "pass\n")
        with self.assertRaisesRegex(ValueError, "unexpected file"):
            read_bundle(BytesIO(buffer.getvalue()))

    def test_launcher_metadata_finds_custom_install_and_active_user_folder(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            game = root / "Custom Install"
            (game / "content" / "levels").mkdir(parents=True)
            launcher = root / "BeamNG"
            launcher.mkdir()
            (launcher / "BeamNG.drive.ini").write_text(f'installPath = "{game}"\n', encoding="utf-8-sig")
            (game / "startup.ini").write_text('[filesystem]\nUserPath = "../Custom Profile"\n', encoding="utf-8")
            user = root / "Custom Profile"
            current = user / "current"
            current.mkdir(parents=True)
            with patch.dict(os.environ, {"LOCALAPPDATA": str(root)}):
                self.assertEqual(find_game(), game)
                self.assertEqual(default_profile(game), current)
                (user / "beamng.log").touch()
                self.assertEqual(default_profile(game), user)
                (current / "beamng.log").touch()
                self.assertEqual(default_profile(game), current)
                (game / "startup.ini").write_text("[filesystem]\nUserPath =\n", encoding="utf-8")
                self.assertEqual(default_profile(game), launcher / "BeamNG.drive" / "current")

    def test_launch_uses_saved_motion_port_and_preserves_an_explicit_override(self):
        with TemporaryDirectory() as directory:
            profile = Path(directory)
            settings = profile / "settings" / "settings.json"
            self.assertEqual(read_motion_settings(profile).port, 4444)
            settings.parent.mkdir()
            settings.write_text("{}", encoding="utf-8")
            self.assertIn("Turn on MotionSim", read_motion_settings(profile).waiting_message(4444))
            settings.write_text(json.dumps({"protocols_motionSim_enabled": True, "protocols_motionSim_port": 4567}),
                                encoding="utf-8")
            self.assertIn("4567", read_motion_settings(profile).waiting_message(4444))
            arguments = ["minimap_overlay.py", "--game", directory, "--profile", directory, "--link-relay"]
            with patch("minimap_overlay.startup_relay_account", return_value=True) as start:
                with patch.object(sys, "argv", arguments):
                    self.assertEqual(main(), 0)
                    self.assertEqual(start.call_args.args[0].udp_port, 4567)
                with patch.object(sys, "argv", [*arguments, "--udp-port", "4445"]):
                    self.assertEqual(main(), 0)
                    self.assertEqual(start.call_args.args[0].udp_port, 4445)
            settings.write_text(json.dumps({"protocols_motionSim_enabled": True, "protocols_motionSim_port": False,
                                            "protocols_motionSim_address": "example.invalid"}), encoding="utf-8")
            motion = read_motion_settings(profile)
            self.assertEqual(motion.port, 4444)
            self.assertIn("Set its address to 127.0.0.1", motion.waiting_message(4444))

    def test_map_library_and_uploads_resolve_untranslated_map_titles(self):
        self.assertEqual(map_label("derby", "levels.derby.info.title"), "Derby")
        self.assertEqual(map_label("jungle_rock_island", "Levels Jungle Rock Island Info Title"), "Jungle Rock Island")
        roads = [[[[0, 0, 1, 8], [90, 0, 1, 8]], 1]]
        data = {"roads": roads, "points": [], "terrain": []}
        raw = encode_archive_map("small_island", "a"*64, "levels.small_island.info.title", data)
        self.assertEqual(json.loads(raw)["map"]["name"], "Small Island")
        self.assertEqual(json.loads(raw)["data"]["roads"], roads)

    def test_map_library_pages_filter_maps_without_roads_and_keep_exact_versions(self):
        def row(level, roads=True):
            return {"map_id": level, "map_name": level, "fingerprint": "a" * 64,
                    "cache_version": 1, "usable_roads": roads}

        pages = [
            {"maps": [row("west_coast_usa"), row("terrain_only", False), row("unverified_mod")], "next_offset": 3},
            {"maps": [{**row("village"), "origin": {"kind": "beammp", "server": "Public Roads"}}], "next_offset": None},
        ]
        library = LibraryData(SimpleNamespace(code_path=Path("unused-code")), None, None)
        with patch("map_library.request", side_effect=pages) as request:
            first, offset = library.remote_page("invite", 0, Event())
            second, end = library.remote_page("invite", offset, Event())
        self.assertEqual([entry.map_id for entry in first + second], ["west_coast_usa", "village"])
        self.assertEqual(first[0].map_name, "West Coast USA")
        self.assertIsNone(end)
        self.assertEqual([item.args[2] for item in request.call_args_list],
                         [{"offset": 0, "include_origin": 1}, {"offset": 3, "include_origin": 1}])
        self.assertEqual(second[0].server, "Public Roads")
        with self.assertRaises(CatalogError):
            map_page({"maps": [], "next_offset": 2}, 2)

    def test_map_provenance_uses_stock_only_catalog_and_retries_uploads_on_an_older_relay(self):
        row = {"map_id":"west_coast_usa", "map_name":"West Coast USA", "fingerprint":"a"*64,
               "cache_version":1, "usable_roads":True}
        library = LibraryData(SimpleNamespace(code_path=Path("unused-code")), None, None)
        old = CatalogError("Unsupported", code="map-origin")
        with patch("map_library.request", side_effect=[old, {"maps":[row], "next_offset":None}]) as request:
            entries, _ = library.remote_page("invite", 0, Event())
        self.assertEqual(entries[0].origin, "stock")
        self.assertEqual(request.call_args.args[2], {"offset":0})
        with patch("relay_upload.HTTPSConnection") as connection:
            response = connection.return_value.getresponse.return_value
            response.status = 400
            response.read.return_value = b'{"error":"Minimap cache must contain exactly its supported fields."}'
            self.assertEqual(upload("map", b'{"origin":{"kind":"stock"}}', "invite", "fixture").status, "wait")

    def test_library_bulk_reuses_downloads_and_fetches_all_other_pages(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            library = MapLibrary(SimpleNamespace(relay=RelaySync(root, root, root), catalog=SimpleNamespace(worker=None),
                                                 args=SimpleNamespace(shared_maps=None)))
            cached = LibraryMap("coast", "Coast", "a" * 64, cached=True)
            remote = (replace(cached, relay=True, cached=False), LibraryMap("track", "Track", "b" * 64, relay=True))
            other = LibraryMap("village", "Village", "c" * 64, relay=True)
            library.data = Mock()
            library.data.cached_maps.return_value = [cached]
            library.data.remote_page.side_effect = [(remote, 2), ([other, remote[1]], None)]
            library.data.installed_maps.return_value = []
            try:
                with patch.object(library.view.relay, "connection_code", return_value="invite"):
                    result = library.discover(True, Event())
                self.assertEqual(result, "3/3 Relay maps ready on this PC")
                self.assertEqual([item.args[0] for item in library.data.cache.call_args_list], [remote[1], other])
            finally:
                library.shutdown()

    def test_folder_map_download_checks_original_bytes_and_reuses_offline_cache(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            relay = RelaySync(root, root, root)
            data = LibraryData(relay, None, None)
            entry = LibraryMap("village", "Villagé", "b" * 64, relay=True, origin="beammp", server="Public Roads")
            raw = encode_portable(entry.map_id, entry.map_fingerprint, {
                "name": "Villagé", "roads": [[[[0, 0, 20, 6], [50, 0, 20, 6]], 1]], "points": [], "terrain": [],
            })
            payload = {"raw": raw.decode("utf-8"), "sha256": sha256(raw).hexdigest(), "bytes": len(raw)}
            with self.assertRaises(CatalogError):
                folder_cache_bytes({**payload, "bytes": len(raw) - 1})
            with self.assertRaises(CatalogError):
                folder_cache_bytes({**payload, "sha256": "c" * 64})
            with patch.object(data, "folder_fetch", return_value=payload) as fetch:
                stop = Event()
                data.cache(entry, None, stop)
                data.cache(entry, None, stop)
                fetch.assert_called_once()
                self.assertEqual(fetch.call_args.args[:2], ("map-cache", {
                    "map": "village", "fingerprint": "b" * 64, "cache_version": 1,
                }))
            self.assertEqual(list(data.cached_maps(Event())), [replace(entry, relay=False, cached=True)])

    def test_installed_library_uses_display_names_and_only_lists_maps_with_roads(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            levels = root / "content" / "levels"
            levels.mkdir(parents=True)
            for level, roads in (("custom_coast", True), ("empty_world", False)):
                with ZipFile(levels / f"{level}.zip", "w") as archive:
                    archive.writestr(f"levels/{level}/info.json", '{"title":"An official display name"}')
                    if roads:
                        archive.writestr(f"levels/{level}/main/Roads/items.level.json", json.dumps({
                            "class": "DecalRoad", "drivability": 1, "nodes": [[0, 20, 30, 8], [240, 20, 30, 8]],
                        }))
            relay = RelaySync(root, root / "profile", root / "data")
            library = LibraryData(relay, None, None)
            entries = list(library.installed_maps(Event(), set()))
            self.assertEqual([(entry.map_id, entry.map_name) for entry in entries],
                             [("custom_coast", "An official display name")])
            self.assertFalse(relay.maps.exists())
            scene, graph = library.prepare_editor(entries[0], Event())
            self.assertTrue(scene.segments and graph.segments)
            self.assertTrue(relay.maps.exists())

    def test_install_repairs_a_broken_bundled_runtime_without_replacing_it_in_place(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "package"
            destination = root / "installed"
            name = "win-x64-20261211"
            runtime = source / "runtimes" / name
            runtime.mkdir(parents=True)
            for item in INSTALL_FILES:
                (source / item).touch()
            (runtime / "python.exe").write_bytes(b"bundled runtime")
            damaged = destination / "runtimes" / name
            damaged.mkdir(parents=True)
            with patch("install_overlay.can_start_runtime", side_effect=[False, True]):
                install(source, destination)
            repaired = damaged.with_name(name + "-000001")
            self.assertEqual((repaired / "python.exe").read_bytes(), b"bundled runtime")
            self.assertTrue(damaged.is_dir())
            with patch("install_overlay.can_start_runtime", return_value=True) as check:
                install(source, destination)
            check.assert_called_once_with(repaired)

    def test_documents_install_uses_the_current_users_fixed_folder_and_keeps_queues(self):
        with TemporaryDirectory() as directory:
            user = Path(directory) / "Fixture User"
            with patch("install_overlay.Path.home", return_value=user):
                destination = user / "Documents" / "universal-minimap"
                self.assertEqual(documents_install(), destination)
                self.assertEqual(relay_sync_folder(), destination / "relay sync")
                install(Path(__file__).resolve().parent, destination)
                self.assertTrue(all((destination / name).is_file() for name in INSTALL_FILES))
                legacy = destination.with_name("Universal Minimap")
                sync = legacy / "Relay Sync 0bb6d9a207f0"
                (sync / "outbox").mkdir(parents=True)
                pending = "route-" + "a" * 64 + ".relay-route.json"
                (sync / "outbox" / pending).write_text("queued", encoding="utf-8")
                (sync / "outbox" / "unrelated.txt").write_text("private", encoding="utf-8")
                copy_legacy_sync(legacy, destination)
                transferred = destination / "relay sync" / "outbox" / pending
                self.assertEqual(transferred.read_text(encoding="utf-8"), "queued")
                self.assertFalse((transferred.parent / "unrelated.txt").exists())
                transferred.write_text("newer", encoding="utf-8")
                copy_legacy_sync(legacy, destination)
                self.assertEqual(transferred.read_text(encoding="utf-8"), "newer")

    def test_sync_folder_follows_the_launcher_without_a_directory_prompt(self):
        with TemporaryDirectory() as directory:
            user = Path(directory)
            snapshot = user / "temporary-snapshot"
            custom = user / "Custom location"
            custom.mkdir()
            args = SimpleNamespace(install_folder=None, relay_sync_folder=None)
            with patch("install_overlay.Path.home", return_value=user):
                self.assertEqual(detect_sync_folder(args, user, snapshot), user / "Documents" / "universal-minimap" / "relay sync")
            settings = user / "relay-sync-location.json"
            settings.write_text(json.dumps({"installation": str(custom)}), encoding="utf-8")
            self.assertEqual(detect_sync_folder(args, user, snapshot), custom / "relay sync")
            launcher = user / "new install"
            launcher.mkdir()
            (launcher / "Start Universal Minimap.cmd").touch()
            self.assertEqual(detect_sync_folder(args, user, launcher), launcher / "relay sync")
            args.install_folder = launcher
            self.assertEqual(detect_sync_folder(args, user, snapshot), launcher / "relay sync")
            args.relay_sync_folder = user / "manual override"
            self.assertEqual(detect_sync_folder(args, user, snapshot), args.relay_sync_folder)

    def test_linked_account_is_saved_with_dpapi_and_replaces_nickname_attribution(self):
        account = RelayAccount(f"rml1_{'b' * 32}_{'a' * 64}", "driver@example.test", "c" * 32, "Drift Pilot")
        key = SyncKey(f"rms1_{'d' * 32}_{'e' * 64}", account.account_id, account.device_id)
        with TemporaryDirectory() as directory:
            code_path = Path(directory) / "relay-upload-code.dat"
            def protect(data, *, decrypt):
                return data[1:][::-1] if decrypt else b"!" + data[::-1]
            with patch("relay_upload.windows_secret", side_effect=protect):
                save_linked_account(code_path, account)
                self.assertNotIn(account.token.encode(), account_path(code_path).read_bytes())
                self.assertEqual(read_linked_account(code_path), account)
                self.assertIsNone(read_upload_code(code_path))
                save_sync_key(code_path, key)
                self.assertNotIn(key.token.encode(), sync_key_path(code_path).read_bytes())
                self.assertEqual(read_upload_code(code_path), key.token)
                set_offline_mode(code_path, True)
                self.assertIsNone(read_upload_code(code_path))
                self.assertEqual(read_sync_key(code_path, account), key)
        editor = DriftEditor.__new__(DriftEditor)
        editor.view = SimpleNamespace(relay_account=account, log=SimpleNamespace(beammp_name="Other nickname"))
        self.assertEqual(editor.local_editor_name(), "Drift Pilot")

    def test_upload_key_fetch_is_separate_retains_existing_key_and_handles_admin_replacement(self):
        account = RelayAccount(f"rml1_{'b'*32}_{'a'*64}", "driver@example.test", "c"*32, "Drift Pilot")
        token = f"rms1_{'d'*32}_{'e'*64}"
        identity = {"account_id": account.account_id, "email": account.email, "nickname": account.nickname,
                    "nickname_required": False}
        payload = {**identity, "access_token":token, "token_type":"Bearer", "can_remove_routes":True,
                   "scopes":["routes.read","routes.write","maps.read","maps.write"]}
        me = {**identity, "can_remove_routes": False, "sync_key_state":"available", "sync_key_id":"d"*32}
        with TemporaryDirectory() as directory, patch("relay_upload.windows_secret", side_effect=lambda raw, **kwargs: raw):
            code_path = Path(directory) / "legacy.dat"
            with patch("relay_link.request_link", side_effect=[payload, me, {**me, "sync_key_id":"f"*32}]) as request:
                self.assertTrue(fetch_sync_key(code_path, account).can_remove_routes)
                self.assertFalse(fetch_sync_key(code_path, account).can_remove_routes)
                self.assertIsNotNone(read_sync_key(code_path, account))
                inspect_account(code_path, account)
                self.assertIsNone(read_sync_key(code_path, account))
            self.assertEqual([request.args for request in request.call_args_list], [("sync-key", {}), ("me",), ("me",)])

    def test_offline_mode_skips_native_scans_queue_and_browser_sync(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            sync = RelaySync(root, root, root / "data", root / "folder", account_only=True)
            set_offline_mode(sync.code_path, True)
            with patch.object(sync, "queue_routes") as queue, patch("relay_sync.download_map_cache") as fetch:
                self.assertFalse(sync.step("fixture").invited)
                self.assertFalse(sync.folder.exists())
                queue.assert_not_called()
                fetch.assert_not_called()
            library = MapLibrary(SimpleNamespace(relay=sync, relay_online=False, catalog=SimpleNamespace(worker=None),
                                                 args=SimpleNamespace(shared_maps=None)))
            try:
                with patch.object(library.data, "remote_page") as catalog:
                    self.assertEqual(library.discover(False, Event()), "Offline mode")
                    catalog.assert_not_called()
            finally:
                library.shutdown()

    def test_relay_device_link_polls_private_proof_and_rejects_other_browser_origins(self):
        code = "A1B2C-D3E4F"
        proof = f"rld1_{'c' * 32}_{'b' * 64}"
        base = "https://gptrelay.tech/minimap/link"
        payload = {"device_code": proof, "user_code": code, "verification_uri": base,
                   "verification_uri_complete": f"{base}?code={code}", "expires_in": 600, "interval": 5}
        with patch("relay_link.request_link", return_value=payload):
            device = start_link()
        self.assertEqual(device.url, f"{base}?code={code}")
        self.assertNotIn(proof, device.url)
        with patch("relay_link.request_link", return_value={**payload, "verification_uri_complete": "https://example.test"}):
            with self.assertRaises(LinkError):
                start_link()
        success = {"status": "authorized", "token_type": "Bearer", "access_token": f"rml1_{'b'*32}_{'a'*64}",
                   "email": "driver@example.test", "account_id": "a"*32,
                   "scopes": ["maps.read", "maps.write", "routes.read", "routes.write"]}
        stopped = Mock()
        stopped.wait.return_value = False
        with patch("relay_link.request_link", side_effect=[{"status": "pending"}, LinkError("wait", 12), success]) as send:
            self.assertEqual(wait_for_approval(device, stopped).email, success["email"])
        self.assertEqual(send.call_args_list, [call("poll", {"device_code": proof})] * 3)
        self.assertEqual(stopped.wait.call_args_list, [call(5), call(5), call(12)])

    def test_linked_upload_does_not_send_self_asserted_contributor(self):
        token = f"rms1_{'a'*32}_{'b'*64}"
        with patch("relay_upload.HTTPSConnection") as connection:
            result = connection.return_value.getresponse.return_value
            result.status, result.read.return_value = 200, b'{"status":"accepted"}'
            self.assertEqual(upload("map", b"{}", token, "Fake nickname").status, "accepted")
            headers = connection.return_value.request.call_args.args[3]
        self.assertEqual(headers["Authorization"], f"Bearer {token}")
        self.assertNotIn("X-Relay-Contributor", headers)

    def test_saved_relay_connection_skips_startup_link_window(self):
        account = RelayAccount(f"rml1_{'b' * 32}_{'a' * 64}", "driver@example.test", "c" * 32, "Drift Pilot")
        key = SyncKey(f"rms1_{'d' * 32}_{'e' * 64}", account.account_id, account.device_id)
        options = SimpleNamespace(game=Path("game"), profile=Path("profile"), relay_sync_folder=None,
                                  install_folder=Path("installation"))
        with patch("minimap_overlay.read_linked_account", return_value=account), patch(
                "minimap_overlay.read_sync_key", return_value=key), patch("minimap_overlay.tk.Tk") as window:
            self.assertEqual(startup_relay_account(options, None), RelayAccess(account, True))
        window.assert_not_called()

    def test_live_update_without_a_sync_key_keeps_the_local_view_without_opening_setup(self):
        with TemporaryDirectory() as directory:
            state = Path(directory) / "state.json"
            state.write_text("{}", encoding="utf-8")
            options = SimpleNamespace(game=Path("game"), profile=Path(directory), relay_sync_folder=None,
                                      install_folder=Path(directory))
            account = RelayAccount(f"rml1_{'b'*32}_{'a'*64}", "fixture@example.test", "c"*32)
            with patch("minimap_overlay.read_linked_account", return_value=account), patch("minimap_overlay.tk.Tk") as window:
                self.assertEqual(startup_relay_account(options, SimpleNamespace(state=state)), RelayAccess(account))
            window.assert_not_called()

    def test_launch_reuses_the_existing_overlay_without_opening_a_window(self):
        with patch("sys.argv", ["minimap_overlay.py", "--replace-overlay"]), patch(
                "minimap_overlay.overlay_running", return_value=True), patch("minimap_overlay.tk.Tk") as create:
            self.assertEqual(main(), 0)
        create.assert_not_called()

    def test_busy_motion_port_explains_how_to_start_on_a_different_port(self):
        receiver = MotionReceiver(0)
        try:
            port = receiver.socket.getsockname()[1]
            with self.assertRaisesRegex(MotionPortError, f"UDP port {port}") as conflict:
                MotionReceiver(port)
            self.assertIn("MotionSim settings", str(conflict.exception))
            self.assertIn("--udp-port", str(conflict.exception))
        finally:
            receiver.close()

    def test_live_single_player_menu_state_overrides_an_outdated_log(self):
        overlay = Overlay.__new__(Overlay)
        overlay.args = SimpleNamespace(demo=False, camera_port=None)
        overlay.camera = Mock(port=29292)
        overlay.log = SimpleNamespace(level="fixture", beammp=False, menu_open=True, ui_route="pause", identity=1,
                                      camera_port=29292, read=Mock())
        overlay.keys = Mock(game_active=True)
        overlay.drift = SimpleNamespace(allowed=True)
        overlay.menu_worker = Mock()
        overlay.last_log = overlay.next_menu_check = overlay.last_menu_reply = 0.0
        overlay.menu_scope = overlay.menu_job = overlay.live_menu_open = None
        overlay.last_vehicle_reset = None
        overlay.vehicle_reset_pending = False
        reply = overlay.menu_worker.submit.return_value
        reply.done.return_value = True
        reply.result.return_value = False, 0
        overlay.refresh_menu(1.0)
        overlay.keys.set_menu_open.assert_called_with(True)
        overlay.refresh_menu(1.1)
        overlay.keys.set_menu_open.assert_called_with(False)
        overlay.menu_worker.submit.assert_called_once_with(overlay.camera.menu_and_respawn, "fixture")
        reply.result.return_value = None, None
        overlay.refresh_menu(1.4)
        overlay.refresh_menu(1.5)
        overlay.keys.set_menu_open.assert_called_with(False)
        overlay.log.beammp = True
        overlay.refresh_menu(1.7)
        overlay.keys.set_menu_open.assert_called_with(True)
        self.assertEqual(overlay.menu_worker.submit.call_count, 2)

    def test_mcp_ui_state_reads_the_committed_route(self):
        camera = CameraReader(29292)

        def state(route):
            return {"route": {"currentRoute": {"resolved": {"name": route}}}}

        with patch.object(camera, "_read", side_effect=[state("pause.options"), state("play"), {"route": {}}]) as read:
            self.assertTrue(camera.ui_menu_open())
            self.assertFalse(camera.ui_menu_open())
            self.assertIsNone(camera.ui_menu_open())
        read.assert_called_with("get_ui_state", {}, timeout=0.4)

    def test_install_handoff_captures_unsaved_session_without_overwriting_reload_state(self):
        with TemporaryDirectory() as directory:
            session = ReloadSession(directory)
            current = {"geometry": "350x356+15+22", "editor": {"draft": {"points": [[1, 2, 3]]}}}
            session.write({"previous": True})
            session.write(current, snapshot=True)
            self.assertEqual(read_saved_state(session.snapshot), current)
            self.assertEqual(session.read(), {"previous": True})

    def test_invite_can_download_only_the_compatible_map_cache_with_a_valid_checksum(self):
        fingerprint = "c" * 64
        code = f"rmi1_{'b'*32}_{'a'*64}"
        encoded = encode_portable("fixture", fingerprint, {"name": "Fixture", "roads": [([[0, 0, 0, 8], [90, 0, 0, 8]], 1)],
                                                            "terrain": [], "points": []})
        with patch("relay_upload.HTTPSConnection") as connect:
            connection = connect.return_value
            response = connection.getresponse.return_value
            response.status = 200
            response.read.return_value = encoded
            response.getheader.return_value = sha256(encoded).hexdigest()
            self.assertEqual(download_map_cache(code, "fixture", fingerprint, 8192), encoded)
            connection.request.assert_called_once_with(
                "GET", f"/api/minimap-catalog/map-cache?map=fixture&fingerprint={fingerprint}&version=1",
                headers={"Authorization": f"Bearer {code}", "Accept": "application/json"},
            )
            response.getheader.return_value = ""
            with self.assertRaisesRegex(ValueError, "invalid map cache checksum"):
                download_map_cache(code, "fixture", fingerprint, 8192)
            response.status = 403
            self.assertIsNone(download_map_cache(code, "fixture", fingerprint, 8192))

        with TemporaryDirectory() as directory:
            root = Path(directory)
            sync = RelaySync(root, root, root)
            with patch("relay_sync.download_map_cache", return_value=encoded) as fetch:
                sync.download_current_map(code, "other-map", fingerprint, 100.0)
                cache = sync.inbox / f"map-{fingerprint}.relay-map.json"
                self.assertFalse(cache.exists())
                sync.download_current_map(code, "fixture", fingerprint, 101.0)
                self.assertEqual(cache.read_bytes(), encoded)
                sync.download_current_map(code, "fixture", fingerprint, 180.0)
                self.assertEqual(fetch.call_count, 2)

    def test_motionsim_polls_recent_valid_loopback_data(self):
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sender:
            receiver = MotionReceiver(0)
            self.addCleanup(receiver.close)
            address = receiver.socket.getsockname()
            floats = [11, 12, 13, 3, 4, 12] + [0] * 15
            floats[14] = math.pi / 2
            sender.sendto(MOTION_PACKET.pack(b"BNG1", *floats), address)
            sender.sendto(b"other protocol", address)
            pose = receiver.latest()
            self.assertEqual((pose.x, pose.y, pose.z, pose.speed), (11, 12, 13, 13))
            self.assertAlmostEqual(pose.heading, -math.pi / 2)
            floats[14] = 0
            self.assertAlmostEqual(decode_motion(MOTION_PACKET.pack(b"BNG1", *floats)).heading, math.pi)
            floats[14] = math.pi
            self.assertAlmostEqual(decode_motion(MOTION_PACKET.pack(b"BNG1", *floats)).heading, 0, places=6)
            floats[0] = float("nan")
            self.assertIsNone(decode_motion(MOTION_PACKET.pack(b"BNG1", *floats)))

    def test_joining_an_unknown_server_map_finds_renamed_zip_and_switches(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            log_path = root / "beamng.log"
            log_path.write_text("12.5|I|GELua.levelLoading| Level loaded: /levels/original/info.json\n",
                                encoding="utf-8")
            log = LevelLog(log_path)
            self.assertEqual(log.read(), "original")
            with log_path.open("a", encoding="utf-8") as f:
                f.write("20|I|GELua.MPCoreNetwork.connectToServer| Connecting to server fixture\n")
            self.assertEqual(log.read(), "original")
            self.assertTrue(log.beammp)
            with log_path.open("a", encoding="utf-8") as f:
                f.write("20.2|W|GELua.MPCoreNetwork.HandleNetwork| Received Map! /levels/server_map_unknown/info.json\n")
                f.write("20.3|I|GELua.levelLoading| Level loading: '/levels/server_map_unknown/info.json'...\n")
            self.assertEqual(log.read(), "")
            with log_path.open("a", encoding="utf-8") as f:
                f.write("22|I|GELua.levelLoading| Level loaded: /levels/server_map_unknown/main.level.json\n")
                f.write("23|I|GELua.mcp_server.mcp_server| MCP listening on http://127.0.0.1:29293/mcp\n")
            name = log.read()
            self.assertEqual(name, "server_map_unknown")
            self.assertEqual(log.camera_port, 29293)
            self.assertTrue(log.beammp)

            mods = root / "mods" / "multiplayer"
            mods.mkdir(parents=True)
            road = {"class": "DecalRoad", "drivability": 0.8, "nodes": [[8, 2, 4, 7], [23, 4, 5, 11]]}
            with ZipFile(mods / "differently_named_download.zip", "w") as pack:
                pack.writestr(f"levels/{name}/main/MissionGroup/Roads/items.level.json", json.dumps(road))
            data = load_level(root / "game", root, name)
            self.assertEqual(data.roads, [(road["nodes"], 0.8)])
            self.assertEqual(load_level(root / "game", root, "other_map").roads, [])
            with log_path.open("a", encoding="utf-8") as f:
                f.write("25|W|GELua.MPCoreNetwork.leaveServer| Reset Session Called! goBack: false\n")
                f.write("26|I|GELua.levelLoading| Level loaded: /levels/original/info.json\n")
            self.assertEqual(log.read(), "original")
            self.assertFalse(log.beammp)

    def test_long_online_log_keeps_the_solo_guidance_disabled(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "beamng.log"
            path.write_text(
                "12|I|GELua.MPCoreNetwork.connectToServer| Connecting to server fixture\n"
                "13|I|GELua.MPConfig.setNickname|Nickname Set To: Online fixture\n"
                + ("123|I|GELua.fixture| Busy log line\n" * (LOG_CHUNK // 20))
                + "900|I|GELua.levelLoading| Level loaded: /levels/any_map/info.json\n",
                encoding="utf-8",
            )
            log = LevelLog(path)
            self.assertEqual(log.read(), "any_map")
            self.assertTrue(log.beammp)
            self.assertEqual(log.beammp_name, "Online fixture")
            with path.open("a", encoding="utf-8") as stream:
                stream.write("901|I|GELua.MPCoreNetwork.leaveServer| Reset Session Called!\n")
                stream.write("902|I|GELua.fixture| Nickname Set To: A different player\n")
            log.read()
            self.assertEqual(log.beammp_name, "")

    def test_overlay_tracks_committed_pause_routes_and_resuming(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "beamng.log"
            prefix = "20|D|GELua.ge_extensions_ui_router_managers_transitionManager."

            def manager(message):
                return f"{prefix}TransitionManager| {message}\n"

            def commit(route):
                return f"{prefix}Router| Router phase routeCommit -> mountReady for route: {route} after 0.01s\n"

            def append(*messages):
                with path.open("a", encoding="utf-8") as stream:
                    stream.writelines(messages)
                log.read()

            path.write_text("12|I|GELua.levelLoading| Level loaded: /levels/fixture/info.json\n", encoding="utf-8")
            log = LevelLog(path)
            self.assertEqual(log.read(), "fixture")
            append(manager("Transition started: pause (transition_1_test)"))
            self.assertFalse(log.menu_open)
            append(commit("pause"))
            self.assertTrue(log.menu_open)
            append(manager("Transition cancelled: transition_1_test reason: fixture cancelled"))
            self.assertFalse(log.menu_open)
            append(manager("Transition started: pause.options (transition_2_test)"),
                   manager("Transition completed: transition_2_test"))
            self.assertTrue(log.menu_open)
            append(manager("Transition started: play (transition_3_test)"))
            self.assertTrue(log.menu_open)
            append(commit("play"), manager("Transition completed: transition_3_test"))
            self.assertFalse(log.menu_open)
            append(manager("Transition started: pause (transition_4_test)"), commit("pause"),
                   "24|I|GELua.clientEndMission| End mission\n", commit("menu"))
            self.assertFalse(log.menu_open)

    def test_pause_menu_is_recovered_when_overlay_reloads_after_a_busy_log(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "beamng.log"
            prefix = "20|D|GELua.ge_extensions_ui_router_managers_transitionManager."
            path.write_text(
                "12|I|GELua.levelLoading| Level loaded: /levels/fixture/info.json\n"
                f"{prefix}TransitionManager| Transition started: menu.careerPause (transition_1_test)\n"
                f"{prefix}TransitionManager| Transition completed: transition_1_test\n"
                + ("21|I|Fixture| Unrelated message\n" * (LOG_CHUNK // 15))
                + f"{prefix}TransitionManager| Transition started: radial (transition_2_test)\n",
                encoding="utf-8",
            )
            log = LevelLog(path)
            self.assertEqual(log.read(), "fixture")
            self.assertTrue(log.menu_open)
            with path.open("a", encoding="utf-8") as stream:
                stream.write(f"{prefix}TransitionManager| Transition completed: transition_2_test\n")
            log.read()
            self.assertFalse(log.menu_open)

    def test_map_cache_reuses_geometry_and_rebuilds_after_the_archive_changes(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            stock = root / "content" / "levels"
            stock.mkdir(parents=True)
            cache = root / "cache"
            archive = stock / "fixture.zip"

            def put_road(endpoint):
                road = {"class": "DecalRoad", "drivability": 1, "nodes": [[0, 0, 0, 8], endpoint]}
                with ZipFile(archive, "w") as pack:
                    pack.writestr("levels/fixture/main/Roads/items.level.json", json.dumps(road))

            put_road([15, 5, 0, 8])
            data = load_level(root, root, "fixture", cache)
            self.assertEqual(data.roads[0][0][-1], [15, 5, 0, 8])
            self.assertEqual(len(list(cache.glob("*.json.gz"))), 1)
            with patch.object(Archive, "read", side_effect=AssertionError("Reparsed unchanged map assets")):
                self.assertEqual(load_level(root, root, "fixture", cache).roads[0][0], data.roads[0][0])
            put_road([150, 500, 0, 8])
            self.assertEqual(load_level(root, root, "fixture", cache).roads[0][0][-1], [150, 500, 0, 8])
            next(cache.glob("*.json.gz")).write_bytes(b"corrupted")
            self.assertEqual(load_level(root, root, "fixture", cache).roads[0][0][-1], [150, 500, 0, 8])

    def test_routes_survive_a_restart_and_the_drift_guide_is_optional(self):
        with TemporaryDirectory() as directory:
            folder = Path(directory)
            route = Route(((-55, 0, 4), (0, 0, 4), (0, 55, 4)))
            second = Route(((0, 55, 4), (-55, 0, 4)))
            RouteStore(folder).save("fixture", "Route 2", {"Route 1": route, "Route 2": second})
            store = RouteStore(folder)
            self.assertEqual(store.load("fixture"), ("Route 2", {"Route 1": route, "Route 2": second}))
            self.assertEqual(store.load("other"), ("", {}))
        graph = RoadGraph([([(-55, 0, 4, 12), (0, 0, 4, 12), (0, 55, 4, 12)], 1)])
        plan = plan_route(route, graph)
        self.assertEqual([leg.road for leg in plan.legs], [True])
        self.assertGreater(plan.length, 100)
        self.assertTrue(any(p != q for p, q in zip(plan.legs[0].points, plan.legs[0].guide)))
        pose = Pose(-24, 24, 4, 0, 0)
        online = draw_map((350, 350), pose, 0, 70, None, None, [], route=plan)
        solo = draw_map((350, 350), pose, 0, 70, None, None, [], route=plan, drift_guide=True)
        online_colors = {color for _, color in online.getcolors(maxcolors=350**2)}
        solo_colors = {color for _, color in solo.getcolors(maxcolors=350**2)}
        self.assertIn(ImageColor.getcolor(ROAD_COLOR, "RGBA"), online_colors)
        self.assertNotIn(ImageColor.getcolor(GUIDE_COLOR, "RGBA"), online_colors)
        self.assertIn(ImageColor.getcolor(GUIDE_COLOR, "RGBA"), solo_colors)

    def test_route_uses_a_direct_road_and_asks_for_waypoints_at_large_bends(self):
        graph = RoadGraph([
            ([(0, 0, 4, 8), (100, 0, 4, 8)], 1),
            ([(40, 0, 4, 8), (40, 35, 4, 8), (90, 35, 4, 8), (100, 0, 4, 8)], 1),
        ])
        start = ((5, 0, 4), (25, 0, 4))
        chosen = plan_route(Route((*start, (90, 0, 4))), graph)
        self.assertFalse(chosen.issue)
        self.assertAlmostEqual(chosen.length, 85)
        self.assertTrue(all(p[1] == 0 for p in chosen.line))

        turn = plan_route(Route((*start, (40, 30, 4))), graph)
        self.assertFalse(turn.issue)
        self.assertAlmostEqual(turn.length, 65)
        self.assertIn((40, 0, 4, 8), turn.line)

        reverse = plan_route(Route((*start, (10, 0, 4))), graph)
        self.assertFalse(reverse.issue)
        self.assertAlmostEqual(reverse.length, 35)

        hairpin = RoadGraph([([(0, 0, 4, 8), (0, 130, 4, 8), (20, 130, 4, 8), (20, 0, 4, 8)], 1)])
        route = plan_route(Route(((0, 0, 4), (20, 0, 4))), hairpin)
        self.assertEqual(route.issue, "bend")
        marked = plan_route(Route(((0, 0, 4), (0, 130, 4), (20, 130, 4), (20, 0, 4))), hairpin)
        self.assertFalse(marked.issue)
        self.assertAlmostEqual(marked.length, 280)

    def test_fork_waypoints_choose_the_user_selected_branch(self):
        straight = ([(0, 0, 4, 8), (152, 0, 4, 8)], 1)
        outside = ([(0, 0, 4, 8), (38, 23, 4, 8), (115, 23, 4, 8), (152, 0, 4, 8)], 1)
        graph = RoadGraph([straight, outside])
        direct = plan_route(Route(((0, 0, 4), (152, 0, 4))), graph)
        marked = plan_route(Route(((0, 0, 4), (38, 23, 4), (115, 23, 4), (152, 0, 4))), graph)
        self.assertFalse(direct.issue or marked.issue)
        self.assertAlmostEqual(direct.length, 152)
        self.assertGreater(marked.length, direct.length)
        self.assertEqual([p[:3] for p in marked.line], [(0, 0, 4), (38, 23, 4), (115, 23, 4), (152, 0, 4)])

    def test_aligned_road_is_preferred_over_a_shorter_road_off_the_waypoint_line(self):
        ends = ((0, 0, 4, 8), (152, 0, 4, 8))
        aligned = [ends[0], *((x, 5 if x % 16 else 0, 4, 8) for x in range(8, 152, 8)), ends[1]]
        shortcut = [ends[0], (14, -12, 4, 8), (138, -12, 4, 8), ends[1]]
        graph = RoadGraph([(shortcut, 1), (aligned, 1)])
        points = tuple(p[:3] for p in ends)
        unguided = plan_route(Route(points), graph, legacy=True)
        guided = plan_route(Route(points), graph)
        self.assertFalse(guided.issue)
        self.assertGreater(guided.length, unguided.length)
        self.assertTrue(all(p[1] >= 0 for p in guided.line))

    def test_routes_use_at_grade_junctions_and_keep_overpasses_separate(self):
        main = ([(0, 0, 4, 8), (100, 0, 4, 8)], 1)
        cross = ([(40, -50, 4, 8), (40, 50, 4, 8)], 1)
        bridge = ([(70, -50, 12, 8), (70, 50, 12, 8)], 1)
        graph = RoadGraph([main, cross, bridge])
        turn = plan_route(Route(((0, 0, 4), (40, 0, 4), (40, 40, 4))), graph)
        self.assertFalse(turn.issue)
        self.assertAlmostEqual(turn.length, 80)
        self.assertEqual(plan_route(Route(((0, 0, 4), (70, 40, 12))), graph).issue, "connection")

        seam = RoadGraph([main, ([(40, 1, 4, 8), (40, 50, 4, 8)], 1)])
        turn = plan_route(Route(((0, 0, 4), (40, 0, 4), (40, 40, 4))), seam)
        self.assertFalse(turn.issue)
        self.assertAlmostEqual(turn.length, 80)

    def test_a_continuous_road_can_curve_outside_the_waypoint_corridor(self):
        points = [(0, 0, 4, 8), (60, 51, 4, 8), (120, 0, 4, 8)]
        graph = RoadGraph([(points, 1)])
        plan = plan_route(Route((points[0][:3], points[-1][:3])), graph)
        self.assertFalse(plan.issue)
        self.assertIn(points[1], plan.line)

    def test_aligned_road_ends_join_across_small_gaps_without_switching_levels(self):
        left = ([(0, 0, 12, 8), (20, 0, 12, 8)], 1)
        right = ([(26, 0, 12, 8), (48, 0, 12, 8)], 1)
        parallel = ([(0, 5, 12, 8), (20, 5, 12, 8)], 1)
        lower = ([(25, -25, 4, 8), (25, 25, 4, 8)], 1)
        graph = RoadGraph([left, right, parallel, lower])
        route = plan_route(Route(((5, 0, 12), (45, 0, 12))), graph)
        self.assertFalse(route.issue)
        self.assertAlmostEqual(route.length, 40.0)
        self.assertEqual(plan_route(Route(((15, 0, 12), (15, 5, 12))), graph).issue, "connection")
        self.assertEqual(plan_route(Route(((15, 0, 12), (25, 0, 4))), graph).issue, "layer")

    def test_explicit_gap_keeps_the_selected_height_and_restores_after_saving(self):
        graph = RoadGraph([
            ([(0, 0, 12, 8), (20, 0, 12, 8)], 1),
            ([(28, -10, 4, 8), (28, 20, 4, 8)], 1),
            ([(48, 0, 12, 8), (75, 0, 12, 8)], 1),
        ])
        points = ((19, 0, 12), (28, 0, 12), (48, 0, 12), (70, 0, 12))
        draft = Route(points, gaps=(1, 2))
        plan = plan_route(draft, graph)
        self.assertFalse(plan.issue)
        self.assertAlmostEqual(plan.length, 51)
        self.assertEqual(plan.waypoints[1], (28, 0, 12, 0))
        too_far = Route((points[0], (100, 0, 12)), gaps=(1,))
        self.assertEqual(plan_route(too_far, graph).issue, "gap_length")
        with TemporaryDirectory() as directory:
            store = RouteStore(Path(directory))
            saved = Route(points, line=plan.line, gaps=draft.gaps)
            store.save("fixture", "", {"Route 1": saved})
            self.assertEqual(store.load("fixture")[1]["Route 1"], saved)

    def test_saved_route_keeps_the_pinned_geometry_and_only_draws_purple(self):
        graph = RoadGraph([([(-45, 0, 4, 8), (0, 0, 4, 8), (0, 55, 4, 8)], 1)])
        route = Route(((-40, 0, 4), (0, 0, 4), (0, 50, 4)))
        draft = plan_route(route, graph)
        saved = Route(route.points, route.loop, draft.line)
        with TemporaryDirectory() as directory:
            store = RouteStore(Path(directory))
            store.save("fixture", "Route 1", {"Route 1": saved})
            saved = store.load("fixture")[1]["Route 1"]
        restored = plan_route(saved, RoadGraph([]))
        self.assertEqual(restored.line, draft.line)
        pose = Pose(-20, 20, 4, 0, 0)
        picture = draw_map((300, 300), pose, 0, 60, None, None, [], route=restored, saved_route=True)
        colors = {color for _, color in picture.getcolors(maxcolors=300**2)}
        self.assertIn(ImageColor.getcolor(SAVED_COLOR, "RGBA"), colors)
        self.assertNotIn(ImageColor.getcolor(ROAD_COLOR, "RGBA"), colors)

    def test_browsing_and_showing_use_the_same_frozen_route(self):
        points = ((0, 0, 4), (100, 0, 4))
        line = ((*points[0], 8), (55, 22, 4, 8), (*points[1], 8))
        saved = Route(points, line=line)
        editor = DriftEditor.__new__(DriftEditor)
        editor.surface = None
        editor.saved = {"Route 1": saved}
        editor.allowed = True
        editor.loop, editor.name, editor.show_button, editor.details, editor.view, editor.delete_button = (
            Mock() for _ in range(6)
        )
        editor.export_button, editor.versions_button = Mock(), Mock()
        editor.route_title = Mock()
        editor.start_button, editor.start_visible = Mock(), False
        editor.move_button, editor.move_history = Mock(), []
        editor.show_button.cget.return_value = "normal"
        editor.graph_for_scene = lambda: RoadGraph([])
        editor.activate = Mock()
        editor.edit("Route 1")
        self.assertEqual(editor.preview.line, line)
        editor.show()
        name, displayed = editor.activate.call_args.args
        self.assertEqual((name, displayed.line), ("Route 1", line))

    def test_relay_export_keeps_exact_geometry_and_encodes_the_loaded_map(self):
        points = ((2.125, 3.75, 5), (101.625, 25.375, 7))
        line = ((*points[0], 9), (29, 17, 6, 8), (*points[1], 9))
        saved = Route(points, line=line, vertices=(0, 2), created_at="2026-12-11T00:01:02Z")
        with TemporaryDirectory() as directory:
            exported = Path(directory) / "route.json"
            export_route(exported, "custom coast +", "Custom Coast", "Route 1", saved)
            payload = json.loads(exported.read_text(encoding="utf-8"))
        self.assertEqual(payload["map"], {"id": "custom coast +", "name": "Custom Coast"})
        self.assertEqual(tuple(map(tuple, payload["route"]["points"])), points)
        self.assertEqual(tuple(map(tuple, payload["route"]["line"])), line)
        self.assertEqual(payload["created_at"], saved.created_at)
        self.assertEqual(relay_url("custom coast +"), "https://gptrelay.tech/drift-routes?map=custom+coast+%2B")

    def test_route_save_requires_a_name_and_map_payload_rejects_blank_names(self):
        editor = DriftEditor.__new__(DriftEditor)
        editor.surface = None
        editor.allowed, editor.selected, editor.saved, editor.level = True, "", {}, "fixture"
        points = ((0, 0, 4), (20, 0, 4))
        line = tuple((*point, 8) for point in points)
        editor.draft = Route(points)
        editor.preview = SimpleNamespace(legs=(object(),), issue="", line=line, vertices=(0, 1))
        editor.route_title, editor.details, editor.store, editor.activate = (Mock() for _ in range(4))
        editor.view = SimpleNamespace(log=SimpleNamespace(beammp_name="Driver"), relay=None)
        editor.route_title.get.return_value = "  "
        editor.save()
        editor.store.save.assert_not_called()
        editor.details.configure.assert_called_with(text="Enter a route name before saving.")
        editor.route_title.get.return_value = "  North loop  "
        editor.save()
        saved = editor.store.save.call_args.args[2]["Route 1"]
        self.assertEqual(saved.title, "North loop")
        self.assertEqual(saved.line, line)
        with self.assertRaisesRegex(ValueError, "needs a valid name"):
            encode_portable("fixture", "a" * 64, {"name": " ", "roads": [(line, 1)], "points": [], "terrain": []})

    def test_invite_upload_uses_only_the_fixed_paths_and_does_not_follow_redirects(self):
        code = f"rmi1_{'b'*32}_{'a'*64}"
        contributor = "Málaga Driver"
        header = urlsafe_b64encode(contributor.encode("utf-8")).decode("ascii").rstrip("=")
        with patch("relay_upload.HTTPSConnection") as factory:
            connection = factory.return_value
            response = connection.getresponse.return_value
            response.status = 302
            self.assertEqual(upload("route", b"{}", code, contributor).status, "wait")
            factory.assert_called_once_with("gptrelay.tech", timeout=4)
            connection.request.assert_called_once_with("POST", "/api/minimap-contributions/routes", b"{}", {
                "Authorization": f"Bearer {code}", "Content-Type": "application/json", "Accept": "application/json",
                "X-Relay-Contributor": header,
            })
            response.status = 429
            response.getheader.return_value = "120"
            self.assertEqual(upload("map", b"{}", code, contributor).retry_after, 120)
            response.status = 401
            self.assertIn("revoked", upload("map", b"{}", code, contributor).message)
            response.status = 200
            response.read.return_value = b'{"status":"accepted"}'
            self.assertEqual(upload("map", b"{}", code, contributor).status, "accepted")
            self.assertEqual(connection.request.call_args.args[1], "/api/minimap-contributions/maps")

    def test_catalog_search_is_scoped_to_the_loaded_map_and_opt_in_code(self):
        code = f"rmi1_{'a'*32}_{'b'*64}"
        row = {"id": "c" * 32, "map_id": "river valley", "title": "East loop", "uploader": "Driver",
               "metres": 52.5, "pins": 2, "uploaded_at": "2026-12-11T04:08:18Z"}
        payload = {"map_id": "river valley", "routes": [row], "next_offset": 24}
        with patch("relay_catalog.read_upload_code", return_value=code), patch("relay_catalog.HTTPSConnection") as factory:
            connection = factory.return_value
            response = connection.getresponse.return_value
            response.status = 200
            response.read.return_value = json.dumps(payload).encode()
            rows, offset = find_routes(Path("fixture"), "river valley", "East & west")
            self.assertEqual((rows[0].title, offset), ("East loop", 24))
            self.assertEqual(rows[0].uploaded_at.timestamp(), 1796962098)
            self.assertTrue(RelayRouteBrowser.result_text(rows[0]).endswith("  East loop"))
            factory.assert_called_once_with("gptrelay.tech", timeout=4)
            connection.request.assert_called_once_with("GET", "/api/minimap-catalog/routes?map=river+valley&q=East+%26+west&offset=0",
                                                       headers={"Authorization": f"Bearer {code}", "Accept": "application/json"})
            response.status = 403
            with self.assertRaisesRegex(CatalogError, "enable Browse drift routes"):
                find_routes(Path("fixture"), "river valley", "")
            response.status = 200
            row["map_id"] = "wrong map"
            response.read.return_value = json.dumps(payload).encode()
            with self.assertRaisesRegex(CatalogError, "invalid route for this map"):
                find_routes(Path("fixture"), "river valley", "")
        with patch("relay_catalog.read_upload_code", return_value=None), patch("relay_catalog.HTTPSConnection") as factory:
            with self.assertRaisesRegex(CatalogError, "Fetch an upload key"):
                find_routes(Path("fixture"), "river valley", "")
            factory.assert_not_called()

    def test_all_map_catalog_is_explicit_and_preserves_exact_map_ids_and_owner_scope(self):
        rows = [
            {"id": "a" * 32, "map_id": "west_coast_usa", "map_name": "West Coast USA",
             "title": "City loop", "uploader": "Driver", "metres": 55, "pins": 2, "yours": True},
            {"id": "b" * 32, "map_id": "jungle_rock_island", "map_name": "jungle_rock_island",
             "title": "Island loop", "uploader": "Driver", "metres": 98, "pins": 2, "yours": True},
        ]
        code, level = Path("fixture"), "west_coast_usa"
        payload = {"scope": "all", "routes": rows, "next_offset": 25}
        with patch("relay_catalog.request", return_value=payload) as request:
            found, offset = find_routes(code, level, "loop", 1, own=True, all_maps=True)
            self.assertTrue(request.call_args.args[1].endswith("/owned-routes"))
            self.assertEqual(request.call_args.args[2], {"scope": "all", "q": "loop", "offset": 1})
            self.assertEqual([(route.map_id, route.map_name) for route in found],
                             [("west_coast_usa", "West Coast USA"), ("jungle_rock_island", "Jungle Rock Island")])
            self.assertEqual(offset, 25)
            with self.assertRaises(CatalogError):
                find_routes(code, level, "loop")
            rows[1]["yours"] = False
            with self.assertRaisesRegex(CatalogError, "your uploads"):
                find_routes(code, level, "loop", own=True, all_maps=True)
        bridge = Mock(spec=FolderCatalog)
        bridge.fetch.return_value = payload
        found, _ = find_routes(code, level, "loop", bridge=bridge, all_maps=True)
        self.assertEqual(len(found), 2)
        self.assertEqual(bridge.fetch.call_args.args[1], {"scope": "all", "map": level, "q": "loop", "offset": 0, "own": False})

    def test_grouped_results_preview_the_exact_map_and_apply_only_on_the_loaded_map(self):
        browser = RelayRouteBrowser.__new__(RelayRouteBrowser)
        current = CatalogRoute("a" * 32, "Harbour", "Driver", 80, 2, True, map_id="west", map_name="West Coast USA")
        other = CatalogRoute("b" * 32, "Hill", "Driver", 200, 3, True, map_id="island", map_name="Jungle Rock Island")
        browser.rows, browser.result_slots, browser.all_maps = (current, other), [], True
        browser.level, browser.visible, browser.native_enabled = "west", True, True
        browser.view = SimpleNamespace(level="west", drift=Mock(allowed=True))
        browser.route = Route(relay_origin=current.id)
        browser.plan = object()
        browser.results, browser.status, browser.details = Mock(), Mock(), Mock()
        browser.set_removal, browser.clear_preview, browser.start_request = Mock(), Mock(), Mock()
        browser.cancel_request, browser.job = Mock(), None
        browser.populate_results()
        self.assertEqual(browser.result_slots, [None, 0, None, 1])
        self.assertEqual([entry.args[1] for entry in browser.results.insert.call_args_list],
                         ["West Coast USA", "    Harbour", "Jungle Rock Island", "    Hill"])
        browser.results.curselection.return_value = (0,)
        browser.select(None)
        browser.start_request.assert_not_called()
        browser.results.curselection.return_value = (3,)
        browser.select(None)
        self.assertEqual(browser.cancel_request.call_count, 2)
        browser.start_request.assert_called_once_with("preview", preview_route, other.id, request_level="island")
        browser.preview_row = other
        self.assertIsNone(browser.current_map_plan)
        browser.use_route()
        browser.view.drift.use_shared_route.assert_not_called()
        browser.results.curselection.return_value = (1,)
        browser.select(None)
        browser.start_request.assert_called_with("preview", preview_route, current.id)
        browser.preview_row = current
        self.assertIs(browser.current_map_plan, browser.plan)
        browser.use_route()
        browser.view.drift.use_shared_route.assert_called_once_with("west", browser.route, browser.plan)

    def test_catalog_removal_only_sends_scoped_post_for_an_owned_route(self):
        code = f"rmi1_{'a'*32}_{'b'*64}"
        identifier = "c" * 32
        row = {"id": identifier, "map_id": "fixture", "title": "My route", "uploader": "Driver",
               "metres": 40.0, "pins": 2, "yours": True}
        payload = {"map_id": "fixture", "routes": [row], "next_offset": None}
        with patch("relay_catalog.read_upload_code", return_value=code), patch("relay_catalog.HTTPSConnection") as factory:
            connection = factory.return_value
            response = connection.getresponse.return_value
            response.status = 200
            response.read.return_value = json.dumps(payload).encode()
            owned, _ = find_routes(Path("fixture"), "fixture", "", own=True)
            self.assertTrue(owned[0].yours)
            self.assertEqual(connection.request.call_args.args[:2],
                             ("GET", "/api/minimap-catalog/owned-routes?map=fixture&q=&offset=0"))
            row["yours"] = False
            response.read.return_value = json.dumps(payload).encode()
            with self.assertRaisesRegex(CatalogError, "invalid list of your uploads"):
                find_routes(Path("fixture"), "fixture", "", own=True)
            response.read.return_value = b'{"deleted":true}'
            remove_upload(Path("fixture"), "fixture", identifier)
            self.assertEqual(connection.request.call_args.args, (
                "POST", f"/api/minimap-contributions/routes/{identifier}/delete?map=fixture", b"{}",
                {"Authorization": f"Bearer {code}", "Accept": "application/json", "Content-Type": "application/json"},
            ))
            response.status = 404
            with self.assertRaisesRegex(CatalogError, "upload is unavailable"):
                remove_upload(Path("fixture"), "fixture", identifier)

    def test_folder_catalog_uses_the_browser_for_search_and_preview_without_an_invite(self):
        with TemporaryDirectory() as directory:
            folder = Path(directory)
            invite_path = folder / "missing-invite"
            identifier = "a" * 32
            row = {"id": identifier, "map_id": "fixture", "title": "East loop", "uploader": "Driver",
                   "metres": 50, "pins": 2, "yours": True, "route_revision": 2}
            other = {**row, "id": "b" * 32, "map_id": "other_map", "map_name": "Other Map"}
            geometry = {"format": "beamng-drift-route", "version": 1, "map": {"id": "fixture", "name": "Fixture"},
                        "title": "East loop", "route": {"points": [[0, 0, 0], [50, 0, 0]],
                                                         "line": [[0, 0, 0, 8], [50, 0, 0, 8]], "loop": False}}
            observed = []
            def browser():
                deadline = monotonic() + 4
                while len(observed) < 4 and monotonic() < deadline:
                    try:
                        request = json.loads((folder / "catalog-request.json").read_bytes())
                    except (OSError, ValueError):
                        sleep(0.02)
                        continue
                    if observed and request["id"] == observed[-1]["id"]:
                        sleep(0.02)
                        continue
                    observed.append(request)
                    payload = ({"map_id": "fixture", "routes": [row], "next_offset": None}
                               if request["action"] == "search" else {"route": row, "package": geometry})
                    if request.get("since_revision") == row["route_revision"]:
                        payload = {"unchanged": True, "route_revision": row["route_revision"]}
                    if request.get("scope") == "all":
                        payload = {"scope": "all", "routes": [row, other], "next_offset": None}
                    response = {"format": BRIDGE_FORMAT, "version": 1, "id": request["id"],
                                "map": request["map"], "status": "ok", "payload": payload}
                    write_bytes(folder / "catalog-response.json", json.dumps(response).encode())
            worker = Thread(target=browser, daemon=True)
            worker.start()
            with patch("relay_catalog.read_upload_code") as code, patch("relay_catalog.HTTPSConnection") as connection:
                rows, _ = find_routes(invite_path, "fixture", "East", own=True, bridge=FolderCatalog(folder, timeout=2))
                _, route = preview_route(invite_path, "fixture", rows[0].id, bridge=FolderCatalog(folder, timeout=2), own=True)
                self.assertIsNone(follow_route(invite_path, FolderCatalog(folder, timeout=2), "fixture", rows[0].id, 2))
                combined, _ = find_routes(invite_path, "fixture", "", bridge=FolderCatalog(folder, timeout=2), all_maps=True)
                code.assert_not_called()
                connection.assert_not_called()
            worker.join(2)
            self.assertEqual(route.points[-1], (50, 0, 0))
            self.assertEqual((observed[0]["map"], observed[0]["q"], observed[0]["own"]), ("fixture", "East", True))
            self.assertEqual((observed[1]["action"], observed[1]["route_id"], observed[1]["own"]), ("preview", identifier, True))
            self.assertEqual((observed[2]["map"], observed[2]["route_id"], observed[2]["since_revision"]),
                             ("fixture", identifier, 2))
            self.assertEqual((observed[3]["map"], observed[3]["scope"]), ("fixture", "all"))
            self.assertEqual([route.map_id for route in combined], ["fixture", "other_map"])

    def test_folder_catalog_ignores_previous_responses_and_explains_disconnection(self):
        with TemporaryDirectory() as directory:
            folder = Path(directory)
            response = {"format": BRIDGE_FORMAT, "version": 1, "id": "a"*32, "map": "fixture", "status": "ok",
                        "payload": {"map_id": "fixture", "routes": [], "next_offset": None}}
            write_bytes(folder / "catalog-response.json", json.dumps(response).encode())
            with self.assertRaisesRegex(CatalogError, "Link your Relay account") as error:
                find_routes(folder / "no-invite", "fixture", "", bridge=FolderCatalog(folder, timeout=0.05))
            self.assertEqual(error.exception.code, "sync")

    def test_catalog_removal_is_hidden_for_non_admins_and_admins_can_confirm_another_owners_route(self):
        browser = RelayRouteBrowser.__new__(RelayRouteBrowser)
        browser.level, browser.result_slots = "fixture", [0, 1]
        browser.rows = (CatalogRoute("a" * 32, "Route one", "Driver", 40, 2, True, map_id=browser.level),
                        CatalogRoute("b" * 32, "Route two", "Driver", 40, 2, map_id="unloaded_map"))
        browser.job = browser.confirm_remove = None
        browser.native_enabled = True
        browser.view = SimpleNamespace(relay_online=True, relay_admin=False)
        browser.results = Mock()
        browser.remove_button, browser.details, browser.mine, browser.status = (Mock() for _ in range(4))
        browser.use_button = Mock()
        browser.remove_button.winfo_manager.return_value = ""
        browser.back_button, browser.next_button, browser.clear_preview, browser.start_request = (Mock() for _ in range(4))
        browser.results.curselection.return_value = (1,)
        browser.update_remove_visibility()
        browser.remove_button.pack_forget.assert_called_once()
        browser.remove_selected()
        browser.start_request.assert_not_called()
        browser.view.relay_admin = True
        browser.update_remove_visibility()
        browser.remove_button.pack.assert_called_once()
        browser.remove_selected()
        browser.start_request.assert_not_called()
        browser.remove_button.configure.assert_called_with(text="Confirm")
        browser.remove_selected()
        browser.start_request.assert_called_once_with("remove", remove_upload, "b" * 32, request_level="unloaded_map")

    def test_catalog_preview_renders_exact_saved_geometry_without_player_telemetry(self):
        identifier = "a" * 32
        points = ((6.125, 11.25, 3), (90.5, 31.75, 4.5))
        line = ((*points[0], 8), (30, 46, 2, 8), (*points[1], 9))
        payload = {
            "route": {"id": identifier, "map_id": "fixture", "title": "East loop", "uploader": "Driver",
                      "metres": 99, "pins": 2},
            "package": {"format": "beamng-drift-route", "version": 1, "map": {"id": "fixture", "name": "Fixture"},
                        "title": "East loop", "route": {"points": [list(p) for p in points],
                        "line": [list(p) for p in line], "loop": False, "vertices": [0, 2]}},
        }
        with patch("relay_catalog.request", return_value=payload):
            info, route = preview_route(Path("fixture"), "fixture", identifier)
            self.assertEqual((info.uploader, route.points, route.line), ("Driver", points, line))
            center, zoom = preview_viewport(route)
            plan = plan_route(route, RoadGraph([]))
            result = draw_map((200, 135), None, 0, zoom, None, None, (), center=center, route=plan, saved_route=True)
            colors = result.convert("RGB").getcolors(200 * 135)
            self.assertIn(ImageColor.getrgb(SAVED_COLOR), {color for _, color in colors})
            payload["package"]["map"]["id"] = "wrong map"
            with self.assertRaisesRegex(CatalogError, "different map"):
                preview_route(Path("fixture"), "fixture", identifier)

    def test_published_route_preview_pulls_only_newer_revisions(self):
        identifier = "a" * 32
        row = {"id": identifier, "map_id": "fixture", "title": "New name", "uploader": "Driver",
               "metres": 100, "pins": 2, "route_revision": 4}
        package = {"format": "beamng-drift-route", "version": 1, "map": {"id": "fixture"}, "title": "New name",
                   "route": {"points": [[0, 0, 0], [83, 17, 1]], "line": [[0, 0, 0, 8], [83, 17, 1, 8]]}}
        payload = {"route": row, "package": package}
        code = Path("fixture")
        with patch("relay_catalog.request", return_value=payload) as request:
            summary, route = preview_route(code, "fixture", identifier, since_revision=3)
            self.assertEqual(request.call_args.args[2], {"map": "fixture", "since_revision": 3})
            self.assertEqual((summary.route_revision, route.relay_published_revision), (4, 4))
            self.assertEqual((route.title, route.points[-1]), ("New name", (83, 17, 1)))
            self.assertIsNone(preview_route(code, "fixture", identifier, since_revision=5))
            request.return_value = {"unchanged": True, "route_revision": 4}
            self.assertIsNone(preview_route(code, "fixture", identifier, since_revision=4))
            with self.assertRaisesRegex(CatalogError, "invalid route revision"):
                preview_route(code, "fixture", identifier, since_revision=5)
            self.assertEqual(route.relay_revision, 0)

        bridge = Mock(spec=FolderCatalog)
        bridge.fetch.return_value = payload
        with patch("relay_catalog.request") as direct:
            _, route = follow_route(Path("missing-invite"), bridge, "fixture", identifier, 3)
            direct.assert_not_called()
        self.assertEqual(bridge.fetch.call_args.args[1], {"map": "fixture", "own": False, "route_id": identifier,
                                                          "since_revision": 3})
        self.assertEqual(route.relay_published_revision, 4)

    def test_editing_an_owned_preview_reuses_its_upload_identity_and_archives_the_old_route(self):
        identifier, identity = "a" * 32, "b" * 64
        row = {"id": identifier, "map_id": "fixture", "title": "Original", "uploader": "Driver",
               "metres": 50, "pins": 2, "yours": True, "route_revision": 2, "sync_id": identity, "sync_revision": 125}
        package = {"format": "beamng-drift-route", "version": 1, "title": "Original", "map": {"id": "fixture"},
                   "route": {"points": [[0, 0, 0], [50, 0, 0]], "line": [[0, 0, 0, 8], [50, 0, 0, 8]]}}
        with patch("relay_catalog.request", return_value={"route": row, "package": package}):
            _, owned = preview_route(Path("fixture"), "fixture", identifier)
            self.assertEqual((owned.relay_id, owned.relay_revision, owned.relay_origin), (identity, 125, identifier))
            row["yours"] = False
            _, shared = preview_route(Path("fixture"), "fixture", identifier)
            self.assertIsNone(shared.relay_id)
        with TemporaryDirectory() as directory:
            root = Path(directory)
            sync = RelaySync(root, root, root / "local")
            editor = DriftEditor.__new__(DriftEditor)
            editor.store, editor.level, editor.surface = sync.store, "fixture", None
            slot = editor.import_shared_route(editor.level, owned)
            editor.allowed, editor.selected = True, slot
            editor.draft = editor.saved[slot]
            editor.preview = plan_route(editor.draft, RoadGraph([]))
            editor.route_title, editor.details, editor.activate = Mock(), Mock(), Mock()
            editor.local_editor_name = Mock(return_value="Editing driver")
            editor.route_title.get.return_value = "Edited from the large preview"
            editor.save()
            new = editor.store.load(editor.level)[1][slot]
            self.assertEqual(new.relay_id, identity)
            self.assertGreater(new.relay_revision, 125)
            self.assertEqual([version.route.title for version in editor.store.versions(editor.level, new)], ["Original"])
            sync.queue_routes()
            packet = json.loads(next(sync.outbox.glob("route-*.json")).read_bytes())
            self.assertEqual((packet["sync_id"], packet["revision"], packet["title"]), (identity, new.relay_revision, new.title))
            self.assertNotEqual(shared.relay_edited(shared).relay_id, identity)

    def test_editor_button_reuses_the_open_large_preview(self):
        overlay = Overlay.__new__(Overlay)
        overlay.level, overlay.drift, overlay.catalog = "fixture", Mock(allowed=True), None
        overlay.map_preview = Mock(external_map=False, library=None)
        overlay.keys_tick_visibility = Mock()
        with patch("minimap_overlay.MapPreview") as window:
            overlay.open_route_editor("Route 2")
            window.assert_not_called()
        overlay.map_preview.edit_route.assert_called_once_with(overlay.drift, "Route 2", None)

    def test_editor_draft_roundtrips_without_requiring_a_process_restart(self):
        route = Route(((0, 0, 0), (70, 20, 0)), line=((0, 0, 0, 8), (70, 20, 0, 8)), vertices=(0, 1),
                      gaps=(1,), title="Open draft")
        restored = read_route(asdict(route))
        self.assertIsNotNone(restored)
        self.assertTrue(restored.same_version(route))

    def test_published_original_binds_only_to_an_owned_copy_at_least_as_current(self):
        local_id, remote_id = "1" * 64, "a" * 32
        row = {"id": remote_id, "map_id": "fixture", "title": "Website edit", "uploader": "Driver",
               "metres": 100, "pins": 2, "route_revision": 2, "sync_revision": 123, "yours": True}
        package = {"format": "beamng-drift-route", "version": 1, "map": {"id": "fixture"}, "title": "Website edit",
                   "route": {"points": [[0, 0, 0], [100, 10, 0]], "line": [[0, 0, 0, 8], [100, 10, 0, 8]]}}
        listing = {"map_id": "fixture", "routes": [row], "next_offset": None}
        payload = {"route": row, "package": package}
        with TemporaryDirectory() as directory:
            code = Path(directory) / "configured"
            code.touch()
            bridge = Mock(spec=FolderCatalog)
            with patch("relay_catalog.request", side_effect=(listing, listing, payload)) as request:
                self.assertIsNone(follow_route(code, bridge, "fixture", local_id, 124, local=True))
                summary, route = follow_route(code, bridge, "fixture", local_id, 122, local=True)
                self.assertEqual(request.call_args_list[0].args[2], {"map": "fixture", "sync_id": local_id})
                self.assertEqual(request.call_args_list[-1].args[2], {"map": "fixture"})
            self.assertEqual((route.relay_id, route.relay_origin), (local_id, remote_id))
            self.assertEqual((route.relay_revision, route.relay_published_revision), (123, summary.route_revision))
            bridge.fetch.assert_not_called()

            code.unlink()
            bridge.fetch.side_effect = (listing, payload)
            self.assertEqual(follow_route(code, bridge, "fixture", local_id, 122, local=True)[1].relay_id, local_id)
            self.assertEqual(bridge.fetch.call_args_list[0].args[1], {"map": "fixture", "sync_id": local_id, "own": True})
            self.assertEqual(bridge.fetch.call_args_list[1].args[1]["own"], True)

    def test_published_edits_replace_geometry_in_place_and_leave_unsaved_drafts(self):
        with TemporaryDirectory() as directory:
            editor = DriftEditor.__new__(DriftEditor)
            editor.level, editor.active, editor.selected = "fixture", "Route 1", "Route 1"
            editor.allowed, editor.move_mode, editor.revision = True, False, 0
            editor.store = RouteStore(Path(directory))
            editor.view, editor.off_button, editor.route_title = Mock(), Mock(), Mock()
            editor.graph_for_scene = Mock(return_value=RoadGraph([]))
            editor.route_title.get.return_value = "Unsaved name"
            points = ((0, 0, 0), (70, 0, 0))
            geometry = tuple((*point, 8) for point in points)
            original = Route(points, line=geometry, vertices=(0, 1), title="Local", relay_id="b" * 64,
                             relay_revision=73)
            copy = replace(original, relay_origin="a" * 32, relay_id=None, relay_revision=0,
                           relay_published_revision=1, title="Downloaded")
            editor.saved = {"Route 1": original, "Route 2": copy}
            editor.store.save(editor.level, "Route 1", editor.saved)
            editor.draft = replace(original, points=(*points, (110, 20, 0)), vertices=(), line=())
            editor.suspended_editor = {"selected": "Route 2", "draft": {"title": "Parked draft"}}
            draft, suspended = editor.draft, editor.suspended_editor
            moved = ((0, 0, 0), (86, 9, 1))
            updated = replace(copy, points=moved, line=tuple((*point, 8) for point in moved), title="Website edit",
                              relay_id=original.relay_id, relay_revision=99, relay_published_revision=2)
            self.assertTrue(editor.update_shared_route(editor.level, updated, local_revision=73, sync_revision=99))
            stored_active, routes = editor.store.load(editor.level)
            self.assertEqual((stored_active, list(routes)), ("Route 1", ["Route 1", "Route 2"]))
            self.assertEqual((routes["Route 1"].relay_id, routes["Route 1"].relay_revision), (original.relay_id, 99))
            self.assertEqual((routes["Route 2"].title, routes["Route 2"].relay_id), ("Website edit", None))
            self.assertEqual(editor.plan.line, updated.line)
            self.assertTrue(editor.markers)
            editor.view.refresh_route_preview.assert_called_once_with(routes["Route 1"], editor.plan)
            self.assertIs(editor.draft, draft)
            self.assertIs(editor.suspended_editor, suspended)
            editor.route_title.set.assert_not_called()
            self.assertFalse(editor.update_shared_route(editor.level, copy))
            self.assertFalse(editor.update_shared_route("other-map", updated, local_revision=73))
            self.assertEqual(editor.import_shared_route(editor.level, copy), "Route 1")
            self.assertEqual(editor.store.load(editor.level)[1]["Route 1"].points, moved)
            sync = RelaySync(Path(directory), Path(directory), Path(directory) / "sync")
            sync.store = editor.store
            sync.queue_routes()
            self.assertFalse(sync.outbox.exists())

    def test_published_follow_applies_only_to_the_current_map_and_keeps_the_preview_on_errors(self):
        identifier = "a" * 32
        browser = RelayRouteBrowser.__new__(RelayRouteBrowser)
        active = Route(relay_origin=identifier, relay_published_revision=1)
        drift = Mock(level="fixture", saved={"Route 1": active}, active="Route 1")
        browser.view = SimpleNamespace(level="fixture", drift=drift, relay=Mock())
        browser.job, browser.follow_job, browser.next_follow = None, None, 0.0
        browser.follow_due, browser.visible, browser.route = {}, True, active
        browser.preview_row = SimpleNamespace(map_id="fixture")
        browser.worker, browser.display_preview = Mock(), Mock()
        browser.view.relay.folder = Path("folder")
        browser.view.relay.code_path = Path("code")
        edited = replace(active, title="Edited", relay_published_revision=2)
        row = CatalogRoute(identifier, "Edited", "Driver", 100, 2, route_revision=2)

        for result in (CatalogError("Denied", code="browse"), CatalogError("Missing", code="missing"), None):
            with self.subTest(result=result):
                check = Future()
                browser.worker.submit.return_value = check
                browser.reset_follow()
                browser.refresh_followed_routes(1)
                _, _, _, level, target, revision = browser.worker.submit.call_args.args
                self.assertEqual((level, target, revision), ("fixture", identifier, 1))
                if isinstance(result, CatalogError):
                    check.set_exception(result)
                else:
                    check.set_result(result)
                browser.refresh_followed_routes(2)
                drift.update_shared_route.assert_not_called()
                browser.display_preview.assert_not_called()

        check = Future()
        browser.worker.submit.return_value = check
        browser.reset_follow()
        browser.refresh_followed_routes(1)
        check.set_result((row, edited))
        browser.view.level = "other-map"
        browser.refresh_followed_routes(2)
        drift.update_shared_route.assert_not_called()

        check = Future()
        browser.worker.submit.return_value = check
        browser.view.level = "fixture"
        browser.reset_follow()
        browser.refresh_followed_routes(1)
        check.set_result((row, edited))
        browser.refresh_followed_routes(2)
        drift.update_shared_route.assert_called_once_with("fixture", edited, local_revision=None, sync_revision=None)
        browser.display_preview.assert_called_once_with(row, edited, refresh=True)

    def test_route_rollback_restores_exact_saved_geometry_and_archives_replaced_version(self):
        with TemporaryDirectory() as directory:
            store = RouteStore(Path(directory))
            editor = DriftEditor.__new__(DriftEditor)
            editor.store, editor.level, editor.active, editor.selected = store, "fixture", "Route 1", "Route 1"
            editor.allowed, editor.revision = True, 0
            editor.view, editor.off_button, editor.details, editor.route_title = (Mock() for _ in range(4))
            editor.graph_for_scene = Mock(return_value=RoadGraph([]))
            editor.local_editor_name = Mock(return_value="Restoring driver")
            editor.route_title.get.return_value = "Draft in progress"
            original = Route(((1.25, 2, 0), (60, 4, 0)), line=((1.25, 2, 0, 8), (60, 4, 0, 8)), vertices=(0, 1),
                             title="Original", updated_at="2026-12-10T10:05:00Z", changed_by="Original driver").relay_edited(None)
            store.save(editor.level, "", {"Route 1": original})
            newer = replace(original, points=((1.25, 2, 0), (91, 10, 0)), line=((1.25, 2, 0, 8), (91, 10, 0, 8)),
                            title="Newer", updated_at="2026-12-11T10:05:00Z", changed_by="Newer driver").relay_edited(original)
            store.save(editor.level, "", {"Route 1": newer})
            editor.saved = store.load(editor.level)[1]
            editor.draft = replace(newer, points=(*newer.points, (92, 50, 0)))
            current, draft = editor.saved[editor.selected], editor.draft
            (version,) = store.versions(editor.level, current)
            self.assertEqual((version.route.title, version.route.changed_by), ("Original", "Original driver"))
            editor.restore_version(current, version.route)
            restored = store.load(editor.level)[1][editor.selected]
            self.assertEqual(restored.geometry(), original.geometry())
            self.assertEqual((restored.title, restored.changed_by, restored.relay_id),
                             (original.title, "Restoring driver", original.relay_id))
            self.assertGreater(restored.relay_revision, newer.relay_revision)
            self.assertEqual(editor.plan.line, original.line)
            self.assertIs(editor.draft, draft)
            self.assertEqual([(v.route.title, v.route.changed_by) for v in store.versions(editor.level, restored)],
                             [("Newer", "Newer driver"), ("Original", "Original driver")])
            editor.restore_version(current, version.route)
            editor.details.configure.assert_called_with(text="This route changed. Open its previous versions again.")

    def test_route_history_follows_the_route_when_slots_renumber_and_survives_a_failed_save(self):
        with TemporaryDirectory() as directory:
            store = RouteStore(Path(directory))
            first = Route(((0, 0, 0), (50, 1, 0)), line=((0, 0, 0, 8), (50, 1, 0, 8)), title="First").relay_edited(None)
            other = replace(first, title="Other").relay_edited(None)
            store.save("fixture", "", {"Route 1": first, "Route 2": other})
            amended = replace(other, title="Amended").relay_edited(other)
            store.save("fixture", "", {"Route 1": first, "Route 2": amended})
            store.save("fixture", "", {"Route 1": amended})
            store.save("fixture", "", {"Route 1": amended})
            with patch("drift.os.replace", side_effect=OSError("fixture failure")), self.assertRaises(OSError):
                store.save("fixture", "", {"Route 1": replace(amended, title="Failed")})
            current = store.load("fixture")[1]["Route 1"]
            self.assertEqual(current.title, "Amended")
            self.assertEqual([v.route.title for v in store.versions("fixture", current)], ["Other"])

    def test_published_history_and_restore_use_owner_scoped_endpoints_and_revisions(self):
        code = Path("fixture-code")
        identifier = "a" * 32
        row = {"id": identifier, "map_id": "fixture", "title": "Old name", "uploader": "Driver", "metres": 50,
               "pins": 2, "route_revision": 4, "yours": 1, "changed_by": "Restoring driver",
               "changed_at": "2026-12-11T08:10:01.010Z"}
        versions = {"route_id": identifier, "map_id": "fixture", "route_revision": 3, "next_before_revision": 1,
                    "current_changed_at": "2026-12-11T08:00:00Z", "current_changed_by": "Relay editor",
                    "versions": [{"route_revision": 2, "title": "Second", "changed_by": "Other driver"},
                                 {"route_revision": 1, "title": "Old name", "changed_by": "Driver"}]}
        old_package = {"format": "beamng-drift-route", "version": 1, "title": "Old name", "map": {"id": "fixture"},
                       "route": {"points": [[0, 0, 0], [50, 0, 0]], "line": [[0, 0, 0, 8], [50, 0, 0, 8]]}}
        payload = {"route": row, "package": old_package}
        with patch("relay_catalog.request", side_effect=(versions, payload)) as request:
            info = published_history(code, "fixture", identifier)
            summary, restored = restore_published_route(code, "fixture", identifier, info.revision, 1, "Restoring driver")
        self.assertEqual([v.revision for v in info.versions], [2, 1])
        self.assertEqual(info.current_changed_by, "Relay editor")
        self.assertTrue(request.call_args_list[0].args[1].endswith("/versions"))
        self.assertTrue(request.call_args.args[1].endswith("/restore"))
        self.assertEqual(request.call_args.kwargs, {"body": {"expected_revision": 3, "target_revision": 1},
                                                    "contributor": "Restoring driver"})
        self.assertEqual((summary.route_revision, restored.title, restored.changed_by, restored.points[-1]),
                         (4, "Old name", "Restoring driver", (50, 0, 0)))
        with patch("relay_catalog.request", return_value={**versions, "map_id": "other"}), self.assertRaises(CatalogError):
            published_history(code, "fixture", identifier)
        with patch("relay_catalog.request", return_value=payload), self.assertRaises(CatalogError):
            restore_published_route(code, "fixture", identifier, 4, 1)

    def test_large_preview_draws_the_route_over_the_current_maps_roads(self):
        points = ((10, 20, 0), (160, 30, 0))
        line = tuple((*point, 8) for point in points)
        route = Route(points=points, line=line, vertices=(0, 1))
        plan = plan_route(route, RoadGraph([]))
        scene = MapLayers(LevelData("Fixture", [([(0, 30, 0, 16), (210, 60, 0, 16)], 1)], [], []))
        center, radius = fitted_view(plan.line)
        fitted = draw_preview(draw_map, (1024, 640), scene, plan, True, center, radius)
        pixels = {color for _, color in fitted.convert("RGB").getcolors(1024 * 640)}
        self.assertIn(ImageColor.getrgb(SAVED_COLOR), pixels)
        self.assertIn(ImageColor.getrgb("#a6b8bb"), pixels)

        margin = 96
        padded = draw_preview(draw_map, (1024, 640), scene, plan, True, center, radius, padding=margin)
        route_color = ImageColor.getcolor(SAVED_COLOR, "RGBA")
        original = [(x, y) for x in range(460, 564) for y in range(300, 340)
                    if fitted.getpixel((x, y)) == route_color]
        self.assertTrue(original)
        self.assertEqual(padded.size, (1024 + 2 * margin, 640 + 2 * margin))
        self.assertTrue(all(padded.getpixel((x + margin, y + margin)) == route_color for x, y in original))

    def test_preview_road_cache_reuses_nearby_views_and_invalidates_on_map_change(self):
        level = LevelData("First", [([(0, 0, 0, 8), (100, 0, 0, 8)], 1)], [], [])
        first, second = MapLayers(level), MapLayers(level)
        cache = PreviewRoadCache()
        starting = cache.roads(first, (0, 0), 2, 55)
        self.assertIs(cache.roads(first, (12, 0), 2.2, 50), starting)
        far = cache.roads(first, (1000, 0), 2, 55)
        self.assertIsNot(far, starting)
        self.assertIs(cache.roads(first, (0, 0), 2, 55), starting)
        self.assertIsNot(cache.roads(first, (0, 0), 4, 55), starting)
        self.assertIsNot(cache.roads(second, (0, 0), 2, 55), starting)

    def test_closing_the_large_preview_returns_to_the_same_relay_route(self):
        overlay = Overlay.__new__(Overlay)
        overlay.map_preview, overlay.level = None, "fixture"
        overlay.closed = False
        selected = SimpleNamespace(title="Selected route")
        plan = object()
        overlay.catalog = SimpleNamespace(visible=True, route=selected, plan=plan, preview_row=None, job=None)
        overlay.keys = Mock()
        overlay.keys.visible = True
        with patch("minimap_overlay.MapPreview") as window:
            window.return_value.editor = None
            overlay.open_preview()
            window.assert_called_once_with(overlay, plan, selected.title, True)
            overlay.keys.poll.assert_called_once_with(suppressed=True)
            overlay.close_preview()
            window.return_value.close.assert_called_once_with()
        self.assertIsNone(overlay.map_preview)
        overlay.keys.poll.assert_called_with(suppressed=False)
        self.assertIs(overlay.catalog.route, selected)

    def test_large_off_map_preview_loads_matching_assets_without_changing_the_loaded_map(self):
        overlay = Overlay.__new__(Overlay)
        overlay.level, overlay.map_preview = "driving", None
        row = CatalogRoute("a" * 32, "Saved turn", "Driver", 100, 2, map_id="other", map_name="Other Map")
        plan = object()
        overlay.catalog = SimpleNamespace(visible=True, route=Route(title=row.title, relay_origin=row.id),
                                          plan=plan, preview_row=row, fetch_backdrop=Mock(), edit_route=Mock(), job=None)
        overlay.keys_tick_visibility, overlay.keys = Mock(), Mock()
        overlay.relay_online = True
        overlay.args = SimpleNamespace(game=Path("game"), profile=Path("profile"), shared_maps=None)
        overlay.data_folder, overlay.relay = Path("local"), SimpleNamespace(inbox=Path("inbox"))
        target = MapLayers(LevelData("Other Map", [([(0, 0, 0, 8), (100, 40, 0, 8)], 1)], [], []))
        with patch("minimap_overlay.MapPreview") as window, patch("minimap_overlay.map_layers", return_value=target) as load:
            overlay.open_preview()
            self.assertEqual(window.call_args.args, (overlay, plan, row.title, True))
            self.assertEqual(window.call_args.kwargs["map_name"], row.map_name)
            self.assertEqual(window.call_args.kwargs["map_id"], row.map_id)
            window.return_value.offer_edit.assert_called_once_with(overlay.catalog.edit_route, "Edit local copy")
            self.assertIs(window.call_args.kwargs["load_scene"](Event()), target)
            load.assert_called_once_with(overlay.args.game, overlay.args.profile, "other", Path("local/maps"), None, Path("inbox"))
        self.assertEqual(overlay.level, "driving")
        overlay.catalog.fetch_backdrop.assert_not_called()

    def test_relay_backdrop_draws_only_valid_geometry_for_the_same_route_revision(self):
        identifier = "a" * 32
        body = {"map_id": "other", "route_revision": 3, "match": "exact",
                "roads": [[[0, 30], [200, 60]]], "terrain": [[0, 0, 200, 120, 0.5]]}
        with patch("relay_catalog.request", return_value=body) as request:
            backdrop = route_backdrop(Path("fixture"), "other", identifier, 3)
            self.assertEqual(request.call_args.args[2], {"map": "other"})
            with self.assertRaisesRegex(CatalogError, "different route revision"):
                route_backdrop(Path("fixture"), "other", identifier, 4)
            request.return_value = {**body, "roads": [[[float("nan"), 0], [20, 0]]]}
            with self.assertRaisesRegex(CatalogError, "invalid map backdrop"):
                route_backdrop(Path("fixture"), "other", identifier, 3)
        overlay = Overlay.__new__(Overlay)
        overlay.args = SimpleNamespace(game=Path("game"), profile=Path("profile"), shared_maps=None)
        overlay.data_folder, overlay.relay = Path("local"), SimpleNamespace(inbox=Path("inbox"))
        overlay.relay_online = True
        overlay.catalog = SimpleNamespace(fetch_backdrop=Mock(return_value=backdrop))
        row = CatalogRoute(identifier, "Other loop", "Driver", 100, 2, route_revision=3, map_id="other", map_name="Other Map")
        with patch("minimap_overlay.map_layers", return_value=MapLayers(LevelData("Other", [], [], []))):
            scene = overlay.preview_map(row, Event())
        self.assertTrue(scene.segments)
        self.assertTrue(scene.terrain)
        self.assertEqual(scene.level.name, "Other Map")
        self.assertTrue(scene.preview_only)

    def test_off_map_waypoints_use_full_cached_elevation_when_local_assets_are_missing(self):
        identifier, fingerprint = "a" * 32, "b" * 64
        row = CatalogRoute(identifier, "Pass", "Driver", 100, 2, route_revision=3, map_id="other", map_name="Other Map")
        body = {"map_id": row.map_id, "route_revision": 3, "match": "exact", "fingerprint": fingerprint, "cache_version": 1,
                "roads": [[[0, 0], [150, 0]]], "terrain": []}
        with TemporaryDirectory() as directory:
            folder = Path(directory)
            cache = folder / f"map-{fingerprint}.relay-map.json"
            data = {"name": "Other Map", "roads": [([[0, 0, 38, 8], [150, 0, 39, 10]], 1)], "points": [], "terrain": []}
            write_bytes(cache, encode_portable(row.map_id, fingerprint, data))
            with patch("relay_catalog.request", return_value=body):
                backdrop = route_backdrop(folder / "unused", row.map_id, identifier, 3)
            overlay = Overlay.__new__(Overlay)
            overlay.relay_online = True
            overlay.args = SimpleNamespace(game=folder, profile=folder, shared_maps=None)
            overlay.data_folder, overlay.relay = folder, SimpleNamespace(inbox=folder)
            overlay.catalog = SimpleNamespace(fetch_backdrop=Mock(return_value=backdrop))
            with patch("minimap_overlay.map_layers", return_value=MapLayers(LevelData("Other", [], [], []))):
                scene = overlay.preview_map(row, Event())
            self.assertFalse(scene.preview_only)
            self.assertEqual(scene.level.roads[0][0][-1], [150, 0, 39, 10])

    def test_off_map_save_preserves_the_driving_route_and_other_saves(self):
        with TemporaryDirectory() as directory:
            store = RouteStore(Path(directory))
            other = Route(((0, 0, 20), (55, 0, 20)), line=((0, 0, 20, 8), (55, 0, 20, 8)), title="Before").relay_edited(None)
            driving = replace(other, title="Driving").relay_edited(None)
            store.save("unloaded", "Route 1", {"Route 1": other})
            store.save("current", "Route 1", {"Route 1": driving})
            editor = DriftEditor.__new__(DriftEditor)
            editor.off_map, editor.level, editor.store, editor.allowed = True, "unloaded", store, True
            editor.saved = store.load(editor.level)[1]
            editor.selected, editor.active, editor.surface = "Route 1", "", None
            editor.draft = editor.saved[editor.selected]
            editor.preview = plan_route(editor.draft, RoadGraph([]))
            editor.route_title, editor.details = Mock(), Mock()
            editor.local_editor_name = Mock(return_value="Driver")
            editor.route_title.get.return_value = "After"
            store.save(editor.level, "Route 1", {**editor.saved, "Route 2": driving})
            editor.save()
            stored_active, updated = store.load(editor.level)
            self.assertEqual((stored_active, updated["Route 1"].title), ("Route 1", "After"))
            self.assertEqual(updated["Route 1"].relay_id, other.relay_id)
            self.assertIn("Route 2", updated)
            self.assertEqual(store.load("current")[1]["Route 1"].title, "Driving")
            self.assertFalse(editor.active)
            self.assertEqual(store.versions(editor.level, updated["Route 1"])[0].route.title, "Before")
            self.assertEqual(set(store.map_ids()), {"current", "unloaded"})

            # A Relay update while the other map is open must not be silently overwritten.
            newer = replace(updated["Route 1"], title="Relay revision").relay_edited(updated["Route 1"])
            store.save(editor.level, stored_active, {**updated, "Route 1": newer})
            editor.save()
            self.assertEqual(store.load(editor.level)[1]["Route 1"].title, "Relay revision")

    def test_minimap_speed_is_in_mph_and_distance_scale_stays_in_metres(self):
        labels = []
        original = ImageDraw.ImageDraw.text

        def record(draw, location, value, *args, **kwargs):
            labels.append(value)
            return original(draw, location, value, *args, **kwargs)

        with patch.object(ImageDraw.ImageDraw, "text", new=record):
            draw_map((350, 300), Pose(0, 0, 0, 26.82, 0), 0, 280, None, None, ())
        self.assertIn("60 mph", labels)
        self.assertTrue(any(label.endswith(" m") for label in labels))

    def test_catalog_overview_can_cover_a_large_area_without_scanning_empty_cells(self):
        scene = MapLayers(LevelData("Fixture", [([(0, 0, 0, 8), (90, 25, 0, 8)], 1)], [], []))
        baseline = scene.cells

        class SparseCells(dict):
            def get(self, key, default=None):
                raise AssertionError("A wide preview should visit only cells that contain roads")

        scene.cells = SparseCells(baseline)
        view = scene.roads(0, 0, 0.00004, 2_000_000)
        self.assertTrue(view.contains(0, 0, 2_000_000))

    def test_catalog_backdrop_uses_roads_at_the_route_viewport(self):
        scene = MapLayers(LevelData("Fixture", [([(0, 0, 0, 8), (90, 0, 0, 8)], 1)], [], []))
        points = ((0, 20, 0), (90, 20, 0))
        route = Route(points, line=tuple((*point, 8) for point in points), vertices=(0, 1))
        center, zoom = preview_viewport(route)
        scale = 150 / (zoom * 2)
        roads = scene.roads(*center, scale, 100)
        self.assertTrue(roads.layer.covers_view(*center, 100, 100))
        self.assertFalse(roads.layer.covers_view(2000, 2000, 20, 20))
        image = draw_map((200, 150), None, 0, zoom, scene, roads, (), center=center,
                         route=plan_route(route, RoadGraph([])), saved_route=True, map_preview=True)
        colors = {color for _, color in image.convert("RGB").getcolors(200 * 150)}
        self.assertIn(ImageColor.getrgb("#a6b8bb"), colors)
        self.assertIn(ImageColor.getrgb(SAVED_COLOR), colors)

    def test_using_a_relay_route_keeps_its_geometry_and_suspends_an_unsaved_draft(self):
        with TemporaryDirectory() as directory:
            editor = DriftEditor.__new__(DriftEditor)
            editor.level, editor.selected, editor.saved = "fixture", "", {}
            editor.store = RouteStore(Path(directory))
            editor.draft = Route(((1, 2, 3),))
            editor.route_title, editor.capture, editor.activate = Mock(), Mock(), Mock()
            editor.route_title.get.return_value = "Draft"
            editor.capture.return_value = {"level": "fixture", "draft": {"points": [[1, 2, 3]]}}
            points = ((10, 20, 3), (45, 23, 5))
            route = Route(points, line=((*points[0], 8), (22, 28, 3, 8), (*points[1], 8)),
                          vertices=(0, 2), title="Relay route", relay_origin="c" * 32)
            plan = plan_route(route, RoadGraph([]))
            editor.use_shared_route("fixture", route, plan)
            editor.activate.assert_called_once_with("Route 1", plan)
            self.assertEqual(editor.suspended_editor, editor.capture.return_value)
            self.assertEqual(editor.saved["Route 1"].geometry(), route.geometry())
            self.assertEqual(editor.import_shared_route("fixture", route), "Route 1")
            self.assertEqual(list(editor.store.load("fixture")[1]), ["Route 1"])

    def test_invite_queue_retries_after_restart_without_using_the_browser_outbox(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            def create_sync():
                return RelaySync(root, root, root / "overlay", root / "browser")
            sender = create_sync()
            points = ((0, 0, 3), (50, 0, 3))
            line = tuple((*point, 8) for point in points)
            route = Route(points, line=line, title="Invitation fixture").relay_edited(None)
            sender.store.save("fixture", "", {"Route 1": route})
            code = f"rmi1_{'b'*32}_{'a'*64}"
            with patch("relay_sync.read_upload_code", return_value=code), patch(
                    "relay_sync.upload", side_effect=[UploadResult("wait", "offline"), UploadResult("accepted")]) as send:
                result = sender.step("fixture")
                self.assertTrue(result.needs_name)
                self.assertEqual(result.pending, 1)
                send.assert_not_called()
                save_contributor_name(sender.contributor_path, "Local name")
                result = sender.step("fixture", "BeamMP name")
                self.assertTrue(result.invited)
                self.assertEqual(send.call_args.args[3], "BeamMP name")
                self.assertEqual((result.pending, result.upload_message), (1, "offline"))
                self.assertEqual(list((sender.folder / "outbox").glob("*.json")), [])
                sender = create_sync()
                self.assertEqual(sender.step("fixture").pending, 0)
                self.assertEqual(sender.step("fixture").pending, 0)
                self.assertEqual(send.call_count, 2)
                kind, encoded, sent_code, contributor = send.call_args.args
                self.assertEqual(kind, "route")
                self.assertEqual(sent_code, code)
                self.assertEqual(contributor, "Local name")
                self.assertNotIn(code.encode(), encoded)
                self.assertEqual(json.loads(encoded)["title"], route.title)

    def test_queued_route_versions_keep_the_editors_name_until_accepted(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            route = Route(((0, 0, 0), (50, 0, 0)), line=((0, 0, 0, 8), (50, 0, 0, 8)), title="Shared road",
                          changed_by="Driver at save time").relay_edited(None)
            sync = RelaySync(root, root, root / "overlay")
            sync.store.save("fixture", "", {"Route 1": route})
            code = f"rmi1_{'b'*32}_{'a'*64}"
            with patch("relay_sync.read_upload_code", return_value=code), patch("relay_sync.upload", side_effect=(
                    UploadResult("wait", "offline"), UploadResult("accepted"))) as upload_request:
                self.assertEqual(sync.step("fixture").pending, 1)
                sync = RelaySync(root, root, root / "overlay")
                self.assertEqual(sync.step("fixture", "Different driver now").pending, 0)
                self.assertEqual([entry.args[3] for entry in upload_request.call_args_list], [route.changed_by] * 2)
                self.assertFalse(any((sync.outbox.parent / "contributors").glob("*.json")))

    def test_relay_queue_survives_restart_and_preserves_named_route_versions(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            sync = RelaySync(root, root, root / "overlay")
            level = "custom_coast"
            points = ((1.125, 4.5, 3), (50.25, 4, 3))
            line = ((*points[0], 8), (18, 9, 3, 8), (*points[1], 8))
            east = Route(points, line=line, vertices=(0, 2), title="East loop").relay_edited(None)
            west = replace(east, title="West loop").relay_edited(east)
            tandem = Route(points, line=line, title="Tandem").relay_edited(None)
            sync.store.save(level, "", {"Route 1": east})
            self.assertEqual(sync.step(level).pending, 1)
            sync.store.save(level, "", {"Route 1": west, "Route 2": tandem})
            sync = RelaySync(root, root, root / "overlay")
            self.assertEqual(sync.step(level).pending, 3)
            packages = {json.loads(file.read_bytes())["title"]: file for file in sync.outbox.glob("*.json")}
            queued = {name: json.loads(file.read_bytes()) for name, file in packages.items()}
            self.assertEqual(queued["East loop"]["sync_id"], queued["West loop"]["sync_id"])
            self.assertLess(queued["East loop"]["revision"], queued["West loop"]["revision"])
            self.assertNotEqual(queued["West loop"]["sync_id"], queued["Tandem"]["sync_id"])
            (sync.receipts / packages["West loop"].name).write_text('{"status":"accepted"}')
            self.assertEqual(sync.step(level).pending, 2)
            self.assertFalse(packages["West loop"].exists())
            sync = RelaySync(root, root, root / "overlay")
            self.assertEqual(sync.step(level).pending, 2)
            self.assertEqual(sync.store.load(level)[1]["Route 1"].title, "West loop")
            self.assertEqual(sync.store.load(level)[1]["Route 1"].line, line)

    def test_relay_queues_prepared_maps_and_uses_exact_downloaded_map(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            mods = root / "content" / "levels"
            mods.mkdir(parents=True)
            level = "west_coast_usa"
            name = f"levels/{level}/main/Roads/items.level.json"
            road = {"class": "DecalRoad", "drivability": 1, "nodes": [[0, 0, 4, 8], [90, 5, 4, 8]]}
            path = mods / f"{level}.zip"
            with ZipFile(path, "w") as archive:
                archive.writestr(name, json.dumps(road))
            sender = RelaySync(root, root, root / "sender")
            data = load_level(root, root, level, sender.maps)
            self.assertEqual(sender.step("").pending, 1)  # Backfill a map other than the loaded level.
            cache = next(sender.outbox.glob("map-*.json"))
            fingerprint = json.loads(cache.read_bytes())["map"]["fingerprint"]
            receiver = RelaySync(root, root, root / "receiver")
            receiver.step(level)
            manifest = json.loads((receiver.folder / "current-map.json").read_bytes())
            self.assertEqual(manifest["map"], {"id": level, "fingerprint": fingerprint})
            downloaded = receiver.inbox / f"map-{fingerprint}.relay-map.json"
            downloaded.write_bytes(cache.read_bytes())
            self.assertEqual(receiver.step(level).downloaded_map, level)
            with patch("beamng_data.road_samples", side_effect=AssertionError("Reparsed downloaded roads")):
                reused = load_level(root, root, level, receiver.maps, relay_inbox=receiver.inbox)
                self.assertEqual(json.dumps(reused.roads), json.dumps(data.roads))
            road["nodes"][1][0] = 1000
            with ZipFile(path, "w") as archive:
                archive.writestr(name, json.dumps(road))
            self.assertEqual(load_level(root, root, level, receiver.maps, relay_inbox=receiver.inbox).roads[0][0][-1][0],
                             1000)

    def test_only_the_live_beammp_join_archives_a_mod_with_the_server_display_name(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            mods = root / "mods" / "multiplayer"
            mods.mkdir(parents=True)
            level = "test_coast"
            road = {"class": "DecalRoad", "drivability": 1, "nodes": [[0, 0, 4, 8], [90, 5, 4, 8]]}
            with ZipFile(mods / "unrelated_filename.zip", "w") as archive:
                archive.writestr(f"levels/{level}/info.json", '{"title":"Coastal Test Track"}')
                archive.writestr(f"levels/{level}/main/Roads/items.level.json", json.dumps(road))
            sync = RelaySync(root, root, root / "data", account_only=True)
            account = RelayAccount(f"rml1_{'b'*32}_{'a'*64}", "driver@example.test", "c"*32, "Drift Pilot")
            key = SyncKey(f"rms1_{'d'*32}_{'e'*64}", account.account_id, account.device_id)
            with patch("relay_sync.read_linked_account", return_value=account), patch(
                    "relay_sync.read_sync_key", return_value=key), patch(
                    "relay_sync.download_map_cache", return_value=None), patch(
                    "relay_sync.resolve_server", return_value="Evening Drift") as resolve, patch(
                    "relay_sync.upload", return_value=UploadResult("accepted")) as send:
                sync.step(level, "Fixture author")
                send.assert_not_called()
                resolve.assert_not_called()
                self.assertEqual(json.loads((sync.folder / "current-map.json").read_bytes())["map"]["id"], "")
                sync.step(level, "Fixture author", address="192.0.2.1:30814")
                sync.step(level, "Fixture author", address="192.0.2.1:30814")
            send.assert_called_once()
            resolve.assert_called_once_with(root, "192.0.2.1:30814")
            kind, encoded, _, _ = send.call_args.args
            packet = json.loads(encoded)
            self.assertEqual(kind, "map")
            self.assertEqual(packet["map"]["name"], "Coastal Test Track")
            self.assertEqual(packet["data"]["roads"], [[road["nodes"], 1.0]])
            self.assertEqual(packet["origin"], {"kind": "beammp", "server": "Evening Drift"})
            self.assertNotIn(b"192.0.2.1", encoded)

    def test_archive_sweep_uploads_stock_and_leaves_mods_including_stock_folder_mods_local(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            stock, mods = root / "content" / "levels", root / "mods"
            stock.mkdir(parents=True)
            mods.mkdir()
            for folder, level, usable in ((stock, "west_coast_usa", True), (mods, "mod_track", True),
                                           (stock, "manual_mod", True), (stock, "smallgrid", False)):
                with ZipFile(folder / f"{level}.zip", "w") as archive:
                    archive.writestr(f"levels/{level}/info.json", '{"title":"Track"}')
                    if usable:
                        archive.writestr(f"levels/{level}/main/Roads/items.level.json", json.dumps({
                            "class": "DecalRoad", "drivability": 1, "nodes": [[0, 0, 4, 8], [90, 5, 4, 8]],
                        }))
            sync = RelaySync(root, root, root / "data")
            code = f"rmi1_{'b'*32}_{'a'*64}"
            with patch("relay_sync.read_upload_code", return_value=code), patch(
                    "relay_sync.upload", return_value=UploadResult("accepted")) as send:
                pending = sync.archive_installed_maps(report=Mock())
                report = sync.archive_installed_maps(beammp_name="Fixture author", report=Mock())
            self.assertEqual(pending["queued"], 1)
            self.assertEqual(report["accepted"], 1)
            self.assertEqual(report["local only"], 2)
            self.assertEqual(report["without roads or unavailable"], 1)
            self.assertEqual({json.loads(c.args[1])["map"]["id"] for c in send.call_args_list},
                             {"west_coast_usa"})

    def test_beammp_server_provenance_requires_matching_loaded_map_and_resets_on_leave(self):
        with TemporaryDirectory() as directory:
            log_path = Path(directory) / "beamng.log"
            log_path.write_text(
                "1.0|M|GELua.MPCoreNetwork.connectToServer| Connecting to server 192.0.2.1:30814\n"
                "2.0|W|GELua.MPCoreNetwork.HandleNetwork| Received Map! /levels/track/info.json\n"
                "3.0|I|GELua.levelLoading| Level loaded: /levels/track/info.json\n", encoding="utf-8")
            log = LevelLog(log_path)
            self.assertEqual(log.read(), "track")
            self.assertEqual(log.joined_server("track"), "192.0.2.1:30814")
            self.assertEqual(log.joined_server("another"), "")
            with log_path.open("a", encoding="utf-8") as stream:
                stream.write("4.0|I|GELua.MPCoreNetwork.leaveServer| Reset Session Called!\n")
            log.read()
            self.assertEqual(log.joined_server("track"), "")

    def test_beammp_server_label_is_matched_locally_and_strips_formatting_and_addresses(self):
        records = [{"ip": "192.0.2.1", "port": "30814", "sname": "^1Evening / Drift"},
                   {"ip": "192.0.2.1", "port": "30815", "sname": "Another Session"}]
        self.assertEqual(match_server(records, endpoint_key("192.0.2.1:30814")), "Evening · Drift")
        self.assertEqual(server_label("Join 192.0.2.1:30814"), "")
        self.assertEqual(server_label("Connect https://example.test/"), "")

    def test_old_beammp_log_is_not_archive_proof_without_live_motion(self):
        overlay = Overlay.__new__(Overlay)
        overlay.log = SimpleNamespace(joined_server=lambda level: "192.0.2.1:30814")
        overlay.pose, overlay.last_pose = None, 10
        self.assertEqual(overlay.observed_beammp_server("track", 10), "")
        overlay.pose = Pose(0, 0, 0, 0, 0)
        self.assertEqual(overlay.observed_beammp_server("track", 11), "192.0.2.1:30814")
        self.assertEqual(overlay.observed_beammp_server("track", 13), "")

    def test_map_fingerprint_streams_large_input_and_matches_original_digest(self):
        with TemporaryDirectory() as directory:
            file = Path(directory) / "fixture.zip"
            asset = "terrain.ter"
            data = b"z" * (2 * 1024 * 1024 + 10)
            with ZipFile(file, "w") as archive:
                archive.writestr(f"levels/track/{asset}", data)
            manifest = json.dumps([(asset, sha256(data).hexdigest())], separators=(",", ":")).encode()
            archive = Archive(file, directory=False)
            try:
                with patch.object(archive, "read", side_effect=AssertionError("Asset loaded all at once")):
                    self.assertEqual(map_fingerprint(archive, "track"), sha256(manifest).hexdigest())
            finally:
                archive.close()

    def test_relay_route_import_preserves_the_path_and_does_not_republish(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            sync = RelaySync(root, root, root / "overlay")
            sync.step("fixture")
            points = ((2.125, 3.75, 5), (101.625, 25.375, 7))
            line = ((*points[0], 9), (29, 17, 6, 8), (*points[1], 9))
            path = sync.inbox / ("route-" + "a" * 32 + ".relay-route.json")
            export_route(path, "fixture", "Fixture", "Shared descent", Route(points, line=line, vertices=(0, 2)))
            _, _, level, route = sync.step("fixture").imports[0]
            editor = DriftEditor.__new__(DriftEditor)
            editor.store, editor.level = sync.store, level
            editor.import_shared_route(level, route)
            editor.import_shared_route(level, route)
            self.assertEqual(list(editor.saved), ["Route 1"])
            self.assertEqual(editor.saved["Route 1"].geometry(), route.geometry())
            self.assertEqual(editor.saved["Route 1"].line, line)
            self.assertEqual(editor.saved["Route 1"].title, "Shared descent")
            self.assertEqual(sync.step(level).pending, 0)

    def test_shared_map_uses_identical_installed_assets_and_rejects_other_revisions(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            shared, native = root / "shared", root / "native"
            one, two = root / "player1", root / "player2"

            def install(game, length):
                levels = game / "content" / "levels"
                levels.mkdir(parents=True, exist_ok=True)
                with ZipFile(levels / "fixture.zip", "w") as package:
                    package.writestr("levels/fixture/main/Roads/items.level.json", json.dumps({
                        "class": "DecalRoad", "drivability": 1, "nodes": [[0, 0, 3, 8], [length, 0, 3, 8]],
                    }))

            install(one, 50)
            install(two, 50)
            original = load_level(one, root, "fixture", shared_folder=shared)
            self.assertEqual(len(list(shared.glob("*.relay-map.json"))), 1)
            with patch("beamng_data.road_samples", side_effect=AssertionError("Reparsed a shared map")):
                reused = load_level(two, root, "fixture", native, shared)
            self.assertEqual(reused.roads[0][0], original.roads[0][0])
            exported = root / "fixture.relay-map.json"
            fingerprint = export_map_cache(one, root, "fixture", exported, native)
            self.assertEqual(json.loads(exported.read_bytes())["map"]["fingerprint"], fingerprint)
            install(two, 90)
            with self.assertRaisesRegex(ValueError, "different map or map version"):
                import_map_cache(two, root, "fixture", exported, native)
            different = load_level(two, root, "fixture", native, shared)
            self.assertEqual(different.roads[0][0][-1][0], 90)
            self.assertEqual(len(list(shared.glob("*.relay-map.json"))), 2)

    def test_exact_pins_and_completed_legs_survive_an_append_and_reload(self):
        road = RoadGraph([([(-30, 0, 4, 8), (100, 0, 4, 8)], 1)])
        revised_roads = RoadGraph([([(-30, 4, 4, 8), (100, 4, 4, 8)], 1)])
        pins = ((-20.125, 2.25, 4), (55.625, 2.875, 4))
        original = plan_route(Route(pins), road)
        self.assertEqual(tuple(p[:3] for p in original.waypoints), pins)
        self.assertEqual(tuple(original.line[i][:3] for i in original.vertices), pins)
        appended_pins = (*pins, (85.375, 4.5, 4))
        extended = plan_route(Route(appended_pins), revised_roads, prefix=original)
        self.assertFalse(extended.issue)
        self.assertEqual(extended.line[:len(original.line)], original.line)
        self.assertEqual(tuple(extended.line[i][:3] for i in extended.vertices), appended_pins)
        with TemporaryDirectory() as directory:
            store = RouteStore(Path(directory))
            saved = Route(appended_pins, line=extended.line, vertices=extended.vertices)
            store.save("fixture", "", {"Route 1": saved})
            reopened = store.load("fixture")[1]["Route 1"]
        self.assertEqual(reopened, saved)
        self.assertEqual(plan_route(reopened, RoadGraph([])).line, extended.line)

    def test_deleting_a_saved_route_compacts_names_and_keeps_the_other_paths(self):
        route = Route(((0, 0, 4), (100, 0, 4)))
        second = Route(((0, 4, 4), (100, 4, 4)))
        third = Route(((0, 8, 4), (100, 8, 4)))
        with TemporaryDirectory() as directory:
            editor = DriftEditor.__new__(DriftEditor)
            editor.store = RouteStore(Path(directory))
            editor.level = "fixture"
            editor.allowed = True
            editor.confirm_delete = ""
            editor.active = "Route 3"
            editor.selected = "Route 1"
            editor.draft = route
            editor.saved = {"Route 1": route, "Route 2": second, "Route 3": third}
            editor.delete_button, editor.details, editor.edit, editor.replace_plan = (Mock() for _ in range(4))
            editor.store.save(editor.level, "", editor.saved)
            editor.delete()
            self.assertEqual(editor.store.load(editor.level)[1], editor.saved)
            editor.delete()
            self.assertEqual(editor.store.load(editor.level)[1], {"Route 1": second, "Route 2": third})
            self.assertEqual(editor.active, "Route 2")
            editor.edit.assert_called_once_with("Route 1")
            editor.replace_plan.assert_not_called()
            editor.selected = editor.active
            editor.delete()
            editor.delete()
            self.assertEqual(editor.store.load(editor.level)[1], {"Route 1": second})
            self.assertEqual(editor.active, "")
            editor.replace_plan.assert_called_once_with(None)
            editor.selected = "Route 1"
            editor.delete()
            editor.delete()
            self.assertEqual(editor.store.load(editor.level)[1], {})
            editor.edit.assert_called_with("")

    def test_road_arrows_replace_the_frame_when_the_display_mode_changes(self):
        rays, frames = [], []

        class FixtureCamera:
            @staticmethod
            def current_level():
                return "fixture"

            @staticmethod
            def road_tools(calls):
                rays.extend(calls)
                return [{"hit": True, "norm": {"z": 1}, "pt": {**args["from"], "z": 4}} for _, args in calls]

            @staticmethod
            def paint_road_chevrons(level, frame):
                frames.append((level, frame))
                return len(frame)

        arrows = RoadArrows(FixtureCamera())
        player = Pose(0, 0, 4, 0, 0)
        markers = ((20, 0, 4, 1, 0, "road", 0), (33, 5, 4, 1, 0, "guide"), (45, 15, 4, 1, 0, "manual", 1.4))
        self.assertIsNone(arrows.update("fixture", 1, markers, player, lambda: False))
        self.assertFalse(rays or frames)
        self.assertEqual(arrows.update("fixture", 1, markers, player, lambda: True), "Road arrows active")
        self.assertEqual(len(rays), 9)
        self.assertTrue(all(name == "raycast" for name, _ in rays))
        self.assertEqual([data[3] for data in frames[-1][1]], [ROUTE_COLORS[0][1], DRIFT_COLOR, ROUTE_COLORS[-1][1]])
        self.assertAlmostEqual(frames[-1][1][0][0]["z"], 4.11)
        arrows.update("fixture", 1, markers, player, lambda: True, mode="drift")
        self.assertEqual([data[3] for data in frames[-1][1]], [DRIFT_COLOR])
        arrows.update("fixture", 1, markers, player, lambda: True, mode="route")
        self.assertEqual([data[3] for data in frames[-1][1]], [ROUTE_COLORS[0][1], ROUTE_COLORS[-1][1]])
        self.assertEqual(len(rays), 9)
        arrows.update("fixture", 2, (), player, lambda: True)
        self.assertEqual(frames[-1], ("fixture", []))

    def test_route_chevrons_turn_red_before_a_tight_corner_and_keep_drift_purple(self):
        straight = ((0, 0, 0, 10), (80, 0, 0, 10))
        corner = ((0, 0, 0, 10), (36, 0, 0, 10), (36, 40, 0, 10))

        def marks(line):
            route = Route((line[0][:3], line[-1][:3]), line=line, vertices=(0, len(line) - 1))
            return markers_for(plan_route(route, RoadGraph([])))

        self.assertTrue(all(marker_color(m) == ROUTE_COLORS[0][1] for m in marks(straight)))
        bent = marks(corner)
        self.assertTrue(any(m[0] < 36 and m[1] == 0 and marker_color(m) == ROUTE_COLORS[-1][1] for m in bent))
        drift = [marker_color(m) for m in bent if m[5] == "guide"]
        self.assertTrue(drift)
        self.assertEqual(set(drift), {DRIFT_COLOR})

    def test_respawn_recentres_the_editor_and_clears_the_old_trail(self):
        from collections import deque

        overlay = Overlay.__new__(Overlay)
        overlay.pose = Pose(100, 100, 4, 12, 0)
        overlay.last_pose = 20
        overlay.trail = deque([(100, 100, False)])
        overlay.map_preview = SimpleNamespace(center=(175, 160), editor=SimpleNamespace(off_map=False))
        overlay.catalog = None
        overlay.drift = SimpleNamespace(pointer=None, active="Route 1")
        overlay.roads = object()
        overlay.vehicle_reset_pending = False
        overlay.accept_pose(Pose(101, 100, 4, 12, 0), 20.05)
        self.assertEqual(overlay.map_preview.center, (175, 160))
        overlay.accept_pose(Pose(92, 101, 6, 0, 0), 20.06)
        self.assertEqual(overlay.map_preview.center, (92, 101))
        self.assertEqual(list(overlay.trail), [(92, 101, True)])
        self.assertEqual(overlay.drift.active, "Route 1")
        overlay.map_preview.center = (150, 200)
        overlay.vehicle_reset_pending = True
        overlay.accept_pose(Pose(92, 101, 6, 0, 0), 21)
        self.assertEqual(overlay.map_preview.center, (92, 101))
        self.assertFalse(overlay.vehicle_reset_pending)

    def test_arrow_mode_cycles_and_is_saved_for_a_new_launch(self):
        with TemporaryDirectory() as directory:
            overlay = Overlay.__new__(Overlay)
            overlay.arrow_settings = Path(directory) / "arrow-display.json"
            overlay.arrow_mode = read_arrow_mode(overlay.arrow_settings)
            self.assertEqual(overlay.arrow_mode, "both")
            for mode in ("drift", "route", "both"):
                self.assertEqual(overlay.cycle_arrow_mode(), mode)
                self.assertEqual(read_arrow_mode(overlay.arrow_settings), mode)
            self.assertEqual(list(ARROW_MODES.values()), ["Both", "Drift line", "Drift route"])
            overlay.arrow_settings.write_text('{"mode":[]}', encoding="utf-8")
            self.assertEqual(read_arrow_mode(overlay.arrow_settings), "both")

    def test_overlay_collects_completed_arrow_work_without_stopping_the_map(self):
        overlay = Overlay.__new__(Overlay)
        overlay.drift = SimpleNamespace(revision=4, markers=(object(),), start_job=None)
        overlay.drift_guidance = True
        overlay.arrow_publisher = Mock()
        overlay.keys = SimpleNamespace(visible=False)
        overlay.arrow_mode = "drift"
        job = Mock()
        job.done.return_value = True
        job.result.return_value = "Road arrows active"
        overlay.arrow_job = 4, "route", job
        overlay.arrow_status = None
        overlay.update_arrows(1)
        self.assertIsNone(overlay.arrow_status)
        overlay.arrow_job = 4, "drift", job
        overlay.update_arrows(1)
        self.assertEqual(overlay.arrow_status, "Road arrows active")
        self.assertIsNone(overlay.arrow_job)

    def test_teleport_heading_follows_the_start_of_the_frozen_route(self):
        start = (150.125, 220.5, 18.25)
        second = (170, 250, 19)
        line = ((*start, 8), (*start, 9), (160, start[1], start[2], 9), (*second, 8))
        route = Route((start, second), line=line, vertices=(0, 3))
        position, heading = route_start_pose(route)
        self.assertEqual(position, start)
        self.assertAlmostEqual(heading, math.pi / 2)
        # A first leg shorter than the lookahead must not take its direction from a later leg.
        short = (start[0], start[1] - 2, start[2])
        route = Route((start, short, second), line=((*start, 8), (*short, 8), (*second, 8)), vertices=(0, 1, 2))
        self.assertAlmostEqual(route_start_pose(route)[1], math.pi)
        self.assertIsNone(route_start_pose(Route((start, second))))

    def test_teleport_targets_only_the_current_solo_player_vehicle_and_uses_beamng_yaw(self):
        api = CameraReader(0)
        status = {"level": "/levels/custom_map/main.level.json", "vehicle": {"id": 47}}
        payloads = []

        def request(body, size, timeout):
            payloads.append(body["params"])
            tool = body["params"]["name"]
            text = json.dumps(status) if tool == "get_status" else "set vehicle 47 to (20.00, 42.00, 18.00)"
            return 200, {"result": {"content": [{"text": text}]}}

        api._request = request
        target = "custom_map", (20, 42, 18), math.pi / 2
        self.assertIn("single-player", api.teleport_to_start(*target, lambda: False))
        self.assertEqual(payloads, [])
        session_changes = iter((True, False))
        self.assertIn("cancelled", api.teleport_to_start(*target, lambda: next(session_changes)))
        self.assertEqual([item["name"] for item in payloads], ["get_status"])
        self.assertIn("different map", api.teleport_to_start("wrong_map", *target[1:], lambda: True))
        self.assertEqual(payloads[-1]["name"], "get_status")
        status["vehicle"] = None
        self.assertIn("vehicle", api.teleport_to_start(*target, lambda: True))
        self.assertEqual(payloads[-1]["name"], "get_status")
        status["vehicle"] = {"id": 47}
        self.assertEqual(api.teleport_to_start(*target, lambda: True), "Moved to waypoint 1.")
        action = payloads[-1]
        self.assertEqual(action["name"], "set_position")
        arguments = action["arguments"]
        self.assertEqual(arguments["id"], 47)
        self.assertEqual(arguments["pos"], {"x": 20, "y": 42, "z": 18})
        self.assertAlmostEqual(arguments["rot"]["z"], math.sqrt(0.5))
        self.assertAlmostEqual(arguments["rot"]["w"], math.sqrt(0.5))

    def test_camera_and_runtime_graph_use_read_only_calls_and_check_level(self):
        level = "server_road_fixture"
        calls = []
        simulated = {
            "get_camera_state": {"rot": {"x": 0, "y": 0, "z": -0.7071068, "w": 0.7071068}},
            "get_status": {"level": f"/levels/{level}/info.json"},
            "get_navgraph": {"nodes": [
                {"name": "a", "pos": {"x": 50, "y": 25, "z": 3}, "radius": 4,
                 "links": [{"to": "b", "drivability": 1}]},
                {"name": "b", "pos": {"x": 90, "y": 50, "z": 4}, "radius": 5,
                 "links": [{"to": "a", "drivability": 1}]},
            ]},
        }

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                return

            def do_POST(self):
                request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                def response(rpc):
                    name = rpc["params"]["name"]
                    arguments = rpc["params"]["arguments"]
                    calls.append((self.path, name))
                    answers = {"raycast": json.dumps({"hit": False}),
                               "debug_draw": arguments.get("id", ""),
                               "debug_clear": "cleared " + arguments.get("id", "")}
                    text = answers[name] if name in answers else json.dumps(simulated[name])
                    return {"id": rpc["id"], "result": {"content": [{"text": text}]}}

                reply = [response(rpc) for rpc in reversed(request)] if isinstance(request, list) else response(request)
                payload = json.dumps(reply).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

        with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
            thread = Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                api = CameraReader(server.server_port)
                heading, live = api.read()
                self.assertTrue(live)
                self.assertAlmostEqual(heading, math.pi / 2)
                self.assertEqual(api.navgraph("old_map"), [])
                roads = api.navgraph(level)
                self.assertEqual(roads, [([[50.0, 25.0, 3.0, 8.0], [90.0, 50.0, 4.0, 10.0]], 1)])
                self.assertEqual([name for path, name in calls if path == "/mcp"],
                                 ["get_camera_state", "get_status", "get_status", "get_navgraph", "get_status"])
                shape = "umm-route-fixture"
                self.assertEqual(api.road_tools([("raycast", {}), ("debug_draw", {"id": shape, "ttl": 0.8}),
                                                ("debug_clear", {"id": shape})]),
                                 [{"hit": False}, shape, "cleared " + shape])
            finally:
                server.shutdown()
                thread.join()

    def test_exterior_terrain_fades_and_join_with_another_tile_stays_solid(self):
        sample = ((0, 0, 600, 600), 13, [20] * (13 * 13), None)
        image = terrain_layer(sample).image
        self.assertEqual(image.getpixel((0, 6))[3], 0)
        self.assertIn(image.getpixel((1, 6))[3], range(1, 255))
        self.assertEqual(image.getpixel((6, 6))[3], 255)
        adjacent = ((600, 0, 1200, 600),)
        joined = terrain_layer(sample, adjacent).image
        self.assertEqual(joined.getpixel((12, 6))[3], 255)
        self.assertEqual(joined.getpixel((0, 6))[3], 0)

    def test_overlay_window_hides_when_another_app_gets_focus(self):
        events = []

        class User32:
            visible = True
            above = False
            iconic = False
            topmost = False

            def IsWindowVisible(self, hwnd):
                return self.visible if hwnd == 7 else True

            def GetTopWindow(self, _):
                return 7 if self.topmost else 11

            def GetWindow(self, hwnd, relation):
                if relation == 2:
                    return 11 if hwnd == 7 else 0
                return 7 if self.above and hwnd == 11 else 0

            def IsIconic(self, hwnd):
                return self.iconic

            def SetWindowPos(self, hwnd, insert_after, x, y, w, h, flags):
                from ctypes import wintypes
                events.append(("position", flags))
                if insert_after.value == wintypes.HWND(HWND_TOPMOST).value:
                    self.topmost = self.above = True
                elif insert_after.value == HWND_BOTTOM:
                    self.topmost = self.above = False
                return True

            def ShowWindow(self, hwnd, mode):
                events.append(("restore", mode))
                self.visible = mode == SW_SHOWNOACTIVATE
                self.above = self.iconic = False

            def RedrawWindow(self, hwnd, rect, region, flags):
                events.append(("redraw", flags))

        window = ZoomKeys.__new__(ZoomKeys)
        window.user32, window.top_window, window.game_only = User32(), 7, True
        window.get_style = lambda hwnd, field: WS_EX_TOPMOST if hwnd == 7 and window.user32.topmost else 0
        window.visible = window.clipped = None
        window.menu_open = False

        def clip_window(clipped):
            window.clipped = clipped
            events.append(("clip", clipped))
            return True

        window.clip_window = clip_window
        window.update_visibility(9, False)
        self.assertTrue(window.clipped)
        self.assertTrue(window.user32.visible)  # Tk stays mapped while the overlay is clipped.
        window.update_visibility(11, True)
        window.update_visibility(7, False)
        self.assertTrue(window.visible)
        self.assertTrue(window.user32.topmost)
        window.update_visibility(9, False)
        self.assertFalse(window.visible)
        self.assertTrue(window.clipped)
        self.assertFalse(window.user32.topmost)
        window.update_visibility(11, True)
        self.assertTrue(window.visible)
        self.assertFalse(window.clipped)
        window.user32.above = False  # The game overtakes the overlay after focus changes.
        window.update_visibility(11, True)
        self.assertTrue(window.user32.above)
        window.set_menu_open(True)
        window.update_visibility(11, True)
        self.assertFalse(window.visible)
        window.set_menu_open(False)
        window.update_visibility(9, False)
        self.assertFalse(window.visible)
        window.update_visibility(11, True)
        self.assertTrue(window.visible)
        self.assertTrue(all(flags & 0x10 for name, flags in events if name == "position"))
        self.assertNotIn("restore", [name for name, _ in events])
        window.user32.iconic = True
        window.update_visibility(11, True)
        self.assertTrue(window.visible)
        self.assertEqual(events[-3][0], "restore")

    def test_route_title_takes_focus_temporarily_and_leaves_other_apps_alone(self):
        window = ZoomKeys.__new__(ZoomKeys)
        window.game_only, window.top_window, window.input_game = True, 7, None
        window.game_in_front = lambda hwnd: hwnd == 11
        state = SimpleNamespace(foreground=11, style=WS_EX_NOACTIVATE | WS_EX_TOPMOST)
        window.user32 = SimpleNamespace(GetForegroundWindow=lambda: state.foreground,
                                        SetForegroundWindow=lambda hwnd: setattr(state, "foreground", hwnd))
        window.get_style = lambda hwnd, field: state.style
        window.set_style = lambda hwnd, field, style: setattr(state, "style", style)
        self.assertTrue(window.begin_text_input())
        self.assertEqual(state.foreground, 7)
        self.assertFalse(state.style & WS_EX_NOACTIVATE)
        window.end_text_input()
        self.assertEqual(state.foreground, 11)
        self.assertTrue(state.style & WS_EX_NOACTIVATE)
        self.assertTrue(state.style & WS_EX_TOPMOST)
        self.assertTrue(window.begin_text_input())
        state.foreground = 21
        window.end_text_input()
        self.assertEqual(state.foreground, 21)
        self.assertTrue(state.style & WS_EX_NOACTIVATE)
        self.assertFalse(window.begin_text_input())

    def test_route_editor_accepts_fifty_waypoints(self):
        editor = DriftEditor.__new__(DriftEditor)
        canvas = SimpleNamespace(winfo_width=lambda: 600, winfo_height=lambda: 600)
        editor.surface = SimpleNamespace(canvas=canvas, center=(0, 0), range=300)
        editor.view = SimpleNamespace(pose=Pose(0, 0, 5, 0, 0))
        editor.allowed, editor.preview = True, None
        editor.move_mode, editor.move_history = False, []
        editor.draft = Route(tuple((i * 5, 0, 5) for i in range(49)))
        editor.graph_for_scene = lambda: RoadGraph([([(0, 0, 5, 8), (300, 0, 5, 8)], 1)])
        editor.refresh, editor.details = Mock(), Mock()
        editor.pointer = 545, 300, editor.surface.center, 1
        editor.up(SimpleNamespace(x=545, y=300, state=0))
        self.assertEqual(len(editor.draft.points), 50)
        self.assertEqual(editor.draft.points[-1], (245, 0, 5))
        editor.pointer = 550, 300, editor.surface.center, 1
        editor.up(SimpleNamespace(x=550, y=300, state=0))
        self.assertEqual(len(editor.draft.points), 50)
        editor.details.configure.assert_called_with(text="Route limit is 50 waypoints.")

    def test_move_waypoint_keeps_unrelated_legs_and_updates_pin_indices(self):
        pins = ((0, 0, 4), (40, 0, 4), (80, 0, 4), (120, 0, 4), (160, 0, 4))
        road = RoadGraph([([(0, 0, 4, 8), (200, 0, 4, 8)], 1)])
        line = [(0, 0, 4, 8), (16, 1, 4, 8), (40, 0, 4, 8), (55, -1, 4, 8),
                (80, 0, 4, 8), (97, 1, 4, 8), (120, 0, 4, 8), (123, 2, 4, 8), (160, 0, 4, 8)]
        route = Route(pins, line=tuple(line), vertices=(0, 2, 4, 6, 8))
        plan = plan_route(route, road)
        target = (83, 3, 4)
        moved = move_waypoint(route, plan, 2, target, road, 10)
        self.assertFalse(moved.issue)
        self.assertEqual(tuple(p[:3] for p in moved.waypoints), (*pins[:2], target, *pins[3:]))
        self.assertEqual(moved.line[:moved.vertices[1] + 1], tuple(line[:3]))
        self.assertEqual(moved.line[moved.vertices[3]:], tuple(line[6:]))
        self.assertEqual(tuple(moved.line[i][:3] for i in moved.vertices), tuple(p[:3] for p in moved.waypoints))
        self.assertEqual(move_waypoint(route, plan, 2, (80, 80, 4), road, 10).issue, "offroad")

    def test_windows_overlay_reenables_input_only_after_passive_style_is_set(self):
        app = Mock()
        show_overlay_window(app.root, app.keys, True)
        self.assertEqual(app.mock_calls, [call.root.deiconify(), call.root.update_idletasks(),
                                         call.keys.refresh_window(), call.keys.set_activation(False),
                                         call.keys.poll(), call.root.attributes("-disabled", False)])
        if hasattr(subprocess, "CREATE_NO_WINDOW"):
            options = background_process_options()
            self.assertTrue(options["creationflags"] & subprocess.CREATE_NO_WINDOW)
            self.assertTrue(options["startupinfo"].dwFlags & subprocess.STARTF_USESHOWWINDOW)
            self.assertEqual(options["startupinfo"].wShowWindow, subprocess.SW_HIDE)

    def test_window_placement_persists_the_latest_size_and_position_across_launches(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "profile" / "window-placement.json"
            root = Mock()
            root.geometry.return_value = "350x356+28+70"
            root.after.side_effect = ("initial", "drag", "resize")
            placement = WindowPlacement(root, path)
            placement.start()
            root.bind.assert_called_once_with("<Configure>", placement.changed, add="+")
            placement.changed(SimpleNamespace(widget=object()))
            self.assertEqual(root.after.call_count, 1)
            root.geometry.return_value = "350x356+-510+150"
            placement.changed(SimpleNamespace(widget=root))
            root.after_cancel.assert_called_once_with("initial")
            root.geometry.return_value = "500x420+-510+150"
            placement.changed(SimpleNamespace(widget=root))
            placement.save()
            self.assertEqual(json.loads(path.read_text(encoding="utf-8")), {"geometry": "500x420+-510+150"})
            self.assertEqual(WindowPlacement(Mock(), path).saved, "500x420+-510+150")
            path.write_text('{"geometry":"broken"}', encoding="utf-8")
            self.assertIsNone(WindowPlacement(Mock(), path).saved)

    def test_game_focus_uses_the_process_even_when_the_window_title_is_blank(self):
        window = ZoomKeys.__new__(ZoomKeys)
        window.top_window = 7
        processes = {11: "beamng.drive.x64.exe", 12: "beamng.drive.x64.exe", 13: "explorer.exe"}
        window.window_executable = processes.__getitem__
        self.assertTrue(window.game_in_front(11))
        self.assertTrue(window.game_in_front(12))
        self.assertFalse(window.game_in_front(13))
        self.assertFalse(window.game_in_front(7))


if __name__ == "__main__":
    unittest.main()

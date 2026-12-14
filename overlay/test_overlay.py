"""Regression checks for changing maps and external telemetry."""

from base64 import urlsafe_b64encode
from collections import deque
from concurrent.futures import Future
from ctypes import POINTER, c_double, c_void_p, cast
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from dataclasses import asdict, replace
from hashlib import sha256
from io import BytesIO
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
from threading import Event, Thread
from time import monotonic, perf_counter, sleep
from types import SimpleNamespace
from unittest.mock import Mock, call, patch
from zipfile import ZipFile
import json
import math
import os
import socket
import sys
import unittest
from weakref import ref

from app_updates import (AppBuild, RELEASE_FILE, UPDATE_INDEX, UPDATE_ROOT, UpdateAsset, download_update,
                         find_update, parse_update_index, read_bundle)
from beamng_data import (Archive, CameraReader, LevelData, LevelLog, LOG_CHUNK, MOTION_PACKET, MotionPortError,
                         MotionReceiver, MotionSample, Pose, decode_motion, load_level, previous_multiplayer_state,
                         read_motion_settings)
from beammp_servers import endpoint_key, match_server, server_label
from drift import (ROAD_COLOR, GUIDE_COLOR, SAVED_COLOR, Leg, Plan, Polyline, RoadGraph, Route, RouteStore,
                   TeleportStore, insert_waypoint, markers_for, move_waypoint, plan_route, read_route,
                   remove_waypoint, road_plan, route_start_pose, sample)
from drift_arrows import ARROW_MODES, DRIFT_COLOR, ROUTE_COLORS, RoadArrows, marker_color
from drift_editor import DriftEditor
from install_overlay import INSTALL_FILES, copy_legacy_sync, documents_install, install
from live_reload import ReloadSession, background_process_options, read_saved_state
from map_cache import (DRIVING_TILE_XPRESS, RASTER_MAGIC, RASTER_XPRESS_MAGIC, driving_tile_pack_path,
                       encode_portable, map_fingerprint, raster_cache_path, read_cache, read_driving_tile,
                       read_driving_tile_pack, read_raster, write_bytes, write_driving_tile_pack,
                       write_driving_tiles, write_raster, xpress_api, xpress_buffer)
from map_library import LibraryData, LibraryMap, MapLibrary, folder_cache_bytes, map_page
from map_preview import (MapPreview, MapViewport, NativePreview, PreviewRoadCache, PreviewTexturePatch, PreviewTextureRef,
                         SoftwareDrivingSurface, draw_preview, draw_preview_frame, fitted_view, player_layout,
                         shared_route_ends)
from minimap_overlay import (APP_UPDATE_INTERVAL, Overlay, default_profile, detect_sync_folder, find_game, main, read_arrow_mode,
                             relay_sync_folder, show_overlay_window, startup_relay_account)
import native_raster
from native_raster import available as native_raster_available, pack_pixels, project_rgb, resize_rgb
from relay_browser import RelayRouteBrowser
from relay_catalog import (BRIDGE_FORMAT, CatalogError, CatalogRoute, FolderCatalog, find_routes, map_label,
                           follow_route, preview_route, preview_viewport, published_history, remove_upload,
                           restore_published_route, route_backdrop)
from relay_routes import export_route, relay_url
from relay_maps import encode_archive_map, export_map_cache, import_map_cache
from relay_link import (LIVE_CLEAR, LIVE_HEARTBEAT, PLAYERS, PRESENCE, LinkError, RelayAccess, RelayLive,
                        exchange_locations, fetch_sync_key, inspect_account, live_positions, request_live, start_link,
                        wait_for_approval)
from relay_sync import RelaySync
from relay_upload import (RelayAccount, SyncKey, UploadResult, account_path, download_map_cache, read_linked_account,
                          read_sync_key, read_upload_code, save_contributor_name, save_linked_account, save_sync_key,
                          set_offline_mode, sync_key_path, upload)
from PIL import Image, ImageChops, ImageColor, ImageDraw
from present_lane import Frame, steady_motion_limit
from render import (AnimatedDrivingMap, DrivingTexture, DrivingViewport, HardwareDrivingMap, Layer, MapLayers, RoadRaster, draw_backdrop,
                    draw_map, draw_preview_outline, draw_route, draw_trail, driving_route_texture, grid_spacing_for, map_projection, paint_grid,
                    prepare_driving_texture, shift_preview_backdrop, terrain_layer)
from windows import (HWND_BOTTOM, HWND_TOPMOST, SW_SHOWNOACTIVATE, WS_EX_NOACTIVATE, WS_EX_TOPMOST,
                     RawInput, WindowPlacement, ZoomKeys)
import ui_theme as theme


class OverlayTests(unittest.TestCase):
    def test_driving_trail_native_order_survives_wrap_and_respawn(self):
        trail = native_raster.DrivingTrail(3)
        renderer = native_raster.NativeTrail()
        target = SimpleNamespace(target=c_void_p(1), trail_brush=c_void_p(2))
        viewport = (-3, 8), (1.2, 0.1), (700, 600)

        def read_points(_target, _brush, address, count, *_viewport):
            data = cast(address, POINTER(c_double))
            self.assertEqual(tuple(data[:count * 3]), tuple(value for point in trail for value in point))

        with patch("native_raster._trail", side_effect=read_points) as draw:
            for point in ((0, 0, True), (2, 3, False), (4, 5, False), (8, 9, True), (10, 11, False)):
                trail.append(point)
                self.assertTrue(renderer.draw(target, trail, *viewport))
            self.assertEqual(tuple(trail), ((4, 5, False), (8, 9, True), (10, 11, False)))
            self.assertEqual(trail[-1], (10, 11, False))
            self.assertEqual(draw.call_count, 4)
            trail.clear()
            trail.append((-150, 120, True))
            self.assertTrue(renderer.draw(target, trail, *viewport))
            self.assertEqual(draw.call_count, 4)
            trail.append((-130, 100, False))
            self.assertTrue(renderer.draw(target, trail, *viewport))
            self.assertEqual(draw.call_count, 5)

    def test_native_trail_retains_unchanged_points_and_packs_mutated_points(self):
        trail = native_raster.NativeTrail()
        target = SimpleNamespace(target=c_void_p(1), trail_brush=c_void_p(2))
        points = [[0, 0, True], [2, 3, False], [4, 5, False]]
        viewport = (-3, 8), (1.2, 0.1), (700, 600)
        with patch("native_raster._trail", return_value=None) as draw:
            self.assertTrue(trail.draw(target, points, *viewport))
            packed = draw.call_args.args[2]
            self.assertTrue(trail.draw(target, points, *viewport))
            self.assertIs(draw.call_args.args[2], packed)
            points[1][0] = 35
            self.assertTrue(trail.draw(target, points, *viewport))
            self.assertIsNot(draw.call_args.args[2], packed)
            self.assertEqual(tuple(draw.call_args.args[2]), (0, 0, 1, 35, 3, 0, 4, 5, 0))
        with patch("native_raster._trail", None):
            self.assertFalse(trail.draw(target, points, *viewport))

    @unittest.skipUnless(native_raster._filter is not None, "requires the optional Windows driving filter")
    def test_driving_filter_stays_close_to_exact_and_rejects_uncovered_views(self):
        image = Image.new("RGB", (720, 680), "#152331")
        draw = ImageDraw.Draw(image)
        draw.line(((19, 14), (664, 640)), fill="#a6b8bb", width=8)
        draw.line(((35, 612), (675, 26)), fill="#b09b76", width=4)
        layer = Layer(image, -180, 170, 2)
        size = 380, 320
        for angle in (-1.4, -0.27, 0, 0.45, 2.6):
            matrix = layer.affine(size, 0, 0, 1.85, angle)
            exact = project_rgb(image, size, matrix)
            filtered = project_rgb(image, size, matrix, filtered=True)
            self.assertIsNotNone(filtered)
            self.assertLessEqual(max(high for _, high in ImageChops.difference(filtered, exact).getextrema()), 2)
        clipped = layer.affine(size, 177, 167, 1.85, 0.45)
        self.assertIsNone(project_rgb(image, size, clipped, filtered=True))

    def test_north_up_filter_preserves_fixed_point_interpolation(self):
        image = Image.new("RGB", (432, 347))
        image.paste(Image.linear_gradient("L").rotate(29).convert("RGB").resize(image.size))
        source = image.load()
        size = 321, 241
        unit = 1 << 20

        def blend(left, right, weight):
            return (left * (256 - weight) + right * weight + 128) >> 8

        for factor, left, top in ((1, 25.375, 19.125), (1.125, 25.375, 19.125),
                                  (-1, 398.75, 295.625)):
            matrix = factor, 0, left, 0, factor, top
            filtered = project_rgb(image, size, matrix, filtered=True)
            if filtered is None and native_raster._filter is None:
                self.skipTest("The Windows filtered raster runtime is unavailable")
            self.assertIsNotNone(filtered)
            for x in (0, 1, 3, 4, 5, 159, 319, 320):
                for y in (0, 1, 71, 239, 240):
                    sx = round((factor * 0.5 + left - 0.5) * unit) + x * round(factor * unit)
                    sy = round((factor * (y + 0.5) + top - 0.5) * unit)
                    ix, iy = sx >> 20, sy >> 20
                    wx, wy = (((value & (unit - 1)) + 2048) >> 12 for value in (sx, sy))
                    p, q, r, s = (source[point] for point in
                                  ((ix, iy), (ix + 1, iy), (ix, iy + 1), (ix + 1, iy + 1)))
                    expected = tuple(blend(blend(a, b, wx), blend(c, d, wx), wy)
                                     for a, b, c, d in zip(p, q, r, s))
                    self.assertEqual(filtered.getpixel((x, y)), expected)

    def test_large_texture_packing_keeps_color_and_alpha_bytes(self):
        gradient = Image.linear_gradient("L").resize((329, 257))
        reverse = gradient.transpose(Image.Transpose.FLIP_TOP_BOTTOM)
        rgb = Image.merge("RGB", (gradient, Image.new("L", gradient.size, 37), reverse))
        rgba = rgb.copy()
        rgba.putalpha(gradient)
        for image, layouts in ((rgb, ("BGRX", "RGBX")), (rgba.convert("RGBa"), ("BGRa", "RGBa"))):
            for layout in layouts:
                with self.subTest(layout=layout):
                    expected = image.tobytes("raw", layout)
                    self.assertEqual(pack_pixels(image, layout), expected)
                    original = Image._getencoder
                    with patch.object(Image, "_getencoder", side_effect=[TypeError, original(image.mode, "raw", (layout,))]):
                        self.assertEqual(pack_pixels(image, layout), expected)

    def test_display_pose_only_predicts_short_translation_and_turns(self):
        pose = Pose(20, 30, 120, 50, 0.5, (30, -40))
        self.assertIs(pose.for_display(-0.01), pose)
        self.assertEqual(pose.for_display(0.02), replace(pose, x=20.6, y=29.2))
        self.assertEqual(pose.for_display(2), pose.for_display(0.032))
        stationary = replace(pose, speed=0.01, velocity=(0.01, 0))
        self.assertIs(stationary.for_display(0.032), stationary)
        self.assertEqual(stationary.for_display(0.02, 0.5), replace(stationary, heading=0.51))

    def test_display_pose_can_bridge_slower_samples_with_a_bounded_prediction(self):
        pose = Pose(20, 30, 120, 50, 0.5, (30, -40))
        self.assertEqual(pose.for_display(0.05, sample_interval=0.05), replace(pose, x=21.5, y=28))
        self.assertEqual(pose.for_display(0.5, sample_interval=0.3),
                         pose.for_display(0.075, sample_interval=0.3))

    def test_fast_turn_uses_current_yaw_rate_across_wrap_and_countersteer(self):
        degrees = math.radians
        before = Pose(20, 30, 120, 28, degrees(179), yaw_rate=degrees(500))
        after = replace(before, heading=degrees(-179.35))
        self.assertAlmostEqual(after.heading_rate_since(before, 0.0033), degrees(500))

        before = replace(before, heading=degrees(174), yaw_rate=degrees(350))
        after = replace(before, heading=degrees(175), yaw_rate=degrees(-250))
        self.assertAlmostEqual(after.heading_rate_since(before, 0.02), degrees(-250))

    def test_slow_or_inconsistent_yaw_uses_measured_heading_change(self):
        degrees = math.radians
        before = Pose(20, 30, 120, 28, degrees(2), yaw_rate=degrees(8))
        after = replace(before, heading=degrees(2.08), yaw_rate=degrees(26))
        self.assertAlmostEqual(after.heading_rate_since(before, 0.01), degrees(8))

        before = replace(before, yaw_rate=degrees(-300))
        after = replace(before, heading=degrees(2.6))
        self.assertAlmostEqual(after.heading_rate_since(before, 0.02), degrees(30))
        self.assertEqual(replace(after, heading=degrees(150)).heading_rate_since(before, 0.02), 0)

    def test_older_sample_recovers_yaw_from_coalesced_packets_without_keeping_a_stale_turn(self):
        start = Pose(20, 30, 120, 30, 0, yaw_rate=4)
        latest = replace(start, heading=.08)
        self.assertEqual(latest.heading_rate_since(latest, .0008), 0)
        self.assertEqual(latest.heading_rate_since(latest, .0008, (start, .020)), 4)
        self.assertEqual(latest.heading_rate_since(latest, .0008, (start, .180)), 0)
        reversed_turn = replace(latest, yaw_rate=-3.8)
        self.assertEqual(reversed_turn.heading_rate_since(reversed_turn, .0008, (start, .020)), 0)

    def test_coasting_covers_a_high_rate_pause_without_leading_an_abrupt_turn(self):
        view = DrivingViewport((440, 304), (0, 0), 2.5, 0)
        previous = Pose(0, 0, 10, 25, 0, (25, 0))
        current = replace(previous, x=0.15)
        self.assertAlmostEqual(steady_motion_limit((0, previous, 0.1), (.006, current, 0.1), .006, view), .065)
        self.assertLess(steady_motion_limit((0, previous, 2), (.006, current, -2), .006, view), 1 / 60)
        moved = replace(current, x=20)
        self.assertEqual(steady_motion_limit((0, previous, 0.1), (.006, moved, 0.1), .006, view), 0)

    def test_recent_native_motion_updates_only_a_covered_driving_view(self):
        original = Pose(0, 0, 10, 25, 0, (25, 0), 2)
        view = DrivingViewport((440, 304), (0, 0), 2.5, 0)
        region = Mock()
        driver = AnimatedDrivingMap.__new__(AnimatedDrivingMap)
        driver.set_motion(2, 0, .008, original, 2, None, (2, "vehicle", None))
        frame = Frame(("italy",), region, view, 0, 56, None, (), driver.motion, driver.motion_revision)
        latest = MotionSample(replace(original, x=.25, heading=.02), 2.01)
        pair = MotionSample(original, 2), latest
        refreshed = frame.with_recent_motion(pair, 2.02)
        self.assertIs(refreshed.region, region)
        self.assertAlmostEqual(refreshed.view.center[0], .5)
        self.assertAlmostEqual(refreshed.view.rotation, .04)
        self.assertEqual(refreshed.motion_context[0], latest.received_at)
        self.assertIsNone(frame.with_recent_motion(pair, 2.10))
        driver.set_motion(2, 0, .008, original, 2, 0, (2, "camera", 2))
        self.assertIsNone(replace(frame, revision=driver.motion_revision).with_recent_motion(pair, 2.02))
        jumped = replace(latest, pose=replace(latest.pose, x=100))
        self.assertIsNone(frame.with_recent_motion((pair[0], jumped), 2.02))
        region.covers_view.return_value = False
        self.assertIsNone(frame.with_recent_motion(pair, 2.02))

    def test_window_catchup_keeps_the_transform_for_the_same_telemetry_packet(self):
        original = Pose(0, 0, 10, 25, 0, (25, 0), 2)
        view = DrivingViewport((440, 304), (0, 0), 2.5, 0)
        region = Mock()
        driver = AnimatedDrivingMap.__new__(AnimatedDrivingMap)
        driver.set_motion(2, 0, .008, original, 2, None, (2, "vehicle", None))
        frame = Frame(("italy",), region, view, 0, 56, None, (), driver.motion, driver.motion_revision)
        latest = MotionSample(replace(original, x=.25, heading=.02), 2.01)
        direct = frame.with_recent_motion((MotionSample(original, 2), latest), 2.02)
        window = replace(frame, revision=direct.revision, trail=((10., 12., True),))
        merged = window.continue_same_packet(direct)
        self.assertEqual(merged.trail, window.trail)
        self.assertIs(merged.motion, direct.motion)
        self.assertEqual(merged.view, direct.view)
        next_map = replace(window, scope=("west_coast_usa",))
        self.assertIs(next_map.continue_same_packet(direct), next_map)

    def test_camera_heading_uses_the_short_arc_and_clears_a_stale_rate(self):
        overlay = Overlay.__new__(Overlay)
        overlay.camera_yaw = overlay.camera_received_at = None
        with patch("minimap_overlay.time.perf_counter", side_effect=[15, 15.05, 15.7]):
            overlay.accept_camera_heading(math.pi - 0.05)
            self.assertEqual(overlay.camera_heading_rate, 0)
            overlay.accept_camera_heading(-math.pi + 0.05)
            self.assertAlmostEqual(overlay.camera_heading_rate, 2)
            overlay.accept_camera_heading(-math.pi + 0.08)
            self.assertEqual(overlay.camera_heading_rate, 0)

    def test_driving_texture_retains_road_pixels_and_crops_route_without_moving_it(self):
        image = Image.new("RGB", (400, 400), "#152a3b")
        layer = Layer(image, -100, 100, 2)
        roads = RoadRaster(layer, 0, 0, 2, 100, 40, True, 10)
        view = DrivingViewport((160, 120), (0, 0), 2, 0)
        line = ((-21, 0, 0, 7), (21, 0, 0, 7))
        route = Plan(list(line), [Leg(line, 42, True, ())], 42, line=line)
        region = prepare_driving_texture(view, None, roads, route, False)
        self.assertEqual(region.size, (400, 400))
        self.assertEqual(region.backdrop, image.tobytes("raw", "BGRX"))
        self.assertTrue(region.contains(0, 0, 50))
        self.assertFalse(region.contains(75, 0, 50))
        left, top, right, bottom = region.route_box
        self.assertEqual((left, right), (158, 243))
        decoded = Image.frombytes("RGBA", (right - left, bottom - top), region.route, "raw", "BGRA")
        self.assertEqual(decoded.getpixel((200 - left, 200 - top)), ImageColor.getcolor(SAVED_COLOR, "RGBA"))

    def test_sparse_driving_route_matches_the_full_raster(self):
        points = tuple((i * 0.47 - 29.11, 7 * math.sin(i / 9), 0, 7) for i in range(121))
        guide = tuple((x + 1.6, y - 2.4, z, width) for x, y, z, width in points)
        leg = Leg(points, 65, True, guide)
        size, density, scale = (920, 760), 3.2, 2.9
        for line in (points, ()):
            route = Plan([points[0], points[-1]], [leg], 65, line)
            for left, top in ((-80.14, 47.19), (-19.82, 4.11), (-310.25, 46.1), (500, 570)):
                with self.subTest(continuous=bool(line), left=left, top=top):
                    width, height = size
                    bounds = left, top - height / density, left + width / density, top
                    full = Image.new("RGBA", size)
                    draw_route(ImageDraw.Draw(full), route, lambda x, y: ((x - left) * density, (top - y) * density),
                               width, height, True, True, None, bounds=bounds, view_bounds=bounds,
                               scale=scale, compact=True, stroke_scale=density / scale)
                    box = full.getbbox()
                    pixels = pack_pixels(full.crop(box).convert("RGBa"), "BGRa") if box else None
                    self.assertEqual(driving_route_texture(route, size, left, top, density, scale, True),
                                     (pixels, box))

    def test_driving_texture_reuses_only_pixel_aligned_terrain(self):
        world = Image.new("RGB", (512, 512), "#152a3b")
        paint = ImageDraw.Draw(world)
        paint.line((8, 63, 433, 296), fill="#abcdef", width=9)
        paint.ellipse((56, 292, 300, 470), fill="#437964")
        original = world.crop((0, 42, 400, 442))
        shifted = world.crop((72, 0, 472, 400))
        old = RoadRaster(Layer(original, -100, 100, 2), 0, 0, 2, 100, 40, True, 10)
        new = RoadRaster(Layer(shifted, -64, 121, 2), 36, 21, 2, 100, 40, True, 10)
        view = DrivingViewport((160, 120), (36, 21), 2, 0)
        previous = prepare_driving_texture(view, None, old, None, False)
        current = prepare_driving_texture(view, None, new, None, False, previous)
        self.assertFalse(current.backdrop)
        reuse = current.overlap
        landed = Image.new("RGB", shifted.size)
        landed.paste(original.crop(reuse.source_box), reuse.destination)
        for (x1, y1, x2, y2), pixels in reuse.patches:
            patch_image = Image.frombytes("RGB", (x2 - x1, y2 - y1), pixels, "raw", "BGRX")
            landed.paste(patch_image, (x1, y1))
        self.assertEqual(landed.tobytes(), shifted.tobytes())
        fractional = replace(new, layer=Layer(shifted, -64.125, 121, 2))
        current = prepare_driving_texture(view, None, fractional, None, False, previous)
        self.assertIsNone(current.overlap)
        self.assertEqual(current.backdrop, shifted.tobytes("raw", "BGRX"))

    def test_driving_overlap_checks_the_rendered_road_style_even_when_zoom_changes(self):
        image = Image.new("RGB", (512, 512), "#243849")
        owner = object()
        old = RoadRaster(Layer(image.crop((0, 0, 320, 320)), -80, 80, 2), 0, 0,
                         2, 80, 20, True, 10, driving_owner=owner)
        new = RoadRaster(Layer(image.crop((40, 20, 420, 400)), -60, 70, 2), 35, -25,
                         1.85, 95, 20, True, 10, driving_owner=owner)
        view = DrivingViewport((160, 120), (35, -25), 1.85, .2)
        previous = prepare_driving_texture(replace(view, center=(0, 0)), None, old, None, False)
        next_texture = prepare_driving_texture(view, None, new, None, False, previous)
        self.assertIs(next_texture.overlap.previous, previous)
        self.assertNotEqual(next_texture.size, previous.size)
        for changed in (replace(new, scale=1), replace(new, grid_spacing=25),
                        replace(new, driving_owner=object())):
            result = prepare_driving_texture(view, None, changed, None, False, previous)
            self.assertIsNone(result.overlap)
            self.assertEqual(result.backdrop, changed.backdrop_pixels)

    def test_driving_texture_tests_the_actual_rotated_view_footprint(self):
        image = Image.new("RGB", (200, 200), "#26364a")
        roads = RoadRaster(Layer(image, -50, 50, 2), 0, 0, 2, 50, 30, True, 10)
        view = DrivingViewport((180, 80), (0, 28), 2, 0)
        texture = prepare_driving_texture(view, None, roads, None, False)
        self.assertEqual(texture.backdrop, image.tobytes("raw", "BGRX"))
        self.assertFalse(texture.contains(*view.center, math.hypot(*view.size) / (2 * view.scale)))
        self.assertTrue(texture.covers_view(*view.center, *view.world_half_extents))
        turned = replace(view, rotation=math.pi / 2)
        self.assertFalse(texture.covers_view(*turned.center, *turned.world_half_extents))
        self.assertFalse(roads.covers_view(*turned.center, *turned.world_half_extents))

    def test_driving_hardware_replaces_the_whole_map_with_detail_when_ready(self):
        surface = HardwareDrivingMap.__new__(HardwareDrivingMap)
        surface.target = Mock()
        surface.region = DrivingTexture((300, 300), -75, 75, 2, b"", None, None)
        surface.scope = "fixture"
        surface.job = surface.requested = surface.last_draw = None
        surface.resume_region = None
        surface.visible = surface.copy_backdrop = True
        surface.worker = Mock()
        surface.draw = Mock()
        scene = SimpleNamespace(driving_layer=SimpleNamespace(pixels_per_metre=1), segments=(object(),))
        tile = RoadRaster(Layer(Image.new("RGB", (300, 300)), -75, 75, 2), 0, 0, 2, 75, 30, True, 10)
        view = DrivingViewport((180, 80), (0, 0), 2, 0)
        pose = Pose(0, 0, 0, 20, 0)
        stale = replace(tile, layer=replace(tile.layer, left=-135), x=-60)
        self.assertTrue(surface._present("fixture", view, pose, scene, stale, (), None, False))
        surface.worker.submit.assert_not_called()
        surface.draw.assert_called_once()
        self.assertTrue(surface._present("fixture", view, pose, scene, tile, (), None, False))
        surface.worker.submit.assert_called_once_with(
            prepare_driving_texture, view, scene, tile, None, False, surface.region)
        surface.draw.assert_called_once()

    def test_hardware_zoom_keeps_coverage_without_using_a_stale_route_or_overview(self):
        surface = HardwareDrivingMap.__new__(HardwareDrivingMap)
        surface.target = Mock()
        surface.region = DrivingTexture((600, 600), -150, 150, 2, b"", None, None, 10)
        surface.scope = ("fixture", 1, 2, 3, False)
        surface.job = surface.requested = surface.last_draw = None
        surface.resume_region = None
        surface.visible = surface.copy_backdrop = True
        surface.worker = Mock()
        surface.draw = Mock()
        scene = SimpleNamespace(driving_layer=SimpleNamespace(pixels_per_metre=1), segments=(object(),))
        view = DrivingViewport((180, 80), (0, 0), 1.5, 0)
        pose = Pose(0, 0, 0, 20, 0)
        scope = ("fixture", 1, 1.5, 3, False)

        self.assertTrue(surface._present(scope, view, pose, scene, None, (), None, False))
        surface.draw.assert_called_once()
        surface.worker.submit.assert_not_called()
        self.assertEqual(surface.scope[2], 2)

        tile = RoadRaster(Layer(Image.new("RGB", (600, 600)), -150, 150, 2), 0, 0, 1.5, 150, 30, True, 20)
        self.assertTrue(surface._present(scope, view, pose, scene, tile, (), None, False))
        surface.worker.submit.assert_called_once_with(prepare_driving_texture, view, scene, tile, None, False, None)

        for rejected_scope, rejected_view in (
            (("fixture", 1, 1.5, 4, False), view),
            (("fixture", 1, 1.5, 3, True), view),
            (("fixture", 2, 1.5, 3, False), view),
            (("fixture", 1, 2.1, 3, False), replace(view, scale=2.1)),
            (scope, replace(view, center=(145, 0))),
        ):
            with self.subTest(scope=rejected_scope, view=rejected_view):
                surface.job = None
                self.assertFalse(surface._present(rejected_scope, rejected_view, pose, scene, None, (), None, False))
        surface.draw.assert_called_once()

    def test_zoom_accepts_a_detailed_raster_when_only_the_sampling_margin_fits(self):
        surface = HardwareDrivingMap.__new__(HardwareDrivingMap)
        surface.target = Mock()
        surface.region = DrivingTexture((320, 320), -100, 100, 1.6, b"", None, None, 10)
        surface.scope = ("fixture", 1, 1.6, 3, False)
        surface.job = surface.requested = surface.last_draw = surface.resume_region = None
        surface.visible = surface.copy_backdrop = True
        surface.worker = Mock()
        surface.draw = Mock()
        scene = SimpleNamespace(driving_layer=None, segments=(object(),))
        view = DrivingViewport((160, 160), (0, 0), 2, math.pi / 4)
        pose = Pose(0, 0, 0, 20, 0)
        scope = ("fixture", 1, 2, 3, False)
        image = Image.new("RGB", (261, 261), (27, 43, 39))
        layer = Layer(image, -58, 58, 2.25)
        tile = RoadRaster(layer, 0, 0, 2, 58, 20, True, 10)
        half_width, half_height = view.world_half_extents
        self.assertTrue(tile.contains(0, 0, math.hypot(*view.size) / (2 * view.scale)))
        self.assertFalse(tile.covers_view(0, 0, half_width + 8, half_height + 8))
        job = Future()
        surface.worker.submit.return_value = job

        # Moving the viewport beyond the filter margin cannot reuse the tile.
        shifted = replace(view, center=(1, 0))
        surface._present(scope, shifted, pose, scene, tile, (), None, False)
        surface.worker.submit.assert_not_called()
        surface._present(scope, view, pose, scene, tile, (), None, False)
        surface.worker.submit.assert_called_once_with(prepare_driving_texture, view, scene, tile, None, False, None)
        texture = prepare_driving_texture(view, scene, tile, None, False)
        self.assertEqual(texture.grid_spacing, 10)
        self.assertEqual(texture.backdrop, tile.backdrop_pixels)
        job.set_result(texture)
        surface.upload = Mock()

        def install(scope, _, region):
            surface.scope, surface.region = scope, region

        surface.upload.side_effect = install
        self.assertTrue(surface._present(scope, view, pose, scene, tile, (), None, False))
        surface.upload.assert_called_once_with(scope, view.size, texture)

    def test_revisiting_a_zoom_uses_exact_detailed_road_and_route_pixels(self):
        from present_lane import ThreadedDrivingMap

        driver = ThreadedDrivingMap.__new__(ThreadedDrivingMap)
        driver.scope = driver.region = driver.texture = driver.previous_zoom = None
        driver.target = Mock()
        driver.job = driver.resume_region = driver.last_draw = driver.requested = None
        driver.visible = True
        driver.ready_for_display = Mock(return_value=True)
        driver.draw = Mock()
        driver.worker = Mock()
        street = bytes((32, 64, 80, 255)) * (320 * 320)
        route = bytes((45, 20, 55, 160)) * 8
        detailed = DrivingTexture((320, 320), -80, 80, 2, street, route, (2, 3, 6, 5), 10)
        scope = ("stock-map", 1, 2, 10, False)
        other = ("stock-map", 1, 3, 10, False)
        view = DrivingViewport((170, 140), (0, 0), 2, math.pi / 9)
        driver.upload(scope, view.size, detailed)
        driver.upload(other, view.size, replace(detailed, backdrop=street, route=None, route_box=None))

        self.assertFalse(driver.reuse_zoom_texture(other, view, None))
        self.assertFalse(driver.reuse_zoom_texture(scope, replace(view, center=(75, 0)), None))
        self.assertFalse(driver.reuse_zoom_texture(scope, view, SimpleNamespace(grid_spacing=5)))
        self.assertTrue(driver._present(scope, view, Pose(0, 0, 0, 10, 0), None, None, (), None, False))
        self.assertIs(driver.texture.backdrop, street)
        self.assertIs(driver.texture.route, route)
        self.assertEqual(driver.region.route_box, (2, 3, 6, 5))
        self.assertEqual(driver.previous_zoom[0], other)
        driver.worker.submit.assert_not_called()

    def test_zoom_during_preparation_can_recover_only_compatible_finished_detail(self):
        from present_lane import ThreadedDrivingMap

        scope = ("stock-map", 1, 2, 10, False)
        driver = ThreadedDrivingMap.__new__(ThreadedDrivingMap)
        driver.previous_zoom = None
        texture = DrivingTexture((200, 200), -50, 50, 2, b"road", None, None, 10)
        job = Future()
        job.set_result(texture)
        for changed in (("stock-map", 2, 1, 10, False), ("stock-map", 1, 1, 11, False),
                        ("stock-map", 1, 1, 10, True)):
            driver.remember_unused_zoom(changed, scope, job)
            self.assertIsNone(driver.previous_zoom)
        active = ("stock-map", 1, 1, 10, False)
        failed = Future()
        failed.set_exception(OSError("outdated raster failed"))
        driver.remember_unused_zoom(active, scope, failed)
        driver.remember_zoom(scope, replace(texture, grid_spacing=None))
        self.assertIsNone(driver.previous_zoom)
        driver.remember_unused_zoom(active, scope, job)
        self.assertEqual(driver.previous_zoom, (scope, texture))

    def test_hidden_driving_region_stages_pixels_and_uploads_on_resume(self):
        surface = HardwareDrivingMap.__new__(HardwareDrivingMap)
        surface.disabled = False
        surface.target = Mock()
        surface.scope = "fixture"
        surface.region = DrivingTexture((320, 320), -80, 80, 2, b"", None, None)
        surface.job = surface.resume_region = surface.last_draw = None
        surface.resume_after = 0.0
        surface.visible = True
        surface.worker = Mock()
        surface.draw = Mock()
        scene = SimpleNamespace(driving_layer=SimpleNamespace(pixels_per_metre=1), segments=(object(),))
        view = DrivingViewport((180, 80), (200, 0), 2, 0)
        pose = Pose(200, 0, 0, 20, 0)
        staged = DrivingTexture((500, 500), 75, 125, 2, b"", None, None)
        job = Future()
        surface.worker.submit.return_value = job

        def upload(scope, size, region):
            surface.scope, surface.region = scope, region

        surface.upload = Mock(side_effect=upload)
        surface.prepare_resume("fixture", view, scene, None, False, 10.0)
        job.set_result(staged)
        surface.prepare_resume("fixture", view, scene, None, False, 10.2)
        surface.worker.submit.assert_called_once()
        surface.upload.assert_not_called()
        surface.draw.assert_not_called()

        self.assertTrue(surface._present("fixture", view, pose, scene, None, (), None, False))
        surface.upload.assert_called_once_with("fixture", view.size, staged)
        surface.draw.assert_called_once()
        self.assertIsNone(surface.resume_region)

    def test_closing_hardware_hud_releases_a_target_still_initializing(self):
        with patch("render.tk.Frame") as frame:
            surface = HardwareDrivingMap(Mock(), Mock())
        starting = Future()
        self.assertTrue(starting.set_running_or_notify_cancel())
        surface.target_job = starting

        surface.close()
        frame.return_value.destroy.assert_called_once()
        self.assertIsNone(surface.target_job)
        target = Mock()
        starting.set_result(target)
        target.close.assert_called_once()

    def test_driving_hardware_retries_once_after_a_lost_target(self):
        surface = HardwareDrivingMap.__new__(HardwareDrivingMap)
        surface.disabled = False
        surface.retry_at = 0.0
        surface.reset_target = Mock()
        surface.close = Mock()
        surface._present = Mock(side_effect=[OSError(0x8899000C, "device lost"), True,
                                              OSError(5, "device unavailable")])
        arguments = (None,) * 8
        with patch("render.monotonic", side_effect=[10, 10.3, 10.6, 11, 11]):
            self.assertFalse(surface.present(*arguments))
            surface.reset_target.assert_called_once()
            self.assertFalse(surface.present(*arguments))
            self.assertTrue(surface.present(*arguments))
            self.assertFalse(surface.present(*arguments))
        self.assertTrue(surface.disabled)
        surface.close.assert_called_once()

    def test_animated_hud_reuses_motion_until_view_or_telemetry_changes(self):
        from animated_hud import AnimatedHudTarget

        surface = AnimatedDrivingMap.__new__(AnimatedDrivingMap)
        surface.target = Mock(spec=AnimatedHudTarget)
        surface.region = SimpleNamespace(left=-300, top=300, density=1, size=(600, 600))
        surface.draw_annotations = Mock()
        surface.sprites = {}
        surface.last_draw = surface.last_prediction = None
        view = DrivingViewport((300, 200), (0, 0), 1, 0)
        pose = Pose(0, 0, 0, 30, 0, (30, 0))
        surface.set_motion(10, 0, 0.04, pose, 0, None, (10, "vehicle", None))
        with patch("render.draw_native_navigation"):
            surface.draw(view, 0, 67, None, ())
            surface.draw(view, 0, 67, None, ())
            surface.target.present_view.assert_called_once()
            surface.target.commit_layers.assert_called_once()
            self.assertEqual(surface.draw_annotations.call_count, 2)

            surface.invalidate()
            surface.draw(view, 0, 67, None, ())
            surface.draw(DrivingViewport((302, 200), (0, 0), 1, 0), 0, 67, None, ())
            surface.set_motion(10.04, 0, 0.04, pose, 0, None, (10.04, "vehicle", None))
            surface.draw(view, 0, 67, None, ())
        self.assertEqual(surface.target.present_view.call_count, 4)
        surface.target.commit_layers.assert_called_once()

    def test_animated_hud_falls_back_to_the_regular_hardware_target(self):
        from animated_hud import AnimatedHudTarget

        surface = AnimatedDrivingMap.__new__(AnimatedDrivingMap)
        surface.target = Mock(spec=AnimatedHudTarget)
        surface.use_composition = True
        surface.reset_target = Mock()
        surface.recover_target(OSError("Compositor device lost"))
        self.assertFalse(surface.use_composition)
        surface.reset_target.assert_called_once()
        with patch.object(HardwareDrivingMap, "create_target") as create:
            self.assertIs(surface.create_target(123, (400, 300)), create.return_value)
            create.assert_called_once_with(123, (400, 300))

    def test_animated_hud_finishes_combined_annotations_and_supports_legacy_surfaces(self):
        from animated_hud import AnimatedHudTarget

        surface = AnimatedDrivingMap.__new__(AnimatedDrivingMap)
        surface.target = Mock(spec=AnimatedHudTarget)
        surface.region = None
        surface.draw_annotations = Mock()
        surface.prediction = Mock(return_value=(10, 0, 0, 0, 0))
        surface.sprites = {}
        view = DrivingViewport((300, 200), (0, 0), 1, 0)
        target = surface.target

        with patch("render.draw_native_navigation") as navigation:
            target.begin_annotations.return_value = True
            surface.draw(view, 0, 67, None, ())
            self.assertEqual(target.method_calls[:3], [
                call.begin_annotations(view.size), call.next_annotation(), call.end(),
            ])
            target.begin_layer.assert_not_called()

            target.reset_mock()
            target.begin_annotations.return_value = False
            surface.draw(view, 0, 67, None, ())
            self.assertEqual(target.method_calls[:5], [
                call.begin_annotations(view.size), call.begin_layer(0, view.size), call.end(),
                call.begin_layer(1, view.size), call.end(),
            ])
            target.next_annotation.assert_not_called()
            self.assertEqual(navigation.call_count, 2)

            target.reset_mock()
            target.begin_annotations.return_value = True
            navigation.side_effect = OSError("Could not draw annotations")
            with self.assertRaises(OSError):
                surface.draw(view, 0, 67, None, ())
            target.end.assert_called_once()
            target.present_view.assert_not_called()

    def test_animated_road_upload_keeps_the_full_region_if_scrolling_fails(self):
        from animated_hud import AnimatedHudTarget
        from render import driving_texture_overlap

        size = (30, 25)
        previous = DrivingTexture(size, 0, 25, 1, b"", None, None, 25)
        image = Image.new("RGB", size, (63, 93, 105))
        overlap = driving_texture_overlap(previous, image, 3, 25, 1, 25)
        region = DrivingTexture(size, 3, 25, 1, b"", None, None, 25, overlap)
        target = AnimatedHudTarget.__new__(AnimatedHudTarget)
        target.animation = c_void_p(1)
        target.library = Mock()
        target.library.minimap_animated_scroll.return_value = -1
        expected = native_raster.pack_pixels(image, "BGRX")
        self.assertEqual(target.update_backdrop(region, previous), expected)
        target.library.minimap_animated_scroll.assert_called_once()
        target.library.reset_mock()
        self.assertEqual(target.update_backdrop(region, None), expected)
        target.library.minimap_animated_scroll.assert_not_called()

    def test_native_frame_marks_the_overlay_ready_for_the_update_launcher(self):
        overlay = Overlay.__new__(Overlay)
        overlay.relay_live = None
        overlay.args = SimpleNamespace(demo=True)
        overlay.orientation = "vehicle"
        overlay.camera = overlay.camera_yaw = overlay.scene = overlay.roads = overlay.catalog = None
        overlay.camera_available = overlay.drift_guidance = False
        overlay.drift = SimpleNamespace(allowed=False)
        overlay.level = "fixture"
        overlay.pose = Pose(0, 0, 0, 20, 0)
        overlay.map_viewport = Mock(return_value=(None, 160))
        overlay.trail = ()
        overlay.hardware_map = SimpleNamespace(disabled=False, present=Mock(return_value=True))
        overlay.software_presentation, overlay.software_surface = False, None
        overlay.software_zoom_frame = None
        overlay.navigation = Mock()
        overlay.frame_job = None
        overlay.last_render = 0
        overlay.update_hud_chrome = Mock()
        overlay.render(350, 300, 2.5)
        overlay.hardware_map.present.assert_called_once()
        self.assertEqual(overlay.last_render, 2.5)

    def test_driving_frames_keep_one_job_and_discard_a_frame_after_the_view_changes(self):
        overlay = Overlay.__new__(Overlay)
        overlay.relay_live = None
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
        overlay.software_presentation, overlay.software_surface = False, None
        overlay.software_zoom_frame = None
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

    def test_software_turn_keeps_its_deadline_and_uses_the_same_bounded_angle_for_map_and_view(self):
        overlay = Overlay.__new__(Overlay)
        overlay.relay_live = None
        overlay.args = SimpleNamespace(demo=False)
        overlay.orientation, overlay.level = "vehicle", "fixture"
        overlay.camera = overlay.camera_yaw = overlay.catalog = overlay.scene = None
        overlay.camera_available = overlay.camera_online_block = overlay.drift_guidance = False
        overlay.roads = object()
        overlay.drift = SimpleNamespace(allowed=False)
        overlay.arrow_status = overlay.motion_settings = None
        overlay.software_presentation = True
        overlay.software_surface = overlay.software_frame = overlay.software_zoom_frame = None
        overlay.trail = ()
        overlay.navigation = Mock()
        overlay.position_hud_image = Mock()
        overlay.hud_worker = Mock()
        overlay.draw_map = overlay.update_hud_chrome = Mock()
        overlay.software_raster_is_detailed = Mock(return_value=True)
        overlay.pose = Pose(0, 0, 0, 100, 0.2)
        overlay.pose_received_at, overlay.pose_sample_interval, overlay.pose_heading_rate = 10, 1 / 60, 4.0
        overlay.map_viewport = Mock(return_value=(None, 60))
        overlay.frame_job = overlay.frame_key = None
        overlay.next_render, overlay.last_render, overlay.redraw = 10.0, 9.96, False
        scope = ("fixture", id(None), 850, 780, "vehicle", None, id(None), False, False, True, 60)
        overlay.driving_frame = scope, DrivingViewport((850, 780), (0, 0), 6.5, 0)
        with patch("minimap_overlay.time.perf_counter", return_value=10.005):
            overlay.render(850, 780, 10.005)

        angle = overlay.hud_worker.submit.call_args.args[3]
        self.assertAlmostEqual(overlay.next_render, 10.0 + 1 / 30)
        self.assertAlmostEqual(angle, 0.225)
        self.assertEqual(overlay.frame_job[2].rotation, angle)
        self.assertTrue(overlay.frame_job[2].needs_frame((0, 0), 0.222))
        self.assertEqual(overlay.pose.heading, 0.2)

        overlay.driving_frame = scope, overlay.frame_job[2]
        overlay.frame_job = None
        overlay.redraw = True
        with patch("minimap_overlay.time.perf_counter", return_value=10.04):
            overlay.render(850, 780, 10.04)
        self.assertEqual(overlay.frame_job[2].rotation, angle)

        overlay.frame_job = None
        overlay.redraw = True
        with patch("minimap_overlay.time.perf_counter", return_value=10.12):
            overlay.render(850, 780, 10.12)
        self.assertEqual(overlay.frame_job[2].rotation, overlay.pose.heading)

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

    def test_preview_curved_outline_matches_pillow_at_fractional_edges(self):
        path = [(-18, 9.25), (-2.75, 21.4), (0.1, 20.7), (12.5, 16.25), (12.5, 16.25),
                (24.4, 44.75), (19.1, 43.7), (43.5, 9.2), (56.01, -4.23), (44.7, -1.25),
                (31.15, 12.9), (5.2, 31.85), (-1.6, 29.75), (-4, 45)]
        size = 48, 40
        for mode in ("RGB", "RGBA"):
            before = Image.new(mode, size)
            ImageDraw.Draw(before).line(path, fill="#102437", width=6, joint="curve")
            for use_internal_arc in (True, False):
                after = Image.new(mode, size)
                draw = ImageDraw.Draw(after)
                if not use_internal_arc:
                    draw = SimpleNamespace(line=draw.line, pieslice=draw.pieslice)
                draw_preview_outline(draw, path, path, (0, 0), (0, 0, size[0] - 1, size[1] - 1))
                self.assertEqual(after.tobytes(), before.tobytes())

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

    @unittest.skipUnless(native_raster_available(), "requires the Windows raster library")
    def test_native_rotation_matches_pillow_inside_and_at_the_texture_edge(self):
        image = Image.new("RGB", (512, 512), "#293546")
        draw = ImageDraw.Draw(image)
        for x in range(5, 512, 17):
            draw.line((x, 0, 511 - x, 511), fill=(x % 180, 181, 230), width=3)
        layer = Layer(image, -256, 256, 1)
        size = (342, 256)
        completed = []
        for x, y, angle in ((0, 0, 0.31), (0, 0, -1.71), (173, 171, 0.44), (-170, -189, -0.87)):
            with self.subTest(x=x, y=y, angle=angle):
                matrix = layer.affine(size, x, y, 1, angle)
                expected = image.transform(size, Image.Transform.AFFINE, matrix, Image.Resampling.BILINEAR)
                actual = project_rgb(image, size, matrix)
                self.assertIsNotNone(actual)
                completed.append((actual, expected.tobytes()))
        for actual, expected in completed:
            self.assertEqual(actual.tobytes(), expected)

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

    def test_native_preview_resize_matches_pillow_for_fractional_rgb_and_alpha_crops(self):
        image = Image.new("RGBA", (747, 541), (28, 48, 72, 255))
        draw = ImageDraw.Draw(image)
        for start in range(11, 730, 29):
            draw.line((start, 0, 742 - start, 540), fill=(149, start % 230, 216, start % 240), width=9)
        for source in (image.convert("RGB"), image.convert("RGBa")):
            for size, box in (((656, 416), (0, 0, 747, 541)),
                              ((718, 462), (17.311, 28.716, 571.439, 432.113))):
                with self.subTest(mode=source.mode, size=size):
                    actual = resize_rgb(source, size, box)
                    if actual is None:
                        self.skipTest("requires the native Windows resize routine and SSE4.1")
                    expected = source.resize(size, Image.Resampling.BILINEAR, box=box)
                    self.assertEqual(actual.tobytes(), expected.tobytes())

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

    def test_sparse_road_blending_keeps_alpha_pixels_at_tile_edges(self):
        roads = Image.new("RGBA", (786, 610))
        draw = ImageDraw.Draw(roads)
        draw.line((0, 15, 785, 534), fill=(180, 148, 99, 223), width=3)
        draw.line((11, 503, 785, 14), fill=(114, 194, 240, 255), width=11)
        draw.line((302, 40, 302, 540), fill=(201, 96, 180, 27), width=5)
        ground = Image.linear_gradient("L").resize((800, 640)).convert("RGB")
        expected = ground.copy()
        box, size, position = (13.25, 7.45, 766.10, 594.37), (746, 591), (19, 28)
        Layer(roads, 0, 0, 1).paint_resized(expected, size, box, position)
        Layer(roads, 0, 0, 1, sparse=True).paint_resized(ground, size, box, position)
        self.assertEqual(ground.tobytes(), expected.tobytes())

    def test_guided_edit_keeps_the_road_base_and_restores_the_guide_under_waypoints(self):
        points = tuple((i, 3 * math.sin(i / 19), 12, 8) for i in range(-180, 181))
        original_guide = [(x, y + 2, z, width) for x, y, z, width in points]
        revised_guide = [(x, y + 2 + (1.9 if -25 < x < 30 else 0), z, width)
                         for x, y, z, width in points]
        pins = [points[40], points[180], points[315]]
        leg = Leg(list(points), 360, True, original_guide)
        original = Plan(pins, [leg], 360, points)
        revised = replace(original, legs=[replace(leg, guide=revised_guide)])
        cache = PreviewRoadCache()
        args = draw_map, (560, 410), None
        options = {"padding": 56, "road_cache": cache, "native": True}
        before, _ = draw_preview_frame(*args, original, False, (0, 0), 185, selected_waypoint=1,
                                        drift_guide=True, edit=True, **options)
        base = cache.editor_base
        changed, patch = draw_preview_frame(*args, revised, False, (0, 0), 185, selected_waypoint=1,
                                             drift_guide=True, edit=True, **options)
        self.assertIs(cache.editor_base, base)
        self.assertIs(patch.source, before)
        self.assertTrue(patch.pixels)
        expected, _ = draw_preview_frame(*args, revised, False, (0, 0), 185, selected_waypoint=1,
                                          drift_guide=True, **options)
        self.assertEqual(changed.tobytes(), expected.tobytes())

        cache.editor_frame.select(2)
        selected, _ = draw_preview_frame(*args, revised, False, (0, 0), 185, selected_waypoint=2,
                                          drift_guide=True, **options)
        self.assertEqual(changed.tobytes(), selected.tobytes())
        hidden, patch = draw_preview_frame(*args, revised, False, (0, 0), 185, selected_waypoint=2,
                                            edit=True, **options)
        self.assertIs(cache.editor_base, base)
        self.assertIs(patch.source, changed)
        expected, _ = draw_preview_frame(*args, revised, False, (0, 0), 185, selected_waypoint=2, **options)
        self.assertEqual(hidden.tobytes(), expected.tobytes())

        mixed = replace(revised, legs=[*revised.legs, Leg(list(reversed(points)), 360, False, original_guide[::-1])])
        embedded, _ = draw_preview_frame(*args, mixed, False, (0, 0), 185, drift_guide=True,
                                          edit=True, **options)
        expected, _ = draw_preview_frame(*args, mixed, False, (0, 0), 185, drift_guide=True, **options)
        self.assertEqual(embedded.tobytes(), expected.tobytes())

    def test_edited_route_sections_match_full_index_after_insertions_and_truncation(self):
        points = tuple((i * 0.7, 34 * math.sin(i / 51), 13, 6) for i in range(517))
        previous = Polyline(points)
        replacement = tuple((i * 0.81, 50 * math.cos(i / 17), 13, 6) for i in range(71))
        for edited in (points[:213], points + replacement, points[:150] + points[214:],
                       points[:173] + replacement[:64] + points[173:],
                       points[:155] + replacement + points[232:],
                       points[:120] + replacement[:14] + points[134:]):
            with self.subTest(points=len(edited)):
                prefix, suffix = shared_route_ends(points, edited)
                current = Polyline(edited)
                current.preserve_sections(previous, prefix, suffix)
                self.assertEqual(current.sections, Polyline(edited).sections)
                self.assertIs(current.sections[0], previous.sections[0])

    def test_shifted_preview_backdrop_preserves_full_resolution_and_filter_edges(self):
        source = Image.new("RGBA", (640, 520), (58, 92, 84, 220))
        draw = ImageDraw.Draw(source)
        for x in range(13, 640, 27):
            draw.line((x, 0, 640 - x, 519), fill=(197, 159, 132, 170), width=3)
        scene = SimpleNamespace(terrain=(Layer(source, -175.23, 130.35, 2),))
        size, zoom, origin = (770, 530), 188, (4.25, 11.7)
        scale = min(size) / (2 * zoom)
        image = draw_backdrop(size, *origin, 0, zoom, scene, None, True, True)
        for dx, dy in ((35, -21), (-87, 47), (61, 26)):
            center = origin[0] + dx / scale, origin[1] - dy / scale
            moved = shift_preview_backdrop(image, origin, center, zoom, scene, None)
            expected = draw_backdrop(size, *center, 0, zoom, scene, None, True, True)
            self.assertIsNotNone(moved)
            self.assertLessEqual(max(high for _, high in ImageChops.difference(moved, expected).getextrema()), 2)
            origin, image = center, moved
        self.assertIsNone(shift_preview_backdrop(image, origin, (origin[0] + 0.5 / scale, origin[1]), zoom, scene, None))


    def test_large_opaque_atlas_crop_preserves_the_hud_raster_and_map_edging(self):
        atlas = Image.new("RGBA", (840, 900))
        draw = ImageDraw.Draw(atlas)
        draw.rectangle((50, 50, 789, 849), fill=(35, 65, 80, 255))
        for x in range(80, 721, 37):
            draw.line((x, 70, x + 20, 820), fill=(175, 140, 95, 255), width=3)
        scene = SimpleNamespace(driving_layer=Layer(atlas, -420, 450, 1))
        for x, y in ((28.13, -75.6), (-356.75, 18)):
            args = ((321, 285), x, y, 0, 85, scene, None, False, True)
            with patch.object(Layer, "resize_opaque", return_value=None):
                expected = draw_backdrop(*args)
            self.assertEqual(draw_backdrop(*args).tobytes(), expected.tobytes())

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
        overlay.road_prefetch = None
        overlay.road_layout, overlay.road_density_until = None, 0.0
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
        self.assertFalse(overlay.worker.submit.call_args.kwargs["reuse_density"])
        for now, width, reuses_density in ((2.1, 164, True), (2.9, 164, True), (3.2, 164, False)):
            overlay.road_job = None
            overlay.update_assets(now, 3.0, width, 160)
            self.assertIs(overlay.worker.submit.call_args.kwargs["reuse_density"], reuses_density)

    def test_rotated_driving_view_reuses_detail_only_when_all_filter_samples_fit(self):
        size, zoom, density = (320, 240), 60, 3
        scale = 2
        image = Image.new("RGB", (720, 720), (44, 61, 67))
        lines = ImageDraw.Draw(image)
        for y in range(20, 720, 13):
            lines.line((0, y, 719, y + 180), fill=(161, y % 255, 184), width=3)
        reference = RoadRaster(Layer(image, -120, 120, density), 0, 0, scale, 120, 30,
                               grid_spacing=grid_spacing_for(zoom))
        crop = image.crop((100, 100, 620, 620))
        half = crop.width / (2 * density)
        roads = replace(reference, layer=Layer(crop, -half, half, density), draw_radius=half)

        for x, y, angle in ((0, 0, 0), (-1.5, -4, 0.07), (1.5, 4, -0.07), (0, 0, math.pi / 2)):
            with self.subTest(x=x, y=y, angle=angle):
                self.assertFalse(roads.contains(x, y, 100))
                self.assertTrue(roads.covers_rotated_frame(size, x, y, scale, angle))
                expected = draw_backdrop(size, x, y, angle, zoom, None, reference, False, True).tobytes()
                with patch("render.paint_grid") as grid:
                    shown = draw_backdrop(size, x, y, angle, zoom, None, roads, False, True)
                    grid.assert_not_called()
                self.assertEqual(shown.tobytes(), expected)
        for x, y, angle in ((6.5, 0, 0), (0, 27, 0.07), (0, 0, 0.4)):
            with self.subTest(x=x, y=y, angle=angle):
                self.assertFalse(roads.covers_rotated_frame(size, x, y, scale, angle))
                with patch("render.paint_grid") as grid:
                    draw_backdrop(size, x, y, angle, zoom, None, roads, False, True)
                    grid.assert_called_once()

    def test_urgent_region_restores_background_priority_even_when_the_job_fails(self):
        scene = MapLayers(LevelData("Fixture", [], [], []))
        with patch("windows.set_worker_background") as priority, patch.object(scene, "driving_roads") as raster:
            self.assertIs(scene.roads(0, 0, 2, 60, grid_spacing=10), raster.return_value)
            priority.assert_not_called()
            self.assertIs(scene.roads(0, 0, 2, 60, grid_spacing=10, urgent=True), raster.return_value)
            self.assertEqual(priority.call_args_list, [call(False), call(True)])
            priority.reset_mock()
            raster.side_effect = MemoryError("Fixture allocation failed")
            with self.assertRaises(MemoryError):
                scene.roads(0, 0, 2, 60, grid_spacing=10, urgent=True)
            self.assertEqual(priority.call_args_list, [call(False), call(True)])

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

    def test_dense_route_reuses_prepared_strokes_without_exceeding_its_cache_budget(self):
        line = tuple((float(x), 0, 0, 7) for x in range(200))
        plan = Plan([], [], 199, line)
        starts = range(0, 72, 6)
        with patch("drift.DRIVING_STROKE_CACHE_POINTS", 96):
            prepared = [plan.driving_stroke(start, start + 7, 2) for start in starts]
            for start, stroke in zip(starts, prepared):
                self.assertIs(plan.driving_stroke(start, start + 7, 2), stroke)
            for start in range(72, 144, 6):
                plan.driving_stroke(start, start + 7, 2)

            _, cached = plan.driving_strokes
            self.assertNotIn((0, 7, 2), cached)
            self.assertLessEqual(sum(len(stroke.points) for stroke in cached.values()), 96)
            self.assertEqual(len(plan.driving_stroke(0, 150, 2).points), 150)
            self.assertNotIn((0, 150, 2), cached)

    def test_driving_tiles_reuse_exact_pixels_after_a_zoom_round_trip(self):
        level = LevelData("Fixture", [([(-500, 20, 0, 4), (500, 20, 0, 4)], 1)], [], [])
        scene = MapLayers(level)
        first = scene.driving_roads(20, 10, 2, 120, 20)
        scene.driving_roads(24, 13, 2.7, 120 / 1.35, 10)
        with patch.object(scene, "paint_driving_tile", wraps=scene.paint_driving_tile) as paint:
            reused = scene.driving_roads(20, 10, 2, 120, 20)
            paint.assert_not_called()
            scene.driving_roads(20, 10, 2, 120, 10)
            self.assertGreater(paint.call_count, 0)
        self.assertEqual(first.layer.image.tobytes(), reused.layer.image.tobytes())
        for scale in range(3, 7):
            scene.driving_roads(20, 10, scale, 240 / scale, 10)
        self.assertLessEqual(len(scene.driving_tiles), scene.TILE_COUNT)
        rebuilt = scene.driving_roads(20, 10, 2, 120, 20)
        self.assertEqual(first.layer.image.tobytes(), rebuilt.layer.image.tobytes())

    def test_driving_prefetch_reuses_exact_tiles_without_evicting_the_active_region(self):
        level = LevelData("Fixture", [([(-200, -25, 0, 8), (100, 40, 2, 12), (300, 50, 5, 7)], 1)], [], [])
        warm, cold = MapLayers(level), MapLayers(level)
        original = warm.driving_roads(10, 0, 8, 69, 25)
        active_keys = set(warm.driving_tiles)
        for _ in range(6):
            warm.prepare_next_road_tile(original, 10, 0, 140, 0)
        prepared = set(warm.prefetched_driving_tiles)
        self.assertTrue(prepared)
        self.assertEqual(set(warm.driving_tiles), active_keys)
        self.assertFalse(active_keys & prepared)

        expected = cold.driving_roads(90, 0, 8, 69, 25)
        current = warm.driving_roads(90, 0, 8, 69, 25)
        self.assertTrue(prepared & set(warm.driving_tiles))
        self.assertEqual(current.layer.image.tobytes(), expected.layer.image.tobytes())

    def test_driving_prefetch_keeps_full_staging_for_the_predicted_region(self):
        level = LevelData("Fixture", [([(-300, 12, 0, 8), (300, 15, 2, 12)], 1)], [], [])
        scene = MapLayers(level)
        roads = scene.driving_roads(10, 0, 8, 69, 25)
        with patch.object(scene, "PREFETCH_TILE_COUNT", 1):
            scene.prepare_next_road_tile(roads, 10, 0, 140, 0)
            forward, = scene.prefetched_driving_tiles
            with patch.object(scene, "load_driving_tile", wraps=scene.load_driving_tile) as load:
                for _ in range(6):
                    scene.prepare_next_road_tile(roads, 10, 0, 140, 0)
                load.assert_not_called()
                self.assertEqual(tuple(scene.prefetched_driving_tiles), (forward,))

                scene.prepare_next_road_tile(roads, 10, 0, -140, 0)
                backward, = scene.prefetched_driving_tiles
                load.assert_called_once()
                self.assertLess(backward[1], forward[1])

    def test_overlapping_driving_regions_preserve_pixels_and_scene_scope(self):
        roads = [([(-450, -120, 0, 8), (65, 38, 1, 14), (500, -130, 0, 8)], 1.0)]
        level = LevelData("Map", roads, [], [])
        scene = MapLayers(level)
        control = MapLayers(level)
        previous = None
        for x, y, scale in ((-30, 20, 2.1), (6, 60, 2.1), (-43, 29, 2.1), (-43, 29, 2.1),
                            (48, -25, 2.1), (45, -27, 3.2), (700, 700, 3.2)):
            with self.subTest(x=x, y=y, scale=scale):
                expected = control.driving_roads(x, y, scale, 128, 25)
                actual = scene.driving_roads(x, y, scale, 128, 25, previous=previous)
                self.assertEqual(actual.layer.image.tobytes(), expected.layer.image.tobytes())
                self.assertEqual((actual.layer.left, actual.layer.top, actual.layer.pixels_per_metre),
                                 (expected.layer.left, expected.layer.top, expected.layer.pixels_per_metre))
                previous = actual

        original = scene.driving_roads(6, 60, 2.1, 128, 25)
        repeated = scene.driving_roads(6, 60, 2.1, 128, 25, previous=original)
        self.assertIs(repeated.layer.image, original.layer.image)
        foreign = MapLayers(LevelData("Another map", [], [], []))
        overlap = foreign.driving_roads(6, 60, 2.1, 128, 25, previous=original)
        expected = foreign.driving_roads(6, 60, 2.1, 128, 25)
        self.assertEqual(overlap.layer.image.tobytes(), expected.layer.image.tobytes())
        self.assertNotEqual(overlap.layer.image.tobytes(), original.layer.image.tobytes())

    def test_driving_tile_revisit_recovers_an_evicted_tile_without_repainting(self):
        if xpress_api("Compress") is None or xpress_api("Decompress") is None:
            self.skipTest("Windows lossless compression is unavailable")
        roads = [([(188, -180, 0, 8), (318, -304, 0, 8)], 1.0)]
        scene = MapLayers(LevelData("Fixture", roads, [], []))
        scene.TILE_COUNT = 1
        with patch.object(scene, "paint_driving_tile", wraps=scene.paint_driving_tile) as paint:
            first = scene.driving_roads(256, -256, 1, 20, 25)
            first_key, = scene.driving_tiles
            scene.driving_roads(896, -256, 1, 20, 25)
            self.assertNotIn(first_key, scene.driving_tiles)
            self.assertIn(first_key, scene.retired_driving_tiles)
            self.assertNotIn(first_key, scene.compressed_tiles)
            scene.compress_retired_driving_tile()
            self.assertIn(first_key, scene.compressed_tiles)
            returned = scene.driving_roads(256, -256, 1, 20, 25)
            self.assertEqual(paint.call_count, 2)
        self.assertEqual(first.layer.image.tobytes(), returned.layer.image.tobytes())
        self.assertLessEqual(scene.compressed_tile_bytes, scene.COMPRESSED_TILE_BUDGET)

    def test_idle_save_reuses_retired_bytes_after_the_raw_queue_drops_the_tile(self):
        if xpress_api("Compress") is None or xpress_api("Decompress") is None:
            self.skipTest("Windows lossless compression is unavailable")
        with TemporaryDirectory() as directory:
            roads = [([(188, -180, 0, 8), (318, -304, 0, 8)], 1.0)]
            path = Path(directory) / "fixture.json.gz"
            data = LevelData("Fixture", roads, [], [], cache_entry=(path, "fixture"))
            data.save_cache(identify_raster=True)
            scene = MapLayers(data)
            scene.TILE_COUNT = 1
            scene.pending_driving_tiles = deque(maxlen=1)
            first = scene.driving_roads(256, -256, 1, 20, 25)
            first_key, = scene.driving_tiles
            first_path, first_tile = scene.pending_driving_tiles[0]
            scene.driving_roads(896, -256, 1, 20, 25)
            second_path, second_tile = scene.pending_driving_tiles[0]
            self.assertNotEqual(second_path, first_path)
            scene.compress_retired_driving_tile()
            self.assertEqual(scene.pending_compressed_driving_tiles[first_key], first_path)
            self.assertFalse(first_path.with_suffix(".tile").exists())
            with patch("map_cache.xpress_buffer", wraps=xpress_buffer) as encode:
                scene.save_prepared_driving_tiles()
                self.assertEqual(encode.call_count, 1)
            self.assertFalse(scene.pending_compressed_driving_tiles)
            self.assertFalse(scene.pending_driving_tiles)
            self.assertFalse(first_path.with_suffix(".tile").exists())
            self.assertFalse(second_path.with_suffix(".tile").exists())
            with read_driving_tile_pack(path) as pack:
                self.assertEqual(read_driving_tile(first_path, first_tile.size, archive=pack).tobytes(),
                                 first_tile.tobytes())
                self.assertEqual(read_driving_tile(second_path, second_tile.size, archive=pack).tobytes(),
                                 second_tile.tobytes())
            reopened = MapLayers(data)
            with patch.object(reopened, "paint_driving_tile", side_effect=AssertionError("retired tile repainted")):
                cached = reopened.driving_roads(256, -256, 1, 20, 25)
            self.assertEqual(cached.layer.image.tobytes(), first.layer.image.tobytes())
            driving_tile_pack_path(path).write_bytes(b"broken index")
            self.assertIsNone(read_driving_tile_pack(path))
            recovered = MapLayers(data).driving_roads(256, -256, 1, 20, 25)
            self.assertEqual(recovered.layer.image.tobytes(), first.layer.image.tobytes())

    def test_short_driving_session_persists_active_tiles_without_retiring_them(self):
        if xpress_api("Compress") is None or xpress_api("Decompress") is None:
            self.skipTest("Windows lossless compression is unavailable")
        with TemporaryDirectory() as directory:
            path = Path(directory) / "fixture.json.gz"
            roads = [([(188, -180, 0, 8), (318, -304, 0, 8)], 1.0)]
            data = LevelData("Fixture", roads, [], [], cache_entry=(path, "fixture"))
            data.save_cache(identify_raster=True)
            scene = MapLayers(data)
            painted = scene.driving_roads(256, -256, 1, 20, 25)
            self.assertIsNone(scene.driving_tile_archive)
            self.assertFalse(scene.pending_compressed_driving_tiles)
            staged, _ = scene.pending_driving_tiles[0]
            scene.save_prepared_driving_tiles()
            self.assertFalse(staged.with_suffix(".tile").exists())
            self.assertIn(staged.with_suffix(".tile").name, scene.driving_tile_archive.namelist())
            reopened = MapLayers(data)
            with patch.object(reopened, "paint_driving_tile", side_effect=AssertionError("active tile repainted")):
                cached = reopened.driving_roads(256, -256, 1, 20, 25)
            self.assertEqual(painted.layer.image.tobytes(), cached.layer.image.tobytes())

    def test_failed_pack_write_reuses_the_prepared_payload_for_an_individual_file(self):
        if xpress_api("Compress") is None or xpress_api("Decompress") is None:
            self.skipTest("Windows lossless compression is unavailable")
        with TemporaryDirectory() as directory:
            path = Path(directory) / "fixture.json.gz"
            roads = [([(188, -180, 0, 8), (318, -304, 0, 8)], 1.0)]
            data = LevelData("Fixture", roads, [], [], cache_entry=(path, "fixture"))
            data.save_cache(identify_raster=True)
            scene = MapLayers(data)
            scene.driving_roads(256, -256, 1, 20, 25)
            tile_path, tile = scene.pending_driving_tiles[0]
            with (patch("render.write_driving_tile_pack", return_value=set()),
                  patch("map_cache.xpress_buffer", wraps=xpress_buffer) as encode):
                scene.save_prepared_driving_tiles()
                self.assertEqual(encode.call_count, 1)
            self.assertTrue(tile_path.with_suffix(".tile").is_file())
            self.assertEqual(read_driving_tile(tile_path, tile.size).tobytes(), tile.tobytes())

    def test_tile_pack_preserves_previously_saved_entries_within_its_budget(self):
        if xpress_api("Compress") is None or xpress_api("Decompress") is None:
            self.skipTest("Windows lossless compression is unavailable")
        with TemporaryDirectory() as directory:
            root = Path(directory)
            geometry = root / "fixture.json.gz"
            names = [root / (str(i) * 64 + ".png") for i in (1, 2)]
            image = Image.new("RGB", (32, 32), "#586987")
            encoded = xpress_buffer("Compress", image.tobytes(), 128 * 1024)
            for path in names:
                self.assertEqual(write_driving_tile_pack(geometry, [(path, image.size, encoded)]), {path})
            with read_driving_tile_pack(geometry) as pack:
                for path in names:
                    self.assertEqual(read_driving_tile(path, image.size, archive=pack).tobytes(), image.tobytes())
            with patch("map_cache.DRIVING_TILE_PACK_MEMBERS", 1):
                all_tiles = [(path, image.size, encoded) for path in names]
                self.assertEqual(write_driving_tile_pack(geometry, all_tiles), {names[-1]})
                with read_driving_tile_pack(geometry) as pack:
                    self.assertEqual(pack.namelist(), [names[-1].with_suffix(".tile").name])

    def test_pending_disk_metadata_does_not_outlive_the_compressed_budget(self):
        scene = MapLayers(LevelData("Fixture", [], [], []))
        scene.COMPRESSED_TILE_BUDGET = 1
        image = Image.new("RGB", (scene.TILE_SIDE, scene.TILE_SIDE), "#586987")
        image.driving_tile_path = Path("unused.png")
        with patch("render.xpress_api", return_value=True), patch("render.xpress_buffer", return_value=b"encoded"):
            scene.hold_driving_tile("recent", image)
            scene.compress_retired_driving_tile()
        self.assertFalse(scene.compressed_tiles)
        self.assertFalse(scene.pending_compressed_driving_tiles)
        self.assertEqual(scene.compressed_tile_bytes, 0)

    def test_retired_road_tile_can_be_restored_while_compression_runs(self):
        scene = MapLayers(LevelData("Fixture", [], [], []))
        tile = Image.new("RGB", (scene.TILE_SIDE, scene.TILE_SIDE), "#586987")
        began, resume = Event(), Event()

        def encode(_operation, _pixels, _capacity):
            began.set()
            if not resume.wait(3):
                raise RuntimeError("Tile test never resumed")
            return b"fake compressed bytes"

        with patch("render.xpress_api", return_value=True), patch("render.xpress_buffer", side_effect=encode):
            scene.hold_driving_tile("recent", tile)
            worker = Thread(target=scene.compress_retired_driving_tile)
            worker.start()
            try:
                self.assertTrue(began.wait(3))
                restored = scene.recover_driving_tile("recent", scene.TILE_SIDE)
                self.assertIs(restored, tile)
            finally:
                resume.set()
                worker.join(3)
            self.assertFalse(worker.is_alive())
            self.assertNotIn("recent", scene.compressed_tiles)
            self.assertEqual(scene.compressed_tile_bytes, 0)
            for key in range(20):
                scene.hold_driving_tile(key, tile)
            self.assertEqual(list(scene.retired_driving_tiles), list(range(20 - scene.RETIRED_TILE_COUNT, 20)))

    def test_packed_road_colors_match_public_pillow_drawing(self):
        roads = [
            ([(-50, -10, 0, 8), (30, -18, 0, 8), (80, -80, 0, 10)], 1.0),
            ([(30, 10, 17, 6), (30, -110, 17, 6)], 0.4),
            ([(-20, -65, 0, 3), (150, -65, 0, 3)], 0.1),
        ]
        scene = MapLayers(LevelData("Crossing roads", roads, [], []))
        public_draw = ImageDraw.Draw

        def without_packed_colors(image):
            draw = public_draw(image)
            return SimpleNamespace(line=draw.line, polygon=draw.polygon)

        for mode, origin in (("RGB", (0, 0)), ("RGBA", None)):
            with self.subTest(mode=mode):
                accelerated = Image.new(mode, (210, 230))
                reference = accelerated.copy()
                args = range(len(scene.segments)), 0, 0, 2.5, 2, 3
                scene.paint_roads(accelerated, *args, sample_origin=origin)
                with patch("render.ImageDraw.Draw", side_effect=without_packed_colors):
                    scene.paint_roads(reference, *args, sample_origin=origin)
                self.assertEqual(accelerated.tobytes(), reference.tobytes())

    def test_smooth_preview_overview_reuses_its_own_cache_and_preserves_driving_pixels(self):
        with TemporaryDirectory() as directory:
            geometry = Path(directory) / "fixture.json.gz"
            roads = [([(-70, -20, 0, 5), (200, 90, 0, 6), (480, -60, 0, 7)], 1.0)]
            data = LevelData("Overview fixture", roads, [], [], cache_entry=(geometry, "fixture"))
            data.save_cache(identify_raster=True)
            scene = MapLayers(data)
            scene.prepare_driving()
            driving = scene.driving_layer
            driving_pixels = driving.image.tobytes()
            cancelled = Event()
            smooth = scene.smooth_overview(cancelled)
            self.assertIs(scene.driving_layer, driving)
            self.assertEqual(scene.driving_layer.image.tobytes(), driving_pixels)
            self.assertNotEqual(smooth.image.tobytes(), driving_pixels)
            reopened = MapLayers(data)
            with patch.object(reopened, "paint_sampled_roads", side_effect=AssertionError("overview repainted")):
                cached = reopened.smooth_overview(cancelled)
            self.assertEqual(cached.image.tobytes(), smooth.image.tobytes())
            self.assertEqual(cached.coverage, smooth.coverage)
            with patch.object(reopened, "paint_roads", side_effect=AssertionError("overview repainted")):
                reopened.prepare_driving()
            self.assertTrue(reopened.driving_overview_smooth)
            self.assertEqual(reopened.driving_layer.image.tobytes(), smooth.image.tobytes())
            self.assertEqual(reopened.driving_layer.coverage, smooth.coverage)
            with patch("render.read_raster", side_effect=AssertionError("overview reloaded")):
                self.assertIs(reopened.smooth_overview(cancelled), reopened.driving_layer)
            raster_cache_path(geometry).with_suffix(".preview-aa2-v1.atlas").write_bytes(b"damaged")
            fallback = MapLayers(data)
            fallback.prepare_driving()
            self.assertFalse(fallback.driving_overview_smooth)
            self.assertEqual(fallback.driving_layer.image.tobytes(), driving_pixels)
            cancelled.set()
            self.assertIsNone(reopened.smooth_overview(cancelled))

    def test_preview_does_not_upload_an_already_smoothed_overview_twice(self):
        scene = MapLayers(LevelData("Preview fixture", [], [], []))
        scene.driving_layer = Mock()
        scene.driving_overview_smooth = True
        scene.segments = [object()]
        preview = MapPreview.__new__(MapPreview)
        preview.native = Mock(atlas=None)
        preview.atlas_scene = None
        preview.last_input = 0
        preview.first_presented_at = 0
        preview.job = None
        preview.rendered = None, scene
        preview.view = SimpleNamespace(raster_cache_worker=Mock())
        first = Future()
        atlas = scene.driving_layer, b"pixels", False
        first.set_result(atlas)
        preview.atlas_job = scene, first, None
        preview.prepare_atlas(scene, 2)
        preview.prepare_atlas(scene, 3)
        preview.native.set_atlas.assert_called_once_with(atlas)
        preview.view.raster_cache_worker.submit.assert_not_called()

    def test_idle_overview_cancels_in_motion_and_persists_the_finished_layer(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "fixture.json.gz"
            roads = [([(-55, -25, 0, 5), (30, 25, 0, 6), (64, -17, 0, 5)], 1.0)]
            data = LevelData("Overview fixture", roads, [], [], cache_entry=(path, "fixture"))
            data.save_cache(identify_raster=True)
            scene = MapLayers(data)
            scene.prepare_driving()
            coarse = scene.driving_layer
            overlay = Overlay.__new__(Overlay)
            overlay.overview_job = overlay.overview_idle_since = overlay.overview_failed_scene = None
            overlay.raster_cache_job = overlay.map_preview = overlay.catalog = None
            overlay.road_job = overlay.frame_job = None
            overlay.keys = SimpleNamespace(visible=True)
            overlay.scene = scene
            overlay.pose = SimpleNamespace(speed=0.0)
            overlay.raster_cache_worker = Mock()
            cancelled_future, finished_future = Future(), Future()
            overlay.raster_cache_worker.submit.side_effect = (cancelled_future, finished_future)
            overlay.clear_software_zoom = Mock()
            overlay.invalidate = Mock()

            overlay.prepare_idle_overview(1)
            overlay.prepare_idle_overview(2)
            overlay.raster_cache_worker.submit.assert_not_called()
            overlay.prepare_idle_overview(3)
            cancelled_future.set_running_or_notify_cancel()
            _, stop, _ = overlay.overview_job
            overlay.pose.speed = 10
            overlay.prepare_idle_overview(4)
            self.assertTrue(stop.is_set())
            cancelled_future.set_result(None)
            overlay.prepare_idle_overview(5)
            self.assertIsNone(overlay.raster_cache_job)
            self.assertIs(scene.driving_layer, coarse)
            overlay.invalidate.assert_not_called()

            overlay.pose.speed = 0
            overlay.prepare_idle_overview(6)
            overlay.prepare_idle_overview(8)
            method, stop = overlay.raster_cache_worker.submit.call_args.args
            smooth = method(stop)
            self.assertIs(scene.driving_layer, coarse)
            finished_future.set_result(smooth)
            overlay.prepare_idle_overview(8.1)
            self.assertIs(scene.driving_layer, smooth)
            self.assertTrue(scene.driving_overview_smooth)
            self.assertIsNone(overlay.raster_cache_job)
            overlay.invalidate.assert_called_once()
            later = MapLayers(data)
            with patch.object(later, "paint_road_tiles", side_effect=AssertionError("repainted stored atlas")):
                later.prepare_driving()
            self.assertTrue(later.driving_overview_smooth)
            self.assertEqual(later.driving_layer.image.tobytes(), smooth.image.tobytes())

    def test_hardware_atlas_refresh_keeps_current_texture_until_replacement_is_ready(self):
        def layer(color):
            return Layer(Image.new("RGBA", (420, 420), color), -210, 210, 1)

        scene = SimpleNamespace(driving_layer=layer("#334450"), segments=[object()])
        view = DrivingViewport((180, 160), (0, 0), 1.0, 0)
        pose = Pose(0, 0, 0, 0, 0)
        old = prepare_driving_texture(view, scene, None, None, False)
        self.assertEqual(old.overview, id(scene.driving_layer))
        hardware = HardwareDrivingMap.__new__(HardwareDrivingMap)
        hardware.target = Mock()
        hardware.scope = "same map"
        hardware.region = old
        hardware.job = hardware.resume_region = None
        hardware.visible, hardware.copy_backdrop = True, True
        hardware.requested = (hardware.scope, old.overview, 0, 0)
        hardware.last_draw = view, 0, 0, None
        hardware.draw = Mock()
        hardware.worker = Mock()
        hardware.worker.submit.return_value = future = Future()
        hardware.upload = Mock(side_effect=lambda scope, size, region: setattr(hardware, "region", region))
        scene.driving_layer = layer("#516778")

        self.assertTrue(hardware._present(hardware.scope, view, pose, scene, None, (), None, False))
        self.assertIs(hardware.region, old)
        hardware.upload.assert_not_called()
        function, *arguments = hardware.worker.submit.call_args.args
        new = function(*arguments)
        self.assertEqual(new.overview, id(scene.driving_layer))
        self.assertEqual(new.size, old.size)
        self.assertNotEqual(new.backdrop, old.backdrop)
        future.set_result(new)
        self.assertTrue(hardware._present(hardware.scope, view, pose, scene, None, (), None, False))
        hardware.upload.assert_called_once_with(hardware.scope, view.size, new)
        hardware.worker.submit.assert_called_once()

    def test_capped_preview_filters_roads_without_moving_the_selected_route(self):
        points = [(-520, -420, 0, 5), (0, -30, 0, 5), (510, 490, 0, 5)]
        scene = MapLayers(LevelData("Preview fixture", [(points, 1.0)], [], []))
        plan = road_plan(points, points)
        cache = PreviewRoadCache()
        size, zoom, center = (1728, 906), 900, (0, 0)
        scale = min(size) / (2 * zoom)
        radius = math.hypot(*size) / (2 * scale)

        roads = cache.roads(scene, center, scale, radius)
        self.assertEqual(roads.layer.image.size, (2048, 2048))
        samples = roads.layer.image.getchannel("a").histogram()
        self.assertGreater(sum(samples[1:255]), 0)
        self.assertIs(cache.roads(scene, (5, 5), scale, radius), roads)
        outside = cache.roads(scene, (30000, 30000), scale, radius)
        self.assertIsNone(outside.layer.image.getbbox())

        filtered = draw_preview(draw_map, size, scene, plan, True, center, zoom, road_cache=cache)
        route_only = draw_map(size, None, 0, zoom, scene, None, (), center=center, route=plan, saved_route=True,
                              map_preview=True, opaque=True)
        purple = bytes(ImageColor.getrgb(SAVED_COLOR))

        def route_pixels(image):
            raw = image.tobytes()
            return [offset for offset in range(0, len(raw), 3) if raw[offset:offset + 3] == purple]

        filtered_route = route_pixels(filtered)
        self.assertTrue(filtered_route)
        self.assertEqual(filtered_route, route_pixels(route_only))

    def test_resize_reuses_saved_tiles_at_nearby_scales_with_same_strokes(self):
        with TemporaryDirectory() as directory:
            geometry = Path(directory) / "fixture.json.gz"
            level = LevelData("Fixture", [([(-650, 20, 0, 4), (650, 20, 0, 4)], 1)], [], [],
                              cache_entry=(geometry, "fixture"))
            level.save_cache(identify_raster=True)
            scene = MapLayers(level)
            first = scene.driving_roads(-130, 90, 2.285, 230, 25, reuse_density=True)
            self.assertTrue(first.contains(-130, 90, 230))
            while scene.pending_driving_tiles:
                scene.save_prepared_driving_tiles()
            reopened = MapLayers(level)
            with patch.object(reopened, "paint_driving_tile", wraps=reopened.paint_driving_tile) as paint:
                resized = reopened.driving_roads(-130, 90, 2.30, 228, 25, reuse_density=True)
                paint.assert_not_called()
                self.assertEqual(first.layer.pixels_per_metre, resized.layer.pixels_per_metre)
                self.assertTrue(resized.contains(-130, 90, 228))
                reopened.driving_roads(-130, 90, 2.30, 228, 50, reuse_density=True)
                self.assertGreater(paint.call_count, 0)

    def test_driving_tiles_are_reused_across_sessions_and_rebuilt_when_stale(self):
        with TemporaryDirectory() as folder:
            geometry = Path(folder) / "roads.json.gz"
            roads = [([(-500, 15, 0, 4), (500, 30, 0, 4)], 1)]
            level = LevelData("Fixture", roads, [], [], cache_entry=(geometry, "v1"), raster_digest=b"a" * 32)
            scene = MapLayers(level)
            original = scene.driving_roads(20, 10, 2, 120, 20).layer.image.tobytes()
            original_tile_count = len(scene.driving_tiles)
            tiles = Path(folder) / "rendered-tiles"
            self.assertFalse(tiles.is_dir())
            while scene.pending_driving_tiles:
                scene.save_prepared_driving_tiles()
            cached = list(tiles.iterdir())
            self.assertTrue(cached)

            reopened = MapLayers(level)
            with patch.object(reopened, "paint_driving_tile", wraps=reopened.paint_driving_tile) as paint:
                result = reopened.driving_roads(20, 10, 2, 120, 20)
                paint.assert_not_called()
                self.assertEqual(result.layer.image.tobytes(), original)
                reopened.driving_roads(20, 10, 2, 120, 10)
                self.assertGreater(paint.call_count, 0)

            pack_path = driving_tile_pack_path(geometry)
            damaged = pack_path if pack_path in cached else cached[0]
            missing_tiles = 1
            if damaged == pack_path:
                with read_driving_tile_pack(geometry) as pack:
                    missing_tiles = len(pack.namelist())
            damaged.write_bytes(b"damaged cache file")
            reopened = MapLayers(level)
            with patch.object(reopened, "paint_driving_tile", wraps=reopened.paint_driving_tile) as paint:
                result = reopened.driving_roads(20, 10, 2, 120, 20)
                self.assertEqual(paint.call_count, missing_tiles)
                self.assertEqual(result.layer.image.tobytes(), original)

            updated = LevelData("Fixture", roads, [], [], cache_entry=(geometry, "v2"), raster_digest=b"b" * 32)
            changed = MapLayers(updated)
            with patch.object(changed, "paint_driving_tile", wraps=changed.paint_driving_tile) as paint:
                changed.driving_roads(20, 10, 2, 120, 20)
                self.assertEqual(paint.call_count, original_tile_count)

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

    def test_driving_raster_is_written_only_while_idle(self):
        overlay = Overlay.__new__(Overlay)
        overlay.raster_cache_after = 1.5
        overlay.raster_cache_job = None
        overlay.raster_cache_worker = Mock()
        overlay.map_preview = overlay.catalog = overlay.road_job = None
        overlay.scene = Mock()
        overlay.scene.pending_driving_tiles = []
        overlay.scene.pending_compressed_driving_tiles = {}
        overlay.scene.retired_driving_tiles = []
        overlay.frame_job = Mock()
        overlay.pose = SimpleNamespace(speed=10)

        overlay.save_idle_map_raster(2)
        overlay.frame_job = None
        overlay.save_idle_map_raster(2)
        overlay.pose.speed = 0
        overlay.map_preview = Mock()
        overlay.save_idle_map_raster(2)
        overlay.raster_cache_worker.submit.assert_not_called()

        overlay.map_preview = None
        overlay.save_idle_map_raster(2)
        overlay.save_idle_map_raster(3)
        overlay.raster_cache_worker.submit.assert_called_once_with(overlay.scene.save_prepared_driving)

        overlay.raster_cache_job = None
        overlay.scene.pending_driving_tiles = [object()]
        overlay.raster_cache_worker.reset_mock()
        overlay.pose.speed = 5
        overlay.save_idle_map_raster(4)
        overlay.raster_cache_worker.submit.assert_not_called()
        overlay.pose.speed = 0
        overlay.save_idle_map_raster(5)
        overlay.raster_cache_worker.submit.assert_called_once_with(overlay.scene.save_prepared_driving_tiles)

        overlay.raster_cache_job = None
        overlay.raster_cache_worker.reset_mock()
        overlay.scene.retired_driving_tiles = [object()]
        overlay.pose.speed = 5
        overlay.road_job = Mock()
        overlay.save_idle_map_raster(6)
        overlay.raster_cache_worker.submit.assert_not_called()
        overlay.road_job = None
        overlay.save_idle_map_raster(6)
        overlay.raster_cache_worker.submit.assert_called_once_with(overlay.scene.compress_retired_driving_tile)

        overlay.raster_cache_job = None
        overlay.raster_cache_worker.reset_mock()
        overlay.scene.retired_driving_tiles = []
        overlay.scene.pending_driving_tiles = []
        overlay.scene.pending_compressed_driving_tiles = {"evicted": Path("unused.png")}
        overlay.save_idle_map_raster(7)
        overlay.raster_cache_worker.submit.assert_not_called()
        overlay.pose.speed = 0
        overlay.save_idle_map_raster(8)
        overlay.raster_cache_worker.submit.assert_called_once_with(overlay.scene.save_prepared_driving_tiles)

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

    def test_app_feed_rejects_modified_packages_and_keeps_core_files_out(self):
        base = AppBuild("a" * 64, 1)
        update = AppBuild(base.core, 2)
        buffer = BytesIO()
        with ZipFile(buffer, "w") as archive:
            archive.writestr(RELEASE_FILE, json.dumps(asdict(update)))
            archive.writestr("minimap_overlay.py", "pass\n")
        payload = buffer.getvalue()
        url = UPDATE_ROOT + update.bundle_name
        digest = sha256(payload).hexdigest()
        index = {"schema": 1, "app": {**asdict(update), "size": len(payload), "sha256": digest}}
        with TemporaryDirectory() as directory:
            pending = Path(directory) / "pending.zip"
            with patch("app_updates.get_bytes", return_value=json.dumps(index).encode()) as fetch:
                asset = find_update(base)
                self.assertEqual(asset, UpdateAsset(update, url, len(payload), digest))
                self.assertIsNone(find_update(update))
                self.assertIsNone(find_update(AppBuild(update.core, 3)))
                self.assertTrue(all(call.args == (UPDATE_INDEX, 4096) for call in fetch.call_args_list))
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

    def test_app_feed_uses_only_the_official_archive_path_and_requires_valid_metadata(self):
        app = {"core": "a" * 64, "version": 25, "size": 120, "sha256": "b" * 64}
        asset = parse_update_index({"schema": 1, "app": {**app, "url": "https://example.com/foreign.zip"}})
        self.assertEqual(asset.url, UPDATE_ROOT + asset.build.bundle_name)
        for changed in ({"size": True}, {"size": 200000000}, {"version": 0}, {"sha256": "invalid"}):
            with self.subTest(changed=changed), self.assertRaises(ValueError):
                parse_update_index({"schema": 1, "app": {**app, **changed}})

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
                self.assertEqual(default_profile(game), current.resolve())
                (user / "beamng.log").touch()
                self.assertEqual(default_profile(game), user.resolve())
                (current / "beamng.log").touch()
                self.assertEqual(default_profile(game), current.resolve())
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
            check.assert_called_once_with(repaired.resolve())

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
                default = user.resolve() / "Documents" / "universal-minimap" / "relay sync"
                self.assertEqual(detect_sync_folder(args, user, snapshot), default)
            settings = user / "relay-sync-location.json"
            settings.write_text(json.dumps({"installation": str(custom)}), encoding="utf-8")
            self.assertEqual(detect_sync_folder(args, user, snapshot), custom.resolve() / "relay sync")
            launcher = user / "new install"
            launcher.mkdir()
            (launcher / "Start Universal Minimap.cmd").touch()
            self.assertEqual(detect_sync_folder(args, user, launcher), launcher.resolve() / "relay sync")
            args.install_folder = launcher
            self.assertEqual(detect_sync_folder(args, user, snapshot), launcher.resolve() / "relay sync")
            args.relay_sync_folder = user / "manual override"
            self.assertEqual(detect_sync_folder(args, user, snapshot), args.relay_sync_folder.resolve())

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

    def test_level_log_poll_publishes_only_completed_state(self):
        overlay = Overlay.__new__(Overlay)
        overlay.args = SimpleNamespace(camera_port=None)
        overlay.camera = SimpleNamespace(port=29292)
        overlay.keys = SimpleNamespace(game_active=True)
        overlay.drift = SimpleNamespace(allowed=False)
        overlay.log = LevelLog(Path("fixture.log"))
        overlay.log_worker = Mock()
        overlay.wake_tick = Mock()
        overlay.log_job = None
        overlay.last_log = 0.0
        pending = Future()
        overlay.log_worker.submit.return_value = pending

        overlay.refresh_log(0.2)
        snapshot = overlay.log_worker.submit.call_args.args[1]
        self.assertIsNot(snapshot, overlay.log)
        snapshot.level, snapshot.beammp, snapshot.camera_port = "fixture", True, 29294
        overlay.refresh_log(0.4)
        self.assertEqual(overlay.log_worker.submit.call_count, 1)
        overlay.wake_tick.assert_not_called()
        self.assertEqual((overlay.log.level, overlay.log.beammp, overlay.camera.port), ("", False, 29292))

        pending.set_result(snapshot)
        overlay.log_worker.submit.return_value = Future()
        overlay.refresh_log(0.41)
        self.assertEqual((overlay.log.level, overlay.log.beammp, overlay.camera.port), ("fixture", True, 29294))
        self.assertEqual(overlay.log_worker.submit.call_count, 2)
        overlay.wake_tick.assert_called_once_with()

    def test_live_single_player_menu_state_overrides_an_outdated_log(self):
        overlay = Overlay.__new__(Overlay)
        overlay.args = SimpleNamespace(demo=False, camera_port=None)
        overlay.camera = Mock(port=29292)
        overlay.log = SimpleNamespace(level="fixture", beammp=False, menu_open=True, ui_route="pause", identity=1,
                                      camera_port=29292, read=Mock())
        overlay.refresh_log = Mock()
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
            floats[0] = 14
            sender.sendto(MOTION_PACKET.pack(b"BNG1", *floats), address)
            sender.sendto(b"other protocol", address)
            deadline = monotonic() + 1
            sample = None
            while monotonic() < deadline:
                sample = receiver.latest()
                if sample is not None and sample.pose.x == 14:
                    break
                sleep(0.002)
            self.assertIsNotNone(sample)
            pose = sample.pose
            self.assertEqual((pose.x, pose.y, pose.z, pose.speed), (14, 12, 13, 13))
            self.assertLessEqual(sample.received_at, perf_counter())
            self.assertIsNone(receiver.latest())
            self.assertAlmostEqual(pose.heading, -math.pi / 2)
            floats[14] = 0
            self.assertAlmostEqual(decode_motion(MOTION_PACKET.pack(b"BNG1", *floats)).heading, math.pi)
            floats[14] = math.pi
            self.assertAlmostEqual(decode_motion(MOTION_PACKET.pack(b"BNG1", *floats)).heading, 0, places=6)
            floats[0] = float("nan")
            self.assertIsNone(decode_motion(MOTION_PACKET.pack(b"BNG1", *floats)))
            receiver.close()
            rebound = MotionReceiver(address[1])
            self.addCleanup(rebound.close)
            self.assertIsNone(receiver.latest())

    def test_motion_packet_keeps_its_pose_when_angular_velocity_is_invalid(self):
        floats = [0.0] * 21
        floats[0] = 24
        floats[11] = 1.0
        floats[17] = 4.0
        upright = decode_motion(MOTION_PACKET.pack(b"BNG1", *floats))
        self.assertEqual(upright.yaw_rate, 4.0)

        for up, rate in ((0.35, -4.0), (1.0, math.nan), (1.0, 15.0)):
            with self.subTest(up=up, rate=rate):
                floats[11], floats[17] = up, rate
                self.assertEqual(decode_motion(MOTION_PACKET.pack(b"BNG1", *floats)), replace(upright, yaw_rate=None))

    def test_native_recent_motion_does_not_consume_window_telemetry(self):
        receiver = MotionReceiver(0)
        self.addCleanup(receiver.close)
        if not receiver.supports_recent_motion:
            self.skipTest("The runtime lacks the native motion snapshot API")
        address = receiver.socket.getsockname()
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sender:
            for x in (1, 2):
                sender.sendto(MOTION_PACKET.pack(b"BNG1", x, *([0.0] * 20)), address)
        deadline = monotonic() + .5
        pair = receiver.recent_after(0)
        while pair is None and monotonic() < deadline:
            sleep(.002)
            pair = receiver.recent_after(0)
        self.assertIsNotNone(pair)
        self.assertEqual([row.pose.x for row in pair], [1, 2])
        self.assertLessEqual(pair[0].received_at, pair[1].received_at)
        self.assertEqual(receiver.latest(), pair[1])
        self.assertEqual(receiver.recent_after(0), pair)
        self.assertIsNone(receiver.recent_after(pair[1].received_at))

    def test_native_recent_motion_includes_a_reference_before_a_packet_burst(self):
        receiver = MotionReceiver(0)
        self.addCleanup(receiver.close)
        if not getattr(receiver._native_library, "minimap_motion_recent_with_history", None):
            self.skipTest("The runtime lacks native heading history")
        address = receiver.socket.getsockname()
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sender:
            sender.sendto(MOTION_PACKET.pack(b"BNG1", 1, *([0.0] * 20)), address)
            start = None
            deadline = monotonic() + .5
            while start is None and monotonic() < deadline:
                start = receiver.latest()
                if start is None:
                    sleep(.001)
            self.assertIsNotNone(start)
            sleep(.018)
            for x in (2, 3):
                sender.sendto(MOTION_PACKET.pack(b"BNG1", x, *([0.0] * 20)), address)
        samples = None
        deadline = monotonic() + .5
        while monotonic() < deadline:
            samples = receiver.recent_after(start.received_at)
            if samples is not None and samples[1].pose.x == 3:
                break
            sleep(.001)
        self.assertEqual([sample.pose.x for sample in samples], [2, 3, 1])
        self.assertEqual(receiver.latest(), samples[1])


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
            self.assertEqual(log.loading_level, "server_map_unknown")
            with log_path.open("a", encoding="utf-8") as f:
                f.write("22|I|GELua.levelLoading| Level loaded: /levels/server_map_unknown/main.level.json\n")
                f.write("23|I|GELua.mcp_server.mcp_server| MCP listening on http://127.0.0.1:29293/mcp\n")
            name = log.read()
            self.assertEqual(name, "server_map_unknown")
            self.assertEqual(log.loading_level, "")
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

    def test_startup_scan_keeps_multibyte_name_across_a_log_chunk_boundary(self):
        log = ("12|I|GELua.MPCoreNetwork.connectToServer| Connecting to server fixture\n"
               "13|I|GELua.MPConfig.setNickname| Nickname Set To: Léa\n"
               "14|I|Fixture| An unrelated log line\n").encode("utf-8")
        split = log.index("é".encode("utf-8")) + 1
        with patch("beamng_data.LOG_CHUNK", len(log) - split):
            self.assertEqual(previous_multiplayer_state(BytesIO(log), len(log)), (True, "Léa"))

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
            shared = root / "shared"
            first = load_level(root, root, "fixture", cache, shared).source_fingerprint
            archive.touch()
            self.assertEqual(load_level(root, root, "fixture", cache, shared).source_fingerprint, first)
            put_road([150, 500, 0, 8])
            self.assertNotEqual(load_level(root, root, "fixture", cache, shared).source_fingerprint, first)
            self.assertEqual(load_level(root, root, "fixture", cache).roads[0][0][-1], [150, 500, 0, 8])
            next(cache.glob("*.json.gz")).write_bytes(b"corrupted")
            self.assertEqual(load_level(root, root, "fixture", cache).roads[0][0][-1], [150, 500, 0, 8])

    def test_driving_raster_matches_pixels_and_rebuilds_when_geometry_changes(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "maps" / "fixture.json.gz"
            roads = [([(0, 0, 0, 8), (80, 40, 0, 8)], 1)]
            original = LevelData("Fixture", roads, [], [], cache_entry=(path, "fixture"))
            original.save_cache(identify_raster=True)
            scene = MapLayers(original)
            scene.prepare_driving()
            raster, _ = scene.pending_driving_cache
            scene.save_prepared_driving()
            self.assertIsNone(scene.pending_driving_cache)

            expected = scene.driving_layer.image.tobytes()
            repeat = MapLayers(LevelData(**read_cache(path, "fixture", identify_raster=True),
                                        cache_entry=original.cache_entry))
            with patch.object(repeat, "paint_roads", side_effect=AssertionError("Redrew a cached raster")):
                repeat.prepare_driving()
            self.assertEqual(repeat.driving_layer.image.tobytes(), expected)
            self.assertIsNone(repeat.pending_driving_cache)

            changed = LevelData("Fixture", [([(0, 0, 0, 8), (80, 40, 0, 8)], 0.15)], [], [],
                                cache_entry=original.cache_entry)
            changed.save_cache(identify_raster=True)
            updated = MapLayers(changed)
            updated.prepare_driving()
            self.assertEqual(updated.driving_layer.image.size, scene.driving_layer.image.size)
            self.assertNotEqual(updated.driving_layer.image.tobytes(), expected)
            updated.save_prepared_driving()
            raster.write_bytes(raster.read_bytes()[:-5])

            recovered = MapLayers(changed)
            recovered.prepare_driving()
            self.assertIsNotNone(recovered.pending_driving_cache)
            self.assertEqual(recovered.driving_layer.image.tobytes(), updated.driving_layer.image.tobytes())

    def test_atlas_reads_existing_deflate_and_checks_windows_encoded_pixels(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "fixture.atlas"
            size = 8, 32
            pixels = bytes(range(256)) * 4
            digest = sha256(b"geometry").digest()
            with patch("map_cache.xpress_api", return_value=None):
                write_raster(path, digest, pixels)
            self.assertTrue(path.read_bytes().startswith(RASTER_MAGIC))
            self.assertEqual(read_raster(path, digest, size), pixels)
            if xpress_api("Compress") is None:
                return
            write_raster(path, digest, pixels)
            encoded = path.read_bytes()
            self.assertTrue(encoded.startswith(RASTER_XPRESS_MAGIC))
            self.assertEqual(read_raster(path, digest, size), pixels)
            self.assertIsNone(read_raster(path, digest, (size[0] * 2, size[1])))
            with patch("map_cache.xpress_api", return_value=None):
                self.assertIsNone(read_raster(path, digest, size))
            path.write_bytes(encoded[:-1] + bytes([encoded[-1] ^ 1]))
            self.assertIsNone(read_raster(path, digest, size))

    def test_driving_tile_codecs_keep_exact_pixels_and_fall_back_to_existing_png(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "fixture.png"
            image = Image.new("RGB", (24, 16), "#436d37")
            ImageDraw.Draw(image).line((0, 0, 23, 15), fill="#d1bb81", width=2)
            with patch("map_cache.xpress_api", return_value=None):
                write_driving_tiles([(path, image)])
            self.assertTrue(path.read_bytes().startswith(b"\x89PNG"))
            self.assertEqual(read_driving_tile(path, image.size).tobytes(), image.tobytes())
            if xpress_api("Compress") is None:
                return
            packed = path.with_suffix(".tile")
            write_driving_tiles([(path, image)])
            original = packed.read_bytes()
            self.assertTrue(original.startswith(DRIVING_TILE_XPRESS))
            self.assertEqual(read_driving_tile(path, image.size).tobytes(), image.tobytes())
            self.assertIsNone(read_driving_tile(path, (16, 24)))
            packed.write_bytes(original[:-3])
            self.assertEqual(read_driving_tile(path, image.size).tobytes(), image.tobytes())
            path.unlink()
            self.assertIsNone(read_driving_tile(path, image.size))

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
        editor.waypoint_buttons = {name: Mock() for name in ("move", "insert", "remove")}
        editor.move_history = []
        editor.loop_button, editor.undo_button, editor.clear_button = Mock(), Mock(), Mock()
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

        cache = PreviewRoadCache()
        with patch("render.draw_backdrop", wraps=draw_backdrop) as backdrop:
            first = draw_preview(draw_map, (1024, 640), scene, plan, True, center, radius, road_cache=cache)
            edited = draw_preview(draw_map, (1024, 640), scene, plan, False, center, radius,
                                  selected_waypoint=0, road_cache=cache)
            shown_again = draw_preview(draw_map, (1024, 640), scene, plan, True, center, radius, road_cache=cache)
            backdrop.assert_called_once()
        self.assertNotEqual(first.tobytes(), edited.tobytes())
        self.assertEqual(first.tobytes(), shown_again.tobytes())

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

    def test_cancelled_preview_skips_route_drawing_and_restores_worker_priority(self):
        cancelled = Event()
        draw = Mock()
        cache = Mock()
        cache.backdrop.side_effect = lambda *_: cancelled.set()
        with patch("map_preview.set_worker_background") as priority:
            frame = draw_preview_frame(draw, (400, 240), None, None, True, (0, 0), 120,
                                       native=True, background=True, road_cache=cache, cancelled=cancelled)
        self.assertIsNone(frame)
        cache.backdrop.assert_called_once()
        draw.assert_not_called()
        self.assertEqual([entry.args for entry in priority.call_args_list], [(True,), (False,)])

    def test_waypoint_selection_patches_match_full_redraw_with_overlaps_and_edges(self):
        size, center, zoom, padding = (400, 240), (0, 0), 120, 60
        points = [(0.65, 0.75, 0), (3.4, 0.25, 0), (265.25, 5.6, 0), (400, 0, 0)]
        points += [(60 + i * 4, 35, 0) for i in range(46)]
        plan = road_plan(points, tuple((*point, 8) for point in points))
        scene = MapLayers(LevelData("Fixture", [([(-130, 2, 0, 8), (160, 6, 0, 8)], 1)], [], []))
        cache = PreviewRoadCache()
        image = draw_preview(draw_map, size, scene, plan, False, center, zoom, padding=padding,
                             road_cache=cache, edit=True)
        uploaded = image.copy()
        # Include overlapping markers, a partially clipped marker, outside the texture, and a two-digit label.
        for index in (0, 1, 2, 3, 49, None):
            frame = cache.editor_frame
            for bounds, pixels in frame.select(index):
                left, top, right, bottom = bounds
                patch_image = Image.frombytes("RGB", (right - left, bottom - top), pixels, "raw", "BGRX")
                uploaded.paste(patch_image, (left, top))
            expected = draw_preview(draw_map, size, scene, plan, False, center, zoom, padding=padding,
                                    road_cache=cache, selected_waypoint=index)
            self.assertEqual(uploaded.tobytes(), expected.tobytes(), index)
            self.assertEqual(image.tobytes(), expected.tobytes(), index)

    def test_editor_route_geometry_patch_preserves_crossings_and_pin_pixels(self):
        size, center, zoom, padding = (620, 380), (0, 0), 120, 60
        scene = MapLayers(LevelData("Fixture", [([(-140, 2, 0, 9), (130, 6, 0, 9)], 1)],
                                    [(8.8, -27.6, "Crossroad"), (-33.5, 23.4, "Junction")], []))
        line = tuple((84 * math.sin(i / 87), 61 * math.cos(i / 22), 0, 8) for i in range(1201))
        shifted = tuple((x + 8 * math.sin(i * math.pi / 65), y + 7, z, w)
                        for i, (x, y, z, w) in enumerate(line[500:566]))
        edited = line[:500] + shifted + line[566:]
        inserted = edited[:549] + ((edited[548][0] + 2, edited[548][1] + 1, 0, 8),) + edited[549:]
        deleted = inserted[:501] + inserted[535:]
        cache = PreviewRoadCache()
        first = road_plan(list(line[::50]), line)
        previous, pixels = draw_preview_frame(draw_map, size, scene, first, False, center, zoom, padding=padding,
                                              selected_waypoint=10, road_cache=cache, native=True, edit=True)
        uploaded = Image.frombytes("RGB", previous.size, pixels, "raw", "BGRX")
        for changed in (edited, inserted, deleted, line):
            plan = road_plan(list(changed[::50]), changed)
            image, patch = draw_preview_frame(draw_map, size, scene, plan, False, center, zoom, padding=padding,
                                              road_cache=cache, native=True, edit=True)
            self.assertIsInstance(patch, PreviewTexturePatch)
            self.assertIs(patch.source, previous)
            for bounds, data in patch.pixels:
                left, top, right, bottom = bounds
                uploaded.paste(Image.frombytes("RGB", (right - left, bottom - top), data, "raw", "BGRX"), (left, top))
            expected = draw_preview(draw_map, size, scene, plan, False, center, zoom, padding=padding,
                                    road_cache=cache)
            self.assertEqual(image.tobytes(), expected.tobytes())
            self.assertEqual(uploaded.tobytes(), expected.tobytes())
            previous = image

    def test_large_preview_rejects_texture_bytes_from_a_replaced_frame(self):
        old = Image.new("RGB", (8, 8), "black")
        current = Image.new("RGB", (8, 8), "white")
        completed, replacement = Future(), Future()
        completed.set_result(old.tobytes("raw", "BGRX"))
        preview = MapPreview.__new__(MapPreview)
        preview.native = Mock(spec=NativePreview)
        preview.native.can_present.return_value = False
        preview.frame = current
        preview.frame_pixels = None
        preview.texture_job = old, completed
        preview.worker = Mock()
        preview.worker.submit.return_value = replacement

        preview.prepare_native_pixels()
        self.assertIsNone(preview.frame_pixels)
        self.assertIs(preview.texture_job[0], current)
        render, raw, layout = preview.worker.submit.call_args.args
        replacement.set_result(render(raw, layout))

        preview.prepare_native_pixels()
        self.assertIsNone(preview.texture_job)
        self.assertEqual(preview.frame_pixels, current.tobytes("raw", "BGRX"))

    def test_native_preview_reuses_only_the_same_map_route_revision_and_view(self):
        with patch("map_preview.tk.Frame") as widget:
            widget.return_value.bindtags.return_value = ("surface", "Frame")
            surface = NativePreview(Mock(), retain_previous=True)
        surface.target = Mock()
        surface.target.bitmap.side_effect = (11, 12, 13)
        saved, near, revised = (Image.new("RGB", (20, 16), color) for color in ("navy", "blue", "red"))
        scene = object()
        initial = MapViewport((14, 10), (-400, 8), 160)
        zoomed = replace(initial, zoom=130)
        saved_key = initial, scene, 4
        zoomed_key = zoomed, scene, 4
        preview = MapPreview.__new__(MapPreview)
        preview.native, preview.rendered = surface, None
        preview.recent_frames, preview.zoom_frames = deque(maxlen=1), deque()
        preview.use_frame(saved_key, saved)
        surface.update_bitmap(saved, saved.tobytes("raw", "BGRX"))
        preview.use_frame(zoomed_key, near)
        surface.update_bitmap(near, near.tobytes("raw", "BGRX"))
        for different in ((initial, object(), 4), (initial, scene, 5),
                          (replace(initial, center=(-399, 8)), scene, 4),
                          (replace(initial, size=(20, 10)), scene, 4)):
            self.assertFalse(preview.reuse_frame(different))
            self.assertIs(preview.frame, near)
        self.assertTrue(preview.reuse_frame(saved_key))
        self.assertIs(preview.frame, saved)
        self.assertIsNone(preview.frame_pixels)
        surface.update_bitmap(saved, None)
        self.assertEqual(surface.bitmap, 11)
        self.assertEqual(surface.target.bitmap.call_count, 2)
        self.assertTrue(surface.can_present(near))

        surface.target.drop.reset_mock()
        preview.use_frame((initial, scene, 5), revised)
        surface.update_bitmap(revised, revised.tobytes("raw", "BGRX"))
        self.assertFalse(surface.can_present(near))
        surface.target.drop.assert_called_once_with(12)
        preview.reuse_frame(saved_key)
        self.assertIs(preview.frame, revised)

    def test_software_preview_refills_the_spare_and_preserves_the_current_texture_on_failure(self):
        with patch("map_preview.tk.Frame") as widget:
            widget.return_value.bindtags.return_value = ("surface", "Frame")
            surface = NativePreview(Mock(), software=True, retain_previous=True)
        surface.target = Mock()
        surface.target.bitmap.side_effect = (11, 12, 13)
        first, second, third, fourth = (
            Image.new("RGB", (6, 4), color) for color in ("navy", "blue", "red", "orange")
        )
        for image in (first, second, third):
            surface.update_bitmap(image, image.tobytes("raw", "BGRX"))
        self.assertEqual(surface.bitmap, 11)
        self.assertEqual(surface.previous, (second, 12))
        self.assertFalse(surface.can_present(first))
        surface.target.write_bitmap.assert_called_once_with(11, (0, 0, 6, 4), third.tobytes("raw", "BGRX"))

        surface.target.drop.reset_mock()
        surface.target.write_bitmap.side_effect = OSError("fixture target cannot refill")
        surface.update_bitmap(fourth, fourth.tobytes("raw", "BGRX"))
        self.assertIs(surface.source, fourth)
        self.assertEqual(surface.bitmap, 13)
        self.assertEqual(surface.previous, (third, 11))
        self.assertFalse(surface.can_present(second))
        surface.target.drop.assert_called_once_with(12)

    def test_software_hud_rotation_headroom_recovers_only_after_smooth_presentations(self):
        with patch("map_preview.tk.Frame") as widget:
            widget.return_value.bindtags.return_value = ("surface", "Frame")
            surface = SoftwareDrivingSurface(Mock())
        surface.target = Mock()
        surface.visible = True
        image = Image.new("RGB", (320, 280))
        view = DrivingViewport((248, 208), (0, 0), 2, 0)
        pose = Pose(0, 0, 0, 35, 0)

        with patch("map_preview.perf_counter") as clock:
            def present(index, instant):
                clock.return_value = instant
                surface.present_driving(view, image, b"pixels", (-36 + index / 100, -36), (120, 100), pose)

            for index in range(30):
                present(index, index / 100)
            self.assertFalse(surface.has_rotation_headroom())
            for index in range(30, 50):
                present(index, index / 100)
            self.assertTrue(surface.has_rotation_headroom())
            present(50, 0.52)
            self.assertFalse(surface.has_rotation_headroom())
            for index in range(51, 94):
                present(index, (index + 2) / 100)
            self.assertTrue(surface.has_rotation_headroom())

    def test_composited_hud_retries_new_pixels_at_the_same_position(self):
        with patch("map_preview.tk.Frame") as widget:
            widget.return_value.bindtags.return_value = ("surface", "Frame")
            surface = SoftwareDrivingSurface(Mock())
        target = surface.target = Mock(retain_contents=False)
        target.ready.side_effect = (True, False, True, True)
        target.end.side_effect = (True, False, True)
        surface.composited = surface.visible = True
        view = DrivingViewport((248, 208), (0, 0), 2, 0)
        pose = Pose(0, 0, 0, 0, 0)
        previous, current = [Image.new("RGB", (320, 280), color) for color in ("blue", "green")]
        position, player = (-36, -36), (124, 104)

        surface.present_driving(view, previous, b"old pixels", position, player, pose)
        first_stamp, first_time = surface.last_draw, surface.last_presented
        surface.present_driving(view, current, b"new pixels", position, player, pose)
        self.assertIs(surface.source, previous)
        self.assertFalse(surface.pending_bitmap)
        self.assertIs(surface.last_presented, first_time)
        target.write_bitmap.assert_not_called()

        surface.present_driving(view, current, b"new pixels", position, player, pose)
        self.assertTrue(surface.pending_bitmap)
        self.assertIs(surface.last_presented, first_time)
        target.write_bitmap.assert_called_once_with(surface.bitmap, (0, 0, 320, 280), b"new pixels")
        surface.present_driving(view, current, None, position, player, pose)
        self.assertFalse(surface.pending_bitmap)
        self.assertEqual(surface.last_draw, first_stamp)
        self.assertGreater(surface.last_presented, first_time)
        target.write_bitmap.assert_called_once()

    def test_hud_keeps_the_latest_bitmap_bytes_until_the_target_receives_them(self):
        overlay = Overlay.__new__(Overlay)
        overlay.software_surface = Mock(source=None, visible=True)
        image = Image.new("RGB", (320, 280), "teal")
        overlay.software_frame = image, b"packed map pixels"
        view = DrivingViewport((248, 208), (0, 0), 2, 0)
        pose = Pose(0, 0, 0, 0, 0)
        position, player = (-36, -36), (124, 104)
        self.assertTrue(overlay.present_software_frame(view, position, player, pose))
        self.assertEqual(overlay.software_frame, (image, b"packed map pixels"))
        overlay.software_surface.source = image
        self.assertTrue(overlay.present_software_frame(view, position, player, pose))
        self.assertEqual(overlay.software_frame, (image, None))
        overlay.software_surface.present_driving.assert_has_calls([
            call(view, image, b"packed map pixels", position, player, pose, 1),
            call(view, image, b"packed map pixels", position, player, pose, 1),
        ])

    def test_composited_hud_treats_occlusion_as_a_normal_present_status(self):
        from windows import CompositedMapTarget

        target = CompositedMapTarget.__new__(CompositedMapTarget)
        target.composition = Mock()
        target.library = Mock()
        target._end = Mock(return_value=0)
        target.library.minimap_composition_present.side_effect = (1, 0x087A0001, 0)
        self.assertFalse(target.end())
        self.assertTrue(target.end())
        self.assertTrue(target.end())

    def test_composited_hud_recreates_a_lost_target_with_the_current_map(self):
        with patch("map_preview.tk.Frame") as widget:
            widget.return_value.bindtags.return_value = ("surface", "Frame")
            surface = SoftwareDrivingSurface(Mock())
        failed = surface.target = Mock(retain_contents=False)
        failed.ready.side_effect = OSError("fixture device lost")
        surface.composited = surface.visible = True
        current = Image.new("RGB", (320, 280), "teal")
        surface.source, surface.bitmap = current, 13
        surface.zoom_texture = current, 13
        surface.sprites["player"] = 19
        view = DrivingViewport((248, 208), (0, 0), 2, 0)
        pose = Pose(0, 0, 0, 0, 0)

        with patch("windows.HardwareMapTarget") as software, patch("windows.CompositedMapTarget") as compose:
            surface.present_driving(view, current, None, (-36, -36), (124, 104), pose)
        failed.close.assert_called_once()
        compose.assert_not_called()
        software.return_value.bitmap.assert_any_call(current.size, current.tobytes("raw", "BGRX"), alpha=False)
        self.assertIs(surface.source, current)
        self.assertFalse(surface.composited)
        self.assertFalse(surface.composition_allowed)
        self.assertIsNone(surface.zoom_texture)
        self.assertNotEqual(surface.sprites.get("player"), 19)

    def test_software_hud_repairs_speed_only_while_the_map_position_is_stable(self):
        with patch("map_preview.tk.Frame") as widget:
            widget.return_value.bindtags.return_value = ("surface", "Frame")
            surface = SoftwareDrivingSurface(Mock())
        surface.target = Mock(retain_contents=True)
        surface.has_rotation_headroom = Mock(return_value=True)
        surface.visible = True
        image = Image.new("RGB", (320, 280))
        view = DrivingViewport((248, 208), (0, 0), 2, 0)
        pose = Pose(0, 0, 0, 4, 0)
        position, player = (-36, -36), (124, 104)

        surface.present_driving(view, image, b"pixels", position, player, pose)
        surface.target.push_clip.assert_not_called()
        pose = replace(pose, speed=5)
        surface.present_driving(view, image, None, position, player, pose)
        surface.target.push_clip.assert_called_once_with((170, 172, 248, 208))
        surface.target.push_clip.reset_mock()

        pose = replace(pose, speed=6)
        surface.has_rotation_headroom.return_value = False
        surface.present_driving(view, image, None, position, player, pose)
        surface.target.push_clip.assert_not_called()

        surface.has_rotation_headroom.return_value = True
        surface.present_driving(view, image, None, (-37, -36), player, pose)
        surface.target.push_clip.assert_not_called()

        surface.present_driving(view, image, None, position, player, pose, 1.1)
        surface.present_driving(view, image, None, position, player, replace(pose, speed=7), 1.1)
        surface.target.push_clip.assert_not_called()

    def test_selecting_a_waypoint_invalidates_a_cached_zoom_view(self):
        preview = MapPreview.__new__(MapPreview)
        image, plan = object(), object()
        frame = Mock(image=image, selection=1)
        frame.select.return_value = (((1, 2, 3, 4), b"marker pixels"),)
        preview.native = Mock(source=image, bitmap=17)
        preview.road_cache = SimpleNamespace(editor_frame=frame, editor_route=plan, editor_guide=False)
        preview.editor = SimpleNamespace(move_index=2, off_map=False)
        preview.view = SimpleNamespace(drift_guidance=False)
        preview.frame, preview.job = image, None
        preview.rendered, preview.route_generation = (object(), object(), 4), 4
        preview.recent_frames = deque([object()], maxlen=1)
        self.assertTrue(preview.update_waypoint_selection(plan))
        self.assertFalse(preview.recent_frames)
        self.assertEqual(preview.route_generation, 4)
        preview.native.patch_bitmap.assert_called_once_with((((1, 2, 3, 4), b"marker pixels"),))

    def test_closing_the_large_preview_returns_to_the_same_relay_route(self):
        overlay = Overlay.__new__(Overlay)
        overlay.map_preview, overlay.level = None, "fixture"
        overlay.software_surface = overlay.startup_notice = None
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
        overlay.pose_received_at = None
        overlay.pose_heading_history = deque(maxlen=12)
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

    def test_modifier_zoom_checks_the_foreground_only_for_real_wheel_input(self):
        window = ZoomKeys.__new__(ZoomKeys)
        window.menu_open = False
        window.game_in_front = Mock(return_value=True)
        window.key_down = Mock(return_value=False)
        window.zoom = Mock()
        window.controls = SimpleNamespace(DefSubclassProc=Mock(return_value=51))

        def dispatch():
            self.assertEqual(window.message(7, 0xFF, 0, 2, 1, 0), 51)

        buttons = 0
        def raw_data(_input, _command, payload, _size, _header_size):
            cast(payload, POINTER(RawInput)).contents.mouse.buttons = buttons
            return len(bytes(RawInput()))

        window.user32 = SimpleNamespace(GetRawInputData=Mock(side_effect=raw_data))
        dispatch()
        window.game_in_front.assert_not_called()
        window.user32.GetRawInputData.assert_not_called()

        window.key_down.return_value = True
        dispatch()
        window.game_in_front.assert_not_called()
        window.user32.GetRawInputData.assert_called_once()

        buttons = 0x0400 | ((-120 & 0xFFFF) << 16)
        dispatch()
        window.game_in_front.assert_called_once()
        window.zoom.assert_called_once_with(-1)

        buttons = 0x0400 | (120 << 16)
        window.game_in_front.return_value = False
        dispatch()
        self.assertEqual(window.game_in_front.call_count, 2)
        window.zoom.assert_called_once_with(-1)

        window.game_in_front.return_value = True
        dispatch()
        self.assertEqual(window.zoom.call_args_list, [call(-1), call(1)])

        buttons = 0x0400
        dispatch()
        self.assertEqual(window.game_in_front.call_count, 3)
        window.menu_open = True
        buttons = 0x0400 | (120 << 16)
        dispatch()
        self.assertEqual(window.game_in_front.call_count, 3)
        self.assertEqual(window.zoom.call_count, 2)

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

    def test_route_editor_prepares_roads_once_and_discards_stale_completion(self):
        first = MapLayers(LevelData("First", [([(0, 0, 0, 8), (50, 0, 0, 8)], 1)], [], []))
        second = MapLayers(LevelData("Second", [([(0, 0, 0, 8), (100, 0, 0, 8)], 1)], [], []))
        old, current = Future(), Future()
        worker = Mock()
        worker.submit.side_effect = (old, current)
        editor = DriftEditor.__new__(DriftEditor)
        editor.view = SimpleNamespace(worker=worker, root=Mock())
        editor.scene, editor.graph, editor.graph_job = first, None, None
        editor.surface, editor.draft, editor.preview = Mock(), Route(), Plan([], [], 0)
        editor.selected, editor.saved, editor.refresh = "", {}, Mock()
        self.assertIsNone(editor.graph_for_scene())
        stale = editor.graph_job
        self.assertIsNone(editor.graph_for_scene())
        self.assertEqual(worker.submit.call_count, 1)
        editor.scene = second
        self.assertIsNone(editor.graph_for_scene())
        next_job = editor.graph_job
        self.assertTrue(old.cancelled())
        editor.finish_graph(stale)
        self.assertIsNone(editor.graph)
        graph = RoadGraph(second.level.roads)
        current.set_result(graph)
        editor.finish_graph(next_job)
        self.assertIs(editor.graph_for_scene(), graph)
        editor.refresh.assert_called_once_with(prefix=editor.preview)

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

    def test_insert_waypoint_keeps_earlier_and_later_legs(self):
        pins = ((0, 0, 4), (40, 0, 4), (80, 0, 4), (120, 0, 4))
        line = ((*pins[0], 8), (17, 2, 4, 8), (*pins[1], 8), (*pins[2], 8), (97, 3, 4, 8), (*pins[3], 8))
        route = Route(pins, line=line, vertices=(0, 2, 3, 5), title="Original")
        roads = RoadGraph([([(0, 0, 4, 8), (120, 0, 4, 8)], 1)])
        before = plan_route(route, roads)
        draft, result = insert_waypoint(route, before, 2, (57, 1, 4), roads, 10)
        self.assertFalse(result.issue)
        self.assertEqual(draft.points, (*pins[:2], (57, 1, 4), *pins[2:]))
        self.assertEqual(result.line[:result.vertices[1] + 1], line[:3])
        self.assertEqual(result.line[result.vertices[3]:], line[3:])
        self.assertEqual(route.line, line)

    def test_remove_waypoint_keeps_existing_path_and_rotates_loop_start(self):
        pins = ((0, 0, 4), (40, 0, 4), (40, 40, 4), (0, 40, 4))
        line = ((*pins[0], 8), (19, 2, 4, 8), (*pins[1], 8), (*pins[2], 8), (*pins[3], 8), (*pins[0], 8))
        loop = Route(pins, loop=True, line=line, vertices=(0, 2, 3, 4))
        preview = plan_route(loop, None)
        middle, unpinned = remove_waypoint(loop, preview, 1, None)
        self.assertEqual(middle.points, (pins[0], *pins[2:]))
        self.assertEqual(unpinned.line, line)
        self.assertEqual(unpinned.vertices, (0, 3, 4))
        rotated, result = remove_waypoint(loop, preview, 0, None)
        self.assertEqual(asdict(rotated)["points"], pins[1:])
        self.assertEqual(result.line, (*line[2:], *line[1:3]))
        self.assertEqual(result.line[0], result.line[-1])

    def test_saved_teleports_round_trip_and_are_map_scoped(self):
        with TemporaryDirectory() as folder:
            store = TeleportStore(Path(folder))
            pin = store.add("italy", "Runway", (102.5, -250, 80), .25)
            self.assertEqual(TeleportStore(Path(folder)).load("italy"), [pin])
            self.assertEqual(store.load("west_coast_usa"), [])
            store.add("west_coast_usa", "Runway", (90, -15, 27), .32)
            with self.assertRaisesRegex(ValueError, "already uses"):
                store.add("italy", "runway", (0, 0, 0), 0)
            self.assertEqual(store.load("italy"), [pin])

    def test_relay_offline_presence_and_automatic_live_positions(self):
        with patch("relay_link.ThreadPoolExecutor") as executor, patch("relay_link.request_live") as api:
            def immediate(work, *args, **kwargs):
                future = Future()
                future.set_result(work(*args, **kwargs))
                return future

            executor.return_value.submit.side_effect = immediate
            api.side_effect = lambda path, **_: {"players": []} if path == PLAYERS else {"ok": True}
            live = RelayLive()
            live.tick(0)
            initial = {"session_id": live.presence_id, "mode": "offline"}
            api.assert_called_once_with(PRESENCE, token=None, body=initial)
            api.reset_mock()
            live.account_changed(SimpleNamespace(token="fixture"), True)
            live.set_map(("italy", "d" * 64), Pose(1, 2, 3, 10, math.pi))
            live.tick(1)
            self.assertNotEqual(live.presence_id, initial["session_id"])
            live.tick(2)
            session = live.session
            queued = live.stopped
            self.assertEqual(api.call_args_list, [
                call(PRESENCE, token="fixture", body={"mode": "linked", "session_id": live.presence_id}),
                call(PLAYERS, token="fixture", query={"map": "italy", "fingerprint": "d" * 64}),
                call(LIVE_HEARTBEAT, token="fixture", body={"session_id": session, "map_id": "italy",
                     "fingerprint": "d" * 64, "x": 1, "y": 2, "heading": 180}),
                call(PLAYERS, token="fixture", query={"map": "italy", "fingerprint": "d" * 64})])
            self.assertTrue(live.published)
            api.reset_mock()
            live.set_map(("west_coast_usa", None), Pose(20, 30, 4, 0, 0))
            api.assert_called_once_with(LIVE_CLEAR, token="fixture", body={"session_id": session})
            self.assertFalse(live.published)
            self.assertIsNone(live.session)
            self.assertTrue(queued.is_set())
            live.tick(3)
            self.assertNotEqual(live.session, session)
            self.assertEqual(api.call_args_list[-2].kwargs["body"]["map_id"], "west_coast_usa")
            api.reset_mock()
            exchange_locations("fixture", ("italy", "d" * 64), Pose(1, 2, 3, 10, 0), session, queued, True)
            api.assert_not_called()
            live.account_changed(SimpleNamespace(token="fixture"), False)
            api.reset_mock()
            live.tick(4)
            api.assert_called_once_with(PRESENCE, token=None, body={"mode": "offline", "session_id": live.presence_id})

    def test_live_player_queries_use_exact_scope_and_sanitize_markers(self):
        with patch("relay_link.request_live") as api:
            api.side_effect = [{"ok": True}, {"players": [
                {"player_id": "a" * 32, "nickname": "Driver", "x": -2, "y": 3},
                {"player_id": "b" * 32, "nickname": "Bad", "x": "5", "y": 0}]}]
            pose = Pose(0, 0, 0, 0, 0)
            self.assertEqual(exchange_locations("fixture", ("italy", None), pose, "e" * 32, Event(), True),
                             ((("a" * 32, "Driver", -2, 3),), True))
            self.assertEqual(api.call_args, call(PLAYERS, token="fixture", query={"map": "italy"}))

    def test_generated_guest_names_shorten_and_labels_clear_all_markers(self):
        names = ["Guest0008712389", "guest 87654321", "Guest123", "Guest driver"]
        payload = {"players": [{"player_id": f"{i:032x}", "nickname": name, "x": 30 + i * 24, "y": 55}
                               for i, name in enumerate(names)]}
        points = [(key, name, round(x), round(y)) for key, name, x, y in live_positions(payload)]
        self.assertEqual([row[1] for row in points], ["Guest", "Guest", "Guest123", "Guest driver"])
        dots, labels = player_layout(points, (220, 110), own=(125, 55))
        self.assertEqual(len(dots), 4)
        self.assertTrue(labels)
        forbidden = [(x - 4, y - 4, x + 5, y + 5) for _, _, x, y in dots]
        forbidden.append((115, 43, 136, 68))
        for _, _, (left, top, right, bottom) in labels:
            self.assertTrue(all(right <= x or bottom <= y or left >= end_x or top >= end_y
                                for x, y, end_x, end_y in forbidden))
            forbidden.append((left, top, right, bottom))

    def test_long_waypoint_edits_finish_on_the_window_or_are_discarded_when_cancelled(self):
        editor = DriftEditor.__new__(DriftEditor)
        editor.view, editor.surface, editor.draft = Mock(), object(), Route(((0, 0, 0),))
        editor.preview = Mock(line=[None] * 4100)
        editor.details, editor.save_button, editor.apply_waypoint_edit = Mock(), Mock(), Mock()
        future = Future()
        planner = Mock()
        editor.view.worker.submit.return_value = future
        editor.edit_waypoint(planner)
        self.assertFalse(planner.called)
        self.assertTrue(editor.save_button.configure.called)
        callback = editor.view.root.after.call_args.args[1:]
        expected = (Route(((1, 0, 0),)), Plan([], [], 0.0))
        planner.return_value = expected
        future.set_result(editor.view.worker.submit.call_args.args[0]())
        callback[0](*callback[1:])
        editor.apply_waypoint_edit.assert_called_once_with(*expected)
        editor.apply_waypoint_edit.reset_mock()

        pending = Future()
        editor.view.worker.submit.return_value = pending
        editor.edit_waypoint(planner)
        callback = editor.view.root.after.call_args.args[1:]
        editor.cancel_waypoint_edit()
        callback[0](*callback[1:])
        self.assertTrue(pending.cancelled())
        editor.apply_waypoint_edit.assert_not_called()

    def test_live_positions_resume_after_online_connection_review_without_relink(self):
        uri = "https://gptrelay.tech/minimap/connections?live=" + "e" * 32
        with patch("relay_link.ThreadPoolExecutor") as executor, patch("relay_link.request_live") as api:
            def immediate(work, *args, **kwargs):
                future = Future()
                try:
                    future.set_result(work(*args, **kwargs))
                except LinkError as error:
                    future.set_exception(error)
                return future

            def response(path, **_):
                if path == PLAYERS:
                    if not approved:
                        raise LinkError("Review", status=403, verification_uri=uri)
                    return {"players": [{"player_id": "c" * 32, "nickname": "Driver", "x": 2, "y": 3}]}
                return {"ok": True}

            approved = False
            executor.return_value.submit.side_effect = immediate
            api.side_effect = response
            live = RelayLive()
            live.account_changed(SimpleNamespace(token="fixture"), True)
            live.set_map(("italy", None), Pose(1, 2, 3, 10, 0))
            live.tick(0)
            live.tick(1)
            self.assertEqual(live.review_uri, uri)
            self.assertEqual([request.args[0] for request in api.call_args_list], [PRESENCE, PLAYERS])
            self.assertFalse(live.published)
            approved = True
            live.tick(16)
            live.tick(17)
            self.assertEqual([request.args[0] for request in api.call_args_list],
                             [PRESENCE, PLAYERS, PLAYERS, LIVE_HEARTBEAT, PLAYERS])
            self.assertIsNone(live.review_uri)
            self.assertTrue(live.published)
            self.assertEqual(live.locations, (("c" * 32, "Driver", 2, 3),))

    def test_online_review_links_must_match_the_relay_device_page(self):
        uri = "https://gptrelay.tech/minimap/connections?live=" + "d" * 32
        with patch("relay_link.HTTPSConnection") as connection:
            response = connection.return_value.getresponse.return_value
            response.status = 403
            for url, expected in ((uri, uri), (uri + "&next=elsewhere", None),
                                  (uri.replace("gptrelay.tech", "gptrelay.tech.invalid"), None)):
                response.read.return_value = json.dumps({"code": "live_access_required", "verification_uri": url}).encode()
                with self.assertRaises(LinkError) as error:
                    request_live(PLAYERS, token="fixture", query={"map": "italy"})
                self.assertEqual(error.exception.status, 403)
                self.assertEqual(error.exception.verification_uri, expected)

    def test_live_player_scope_waits_for_the_loaded_map_content_fingerprint(self):
        overlay = Overlay.__new__(Overlay)
        overlay.level = "italy"
        overlay.args = SimpleNamespace(game=Path("game"), profile=Path("profile"))
        overlay.scene = SimpleNamespace(level=LevelData("Italy", [], [], [], cache_entry=(Path("cache"), "b" * 64)))
        overlay.live_map = overlay.live_map_job = None
        future = Future()
        overlay.raster_cache_worker = Mock()
        overlay.raster_cache_worker.submit.return_value = future
        self.assertIsNone(overlay.resolve_live_map())
        self.assertIsNone(overlay.resolve_live_map())
        future.set_result("c" * 64)
        self.assertEqual(overlay.resolve_live_map(), ("italy", "c" * 64))
        self.assertEqual(overlay.resolve_live_map(), ("italy", "c" * 64))
        self.assertEqual(overlay.raster_cache_worker.submit.call_count, 1)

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

    def test_preloaded_map_job_is_kept_when_the_same_level_finishes_loading(self):
        overlay = Overlay.__new__(Overlay)
        overlay.level_job = None
        overlay.worker = Mock()
        overlay.args = SimpleNamespace(game=Path("game"), profile=Path("profile"), shared_maps=None)
        overlay.data_folder, overlay.relay = Path("app"), None
        overlay.queue_level_assets("italy", preload=True)
        future = overlay.worker.submit.return_value
        overlay.queue_level_assets("italy")
        self.assertEqual(overlay.level_job, ("italy", future))
        self.assertEqual(overlay.preloaded_level, "italy")
        self.assertEqual(overlay.worker.submit.call_count, 1)
        future.cancel.assert_not_called()
        overlay.queue_level_assets("west_coast_usa", preload=True)
        future.cancel.assert_called_once()
        self.assertEqual(overlay.level_job[0], "west_coast_usa")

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


    def test_software_hud_presentation_failure_restores_the_canvas_image(self):
        overlay = Overlay.__new__(Overlay)
        image = Image.new("RGB", (8, 8), "white")
        overlay.software_frame = image, b"frame"
        presenter = overlay.software_surface = Mock(visible=True)
        presenter.present_driving.side_effect = OSError("Device lost")
        overlay.present_hud_frame = Mock()
        self.assertFalse(overlay.present_software_frame(Mock(), (0, 0), (0, 0), Mock()))
        presenter.close.assert_called_once()
        overlay.present_hud_frame.assert_called_once_with(image)
        self.assertIsNone(overlay.software_frame)
        self.assertFalse(overlay.software_presentation)

    def test_software_hud_zoom_keeps_the_player_aligned_in_the_cached_map(self):
        overlay = Overlay.__new__(Overlay)
        view = DrivingViewport((350, 300), (100, 200), 2, 0)
        pose = Pose(104, 205, 0, 30, 0)
        overlay.software_frame = Image.new("RGB", view.raster_size), None
        overlay.software_surface = Mock(visible=True)
        overlay.present_software_frame = Mock(return_value=True)
        self.assertTrue(overlay.present_cached_zoom(view, 2.7, pose))
        displayed, origin, player, displayed_pose, ratio = overlay.present_software_frame.call_args.args
        dx, dy = view.player_offset(pose)
        self.assertEqual((displayed.scale, player, displayed_pose, ratio), (2.7, (175, 150), pose, 1.35))
        self.assertAlmostEqual(origin[0] + (175 + view.padding + dx) * ratio, 175)
        self.assertAlmostEqual(origin[1] + (150 + view.padding + dy) * ratio, 150)

    def test_software_hud_zoom_out_holds_the_previous_frame_until_coverage_is_ready(self):
        overlay = Overlay.__new__(Overlay)
        view = DrivingViewport((350, 300), (100, 200), 2, 0)
        pose = Pose(104, 205, 0, 30, 0)
        overlay.software_frame = Image.new("RGB", view.raster_size), None
        overlay.software_surface = Mock(visible=True)
        overlay.present_software_frame = Mock(return_value=True)
        self.assertTrue(overlay.present_cached_zoom(view, 1.5, pose))
        overlay.present_software_frame.assert_not_called()
        overlay.software_surface.visible = False
        self.assertTrue(overlay.present_cached_zoom(view, 1.5, pose))
        self.assertIs(overlay.present_software_frame.call_args.args[0], view)
        self.assertFalse(overlay.present_cached_zoom(view, 1.5, Pose(250, 400, 0, 30, 0)))

    def test_large_preview_zoom_reuses_the_bitmap_and_releases_its_cpu_image(self):
        from map_preview import PreviewOverviewWork

        with patch("map_preview.tk.Frame") as widget:
            widget.return_value.bindtags.return_value = ("surface", "Frame")
            surface = NativePreview(Mock(), software=True, retain_previous=True)
        surface.target = Mock()
        surface.target.bitmap.side_effect = (100, 101)
        preview = MapPreview.__new__(MapPreview)
        preview.native = surface
        preview.recent_frames = deque(maxlen=1)
        preview.zoom_frames = deque(maxlen=2)
        preview.presented = preview.texture_job = None
        refinement, refinement_job = PreviewOverviewWork(), Future()
        refinement.ready.clear()
        preview.atlas_job = None, refinement_job, refinement
        view = MapViewport((340, 250), (100, 200), 160)
        near_view = replace(view, zoom=130)
        scene = object()
        far_key, near_key = (view, scene, 1), (near_view, scene, 1)
        far = Image.new("RGB", (460, 370))
        near = Image.new("RGB", far.size)
        far_image, near_image = ref(far), ref(near)
        preview.rendered, preview.frame, preview.frame_photo = far_key, far, None
        surface.update_bitmap(far, b"far")
        with patch("map_preview.PREVIEW_TEXTURE_CACHE_PIXELS", 100_000):
            preview.use_frame(near_key, near, texture=b"near")
            surface.update_bitmap(near, b"near")
            del far
            self.assertIsNone(far_image())
            self.assertIsInstance(preview.recent_frames[0][1], PreviewTextureRef)
            preview.reuse_frame(far_key)
            surface.update_bitmap(preview.frame, None)
            del near
            self.assertIsNone(near_image())
            self.assertEqual(surface.bitmap, 100)
            preview.reuse_frame(near_key)
            surface.update_bitmap(preview.frame, None)
            self.assertEqual(surface.bitmap, 101)
            self.assertEqual(surface.target.bitmap.call_count, 2)
            preview.use_tk()
        self.assertTrue(refinement.cancelled.is_set())
        self.assertTrue(refinement.ready.is_set())
        self.assertTrue(refinement_job.cancelled())
        self.assertIsNone(preview.rendered)
        self.assertIsNone(preview.frame)
        self.assertEqual(list(preview.recent_frames), [])

    def test_cached_waypoint_labels_match_full_text_at_fractional_positions(self):
        from render import draw_waypoints, map_font, waypoint_glyph

        positions = ((0, -1.3, 13.82), (9, 25.125, 28.51), (49, 31.16, 34.75))
        expected = Image.new("RGB", (80, 80), "#345348")
        actual = expected.copy()
        font = map_font()
        waypoint_glyph.cache_clear()

        for selection in (None, 9, 49, None):
            draw_waypoints(ImageDraw.Draw(expected), positions, font, selection)
            draw_waypoints(ImageDraw.Draw(actual), positions, font, selection, cache_labels=True)
            self.assertEqual(expected.tobytes(), actual.tobytes())
        self.assertEqual(waypoint_glyph.cache_info().hits, 9)

    def test_preview_reuses_a_scaled_backing_bitmap_and_releases_it_on_failure(self):
        preview = NativePreview.__new__(NativePreview)
        preview.target, preview.bitmap = Mock(), 11
        preview.atlas_bitmap = None
        preview.background = (0, 0, 0, 1)
        preview.scaled_key = preview.scaled_surface = None
        preview.scaled_supported = True
        size = (1920, 1080)
        view = MapViewport(size, (0, 0), 100)
        key = view, view, preview.bitmap, None
        projection = 1.22, 0, 0, 1.22, -135, -83
        bounds = (-135, -83, 2015, 1154)
        with patch("windows.CompatibleMapSurface") as make:
            backing = make.return_value
            backing.surface_size, backing.bitmap.value = size, 123
            self.assertEqual(preview.prepare_scaled_view(key, projection, False, None, bounds), 123)
            self.assertEqual(preview.prepare_scaled_view(key, projection, False, None, bounds), 123)
            backing.compose.assert_called_once()
            backing.compose.side_effect = OSError("Device unavailable")
            moved = replace(view, center=(10, 20))
            moved_key = moved, view, preview.bitmap, None
            self.assertIsNone(preview.prepare_scaled_view(moved_key, projection, False, None, bounds))
            self.assertIsNone(preview.prepare_scaled_view(moved_key, projection, False, None, bounds))
            backing.close.assert_called_once()
            make.assert_called_once()
            self.assertIsNone(preview.scaled_surface)
            self.assertIsNone(preview.scaled_key)

    def test_preview_damage_keeps_a_distant_marker_repaint_local(self):
        surface = NativePreview.__new__(NativePreview)
        size = (1920, 1080)
        old_marker, new_marker = (100, 100, 0), (1800, 900, 1.3)
        surface.last_draw = None, old_marker, None
        surface.pending_damage = []

        self.assertEqual(surface.damage_regions(size, 0, 0, 1, new_marker),
                         [(79, 79, 121, 121), (1779, 879, 1821, 921)])
        self.assertEqual(surface.damage_regions(size, 0, 0, 1, (103, 97, 0)),
                         [(79, 76, 124, 121)])
        surface.pending_damage = [(3, 3, 6, 6)]
        self.assertEqual(surface.damage_regions(size, -40, -40, 1, old_marker), [])

    def test_editor_image_stays_readable_until_the_navigating_worker_finishes(self):
        preview = MapPreview.__new__(MapPreview)
        view = MapViewport((1600, 1200), (10, 20), 100)
        scene = object()
        image = Image.new("RGB", (1800, 1400))
        preview.rendered, preview.frame = (view, scene, 1), image
        preview.road_cache = SimpleNamespace(editor_frame=SimpleNamespace(image=image, reuse_source=None))
        preview.native = SimpleNamespace(target=object(), source=image)
        preview.recent_frames = deque([(preview.rendered, image, None)])
        preview.texture_job = None
        reader = Future()
        preview.zoom_job = image, view, reader
        edit = view, scene, 2

        self.assertIsNone(preview.hand_off_editor_image(edit))
        self.assertIs(preview.frame, image)
        self.assertIs(preview.native.source, image)
        reader.set_result(None)
        self.assertIsNone(preview.hand_off_editor_image((replace(view, zoom=85), scene, 2)))
        reservation = preview.hand_off_editor_image(edit)
        self.assertIsInstance(reservation, PreviewTextureRef)
        self.assertIs(preview.frame, reservation)
        self.assertIs(preview.native.source, reservation)
        self.assertIs(preview.road_cache.editor_frame.image, image)
        self.assertFalse(preview.recent_frames)

    def test_route_sampling_chooses_the_first_vertex_at_a_repeated_distance(self):
        line = ((0, 0, 0, 6), (3.5, 0, 7, 8), (3.5, 0, 15, 12), (7, 0, 14, 6), (14, 0, 28, 6))
        points, length = sample(line)

        self.assertEqual(length, 14)
        self.assertEqual(points, [line[0], line[1], line[3], (10.5, 0, 21, 6), line[-1]])

    def test_native_preview_layers_match_the_existing_masked_paste(self):
        from random import Random

        import native_raster
        from render import Layer

        if native_raster._compose is None:
            self.skipTest("optional native layer compositor unavailable")
        rng = Random(183)
        source = Image.frombytes("RGBA", (79, 103), rng.randbytes(79 * 103 * 4))
        source.paste((105, 119, 124, 255), (0, 0, 79, 42))
        source.paste((0, 0, 0, 0), (0, 65, 79, 103))
        layer = Layer(source, 0, 0, 1)
        parts = [((519, 421), (0.25, 0.75, 77.5, 100.5), (39, 4)),
                 ((213, 111), (1.5, 9.25, 75.25, 99.5), (97, 100))]
        background = Image.frombytes("RGB", (563, 439), rng.randbytes(563 * 439 * 3))
        expected = background.copy()
        for area in parts:
            layer.paint_resized(expected, *area)

        pixels = native_raster.pack_pixels(background, "RGBX")
        span = background.width * 4
        rows = (pixels[start:start + span] for start in range(0, len(pixels), span))
        actual = native_raster.compose_north_up(background.size, [(layer.image, area) for area in parts], rows)
        self.assertIsNotNone(actual)
        self.assertEqual(actual.tobytes(), expected.tobytes())

    def test_north_up_grid_buffer_matches_pillow_lines_at_fractional_centers(self):
        from render import PAPER, preview_grid_rows

        size = (319, 265)
        bounds = (39, 15, 86, 170)
        cropped_size = (bounds[2] - bounds[0], bounds[3] - bounds[1])
        for x, y, scale, spacing in ((-50.643, 425.99, 1.732, 100), (14.2, -7.83, 2.625, 10)):
            expected = Image.new("RGB", size, PAPER)
            paint_grid(expected, x, y, scale, 0, spacing)
            rows = preview_grid_rows(size, x, y, scale, spacing)
            actual = Image.frombytes("RGB", size, b"".join(rows), "raw", "RGBX")
            self.assertEqual(actual.tobytes(), expected.tobytes())
            rows = preview_grid_rows(size, x, y, scale, spacing, bounds)
            actual = Image.frombytes("RGB", cropped_size, b"".join(rows), "raw", "RGBX")
            self.assertEqual(actual.tobytes(), expected.crop(bounds).tobytes())

    def test_software_hud_restores_only_a_parked_detailed_zoom_and_reuses_the_native_texture(self):
        with patch("map_preview.tk.Frame") as widget:
            widget.return_value.bindtags.return_value = ("surface", "Frame")
            surface = SoftwareDrivingSurface(Mock())
        surface.target = Mock()
        surface.target.bitmap.side_effect = (11, 12)
        overlay = Overlay.__new__(Overlay)
        overlay.software_surface = surface
        overlay.software_zoom_frame = None
        overlay.software_frame_is_detailed = True
        center, rotation = (-350, 75), 0.27
        distant = DrivingViewport((284, 240), center, 1.5, rotation)
        near = replace(distant, scale=2.025)
        distant_key, near_key = ("map", "vehicle", 120), ("map", "vehicle", 88.89)
        first, second = (Image.new("RGB", distant.raster_size, color) for color in ("navy", "teal"))
        parked = Pose(*center, 32, 0, rotation)
        overlay.driving_frame, overlay.software_frame = (distant_key, distant), (first, None)
        surface.update_bitmap(first, first.tobytes("raw", "BGRX"))
        self.assertFalse(overlay.restore_software_zoom(near_key, parked, rotation))
        self.assertEqual(surface.zoom_texture[1], 11)
        surface.update_bitmap(second, second.tobytes("raw", "BGRX"))
        surface.target.write_bitmap.assert_not_called()
        overlay.driving_frame, overlay.software_frame = (near_key, near), (second, None)
        self.assertTrue(overlay.restore_software_zoom(distant_key, parked, rotation))
        self.assertIs(overlay.software_frame[0], first)
        self.assertEqual(surface.bitmap, 11)
        self.assertEqual(surface.target.bitmap.call_count, 2)
        self.assertEqual(surface.zoom_texture[1], 12)
        self.assertFalse(overlay.restore_software_zoom(("new map", "vehicle", 88.89), parked, rotation))
        self.assertIsNone(overlay.software_zoom_frame)
        surface.target.drop.assert_called_with(12)
        overlay.software_frame_is_detailed = False
        self.assertFalse(overlay.restore_software_zoom(near_key, parked, rotation))
        self.assertIsNone(surface.zoom_texture)

    def test_software_hud_refills_an_unreserved_bitmap_and_can_replace_it_on_error(self):
        with patch("map_preview.tk.Frame") as widget:
            widget.return_value.bindtags.return_value = ("surface", "Frame")
            surface = SoftwareDrivingSurface(Mock())
        surface.target = Mock()
        surface.target.bitmap.side_effect = (11, 12)
        first, second, third = [Image.new("RGB", (3, 2), color) for color in ("black", "blue", "green")]
        surface.update_bitmap(first, first.tobytes("raw", "BGRX"))
        data = second.tobytes("raw", "BGRX")
        surface.update_bitmap(second, data)
        self.assertIs(surface.source, second)
        self.assertEqual(surface.bitmap, 11)
        surface.target.write_bitmap.assert_called_once_with(11, (0, 0, 3, 2), data)
        surface.target.write_bitmap.side_effect = OSError("fixture target cannot refill")
        surface.update_bitmap(third, third.tobytes("raw", "BGRX"))
        self.assertIs(surface.source, third)
        self.assertEqual(surface.bitmap, 12)
        surface.target.drop.assert_called_with(11)


if __name__ == "__main__":
    unittest.main()

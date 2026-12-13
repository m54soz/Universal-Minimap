"""Try submitting complete DirectComposition frames on their own thread."""

from collections import OrderedDict, deque
import ctypes as ct
from ctypes import wintypes
from dataclasses import dataclass, replace
from functools import partial
import math
from os import cpu_count
from threading import Condition, Thread
from time import perf_counter
import tkinter as tk

from animated_hud import AnimatedHudTarget
from render import AnimatedDrivingMap, DrivingTextureOverlap, NativeTrail, PAPER
from region_motion_bounds import covers_motion

ZOOM_TEXTURE_LIMIT = 24 * 1024 * 1024
MOTION_POLL_SECONDS = .006
MOTION_HANDOFF_DELAY = .012
MOTION_HANDOFF_LIMIT = .085


def same_map_and_route(prior, scope):
    return prior is not None and prior[:2] == scope[:2] and prior[3:] == scope[3:]


def retainable_zoom(region):
    return (region is not None and region.grid_spacing is not None and region.overlap is None
            and bool(region.backdrop) and len(region.backdrop) + len(region.route or b"") <= ZOOM_TEXTURE_LIMIT)


@dataclass(frozen=True)
class TextureSource:
    backdrop: bytes
    route: bytes | None
    overlap: DrivingTextureOverlap | None

    def stage(self, target, region, previous):
        # Only the owning lane can scroll an existing surface. A new lane
        # stages the exact full image already retained by the overlap.
        target.stage(replace(region, backdrop=self.backdrop, route=self.route, overlap=self.overlap), previous)


@dataclass(frozen=True)
class Frame:
    scope: tuple
    region: object
    view: object
    heading: float
    speed: int
    scene: object
    trail: tuple
    motion: tuple
    revision: tuple
    texture: TextureSource | None = None

    @property
    def motion_context(self):
        return self.revision[0]

    def continue_same_packet(self, displayed):
        if self.motion_context != displayed.motion_context or self.scope != displayed.scope:
            return self
        view = displayed.view
        if self.region is not displayed.region and not self.region.covers_view(*view.center, *view.world_half_extents):
            return self
        return replace(self, view=view, heading=displayed.heading, speed=displayed.speed,
                       motion=displayed.motion, revision=displayed.revision)

    def with_recent_motion(self, samples, stamp):
        previous, latest, *history = samples
        received, orientation, camera_stamp = self.motion_context
        if received is None or camera_stamp is not None or orientation not in ("vehicle", "north"):
            return None
        elapsed = latest.received_at - received
        age = stamp - latest.received_at
        if not 0 < elapsed <= MOTION_HANDOFF_LIMIT or not 0 <= age <= .035:
            return None
        old_pose, pose = self.motion[3], latest.pose
        distance = math.dist((old_pose.x, old_pose.y, old_pose.z), (pose.x, pose.y, pose.z))
        turn = abs(math.remainder(pose.heading - old_pose.heading, math.tau))
        expected = max(old_pose.speed, pose.speed) * elapsed
        if distance > max(4, expected * 2.5 + 2) or turn > .05 + 4 * math.pi * elapsed:
            return None
        interval = self.motion[2]
        anchor = history[0] if history else None
        older = (anchor.pose, latest.received_at - anchor.received_at) if anchor is not None else None
        rate = pose.heading_rate_since(previous.pose, latest.received_at - previous.received_at, older)
        if pose.speed < .25 and abs(rate) < .1:
            return None
        projected = pose.for_display(age, rate, interval)
        rotation = projected.heading if orientation == "vehicle" else self.view.rotation
        view = replace(self.view, center=(projected.x, projected.y), rotation=rotation)
        if not self.region.covers_view(*view.center, *view.world_half_extents):
            return None
        view_rate = rate if orientation == "vehicle" else 0.0
        context = latest.received_at, orientation, None
        return replace(self, view=view, heading=projected.heading - rotation, speed=round(pose.speed * 2.236936),
                       motion=(stamp, age, interval, pose, view_rate, None),
                       revision=(context, pose, view_rate, interval))


def eligible_processors():
    kernel = ct.WinDLL("kernel32", use_last_error=True)
    kernel.GetCurrentProcess.restype = wintypes.HANDLE
    kernel.GetProcessAffinityMask.argtypes = (wintypes.HANDLE, ct.POINTER(ct.c_size_t), ct.POINTER(ct.c_size_t))
    kernel.GetProcessAffinityMask.restype = wintypes.BOOL
    process, system = ct.c_size_t(), ct.c_size_t()
    if kernel.GetProcessAffinityMask(kernel.GetCurrentProcess(), ct.byref(process), ct.byref(system)) and process.value:
        return process.value.bit_count()
    return cpu_count() or 1


def prefer_software(size, processors, software_active=False, *, expensive_route=False):
    width, height = size
    if processors <= 2 and max(size) <= 1024:
        # This size remains responsive on WARP even during dense route zooms.
        limit = 670_000 if software_active else 620_000
    elif expensive_route:
        limit = 230_400 if software_active else 160_000
    else:
        limit = 540_000 if software_active else 480_000
    return processors <= 4 and min(size) >= 64 and width * height <= limit


@dataclass(frozen=True)
class DriverChange:
    widget: tk.Frame
    lane: "PresentationLane"
    software: bool
    deadline: float


def steady_motion_limit(previous, current, interval, view):
    """Bound extra motion by recent acceleration in displayed pixels."""
    old_stamp, old_pose, old_rate = previous
    stamp, pose, rate = current
    elapsed = stamp - old_stamp
    if not .004 <= elapsed <= .105 or not .003 <= interval <= .075 or pose.speed < 1:
        return 0.
    vx, vy = pose.velocity
    old_vx, old_vy = old_pose.velocity
    displacement = (pose.x - old_pose.x - elapsed * (vx + old_vx) / 2,
                    pose.y - old_pose.y - elapsed * (vy + old_vy) / 2)
    if math.hypot(*displacement) > .15 + pose.speed * min(elapsed / 4, .009):
        return 0.
    linear = math.hypot(vx - old_vx, vy - old_vy) * view.scale
    turning = abs(rate - old_rate) * math.hypot(*view.size) / 2
    acceleration = (linear + turning) / elapsed
    # A reliable high-rate feed can still lose multiple samples to scheduling.
    # Keep the same pixel-error limit when coasting across that shorter gap.
    maximum = min(.130, max(.065, 3 * interval))
    # Use at most one screen pixel of estimated error over the extra interval.
    if acceleration:
        maximum = min(maximum, math.sqrt(2 / acceleration))
    return maximum


class CoastingPainter(AnimatedDrivingMap):
    def __init__(self):
        self.previous_sample = self.sample = self.sample_scope = None
        self.extensions = 0

    def set_frame(self, frame):
        self.motion, self.motion_revision = frame.motion, frame.revision
        stamp, age, _, pose, rate, camera_age = self.motion
        scope = (*frame.scope[:2], camera_age is not None)
        sample = stamp - age, pose, rate
        if scope != self.sample_scope or camera_age is not None:
            self.previous_sample = self.sample = None
            self.sample_scope = scope
        elif self.sample is not None and sample[0] - self.sample[0] > 1e-6:
            self.previous_sample = self.sample
        self.sample = sample

    def prediction(self, view):
        baseline = super().prediction(view)
        if self.previous_sample is None:
            return baseline
        _, age, interval, _, _, _ = self.motion
        if age > .060:
            return baseline
        stamp, vx, vy, rate, seconds = baseline
        limit = steady_motion_limit(self.previous_sample, self.sample, interval, view) - age
        if limit <= seconds + .006 or not (vx or vy or rate):
            return baseline
        region = self.region
        density = region.density
        x, y = view.center
        if not covers_motion((0, 0, *region.size), view.size,
                             ((x - region.left) * density, (region.top - y) * density),
                             (vx * density, -vy * density), view.rotation, rate, view.scale / density, limit):
            return baseline
        self.extensions += 1
        return stamp, vx, vy, rate, limit


class PresentationLane:
    def __init__(self, window, size, target_type=AnimatedHudTarget):
        self.condition = Condition()
        self.pending = self.completed = self.error = None
        self.motion_source = None
        self.stopped = False
        self.replaced = self.drawn = 0
        self.motion_updates = 0
        self.extensions = 0
        self.software = None
        self.completion_times = deque(maxlen=4096)
        self.thread = Thread(target=self.run, args=(window, size, target_type),
                             name="minimap-presentation", daemon=True)
        self.thread.start()

    def submit(self, frame):
        with self.condition:
            if self.stopped:
                return
            self.replaced += self.pending is not None
            self.pending = frame
            self.condition.notify()

    def status(self):
        with self.condition:
            return self.completed, self.error

    def set_motion_source(self, receiver):
        if receiver is not self.motion_source:
            with self.condition:
                self.motion_source = receiver
                self.condition.notify()

    def close(self):
        with self.condition:
            self.stopped = True
            self.pending = None
            self.condition.notify_all()

    def run(self, window, size, target_type):
        ole = ct.WinDLL("ole32")
        com_status = ole.CoInitializeEx(None, 0)
        painter = CoastingPainter()
        painter.target = painter.region = painter.last_prediction = None
        painter.sprites = OrderedDict()
        painter.native_trail = NativeTrail()
        last_window_frame = latest_frame = None
        latest_followed_receiver = False
        try:
            painter.target = target_type(window, size)
            self.software = painter.target.software
            while True:
                with self.condition:
                    follow_motion = self.motion_source is not None and last_window_frame is not None
                    self.condition.wait_for(lambda: self.stopped or self.pending is not None,
                                            timeout=MOTION_POLL_SECONDS if follow_motion else None)
                    if self.stopped:
                        return
                    frame, self.pending = self.pending, None
                    receiver = self.motion_source
                tracked = frame is None
                new_receiver_sample = tracked
                stamp = perf_counter()
                if tracked:
                    if receiver is None or latest_frame is None or last_window_frame is None:
                        continue
                    elapsed = stamp - last_window_frame.motion[0]
                    if elapsed > MOTION_HANDOFF_LIMIT:
                        last_window_frame = None
                        continue
                    received = latest_frame.motion_context[0]
                    if elapsed < MOTION_HANDOFF_DELAY or received is None:
                        continue
                    pair = receiver.recent_after(received)
                    frame = latest_frame.with_recent_motion(pair, stamp) if pair is not None else None
                    if frame is None:
                        continue
                    with self.condition:
                        if self.stopped or self.pending is not None or receiver is not self.motion_source:
                            continue
                else:
                    last_window_frame = frame
                    if receiver is not None and latest_frame is not None and frame.scope == latest_frame.scope:
                        received, orientation, camera = frame.motion_context
                        previous, last_orientation, last_camera = latest_frame.motion_context
                        if (latest_followed_receiver and received is not None
                                and frame.motion_context == latest_frame.motion_context):
                            frame = frame.continue_same_packet(latest_frame)
                            tracked = frame.motion is latest_frame.motion
                        elif (received is not None and previous is not None and received < previous
                              and orientation == last_orientation and camera == last_camera):
                            pair = receiver.recent_after(received)
                            current = frame.with_recent_motion(pair, stamp) if pair is not None else None
                            if current is None and frame.region is latest_frame.region:
                                continue
                            if current is not None:
                                frame = current
                                tracked = new_receiver_sample = True
                if frame.region is not painter.region:
                    if frame.texture is None:
                        painter.target.stage(frame.region, painter.region)
                    else:
                        frame.texture.stage(painter.target, frame.region, painter.region)
                    painter.region = frame.region
                    painter.last_prediction = None
                painter.set_frame(frame)
                painter.draw(frame.view, frame.heading, frame.speed, frame.scene, frame.trail)
                with self.condition:
                    self.completed = frame
                    latest_frame = frame
                    latest_followed_receiver = tracked
                    self.drawn += 1
                    self.motion_updates += new_receiver_sample
                    self.extensions = painter.extensions
                    self.completion_times.append(perf_counter())
                    self.condition.notify_all()
        except (OSError, ValueError, MemoryError) as error:
            with self.condition:
                self.error = error
                self.condition.notify_all()
        finally:
            if painter.target is not None:
                painter.target.close()
            if com_status >= 0:
                ole.CoUninitialize()


class ThreadedDrivingMap(AnimatedDrivingMap):
    def __init__(self, canvas, worker, route_worker=None):
        super().__init__(canvas, worker, route_worker)
        self.presentation = None
        self.driver_change = None
        self.texture = None
        self.motion_source = None
        self.previous_zoom = None
        self.software = False
        self.software_available = True
        self.available_cpus = eligible_processors()
        self.resize_size = None
        self.resize_since = self.retry_driver_at = 0.
        self.driver_events = deque(maxlen=32)
        self.driver_reported = False
        self.retiring = []

    def warm_target(self, size):
        if self.target is None and min(size) >= 64:
            self.software = self.software_available and prefer_software(size, self.available_cpus)
            self.presentation = self.start_driver(self.widget, size, self.software)
            self.target = self.presentation
            self.resize_size, self.resize_since = size, perf_counter()

    def start_driver(self, widget, size, software):
        lane = PresentationLane(widget.winfo_id(), size, partial(AnimatedHudTarget, software=software))
        lane.set_motion_source(self.motion_source)
        return lane

    def set_motion_source(self, receiver):
        receiver = receiver if getattr(receiver, "supports_recent_motion", False) else None
        if receiver is self.motion_source:
            return
        self.motion_source = receiver
        if self.presentation is not None:
            self.presentation.set_motion_source(receiver)
        if self.driver_change is not None:
            self.driver_change.lane.set_motion_source(receiver)

    def present(self, scope, view, pose, scene, roads, trail, route, drift_guide):
        if self.previous_zoom is not None and not same_map_and_route(self.previous_zoom[0], scope):
            self.previous_zoom = None
        if not self.disabled and self.target is None:
            self.warm_target(view.size)
        if not self.disabled:
            if self.presentation is None:
                return False
            _, error = self.presentation.status()
            if error is not None:
                self.error = error
                self.disabled = True
                self.close()
                return False
            if self.presentation.software is not None and not self.driver_reported:
                if self.software and not self.presentation.software:
                    self.software_available = False
                self.software = self.presentation.software
                self.driver_events.append(("initial", self.software, view.size, perf_counter()))
                self.driver_reported = True
            expensive_route = self.route_worker is not None and self.route_worker.is_expensive(route)
            self.advance_driver_change(scope, view, perf_counter(), expensive_route)
        return super().present(scope, view, pose, scene, roads, trail, route, drift_guide)

    def upload(self, scope, size, region):
        if self.scope != scope and same_map_and_route(self.scope, scope) and self.texture is not None:
            old = self.texture
            self.remember_zoom(self.scope, replace(self.region, backdrop=old.backdrop,
                                                   route=old.route, overlap=old.overlap))
        if region.zoom_key is None and retainable_zoom(region):
            region.zoom_key = (*scope[:2], *scope[3:]), scope[2], object()
        self.texture = TextureSource(region.backdrop, region.route, region.overlap)
        region.backdrop = b""
        region.route = region.overlap = None
        self.region, self.scope = region, scope
        self.invalidate()

    def remember_zoom(self, scope, region):
        if retainable_zoom(region):
            self.previous_zoom = scope, region

    def remember_unused_zoom(self, scope, ready_scope, job):
        if same_map_and_route(ready_scope, scope) and not job.cancelled() and job.exception() is None:
            self.remember_zoom(ready_scope, job.result())

    def reuse_zoom_texture(self, scope, view, roads):
        cached = self.previous_zoom
        if cached is None or cached[0] != scope:
            return False
        _, region = cached
        margin = 2 / region.density
        half_width, half_height = view.world_half_extents
        if (region.density < view.scale * .999
                or roads is not None and roads.grid_spacing != region.grid_spacing
                or not region.covers_view(*view.center, half_width + margin, half_height + margin)):
            return False
        self.previous_zoom = None
        self.upload(scope, view.size, region)
        return True

    def hide(self):
        super().hide()
        for widget, _ in self.retiring:
            widget.place_forget()

    @staticmethod
    def can_use(completed, scope, view):
        if completed is None:
            return False
        region = completed.region
        prior = completed.scope
        compatible = prior == scope or (prior[:2] == scope[:2] and prior[3:] == scope[3:] and
                                        region.grid_spacing is not None and region.density >= view.scale * .999)
        return compatible and region.covers_view(*view.center, *view.world_half_extents)

    def ready_for_display(self, scope, view):
        frame, _ = self.presentation.status()
        return self.can_use(frame, scope, view)

    def retained_zoom_view(self, scope, view):
        region, prior = self.region, self.scope
        if (not self.visible or region is None or prior is None or region.grid_spacing is None
                or prior == scope or prior[:2] != scope[:2] or prior[3:] != scope[3:]
                or region.density < prior[2] * .999):
            return None
        hold = replace(view, scale=prior[2])
        if region.covers_view(*hold.center, *hold.world_half_extents):
            return hold
        return None

    def draw(self, view, heading, speed, scene, trail):
        frame = Frame(self.scope, self.region, view, heading, speed, scene, tuple(trail),
                      self.motion, self.motion_revision, self.texture)
        self.presentation.submit(frame)
        if self.driver_change is not None:
            self.driver_change.lane.submit(frame)

    def advance_driver_change(self, scope, view, now, expensive_route):
        if view.size != self.resize_size:
            self.resize_size, self.resize_since = view.size, now
        desired = self.software_available and prefer_software(view.size, self.available_cpus, self.software,
                                                               expensive_route=expensive_route)
        change = self.driver_change
        if change is not None:
            frame, error = change.lane.status()
            if (error is not None or now >= change.deadline or desired != change.software
                    or change.lane.software is not None and change.lane.software != change.software):
                if change.software and change.lane.software is False:
                    self.software_available = False
                self.stop_driver_change()
                self.retry_driver_at = now + 1.
            elif (self.visible and frame is not None and frame.view.size == view.size
                  and frame.scope == scope and self.can_use(frame, scope, view)
                  and now - frame.motion[0] < .12):
                old_widget, old_lane = self.widget, self.presentation
                self.widget, self.presentation = change.widget, change.lane
                self.target = self.presentation
                self.software = change.software
                self.widget.place(x=0, y=0, relwidth=1, relheight=1)
                self.widget.lift(old_widget)
                self.retiring.append((old_widget, old_lane))
                self.widget.master.after(50, self.hide_retired_widget, old_widget, old_lane)
                old_lane.close()
                self.driver_change = None
                self.driver_events.append(("switch", self.software, view.size, now))
            self.last_draw = None
        elif (desired != self.software and self.driver_reported and self.visible and not self.retiring
              and now >= self.retry_driver_at and now - self.resize_since >= .18):
            widget = tk.Frame(self.widget.master, background=PAPER, borderwidth=0, highlightthickness=0,
                              takefocus=False)
            widget.bind("<Expose>", lambda event: self.invalidate())
            self.driver_change = DriverChange(widget, self.start_driver(widget, view.size, desired),
                                              desired, now + 2.)
            self.last_draw = None

    def hide_retired_widget(self, widget, lane):
        row = widget, lane
        if row not in self.retiring:
            return
        widget.place_forget()
        if lane.thread.is_alive():
            self.widget.master.after(50, self.hide_retired_widget, widget, lane)
        else:
            self.retiring.remove(row)
            widget.destroy()

    def stop_driver_change(self):
        change, self.driver_change = self.driver_change, None
        if change is not None:
            change.lane.close()
            self.retiring.append((change.widget, change.lane))
            self.widget.master.after(50, self.hide_retired_widget, change.widget, change.lane)

    def reset_target(self):
        self.stop_driver_change()
        retiring, self.retiring = self.retiring, []
        for widget, _ in retiring:
            widget.destroy()
        if self.presentation is not None:
            self.presentation.close()
            self.presentation = None
            self.target = None
        self.texture = None
        self.previous_zoom = None
        self.driver_reported = False
        super().reset_target()

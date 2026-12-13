"""Conservative source bounds for a compositor animation of one road region."""

import math


def motion_bounds(size, center, velocity, angle, angular_speed, scale, seconds):
    half_width, half_height = (span / (2 * scale) for span in size)
    radius = math.hypot(half_width, half_height)
    turn = angular_speed * seconds

    def extents(theta):
        cosine, sine = abs(math.cos(theta)), abs(math.sin(theta))
        return (half_width * cosine + half_height * sine, half_width * sine + half_height * cosine)

    start_x, start_y = extents(angle)
    end_x, end_y = extents(angle + turn)
    # At any interior time the nearer endpoint's orientation differs by at most
    # half the sweep. No corner can travel farther than the corresponding arc.
    arc = radius * min(math.pi, abs(turn) / 2)
    bound_x = min(radius, max(start_x, end_x) + arc)
    bound_y = min(radius, max(start_y, end_y) + arc)
    advance_x, advance_y = (speed * seconds for speed in velocity)
    stop_x, stop_y = center[0] + advance_x, center[1] + advance_y
    margin = 2  # Source pixels for the filter around the swept footprint.
    return (min(center[0], stop_x) - bound_x - margin, min(center[1], stop_y) - bound_y - margin,
            max(center[0], stop_x) + bound_x + margin, max(center[1], stop_y) + bound_y + margin)


def covers_motion(region, size, center, velocity, angle, angular_speed, scale, seconds):
    left, top, right, bottom = motion_bounds(size, center, velocity, angle, angular_speed, scale, seconds)
    return region[0] <= left and region[1] <= top and right <= region[2] and bottom <= region[3]


def compositor_motion(view, atlas_left, atlas_top, atlas_density, velocity, angular_speed):
    """Convert the driving view's Y-up world coordinates to a Y-down visual."""
    width, height = view.size
    world_x, world_y = view.center
    vx, vy = velocity
    return (width / 2 + (atlas_left - world_x) * view.scale,
            height / 2 + (world_y - atlas_top) * view.scale,
            -math.degrees(view.rotation), -vx * view.scale, vy * view.scale,
            -math.degrees(angular_speed), view.scale / atlas_density)

# SPDX-License-Identifier: GPL-3.0-or-later

"""Map the active Blender viewport and its render bounds to cache pixels."""

from contextlib import contextmanager
from dataclasses import dataclass
from math import floor, isfinite

import bpy
from bpy_extras.view3d_utils import location_3d_to_region_2d
from mathutils import Matrix


_MAX_DIMENSION = 8192
_MAX_PIXELS = 16_777_216


def matrix_rows(matrix):
    return tuple(tuple(row) for row in matrix)


@dataclass(frozen=True)
class Domain:
    # Playback coordinates use the native compositor's origin and extent.
    # A full viewport image can extend past the virtual camera display.
    width: int
    height: int
    x0: float
    y0: float
    sample_size: tuple
    view: tuple
    projection: tuple
    camera_name: str | None
    clip: tuple

    @property
    def clipped(self):
        return (self.x0, self.y0, *self.sample_size) != (0, 0, self.width, self.height)

    def render_settings(self):
        width, height = self.sample_size
        projection = self.projection
        ratio = width * projection[0][0] / (height * projection[1][1])
        return {
            "resolution_x": width, "resolution_y": height, "resolution_percentage": 100,
            "pixel_aspect_x": max(1.0, 1.0 / ratio), "pixel_aspect_y": max(1.0, ratio),
            "use_border": False, "use_crop_to_border": False,
        }


def _camera_bounds(viewport, camera):
    region, view = viewport.region, viewport.space.region_3d
    world = camera.matrix_world.normalized()
    corners = [location_3d_to_region_2d(region, view, world @ co)
               for co in camera.data.view_frame(scene=viewport.scene)]
    if any(co is None or not all(map(isfinite, co)) for co in corners):
        return None
    return (int(min(co.x for co in corners)), int(min(co.y for co in corners)),
            int(max(co.x for co in corners)), int(max(co.y for co in corners)))


def _subregion(bounds, border):
    x0, y0, x1, y1 = bounds
    return tuple(base + offset * extent for base, offset, extent in zip(
        (x0, y0, x0, y0), border, (x1 - x0, y1 - y0, x1 - x0, y1 - y0), strict=True,
    ))


def domain_for(viewport, percent):
    """Return the renderer's visible bounds and the exact cropped projection."""
    scene, space, region = viewport.scene, viewport.space, viewport.region
    camera = viewport.camera
    view = space.region_3d
    camera_view = view.view_perspective == "CAMERA"
    if (scene.render.use_multiview or space.region_quadviews or view.use_clip_planes
            or (camera_view and (camera is None or camera.type != "CAMERA"))):
        return None
    display = bounds = (0, 0, region.width, region.height)
    clip = space.clip_start, space.clip_end
    if camera_view:
        with bpy.context.temp_override(window=viewport.window, area=viewport.area, region=region):
            camera = camera.evaluated_get(bpy.context.evaluated_depsgraph_get())
            if camera.data.type not in {"PERSP", "ORTHO"}:
                return None
            display = _camera_bounds(viewport, camera)
            if display is None or min(display[2] - display[0], display[3] - display[1]) < 1:
                return None
            clip = camera.data.clip_start, camera.data.clip_end
            render = scene.render
            if render.use_border:
                bounds = _subregion(display, (
                    render.border_min_x, render.border_min_y, render.border_max_x, render.border_max_y,
                ))
            elif camera.data.show_passepartout and camera.data.passepartout_alpha == 1.0:
                bounds = display
    elif space.use_render_border:
        bounds = _subregion(bounds, (
            space.render_border_min_x, space.render_border_min_y, space.render_border_max_x, space.render_border_max_y,
        ))

    x0, y0 = max(0, floor(bounds[0])), max(0, floor(bounds[1]))
    x1, y1 = min(region.width, floor(bounds[2])), min(region.height, floor(bounds[3]))
    width, height = x1 - x0, y1 - y0
    if width < 1 or height < 1:
        return None
    # Adjacent kernels sample within the same pixel centers at this percentage.
    sample = max(4, round(width * percent / 100)), max(4, round(height * percent / 100))
    scaled_x, scaled_y = sample[0] / width, sample[1] / height
    display_width = max(1, round((display[2] - display[0]) * scaled_x))
    display_height = max(1, round((display[3] - display[1]) * scaled_y))
    if max(*sample, display_width, display_height) > _MAX_DIMENSION or sample[0] * sample[1] > _MAX_PIXELS:
        return None
    crop = Matrix.Identity(4)
    crop[0][0], crop[1][1] = region.width / width, region.height / height
    crop[0][3] = (region.width - x0 - x1) / width
    crop[1][3] = (region.height - y0 - y1) / height
    projection = crop @ view.window_matrix
    if (not all(isfinite(value) for row in projection for value in row)
            or projection[0][0] <= 0.0 or projection[1][1] <= 0.0):
        return None
    return Domain(display_width, display_height, (x0 - display[0]) * scaled_x, (y0 - display[1]) * scaled_y,
                  sample, matrix_rows(view.view_matrix), matrix_rows(projection),
                  viewport.camera.name if camera_view else None, clip)


@contextmanager
def projected_camera(scene, view, projection, camera_name, clip):
    """Give a render-only camera the viewport's linear projection."""
    original = scene.camera
    source = scene.objects.get(camera_name) if camera_name else None
    if source is not None and bpy.context.scene == scene:
        source = source.evaluated_get(bpy.context.evaluated_depsgraph_get())
    data = source.data.copy() if source else bpy.data.cameras.new("Cache Viewport Camera")
    camera = None
    try:
        data.animation_data_clear()
        data.sensor_fit = "HORIZONTAL"
        scale_x, scale_y = projection[0][0], projection[1][1]
        perspective = abs(projection[3][2]) > 0.5
        world = Matrix(view).inverted()
        if perspective:
            data.type = "PERSP"
            data.lens = data.sensor_width * scale_x / 2.0
            data.shift_x = projection[0][2] / 2.0
            data.shift_y = projection[1][2] * scale_x / (2.0 * scale_y)
            data.clip_end = clip[1]
            data.clip_start = clip[0]
        else:
            data.type = "ORTHO"
            data.ortho_scale = 2.0 / scale_x
            data.shift_x = -projection[0][3] / 2.0
            data.shift_y = -projection[1][3] * scale_x / (2.0 * scale_y)
            near = (projection[2][3] + 1.0) / projection[2][2]
            far = (projection[2][3] - 1.0) / projection[2][2]
            padding = max(0.0, 0.001 - near)
            world.translation += world.to_3x3().col[2] * padding
            data.clip_end = far + padding
            data.clip_start = near + padding
        camera = bpy.data.objects.new("Cache Viewport Camera", data)
        scene.collection.objects.link(camera)
        camera.matrix_world = world
        scene.camera = camera
        yield
    finally:
        scene.camera = original
        if camera is not None:
            bpy.data.objects.remove(camera, do_unlink=True)
        bpy.data.cameras.remove(data)

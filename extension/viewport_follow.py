# SPDX-License-Identifier: GPL-3.0-or-later

"""Track the viewport used by each opted-in Live cache."""

from dataclasses import dataclass
from time import monotonic

import bpy

from . import storage, viewport_domain


_SETTLE_SECONDS = 0.20
_watched = set()
_references = {}
_pending = {}
_geometry = {}
_muted = set()
_dirty = False


@dataclass(frozen=True, slots=True)
class Viewport:
    scene: object
    window: object
    area: object
    region: object
    space: object
    camera: object
    zoom: float
    offset: tuple
    width: int
    height: int
    key: tuple
    signature: tuple


def _candidates(windows):
    views = {}
    conflicts = set()
    for window in windows:
        scene, screen = window.scene, window.screen
        if screen is None or scene is None or scene.compositing_node_group is None:
            continue
        views.setdefault(scene, [])
        for area in screen.areas:
            if area.type != "VIEW_3D":
                continue
            space = area.spaces.active
            shading = space.shading
            if shading.type not in {"MATERIAL", "RENDERED"} or shading.use_compositor == "DISABLED":
                continue
            view = space.region_3d
            if view is None or (view.view_perspective != "CAMERA" and shading.use_compositor != "ALWAYS"):
                continue
            camera_view = view.view_perspective == "CAMERA"
            camera = (space.camera if space.use_local_camera else scene.camera) if camera_view else None
            region = next((item for item in area.regions if item.type == "WINDOW"), None)
            if ((camera_view and (camera is None or camera.type != "CAMERA"))
                    or region is None or not region.width or not region.height or space.region_quadviews):
                conflicts.add(scene)
                continue
            zoom, offset = view.view_camera_zoom, tuple(view.view_camera_offset)
            key = window.as_pointer(), area.as_pointer(), region.as_pointer()
            if camera:
                data, render = camera.data, scene.render
                projection = (camera.as_pointer(), zoom, offset, data.type, data.show_passepartout, data.passepartout_alpha,
                              render.resolution_x, render.resolution_y, render.pixel_aspect_x, render.pixel_aspect_y,
                              render.use_border, render.border_min_x, render.border_min_y,
                              render.border_max_x, render.border_max_y)
            else:
                projection = (view.view_perspective, viewport_domain.matrix_rows(view.view_matrix),
                              viewport_domain.matrix_rows(view.window_matrix), space.use_render_border,
                              space.render_border_min_x, space.render_border_min_y,
                              space.render_border_max_x, space.render_border_max_y)
            signature = (scene.render.engine, shading.type, region.width, region.height, view.use_clip_planes, projection)
            views[scene].append(Viewport(
                scene, window, area, region, space, camera, zoom, offset, region.width, region.height, key, signature,
            ))
    current_window = getattr(bpy.context, "window", None)
    current_area = getattr(bpy.context, "area", None)
    return {
        scene: max(options, key=lambda item: (item.window == current_window, item.area == current_area))
        if scene not in conflicts and options and len({item.signature for item in options}) == 1 else None
        for scene, options in views.items()
    }


def mark_dirty():
    global _dirty
    if _watched:
        _dirty = True


def update(cache):
    global _dirty
    if bpy.app.background:
        return
    if cache.mode == "LIVE" and cache.follow_viewport and cache.id_data.is_editable:
        _watched.add(cache)
        _dirty = True
    else:
        had_viewport = cache in _watched or cache.follow_viewport
        forget(cache)
        if had_viewport:
            storage.clear_viewport(cache)


def forget(cache):
    _watched.discard(cache)
    _references.pop(cache, None)
    _pending.pop(cache, None)
    _muted.discard(cache)


def reset():
    global _dirty
    _watched.clear()
    _references.clear()
    _pending.clear()
    _geometry.clear()
    _muted.clear()
    if not bpy.app.background and hasattr(bpy.data, "node_groups"):
        _watched.update(cache for cache in storage.all_caches()
                        if cache.bl_idname == storage.PASS_CACHE and cache.mode == "LIVE" and cache.follow_viewport)
    _dirty = bool(_watched)


def watching():
    return bool(_watched)


def poll(windows, graph_for):
    global _dirty
    if not _watched:
        return
    references = _candidates(windows)
    signature = {scene: (scene.compositing_node_group,
                         reference.signature if reference else None)
                 for scene, reference in references.items()}
    muted = set()
    for cache in tuple(_watched):
        try:
            if cache.mute:
                muted.add(cache)
        except ReferenceError:
            forget(cache)
    if not _dirty and signature == _geometry and muted == _muted:
        for cache, old in _references.items():
            _references[cache] = references[old.scene]
        return
    _dirty = False
    _geometry.clear()
    _geometry.update(signature)
    _muted.clear()
    _muted.update(muted)
    when = monotonic()
    graphs = {scene: graph_for(scene) for scene in references}
    for cache in tuple(_watched):
        owners = [scene for scene, graph in graphs.items() if cache in graph.occurrences]
        reference = references[owners[0]] if len(owners) == 1 and cache not in muted else None
        previous = _references.get(cache)
        if previous and (reference is None or reference.scene != previous.scene
                         or reference.signature != previous.signature):
            # The old crop might not cover the newly visible area. Rebind
            # the ordinary frame while the next viewport update is pending.
            storage.clear_viewport(cache, scene=previous.scene)
        if reference is None:
            _references.pop(cache, None)
            _pending.pop(cache, None)
            continue
        _references[cache] = reference
        if previous is None or reference.scene != previous.scene or reference.signature != previous.signature:
            _pending[cache] = when


def request_frame(scene):
    for cache, reference in _references.items():
        if reference.scene == scene:
            _pending.setdefault(cache, 0)


def reference(cache, scene):
    viewport = _references.get(cache)
    return viewport if viewport and viewport.scene == scene else None


def pending_scenes():
    return {_references[cache].scene for cache in _pending}


def ready(scene, moving, now):
    for cache, changed in tuple(_pending.items()):
        reference = _references[cache]
        if (reference.scene == scene and not cache.mute
                and (not cache.on_mouse_up or (not moving and now - changed >= _SETTLE_SECONDS))):
            yield cache, reference


def complete(cache):
    _pending.pop(cache, None)

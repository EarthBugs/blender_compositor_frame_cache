# SPDX-License-Identifier: GPL-3.0-or-later

"""Draw the active packed cache output above its compositor node."""

import blf
import bpy
import gpu
from bpy.app.handlers import persistent
from gpu_extras.batch import batch_for_shader

from . import storage
from .i18n import interface_text


_handle = None
_shaders = {}
_displayed_frames = {}


def update(cache, _context=None):
    # Blender's own compositor can preview a live pass-through when evaluated.
    # The packed-image path has its own drawing and uses only one of the two.
    native = cache.show_output_preview and cache.bl_idname == storage.PASS_CACHE and cache.mode == "BYPASS"
    if cache.show_preview != native:
        cache.show_preview = native


def set_displayed_frame(cache, scene, frame):
    if frame is None:
        forget(cache)
    else:
        _displayed_frames[cache.as_pointer()] = (scene.as_pointer(), frame)


def displayed_frame(cache, scene):
    displayed = _displayed_frames.get(cache.as_pointer())
    return displayed[1] if displayed and scene is not None and displayed[0] == scene.as_pointer() else None


def forget(cache):
    _displayed_frames.pop(cache.as_pointer(), None)


@persistent
def _clear(_unused):
    _displayed_frames.clear()


def selection(cache, scene):
    if cache.node_tree is None:
        return None
    if cache.bl_idname == storage.VOLUME_CACHE:
        image = cache.playback_node().image
        return (image, cache.captured_frame, cache.outputs[0].name) if image is not None else None
    if cache.mode == "BYPASS" or scene is None:
        return None
    frame = displayed_frame(cache, scene)
    if frame is None:
        return None
    for socket, playback in zip(cache.outputs, cache.playback_nodes(), strict=True):
        image = playback.image
        if image is not None and not image.get("frame_cache_placeholder"):
            return image, frame, socket.name
    return None


def _shader(name):
    if name not in _shaders:
        _shaders[name] = gpu.shader.from_builtin(name)
    return _shaders[name]


def _positions(left, bottom, right, top):
    return ((left, bottom), (right, bottom), (left, top), (right, top))


def _rect(left, bottom, right, top, color):
    shader = _shader("UNIFORM_COLOR")
    batch = batch_for_shader(shader, "TRI_STRIP", {"pos": _positions(left, bottom, right, top)})
    shader.bind()
    shader.uniform_float("color", color)
    batch.draw(shader)


def _image(texture, image, left, bottom, right, top):
    shader = _shader(
        "IMAGE" if image.colorspace_settings.is_data else "IMAGE_SCENE_LINEAR_TO_REC709_SRGB"
    )
    batch = batch_for_shader(shader, "TRI_STRIP", {
        "pos": _positions(left, bottom, right, top),
        "texCoord": ((0, 0), (1, 0), (0, 1), (1, 1)),
    })
    shader.bind()
    shader.uniform_sampler("image", texture)
    batch.draw(shader)


def bounds(cache, region, scale):
    view = region.view2d
    x, y = cache.location_absolute
    left, bottom = view.view_to_region(x * scale, y * scale, clip=False)
    right, _ = view.view_to_region((x + cache.width) * scale, y * scale, clip=False)
    left += 3
    right -= 3
    width = right - left
    top = bottom + width * 0.65
    if width < 38 or right <= 0 or left >= region.width or top <= 0 or bottom >= region.height:
        return None
    return left, bottom, right, top


def _draw_card(selection, rect):
    image, frame, channel = selection
    width, height = image.size
    if not width or not height:
        return
    try:
        # Use Blender's GPU texture for the Image datablock. The draw only
        # samples it into the small card and owns no copy of the image buffer.
        texture = gpu.texture.from_image(image)
    except RuntimeError:
        return
    left, bottom, right, top = rect
    font = 0
    points = max(8.0, min(13.0, (right - left) / 16))
    caption = points + 8
    margin = 3
    image_bottom = bottom + caption
    fit = min((right - left - 2 * margin) / width, (top - margin - image_bottom) / height)
    if fit <= 0:
        return
    center_x = (left + right) / 2
    center_y = (image_bottom + top - margin) / 2
    half_x, half_y = width * fit / 2, height * fit / 2
    _rect(left, bottom, right, top, (0.09, 0.09, 0.09, 1.0))
    blend = gpu.state.blend_get()
    try:
        gpu.state.blend_set("ALPHA_PREMULT" if image.alpha_mode == "PREMUL" else "ALPHA")
        _image(texture, image, center_x - half_x, center_y - half_y, center_x + half_x, center_y + half_y)
    finally:
        gpu.state.blend_set(blend)
    title = interface_text("Frame {frame} · {channel}").format(frame=frame, channel=channel)
    blf.size(font, points)
    if blf.dimensions(font, title)[0] > right - left - 10:
        title = interface_text("Frame {frame}").format(frame=frame)
    if blf.dimensions(font, title)[0] <= right - left - 10:
        blf.position(font, left + 5, bottom + 4, 0)
        blf.color(font, 0.87, 0.87, 0.87, 1.0)
        blf.draw(font, title)


def _draw():
    context = bpy.context
    space = context.space_data
    tree = getattr(space, "edit_tree", None)
    if tree is None or tree.bl_idname != "CompositorNodeTree":
        return
    if not space.overlay.show_overlays or not space.overlay.show_previews:
        return
    region = context.region
    scale = context.preferences.system.ui_scale or context.preferences.view.ui_scale
    for cache in tree.nodes:
        if (
            cache.bl_idname not in {storage.PASS_CACHE, storage.VOLUME_CACHE}
            or cache.hide or cache.mute or not cache.show_output_preview or cache.show_preview
        ):
            continue
        rect = bounds(cache, region, scale)
        if rect is not None:
            output = selection(cache, context.scene)
            if output is not None:
                _draw_card(output, rect)


def register():
    global _handle
    bpy.app.handlers.load_pre.append(_clear)
    if not bpy.app.background:
        _handle = bpy.types.SpaceNodeEditor.draw_handler_add(_draw, (), "WINDOW", "POST_PIXEL")


def unregister():
    global _handle
    if _handle is not None:
        bpy.types.SpaceNodeEditor.draw_handler_remove(_handle, "WINDOW")
        _handle = None
    bpy.app.handlers.load_pre.remove(_clear)
    _clear(None)
    _shaders.clear()

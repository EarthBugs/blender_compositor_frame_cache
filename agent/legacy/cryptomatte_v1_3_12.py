# SPDX-License-Identifier: GPL-3.0-or-later

"""Historical archive only. Not part of the add-on or the installation package."""

from contextlib import ExitStack
from io import BytesIO
from pathlib import Path
import re
from struct import unpack
from tempfile import TemporaryDirectory

import bpy
from bpy.props import StringProperty

from . import capture, storage, ui, viewport_status
from .i18n import CONTEXT, report_text


_ARCHIVES = "frame_cache_cryptomatte_archives"
_SOURCE_LAYER = "frame_cache_cryptomatte_layer"
_RAW_PASS = re.compile(r"Crypto(Object|Material)\d+")
_CRYPTO_NODE = "CompositorNodeCryptomatteV2"
_IMAGE_SETTINGS = ("media_type", "file_format", "color_depth", "color_mode", "exr_codec",
                   "use_exr_interleave", "views_format")


def _raw_source(cache, scene):
    found = set()
    for inlet in cache.inputs:
        for link in inlet.links:
            if not link.is_valid or link.is_muted:
                continue
            port = link.from_socket
            node = port.node
            if node.bl_idname == "CompositorNodeRLayers" and _RAW_PASS.fullmatch(port.identifier):
                if node.mute:
                    continue
                owner = node.scene or scene
                if owner is not None and (layer := owner.view_layers.get(node.layer)) is not None:
                    found.add((owner, layer.name))
    return found


def archives(cache):
    data = cache.get(_ARCHIVES)
    return {int(frame): image for frame, image in data.items() if image and image.packed_file} if data else {}


def packed_bytes(*, excluding=None):
    return sum(
        image.packed_file.size for image in bpy.data.images
        if image != excluding and image.users and image.get(_SOURCE_LAYER) and image.packed_file
    )


def detach_archives(cache):
    data = cache.get(_ARCHIVES)
    if data is None:
        return ()
    images = tuple(data.values())
    del cache[_ARCHIVES]
    return images


def clear(cache):
    storage._owned_remove(detach_archives(cache))


def _set_values(target, values):
    for attr, value in values.items():
        if getattr(target, attr) != value:
            setattr(target, attr, value)


def _save_native_result(scene, path):
    result = bpy.data.images.get("Render Result")
    if result is None:
        raise RuntimeError("The capture did not produce a render result")
    settings = scene.render.image_settings
    original = {attr: getattr(settings, attr) for attr in _IMAGE_SETTINGS}
    color_space = settings.linear_colorspace_settings.name
    try:
        settings.media_type = "MULTI_LAYER_IMAGE"
        settings.color_depth = "32"
        settings.exr_codec = "ZIP"
        settings.use_exr_interleave = True
        result.save_render(str(path), scene=scene)
    finally:
        _set_values(settings, original)
        if color_space and settings.linear_colorspace_settings.name != color_space:
            settings.linear_colorspace_settings.name = color_space


def _render_native_result(scene, layer, path):
    render = scene.render
    settings = {
        "use_compositing": False,
        "use_sequencer": False,
        "use_render_cache": False,
        "use_auto_generate_texture_cache": False,
        "use_single_layer": False,
    }
    with ExitStack() as restore:
        restore.callback(_set_values, render, {attr: getattr(render, attr) for attr in settings})
        restore.callback(setattr, layer, "use", layer.use)
        _set_values(render, settings)
        layer.use = True
        if bpy.ops.render.render(scene=scene.name, layer=layer.name, write_still=False) != {"FINISHED"}:
            raise RuntimeError("The capture render did not finish")
        _save_native_result(scene, path)


def _string(stream):
    data = bytearray()
    while byte := stream.read(1):
        if byte == b"\0":
            return bytes(data)
        data.extend(byte)
    raise ValueError("Incomplete Cryptomatte EXR header")


def _validate_header(path, layer, families, levels):
    attributes = {}
    with path.open("rb") as stream:
        if stream.read(4) != b"\x76\x2f\x31\x01":
            raise ValueError("The render result is not an OpenEXR")
        stream.read(4)
        while name := _string(stream):
            _string(stream)
            size = unpack("<I", stream.read(4))[0]
            if name == b"channels" or (name.startswith(b"cryptomatte/") and name.endswith(b"/name")):
                attributes[name] = stream.read(size)
            elif name.startswith(b"cryptomatte/") and name.endswith(b"/manifest"):
                attributes[name] = None
                stream.seek(size, 1)
            else:
                stream.seek(size, 1)
    stream = BytesIO(attributes.get(b"channels", b"\0"))
    floats = set()
    while channel := _string(stream):
        pixel_type, _, _, _ = unpack("<iB3xii", stream.read(16))
        if pixel_type == 2:
            floats.add(channel.lower())
    for family in families:
        prefix = f"{layer}.Crypto{family}".encode()
        if not any(name.endswith(b"/name") and value == prefix
                   and name.removesuffix(b"/name") + b"/manifest" in attributes
                   for name, value in attributes.items()):
            raise ValueError("The render result is missing an enabled Cryptomatte manifest")
        required = {prefix.lower() + f"{index:02d}.{component}".encode()
                    for index in range((levels + 1) // 2) for component in "rgba"}
        if not required <= floats:
            raise ValueError("The render result is missing a 32-bit Cryptomatte pass")


def capture_archive(cache, *, scene=None):
    """Render and pack one source layer at its current frame, with original ID bits."""
    from . import _check_multi_cache

    _check_multi_cache(cache)
    if capture.render_paused() or storage.is_internal():
        raise RuntimeError("Wait for the running render or cache bake")
    sources = _raw_source(cache, scene or bpy.context.scene)
    if len(sources) != 1:
        raise ValueError("Connect original Cryptomatte passes from one Render Layers source")
    (source, layer_name), = sources
    if not source.is_editable or source.render.use_multiview:
        raise ValueError("Cryptomatte capture requires an editable single-view scene")
    layer = source.view_layers[layer_name]
    families = tuple(kind for kind in ("Object", "Material") if getattr(layer, f"use_pass_cryptomatte_{kind.lower()}"))
    if not families:
        raise ValueError("Enable Object or Material Cryptomatte in the source view layer")
    frame = source.frame_current
    previous = archives(cache).get(frame)
    replaceable = previous if previous is not None and previous.users == 1 else None
    image = None
    with viewport_status.computing(), storage.internal(), TemporaryDirectory(prefix="frame-cache-cryptomatte-") as folder:
        capture._busy = True
        try:
            path = Path(folder) / "Cryptomatte.exr"
            _render_native_result(source, layer, path)
            _validate_header(path, layer_name, families, layer.pass_cryptomatte_depth)
            used = packed_bytes(excluding=replaceable) + storage._byte_count(storage._images(storage._entries()))
            if used + path.stat().st_size > ui.cache_limit_bytes():
                raise ValueError("The Cryptomatte archive exceeds the remaining project cache budget")
            image = bpy.data.images.load(str(path), check_existing=False)
            # Accessing the dimensions initializes Blender's EXR loader.
            _ = image.size[:]
            if image.type != "MULTILAYER":
                raise RuntimeError("Blender did not read the Cryptomatte archive as a multilayer image")
            image.pack()
            if not image.packed_file or image.packed_file.size != path.stat().st_size:
                raise RuntimeError("Blender did not pack the complete Cryptomatte archive")
            image.name = f"Cryptomatte · {source.name} · {layer_name} · {frame}F"
            image.filepath_raw = "//Packed Cryptomatte.exr"
            image["volume_cache_owned"] = True
            image[_SOURCE_LAYER] = layer_name
            image["frame_cache_cryptomatte_families"] = ",".join(families)
            if _ARCHIVES not in cache:
                cache[_ARCHIVES] = {}
            cache[_ARCHIVES][str(frame)] = image
            storage._owned_remove((previous,))
        except BaseException:
            if image is not None and image.users == 0:
                bpy.data.images.remove(image, do_unlink=False)
            raise
        finally:
            try:
                capture._update_view_layer()
            finally:
                capture._busy = False
    ui.redraw()
    return image


def add_reader(cache, *, frame=None, family=None, scene=None):
    """Add a native Image-mode reader pinned to a packed source frame."""
    saved = archives(cache)
    if not saved:
        raise ValueError("Capture a Cryptomatte archive first")
    if frame is None:
        scene = scene or bpy.context.scene
        sources = _raw_source(cache, scene)
        reference = next(iter(sources))[0] if len(sources) == 1 else scene
        current = reference.frame_current if reference is not None else min(saved)
        frame = min(saved, key=lambda number: (abs(current - number), number))
    if frame not in saved:
        raise ValueError("That frame has no Cryptomatte archive")
    image = saved[frame]
    families = image["frame_cache_cryptomatte_families"].split(",")
    family = family.title() if family is not None else families[0]
    if family not in families:
        raise ValueError("That Cryptomatte family is not available in the packed frame")
    node = cache.id_data.nodes.new(_CRYPTO_NODE)
    node.location = (cache.location.x + cache.width + 56, cache.location.y)
    try:
        node.source = "IMAGE"
        node.image = image
        node.layer_name = f"{image[_SOURCE_LAYER]}.Crypto{family}"
        return node
    except BaseException:
        cache.id_data.nodes.remove(node)
        raise


class NODE_OT_capture_cache_cryptomatte(bpy.types.Operator):
    bl_idname = "node.capture_cache_cryptomatte"
    bl_label = "Capture Raw Cryptomatte"
    bl_description = "Pack the original Cryptomatte passes and metadata for this frame"
    bl_translation_context = CONTEXT
    bl_options = {"UNDO", "INTERNAL"}

    node_name: StringProperty(options={"HIDDEN", "SKIP_SAVE"})

    def execute(self, context):
        cache = ui._context_cache(context, self.node_name)
        if cache is None:
            return {"CANCELLED"}
        try:
            capture_archive(cache, scene=context.scene)
        except (RuntimeError, ValueError, OSError) as error:
            self.report({"ERROR"}, report_text(str(error)))
            return {"CANCELLED"}
        return {"FINISHED"}


class NODE_OT_add_cache_cryptomatte_reader(bpy.types.Operator):
    bl_idname = "node.add_cache_cryptomatte_reader"
    bl_label = "Add Cryptomatte Reader"
    bl_description = "Add a native Cryptomatte node reading the nearest packed frame"
    bl_translation_context = CONTEXT
    bl_options = {"UNDO", "INTERNAL"}

    node_name: StringProperty(options={"HIDDEN", "SKIP_SAVE"})

    def execute(self, context):
        cache = ui._context_cache(context, self.node_name)
        if cache is None:
            return {"CANCELLED"}
        try:
            add_reader(cache, scene=context.scene)
        except (RuntimeError, ValueError) as error:
            self.report({"ERROR"}, report_text(str(error)))
            return {"CANCELLED"}
        return {"FINISHED"}


def draw(cache, context, layout):
    can_capture = bool(_raw_source(cache, context.scene))
    saved = bool(cache.get(_ARCHIVES))
    if not (can_capture or saved):
        return
    controls = layout.column(align=True)
    if can_capture:
        controls.operator(NODE_OT_capture_cache_cryptomatte.bl_idname, icon="RENDER_STILL").node_name = cache.name
    if saved:
        controls.operator(NODE_OT_add_cache_cryptomatte_reader.bl_idname, icon="NODE").node_name = cache.name


def register():
    bpy.utils.register_class(NODE_OT_capture_cache_cryptomatte)
    bpy.utils.register_class(NODE_OT_add_cache_cryptomatte_reader)


def unregister():
    bpy.utils.unregister_class(NODE_OT_add_cache_cryptomatte_reader)
    bpy.utils.unregister_class(NODE_OT_capture_cache_cryptomatte)

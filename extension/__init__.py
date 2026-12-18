# SPDX-License-Identifier: GPL-3.0-or-later

"""Packed frame caches for typed compositor channels."""

from contextlib import ExitStack, contextmanager
from pathlib import Path
from typing import NamedTuple

import bpy
from bpy.props import BoolProperty, EnumProperty, IntProperty, StringProperty

from . import preview, storage, ui
from .i18n import CONTEXT, TRANSLATIONS, interface_text, report_text


NODE_ID = "CompositorNodeVolumeCache"
PASS_CACHE_NODE_ID = "CompositorNodeRenderPassCache"
VOLUME_PASS_ID = "Volume Direct"
_ADD_MENU = "NODE_MT_compositor_node_add_all"
_pending_sync = {}
_syncing = set()


class _Pass(NamedTuple):
    identifier: str
    socket_type: str


_SOCKET_TYPES = {"RGBA": "NodeSocketColor", "VALUE": "NodeSocketFloat", "VECTOR": "NodeSocketVector"}


def _socket_kind(socket):
    if socket.bl_idname == _SOCKET_TYPES.get(socket.type):
        return socket.type
    return None


def _check_tree(tree):
    if tree.bl_idname != "CompositorNodeTree" or not tree.is_editable:
        raise ValueError("Use an editable compositor node tree")


def _socket(sockets, identifier):
    return next((socket for socket in sockets if socket.identifier == identifier), None)


def _check_link(tree, source_socket, target_socket):
    if not source_socket.is_output or _socket_kind(source_socket) is None:
        raise ValueError("Capture supports color, value and 3D vector passes")
    if target_socket.id_data != tree or source_socket.id_data != tree:
        raise ValueError("Both sockets must belong to the supplied compositor tree")
    if target_socket.is_output or target_socket.is_multi_input:
        raise ValueError("The destination must be a single-link input")
    link = next(
        (item for item in target_socket.links if item.from_socket == source_socket),
        None,
    )
    if link is None or not link.is_valid or link.is_muted:
        raise ValueError("Use a connected and active source → destination link")


def insert_pass_cache(tree, connections):
    """Insert a bypassed Compositor Frame Cache on existing (source, target) links."""
    _check_tree(tree)
    connections = tuple(connections)
    if not connections:
        raise ValueError("Provide at least one pass connection")
    if len({target for _, target in connections}) != len(connections):
        raise ValueError("Use different destination inputs for each pass")
    for source_socket, target_socket in connections:
        _check_link(tree, source_socket, target_socket)
    source = connections[0][0].node

    destination = connections[0][1].node
    common_parent = source.parent == destination.parent and all(
        target.node.parent == source.parent for _, target in connections
    )
    selected = [(node, node.select) for node in tree.nodes]
    active = tree.nodes.active
    cache = tree.nodes.new(PASS_CACHE_NODE_ID)
    try:
        _remove_channel(cache.node_tree, cache.playback_nodes()[0])
        for socket, _ in connections:
            _add_channel(cache.node_tree, socket.type, socket.name)
        if common_parent:
            cache.parent = source.parent
            start, end = source.location, destination.location
        else:
            start, end = source.location_absolute, destination.location_absolute
        cache.location = ((start.x + source.width + end.x) / 2, (start.y + end.y) / 2)
        for index, (source_socket, target_socket) in enumerate(connections):
            tree.links.new(source_socket, cache.inputs[index])
            tree.links.new(cache.outputs[index], target_socket)
    except Exception:
        backing_tree = cache.node_tree
        tree.nodes.remove(cache)
        for source_socket, target_socket in connections:
            if not target_socket.is_linked:
                tree.links.new(source_socket, target_socket)
        bpy.data.node_groups.remove(backing_tree)
        raise
    finally:
        for node, was_selected in selected:
            node.select = was_selected
        tree.nodes.active = active
    cache.select = False
    return cache


def insert_cache(tree, source_socket, target_socket):
    """Insert a one-channel Manual cache on the specified existing link."""
    cache = insert_pass_cache(tree, ((source_socket, target_socket),))
    cache.mode = "MANUAL"
    return cache


def migrate_pass_cache(tree, source_sockets):
    """Wrap each unambiguous existing link, or return the already inserted cache."""
    _check_tree(tree)
    sockets = tuple(source_sockets)
    if not sockets:
        raise ValueError("Provide at least one pass connection")
    for socket in sockets:
        if not socket.is_output or _socket_kind(socket) is None or socket.id_data != tree:
            raise ValueError("Use a Render Layers node from the supplied compositor tree")
    if any(len(socket.links) != 1 for socket in sockets):
        raise ValueError("Migration requires one existing link per pass. Use explicit insertion for fan-out")
    targets = [socket.links[0].to_socket for socket in sockets]
    cache = targets[0].node
    if cache.bl_idname == PASS_CACHE_NODE_ID and all(target.node == cache for target in targets):
        return cache
    if any(target.node.bl_idname == PASS_CACHE_NODE_ID for target in targets):
        raise ValueError("A pass is already connected to a Compositor Frame Cache node")
    return insert_pass_cache(tree, zip(sockets, targets, strict=True))


def _capture_tree(tree, scene, layer, directory, passes, *, output_size=None):
    source = tree.nodes.new("CompositorNodeRLayers")
    source.scene = scene
    source.layer = layer.name
    sockets = [_socket(source.outputs, item.identifier) for item in passes]
    if any(
        socket is None or not socket.enabled or _socket_kind(socket) != item.socket_type
        for socket, item in zip(sockets, passes, strict=True)
    ):
        raise RuntimeError("The capture compositor did not expose the requested passes")

    tree.interface.new_socket(name="Image", in_out="OUTPUT", socket_type="NodeSocketColor")
    output = tree.nodes.new("NodeGroupOutput")
    tree.links.new(sockets[0], output.inputs[0])

    for index, (socket, item) in enumerate(zip(sockets, passes, strict=True)):
        subdirectory = directory / str(index)
        subdirectory.mkdir()
        _capture_file_output(tree, socket, subdirectory, item, output_size=output_size)


def _capture_file_output(tree, socket, directory, render_pass, *, output_size=None):
    file_output = tree.nodes.new("CompositorNodeOutputFile")
    file_output.directory = str(directory)
    file_output.file_name = "Cache"
    file_output.use_file_extension = True
    file_output.save_as_render = False
    file_output.format.media_type = "IMAGE"
    file_output.format.file_format = "OPEN_EXR"
    is_scalar = render_pass.socket_type == "VALUE"
    file_output.format.color_mode = "BW" if is_scalar else "RGBA"
    file_output.format.color_depth = "32"
    file_output.format.exr_codec = "ZIP"
    file_output.file_output_items.new("FLOAT" if is_scalar else "RGBA", "Pass")
    if render_pass.socket_type == "VECTOR":
        components = tree.nodes.new("ShaderNodeSeparateXYZ")
        tree.links.new(socket, components.inputs[0])
        socket = _encode_capture_color(tree, components.outputs[:3])
    elif is_scalar and output_size is not None:
        socket = _encode_capture_color(tree, (socket,))
    if output_size is not None:
        socket = storage.scale_color_output(tree, socket, size=output_size)
        if is_scalar:
            split = tree.nodes.new("CompositorNodeSeparateColor")
            tree.links.new(socket, split.inputs[0])
            socket = split.outputs[0]
    tree.links.new(socket, file_output.inputs[0])


def _encode_capture_color(tree, channels):
    color = tree.nodes.new("CompositorNodeCombineColor")
    color.inputs[3].default_value = 1.0
    for index, component in enumerate(channels):
        tree.links.new(component, color.inputs[index])
    return color.outputs[0]


def _render_passes(scene, layer, directory, passes, *, output_size=None):
    from .cycles_passes import narrowed_source

    with narrowed_source(scene, layer, passes) as (source, source_layer):
        return _render_capture_passes(source, source_layer, directory, passes, output_size=output_size)


@contextmanager
def _capture_setup(scene, layer, directory, passes, *, output_size=None):
    render = scene.render
    capture_settings = {
        "use_compositing": True,
        "use_sequencer": False,
        "use_render_cache": False,
        "use_auto_generate_texture_cache": False,
        "compositor_precision": "FULL",
    }
    tree = bpy.data.node_groups.new("Compositor Frame Cache Capture", "CompositorNodeTree")
    try:
        with ExitStack() as restore:
            options = {"output_size": output_size} if output_size is not None else {}
            _capture_tree(tree, scene, layer, directory, passes, **options)
            restore.callback(setattr, scene, "compositing_node_group", scene.compositing_node_group)
            scene.compositing_node_group = tree
            for name, value in capture_settings.items():
                restore.callback(setattr, render, name, getattr(render, name))
                setattr(render, name, value)
            restore.callback(setattr, layer, "use", layer.use)
            layer.use = True
            yield tree, restore
    finally:
        if scene.compositing_node_group != tree:
            bpy.data.node_groups.remove(tree)


def _render_capture_passes(scene, layer, directory, passes, *, output_size=None):
    with _capture_setup(scene, layer, directory, passes, output_size=output_size):
        status = bpy.ops.render.render(scene=scene.name, layer=layer.name, write_still=False)
        if "FINISHED" not in status:
            raise RuntimeError("The capture render did not finish")
    paths = []
    for index in range(len(passes)):
        files = list((directory / str(index)).glob("*.exr"))
        if len(files) != 1 or files[0].stat().st_size == 0:
            raise RuntimeError("The capture render did not write all requested EXRs")
        paths.append(files[0])
    return paths


def _load_packed_exr(path, frame, render_pass, *, percent=100, size=None):
    image = bpy.data.images.load(str(path), check_existing=False)
    try:
        if not image.has_data:
            # Accessing the dimensions makes Blender read the image from disk.
            width, height = image.size
            if not width or not height:
                raise RuntimeError("Blender could not read the captured EXR")
        scalar = render_pass.socket_type == "VALUE"
        if not image.is_float or image.channels not in ((1, 4) if scalar else (4,)):
            raise RuntimeError("The captured EXR has an unexpected floating-point image format")
        if render_pass.socket_type != "RGBA":
            image.colorspace_settings.is_data = True
            image.alpha_mode = "CHANNEL_PACKED"
        if percent != 100 or size is not None:
            original_size = tuple(image.size)
            size = size or storage.sample_size(original_size, percent)
            if size != original_size:
                image.scale(*size)
                image.save(filepath=str(path))
                image["cache_original_size"] = original_size
        image.name = f"{render_pass.identifier} Cache · Frame {frame}"
        image.pack()
        if image.packed_file is None or image.packed_file.size != path.stat().st_size:
            raise RuntimeError("Blender could not pack the captured EXR")
        stem = "".join(char if char.isalnum() else "-" for char in render_pass.identifier)[:48]
        image.filepath_raw = f"//{stem} Cache - Frame {frame}.exr"
        image["volume_cache_owned"] = True
        return image
    except BaseException:
        if image.users == 0:
            bpy.data.images.remove(image, do_unlink=False)
        raise


def refresh_cache(cache, *, scene=None):
    """Capture a one-channel cache and return its packed bpy.types.Image."""
    _check_multi_cache(cache)
    if len(cache.inputs) != 1:
        raise ValueError("Use refresh_pass_cache for multiple channels")
    return next(iter(refresh_pass_cache(cache, scene=scene).values()))


def refresh_pass_cache(cache, *, scene=None):
    """Capture all connected passes together. Return images by pass identifier."""
    from . import capture

    _check_multi_cache(cache)
    sync_cache_channels(cache)
    return capture.refresh(cache, scene=scene)


def _check_multi_cache(cache):
    if cache.bl_idname != PASS_CACHE_NODE_ID:
        raise ValueError("Use a Compositor Frame Cache node")
    _check_tree(cache.id_data)


def _copy_playback(cache, source):
    from . import capture

    if not capture.is_copying_compositor():
        cache.node_tree = source.node_tree.copy()
        cache.node_tree["frame_cache_private"] = True
        storage.detach_copied_viewport(cache)


def _node_by_type(tree, idname):
    return next(node for node in tree.nodes if node.bl_idname == idname)


def _add_channel(tree, socket_type, name, *, auto_name=True):
    socket_class = _SOCKET_TYPES[socket_type]
    input_id = tree.interface.new_socket(name=name, in_out="INPUT", socket_type=socket_class).identifier
    output_id = tree.interface.new_socket(name=name, in_out="OUTPUT", socket_type=socket_class).identifier
    live = _node_by_type(tree, "NodeGroupInput")
    output = _node_by_type(tree, "NodeGroupOutput")
    tree.links.new(_socket(live.outputs, input_id), _socket(output.inputs, output_id))

    image = tree.nodes.new("CompositorNodeImage")
    image["cache_input"] = input_id
    image["cache_output"] = output_id
    image["cache_type"] = socket_type
    image["auto_name"] = auto_name
    image.location = (-480, -200 * (len(live.outputs) - 2))
    _add_decoder(tree, image)


def _add_decoder(tree, image):
    kind = image["cache_type"]
    if kind == "RGBA":
        return
    components = tree.nodes.new("CompositorNodeSeparateColor")
    components.location = (-240, image.location.y)
    # Read the scalar EXR's gray sample through R, without a luminance conversion.
    tree.links.new(image.outputs[0], components.inputs[0])
    if kind == "VECTOR":
        vector = tree.nodes.new("ShaderNodeCombineXYZ")
        vector.location = (0, image.location.y)
        for index in range(3):
            tree.links.new(components.outputs[index], vector.inputs[index])


def _decoder_nodes(playback):
    kind = playback["cache_type"]
    if kind == "RGBA":
        return ()
    components = next(
        link.to_node for link in playback.outputs[0].links
        if link.to_node.bl_idname == "CompositorNodeSeparateColor"
    )
    if kind == "VALUE":
        return (components,)
    vector = next(
        link.to_node for link in components.outputs[0].links
        if link.to_node.bl_idname == "ShaderNodeCombineXYZ"
    )
    return components, vector


def _remove_decoders(tree, playback):
    for node in reversed(_decoder_nodes(playback)):
        tree.nodes.remove(node)


def _remove_channel(tree, playback):
    old_image = playback.image
    ids = {playback["cache_input"], playback["cache_output"]}
    items = [
        item for item in tree.interface.items_tree
        if item.item_type == "SOCKET" and item.identifier in ids
    ]
    _remove_decoders(tree, playback)
    storage.clear_channel_helpers(tree, playback["cache_input"])
    tree.nodes.remove(playback)
    for item in items:
        tree.interface.remove(item)
    storage._owned_remove((old_image,))


def add_cache_channel(cache, socket_type=None, *, name=None):
    """Append a socket pair whose type follows the source link. Return its input."""
    _check_multi_cache(cache)
    socket_type = "RGBA" if socket_type is None else socket_type
    if socket_type not in _SOCKET_TYPES:
        raise ValueError("Use RGBA, VALUE or VECTOR as the initial channel type")
    storage.clear(cache)
    _add_channel(
        cache.node_tree, socket_type, name or f"Pass {len(cache.inputs) + 1}", auto_name=name is None,
    )
    return cache.inputs[-1]


def remove_cache_channel(cache):
    """Remove the last socket pair and its snapshot, leaving at least one channel."""
    _check_multi_cache(cache)
    if len(cache.inputs) < 2:
        raise ValueError("Keep at least one cache channel")
    storage.clear(cache)
    _remove_channel(cache.node_tree, cache.playback_nodes()[-1])


def _channel_sync_changes(cache):
    inputs = {socket.identifier: socket for socket in cache.inputs}
    for image in cache.node_tree.nodes:
        if image.bl_idname != "CompositorNodeImage":
            continue
        input_socket = inputs.get(image.get("cache_input"))
        if input_socket is None or not input_socket.is_linked:
            continue
        source = input_socket.links[0].from_socket
        kind = _socket_kind(source)
        name = source.name if image.get("auto_name", True) and source.name != input_socket.name else None
        if kind and (kind != image["cache_type"] or name):
            yield image, kind, name


def sync_cache_channels(cache):
    """Apply the linked socket types and names immediately after scripted rewiring."""
    _check_multi_cache(cache)
    tree = cache.node_tree
    pointer = cache.as_pointer()
    if pointer in _syncing:
        return
    _syncing.add(pointer)
    try:
        changes = list(_channel_sync_changes(cache))
        if any(kind != image["cache_type"] for image, kind, _ in changes):
            storage.clear(cache)
        for image, kind, name in changes:
            changed_type = kind != image["cache_type"]
            if changed_type:
                old_image = image.image
                image.image = None
                storage._owned_remove((old_image,))
                _remove_decoders(tree, image)
                image["cache_type"] = kind
                _add_decoder(tree, image)
            ids = {image["cache_input"], image["cache_output"]}
            for item in tree.interface.items_tree:
                if item.item_type != "SOCKET" or item.identifier not in ids:
                    continue
                if changed_type:
                    item.socket_type = _SOCKET_TYPES[kind]
                if name:
                    item.name = name
        if changes and bpy.context.scene:
            storage.apply(cache, bpy.context.scene)
    finally:
        _syncing.discard(pointer)


def _sync_pending_channels():
    pending = tuple(_pending_sync.values())
    _pending_sync.clear()
    for cache in pending:
        try:
            if cache.id_data.is_editable:
                sync_cache_channels(cache)
                _schedule_live(cache, bpy.context.scene)
        except ReferenceError:
            # The node can be deleted or the file closed before the timer runs.
            continue
    return 0.0 if _pending_sync else None


def _queue_channel_sync(cache):
    pointer = cache.as_pointer()
    if pointer not in _syncing and pointer not in _pending_sync:
        _pending_sync[pointer] = cache
        if not bpy.app.timers.is_registered(_sync_pending_channels):
            bpy.app.timers.register(_sync_pending_channels)


def _pass_mode_changed(cache, context):
    from . import live_refresh, manual_refresh, resident, viewport_follow

    preview.update(cache, context)
    if not storage.is_internal():
        live_refresh.invalidate(cache)
        manual_refresh.cancel(cache)
        if cache.mode != "LIVE":
            resident.forget(cache)
            if cache.mode == "MANUAL":
                storage.discard_live(cache, context.scene)
            else:
                storage.clear_viewport(cache, restore=False)
        viewport_follow.update(cache)
        storage.apply(cache, context.scene)
        storage.mark_consumers_stale(cache)
        _schedule_live(cache, context.scene)
    ui.redraw()


def _follow_viewport_changed(cache, context):
    from . import cache_settings, resident, viewport_follow

    if not storage.is_internal():
        cache_settings.edited(cache, context, "follow_viewport")
        resident.changed(cache, reload=False)
        storage.clear_viewport(cache)
        viewport_follow.update(cache)
        _schedule_live(cache, context.scene)
        ui.redraw()


def _resolution_changed(cache, context):
    from . import cache_settings

    if not cache_settings.edit_percent(cache, context):
        return
    storage.mark_stale(cache, reload_preview=False)
    if cache.mode != "MANUAL":
        storage.mark_consumers_stale(cache)
    ui.redraw()


def _mouse_up_changed(cache, context):
    from . import cache_settings

    cache_settings.edited(cache, context, "on_mouse_up")
    _schedule_live(cache, context.scene)


def _resident_checkbox_get(cache):
    from . import resident

    return resident.active(cache)


def _resident_checkbox_set(cache, enabled):
    # Keep confirmation and Shift-click handling on the existing operator.
    if (enabled != _resident_checkbox_get(cache)
            and getattr(bpy.context.space_data, "edit_tree", None) == cache.id_data):
        bpy.ops.node.toggle_cache_resident_preview("INVOKE_DEFAULT", node_name=cache.name, from_checkbox=True)


def _resident_changed(cache, context):
    from . import cache_settings, resident

    if storage.is_internal():
        return
    cache_settings.edited(cache, context, "use_resident_renderer")
    if not cache.use_resident_renderer:
        kept = storage.keep_resident_for_offline(cache, context.scene)
        resident.forget(cache)
        if not kept:
            storage.clear_viewport(cache)
    _schedule_live(cache, context.scene)
    ui.redraw()


def _schedule_live(cache, scene):
    if scene and cache.mode == "LIVE" and not storage.is_internal():
        from . import capture
        capture.request(scene)


def set_pass_cache_mode(cache, mode):
    """Switch paired sockets to BYPASS, LIVE or MANUAL. CACHE aliases MANUAL."""
    _check_multi_cache(cache)
    if mode not in ("BYPASS", "LIVE", "MANUAL", "CACHE", "MANUAL_CACHE"):
        raise ValueError("Use BYPASS, LIVE or MANUAL as the playback mode")
    cache.mode = "MANUAL" if mode in {"CACHE", "MANUAL_CACHE"} else mode


def get_cache_node_info(cache=None):
    """Return the localized guide, or include it in a node settings dictionary."""
    if cache is None:
        return ui.usage_text()
    if cache.bl_idname != PASS_CACHE_NODE_ID:
        raise ValueError("Use a Compositor Frame Cache node")

    fields = (
        "mode", "resolution_percent", "on_mouse_up", "follow_viewport",
        "freeze_render_frames", "auto_fill_render_frames", "show_output_preview", "use_resident_renderer",
    )
    settings = {}
    for name in fields:
        prop = cache.bl_rna.properties[name]
        value = getattr(cache, name)
        description = prop.enum_items[value].description if name == "mode" else prop.description
        settings[name] = {"value": value, "description": description}

    readme = Path(__file__).with_name("README.md")
    if not readme.is_file():
        readme = readme.parent.parent / "README.md"
    return {
        "name": cache.name,
        "type": cache.bl_idname,
        "description": cache.bl_description,
        "settings": settings,
        "usage": ui.usage_text(),
        "python_api": {
            "module": __package__,
            "documentation": str(readme),
            "section": "Python API",
        },
    }


class CompositorNodeRenderPassCache(bpy.types.CompositorNodeCustomGroup):
    bl_idname = PASS_CACHE_NODE_ID
    bl_label = "Compositor Frame Cache"
    bl_description = "Capture multiple render passes or pass through the live inputs. See the add-on description for details."
    bl_translation_context = CONTEXT
    bl_width_default = 220
    bl_width_min = 200

    captured_frame: IntProperty(options={"HIDDEN"})
    show_output_preview: BoolProperty(
        name="Output Preview", description="Show the first output channel’s current image above the node",
        default=True, options=set(), translation_context=CONTEXT, update=preview.update,
    )
    on_mouse_up: BoolProperty(
        name="Refresh on Mouse Up",
        description="Refresh on mouse release after scrubbing or editing cache inputs. Disable to refresh in real time while dragging or editing",
        default=True,
        options=set(),
        translation_context=CONTEXT,
        update=_mouse_up_changed,
    )
    use_resident_renderer: BoolProperty(
        name="Resident Offscreen Renderer",
        description="Keep the real-time renderer running in the background to avoid loading and unloading it. If you save and reopen the project with this option enabled, start it again manually",
        default=False, options=set(), translation_context=CONTEXT, update=_resident_changed,
    )
    resident_preview_checkbox: BoolProperty(
        name="Resident Offscreen Renderer",
        description="Keep the real-time renderer running in the background to avoid loading and unloading it. If you save and reopen the project with this option enabled, start it again manually",
        options={"SKIP_SAVE"}, translation_context=CONTEXT,
        get=_resident_checkbox_get, set=_resident_checkbox_set,
    )
    follow_viewport: BoolProperty(
        name="Follow Viewport Zoom",
        description="When enabled, render the cache using the zoomed viewport bounds and resolution. If camera passepartout opacity is 1, skip the area outside the camera frame. When disabled, use the active camera bounds and scene resolution, then resample to the viewport resolution for display in the viewport",
        default=False, options=set(), translation_context=CONTEXT, update=_follow_viewport_changed,
    )
    # Keep the original RNA field and saved values for old files and scripts.
    auto_fill_render_frames: BoolProperty(default=True, options={"HIDDEN"})
    freeze_render_frames: BoolProperty(
        name="Freeze Frames in Final Render",
        description="When enabled, composite with the nearest cached frame during final rendering. When disabled, render and composite the current frame, reusing its cache if valid and at final render resolution",
        default=False, options={"SKIP_SAVE"}, translation_context=CONTEXT,
        get=lambda self: not self.auto_fill_render_frames,
        set=lambda self, value: setattr(self, "auto_fill_render_frames", not value),
    )
    resolution_percent: IntProperty(
        name="Cache Resolution Scale", default=100, min=1, max=100, subtype="PERCENTAGE",
        description=ui._RESOLUTION_DESCRIPTION,
        options=set(), translation_context=CONTEXT, update=_resolution_changed,
    )
    show_resolution_settings: BoolProperty(name="Resolution", default=False, options=set(), translation_context=CONTEXT)
    mode: EnumProperty(
        name="Playback",
        items=(
            ("BYPASS", "Bypass", "Pass each input straight through to its corresponding output", 0),
            ("LIVE", "Live", "Refresh automatically when scrubbing the timeline, playing the animation or editing the project", 2),
            ("MANUAL", "Manual Cache", "Refresh only when you choose to do so", 1),
        ),
        translation_context=CONTEXT,
        default="BYPASS",
        options=set(),
        update=_pass_mode_changed,
    )

    def init(self, context):
        tree = bpy.data.node_groups.new("Compositor Frame Cache Playback", "CompositorNodeTree")
        tree["frame_cache_private"] = True
        live = tree.nodes.new("NodeGroupInput")
        live.location = (-440, 200)
        tree.nodes.new("NodeGroupOutput")
        _add_channel(tree, "RGBA", "Pass 1")
        self.node_tree = tree
        preview.update(self, context)

    def copy(self, source):
        _copy_playback(self, source)
        if not storage.is_internal() and self.mode == "LIVE" and self.follow_viewport:
            from . import viewport_follow
            viewport_follow.update(self)

    def free(self):
        from . import capture, manual_refresh, resident, viewport_follow

        manual_refresh.cancel(self)
        viewport_follow.forget(self)
        resident.forget(self)
        storage.clear_viewport(self, restore=False)
        storage.retire_node(self)
        capture.forget_cache_error(self)
        preview.forget(self)

    def insert_link(self, link):
        if link.to_node == self and not bpy.app.background and not storage.is_internal():
            _queue_channel_sync(self)

    def update(self):
        if (
            not bpy.app.background
            and not storage.is_internal()
            and self.node_tree
            and self.id_data.is_editable
            and next(_channel_sync_changes(self), None)
        ):
            _queue_channel_sync(self)

    def playback_nodes(self):
        by_pass = {
            node["cache_input"]: node
            for node in self.node_tree.nodes
            if node.bl_idname == "CompositorNodeImage" and "cache_input" in node
        }
        return tuple(by_pass[socket.identifier] for socket in self.inputs)

    def has_cache(self):
        return bool(bpy.context.scene and storage.frames(self, bpy.context.scene))

    def draw_label(self):
        return interface_text(self.bl_label)

    def draw_buttons(self, context, layout):
        ui.draw_cache_header(self, context, layout)
        controls = layout.split(factor=0.66)
        controls.enabled = not ui.bake_in_progress()
        mode = controls.column(align=True)
        mode.label(text="Playback Mode", text_ctxt=CONTEXT)
        mode.prop(self, "mode", text="")
        channels = controls.column(align=True)
        title = channels.row()
        title.alignment = "RIGHT"
        title.label(text="Channels", text_ctxt=CONTEXT)
        buttons = channels.row(align=True)
        buttons.alignment = "RIGHT"
        add = buttons.operator(NODE_OT_add_cache_channel.bl_idname, text="", icon="ADD")
        add.node_name = self.name
        remove = buttons.row(align=True)
        remove.enabled = len(self.inputs) > 1
        operation = remove.operator(NODE_OT_remove_cache_channel.bl_idname, text="", icon="REMOVE")
        operation.node_name = self.name

        row = layout.row()
        row.enabled = self.mode != "BYPASS" and not _render_in_progress()
        operator = row.operator(NODE_OT_refresh_volume_cache.bl_idname, icon="FILE_REFRESH")
        operator.node_name = self.name
        ui.draw_cache_settings(self, context, layout)


def _render_in_progress():
    from . import capture, manual_refresh
    return manual_refresh.working() or capture.render_paused() or bpy.app.is_job_running("RENDER")


def _active_cache(context, node_name):
    tree = getattr(context.space_data, "edit_tree", None)
    return tree.nodes.get(node_name) if tree else None


class NODE_OT_add_cache_channel(bpy.types.Operator):
    bl_idname = "node.add_pass_cache_channel"
    bl_label = "Add Channel"
    bl_description = "Add a cache input and output pair"
    bl_translation_context = CONTEXT
    bl_options = {"UNDO", "INTERNAL"}

    node_name: StringProperty(options={"HIDDEN", "SKIP_SAVE"})
    def execute(self, context):
        cache = _active_cache(context, self.node_name)
        if cache is None or cache.bl_idname != PASS_CACHE_NODE_ID:
            return {"CANCELLED"}
        add_cache_channel(cache)
        return {"FINISHED"}


class NODE_OT_remove_cache_channel(bpy.types.Operator):
    bl_idname = "node.remove_pass_cache_channel"
    bl_label = "Remove Channel"
    bl_description = "Remove the last cache channel"
    bl_translation_context = CONTEXT
    bl_options = {"UNDO", "INTERNAL"}

    node_name: StringProperty(options={"HIDDEN", "SKIP_SAVE"})

    def execute(self, context):
        cache = _active_cache(context, self.node_name)
        if cache is None or cache.bl_idname != PASS_CACHE_NODE_ID or len(cache.inputs) < 2:
            return {"CANCELLED"}
        remove_cache_channel(cache)
        return {"FINISHED"}


class NODE_OT_refresh_volume_cache(bpy.types.Operator):
    bl_idname = "node.refresh_volume_cache"
    bl_label = "Refresh Cache"
    bl_description = "Refresh this node's cache for the current frame"
    bl_translation_context = CONTEXT
    bl_options = {"REGISTER", "UNDO"}

    node_name: StringProperty(options={"HIDDEN", "SKIP_SAVE"})

    def execute(self, context):
        cache = _active_cache(context, self.node_name)
        if cache is None or cache.bl_idname != PASS_CACHE_NODE_ID:
            self.report({"ERROR"}, report_text("Cache node was not found in the current group"))
            return {"CANCELLED"}
        from . import capture, live_refresh, manual_refresh, resident, viewport_follow

        if cache.mode == "BYPASS":
            return {"CANCELLED"}
        if resident.active(cache):
            scene = context.scene
            if not resident.status(cache) or resident.needs_background_capture(cache, capture._graph_for(cache, scene)):
                storage.mark_stale(cache, scene, frame=scene.frame_current)
                return {"FINISHED"}
        try:
            if cache.mode == "MANUAL" and not bpy.app.background:
                manual_refresh.start(cache, context)
                self.report({"INFO"}, report_text("Refreshing manual cache…"))
                return {"FINISHED"}
            if cache.mode == "LIVE" and not bpy.app.background:
                if _render_in_progress() or capture._busy:
                    raise RuntimeError("Wait for the current render to finish")
                scene = context.scene
                graph = capture._graph_for(cache, scene)
                viewport = viewport_follow.reference(cache, scene)
                if viewport and not storage.viewport_eligible(cache, scene, viewport, graph=graph):
                    viewport = None
                live_refresh.cancel(requeue=True)
                request = capture.Request(cache, graph, scene.frame_current, scene.frame_subframe, viewport=viewport)
                if not live_refresh.start((request,)):
                    raise RuntimeError(capture.capture_error(cache))
                return {"FINISHED"}
            refresh_pass_cache(cache, scene=context.scene)
        except Exception as error:
            self.report(
                {"ERROR"},
                report_text("Cache refresh failed: {error}").format(error=report_text(str(error))),
            )
            return {"CANCELLED"}
        self.report(
            {"INFO"},
            report_text("Cached frame {frame}").format(frame=context.scene.frame_current),
        )
        return {"FINISHED"}


def _draw_add_menu(menu, context):
    menu.layout.separator()
    cls = CompositorNodeRenderPassCache
    operator = menu.layout.operator("node.add_node", text=cls.bl_label, text_ctxt=CONTEXT)
    operator.type = cls.bl_idname
    operator.use_transform = True


_CLASSES = (
    CompositorNodeRenderPassCache,
    NODE_OT_add_cache_channel,
    NODE_OT_remove_cache_channel,
    NODE_OT_refresh_volume_cache,
)


def register():
    from . import bake, capture, live_refresh, manual_refresh, migration, resident

    bpy.app.translations.register(__name__, TRANSLATIONS)
    for cls in _CLASSES:
        bpy.utils.register_class(cls)
    getattr(bpy.types, _ADD_MENU).append(_draw_add_menu)
    migration.register()
    ui.register()
    # A bake can restore its playback while stopping for undo or redo.
    bake.register()
    live_refresh.register()
    manual_refresh.register()
    storage.register()
    resident.register()
    capture.register()
    preview.register()


def unregister():
    from . import bake, capture, live_refresh, manual_refresh, migration, resident

    bake.unregister()
    live_refresh.unregister()
    manual_refresh.unregister()
    preview.unregister()
    capture.unregister()
    resident.unregister()
    storage.unregister()
    ui.unregister()
    migration.unregister()
    if bpy.app.timers.is_registered(_sync_pending_channels):
        bpy.app.timers.unregister(_sync_pending_channels)
    _pending_sync.clear()
    getattr(bpy.types, _ADD_MENU).remove(_draw_add_menu)
    for cls in reversed(_CLASSES):
        bpy.utils.unregister_class(cls)
    bpy.app.translations.unregister(__name__)

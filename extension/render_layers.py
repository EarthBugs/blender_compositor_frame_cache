# SPDX-License-Identifier: GPL-3.0-or-later

"""Choose temporary compositor and View Layer settings for formal renders."""

import re

import bpy

from . import storage
from .capture import Graph, Port, _group_output, _inputs
from .ui import log


_RENDER_LAYERS = "CompositorNodeRLayers"
_GROUP = "CompositorNodeGroup"
_FILE_OUTPUT = "CompositorNodeOutputFile"
_VIEWER = "CompositorNodeViewer"
_SIDE_OUTPUTS = {_FILE_OUTPUT, _VIEWER, "GeometryNodeWarning"}
_SCALAR_SCENE_PROPERTY = re.compile(r'\["(?:[^"\\]|\\.)+"\]')
_KNOWN_RENDER_ENGINES = {"BLENDER_EEVEE", "CYCLES"}
_restorations = set()


def _animated(id_data):
    animation = id_data.animation_data
    return bool(animation and (animation.action or animation.drivers or animation.nla_tracks))


def _scene_settings_animated(scene):
    animation = scene.animation_data
    if not animation:
        return False
    if animation.drivers or animation.nla_tracks:
        return True
    action = animation.action
    if action is None:
        return False
    if not animation.action_slot or len(action.layers) != 1:
        return True
    strips = action.layers[0].strips
    if len(strips) != 1 or strips[0].type != "KEYFRAME":
        return True
    bag = strips[0].channelbag(animation.action_slot)
    if bag is None:
        return True
    # Direct numeric user properties cannot keyframe render settings or View
    # Layers. Any drivers and animated compositor trees remain separate guards.
    for curve in bag.fcurves:
        path = curve.data_path
        if not _SCALAR_SCENE_PROPERTY.fullmatch(path):
            return True
        try:
            if not isinstance(scene.path_resolve(path), (bool, int, float)):
                return True
        except ValueError:
            return True
    return False


def _strips(scene):
    editor = scene.sequence_editor
    return editor.strips_all if editor else ()


def _multilayer(settings):
    return settings.media_type == "MULTI_LAYER_IMAGE" or settings.file_format == "OPEN_EXR_MULTILAYER"


def _reads_render_result_image(node):
    # Unknown implicit render consumers cannot be replaced by pass sequences.
    if getattr(node, "source", None) == "RENDER" and hasattr(node, "scene"):
        return True
    image = getattr(node, "image", None)
    return isinstance(image, bpy.types.Image) and image.type == "RENDER_RESULT"


def _opaque_node(node):
    kind = node.bl_idname
    return kind not in {_GROUP, storage.PASS_CACHE} and (
        kind == "NodeUndefined" or node.type in {"CUSTOM", "CUSTOM GROUP", "UNDEFINED"}
        or getattr(node, "node_tree", None) is not None
    )


def _native_layers_required(scene, trees):
    render = scene.render
    if (
        render.engine not in _KNOWN_RENDER_ENGINES
        or not render.use_compositing or render.use_single_layer or render.use_multiview
        or render.use_render_cache or _multilayer(render.image_settings)
        or (render.use_sequencer and _strips(scene)) or _scene_settings_animated(scene)
        or any(_animated(tree) for tree in trees)
    ):
        return True
    for tree in trees:
        for node in tree.nodes:
            if _reads_render_result_image(node) or _opaque_node(node):
                # These consumers can require native passes outside the links
                # represented by the add-on's compositor graph.
                return True
    return False


def _external_consumers(scene):
    """Retain native layers referenced by other scenes in this file."""
    protected = set()
    for other in bpy.data.scenes:
        if other == scene:
            continue
        if other.background_set == scene or any(
            strip.type == "SCENE" and strip.scene == scene for strip in _strips(other)
        ):
            return set(scene.view_layers)
        trees = tuple(storage._scene_trees(other))
        dynamic = _animated(other) or any(_animated(tree) for tree in trees)
        for tree in trees:
            for node in tree.nodes:
                if _reads_render_result_image(node) or _opaque_node(node):
                    return set(scene.view_layers)
                if node.bl_idname == _RENDER_LAYERS and node.scene == scene:
                    layer = scene.view_layers.get(node.layer)
                    if layer is None or dynamic:
                        return set(scene.view_layers)
                    protected.add(layer)
    return protected


def _packed_full_output(record, channel, scene):
    image = record.images.get(channel)
    if not (record.full_resolution and image and image.packed_file and image.packed_file.size):
        return False
    # Current records have been checked against their signature during final
    # preparation. Old records carry no contract for post-scale output sizes.
    return bool(record.resolution_signature) or tuple(image.size) == storage.render_output_size(scene)


def _manual_outputs(graph, scene, animation):
    from .animation import owns, render_records
    from .capture import formal_animation_frames

    covered = set()
    for cache in graph.occurrences:
        if cache.mute or cache.mode != "MANUAL" or cache.node_tree is None or not cache.node_tree.is_editable:
            continue
        try:
            graph.path(cache)
        except ValueError:
            continue
        if animation:
            records = render_records(cache, scene)
            if cache.auto_fill_render_frames and len(records) != len(formal_animation_frames(scene)):
                continue
            selected = tuple(records.values())
        else:
            source_frame, record = storage._chosen(cache, scene, scene.frame_current, final=True)
            if cache.auto_fill_render_frames and source_frame != scene.frame_current:
                continue
            selected = (record,) if record else ()
        if not selected:
            continue
        if len(selected) > 1 and not owns(cache):
            continue
        for playback in cache.playback_nodes():
            channel = playback["cache_input"]
            # Manual deliberately plays the chosen snapshot even if past edits
            # have marked its source stale. The packed image is what matters.
            if not owns(cache) and len(selected) == 1 and playback.image != selected[0].images.get(channel):
                continue
            if all(_packed_full_output(record, channel, scene) for record in selected):
                covered.add((cache, playback["cache_output"]))
    return covered


def _roots(graph, output):
    if output and not output.mute:
        yield from (Port((), socket) for socket in output.inputs if socket.enabled)
    pending = [(graph.root, ())]
    while pending:
        tree, path = pending.pop()
        for node in tree.nodes:
            if node.mute:
                continue
            if node.bl_idname == _GROUP and node.node_tree:
                pending.append((node.node_tree, (*path, node)))
            elif node.bl_idname in _SIDE_OUTPUTS:
                # A File Output can still execute inside a disconnected group.
                # Viewers depend on the active editor group. Protect every
                # unmuted candidate when that context is not available here.
                yield from (Port(path, socket) for socket in node.inputs if socket.enabled)


def use_safe_compositor_device(scene, cleanup):
    render = scene.render
    if (
        bpy.app.version[:2] != (5, 2) or render.compositor_device != "GPU"
        or not render.use_compositing or not scene.is_editable
        or scene.compositing_node_group is None
    ):
        return

    graph = Graph(scene)
    pending = list(_roots(graph, _group_output(graph.root)))
    seen = set()
    while pending:
        port = pending.pop()
        if port in seen:
            continue
        seen.add(port)
        node = port.node
        if (
            port.socket.is_output and node.bl_idname == _RENDER_LAYERS and not node.mute
            and node.scene and node.scene != scene
        ):
            break
        # Follow cache inputs as well. A native pass can still be evaluated
        # on a branch with Manual playback.
        pending.extend(graph.predecessors(port))
    else:
        return

    def set_device(device):
        try:
            with storage.internal():
                render.compositor_device = device
        except ReferenceError:
            # The scene can be removed before an asynchronous render ends.
            pass

    # Blender 5.2 can crash while acquiring a GPU pass texture from another scene.
    _temporary_render_settings(cleanup, lambda: set_device("CPU"), lambda: set_device("GPU"))
    log("final_render_cpu_cross_scene", scene=scene.name, source=node.scene.name)


def final_cache_outputs(graph):
    """Find cache output sockets reached by formal sinks before Manual playback."""
    if graph.root is None or not graph.scene.render.use_compositing:
        return set()
    trees = tuple(storage._scene_trees(graph.scene))
    if (_scene_settings_animated(graph.scene) or any(_animated(tree) for tree in trees)
        or any(_opaque_node(node) for tree in trees for node in tree.nodes)):
        return None

    seen, outputs = set(), set()
    pending = list(_roots(graph, _group_output(graph.root)))
    while pending:
        port = pending.pop()
        if port in seen:
            continue
        seen.add(port)
        node = port.node
        if port.socket.is_output and node in graph.occurrences and not node.mute:
            if node.mode != "BYPASS":
                outputs.add(port)
            if node.mode == "MANUAL":
                continue
        pending.extend(graph.predecessors(port))
    return outputs


def final_manual_caches(graph):
    outputs = final_cache_outputs(graph)
    return None if outputs is None else {port.node for port in outputs if port.node.mode == "MANUAL"}


def _consumed_layers(graph, roots, manual_outputs):
    # The same output can reach a sink both directly and through a Manual
    # cache. Keep those visits distinct so the direct path retains the layer.
    cached, native, seen = set(), set(), set()
    pending = [(port, False) for port in roots]
    while pending:
        port, via_manual = pending.pop()
        if (port, via_manual) in seen:
            continue
        seen.add((port, via_manual))
        node = port.node
        if port.socket.is_output and not node.mute:
            if node.bl_idname == _RENDER_LAYERS:
                owner = node.scene or graph.scene
                if owner == graph.scene:
                    layer = owner.view_layers.get(node.layer)
                    if layer is None:
                        return set(), set(graph.scene.view_layers)
                    (cached if via_manual else native).add(layer)
                continue
            via_manual |= (node, port.socket.identifier) in manual_outputs
        pending.extend((upstream, via_manual) for upstream in graph.predecessors(port))
    return cached, native


def skippable_layers(scene, *, animation):
    """Return enabled layers with no reference or only packed snapshot uses."""
    enabled = tuple(layer for layer in scene.view_layers if layer.use)
    root = scene.compositing_node_group
    output = _group_output(root) if root else None
    if (
        not scene.is_editable or len(enabled) < 2
        or output is None or output.mute or not output.inputs or not _inputs(output.inputs[0])
    ):
        return ()
    trees = tuple(storage._scene_trees(scene))
    if _native_layers_required(scene, trees):
        return ()
    graph = Graph(scene)
    if not any(cache.mode != "BYPASS" and not cache.mute for cache in graph.occurrences):
        return ()
    covered = _manual_outputs(graph, scene, animation)
    _cached, native = _consumed_layers(graph, _roots(graph, output), covered)
    native.update(_external_consumers(scene))
    skipped = tuple(layer for layer in enabled if layer not in native)
    # Blender still needs one engine layer to create the composited Render Result.
    if len(skipped) == len(enabled):
        active = bpy.context.view_layer if bpy.context.scene == scene else None
        anchor = active if active in enabled else enabled[0]
        return tuple(layer for layer in skipped if layer != anchor)
    return skipped


def _set_use(layers, enabled):
    with storage.internal():
        for layer in layers:
            try:
                layer.use = enabled
            except ReferenceError:
                # A layer deleted after render launch no longer needs restoration.
                continue


def _temporary_render_settings(cleanup, apply, revert):
    def before_save(_filename):
        revert()

    def after_save(_filename):
        apply()

    def restore(*_):
        if restore in _restorations:
            _restorations.remove(restore)
            for handlers, callback in hooks:
                if callback in handlers:
                    handlers.remove(callback)
            revert()

    # If Blender saves during an asynchronous render, serialize the original
    # settings and then reapply the temporary settings.
    hooks = (
        (bpy.app.handlers.save_pre, before_save),
        (bpy.app.handlers.save_post, after_save),
        (bpy.app.handlers.save_post_fail, after_save),
        (bpy.app.handlers.load_pre, restore),
    )
    cleanup.callback(restore)
    _restorations.add(restore)
    for handlers, callback in hooks:
        handlers.append(callback)
    apply()


def skip_cached_layers(scene, cleanup, *, animation):
    try:
        layers = skippable_layers(scene, animation=animation)
    except (AttributeError, ReferenceError, RuntimeError, TypeError, ValueError) as error:
        log("final_render_keep_native_layers", scene=scene.name, error=str(error))
        return
    if not layers:
        return

    _temporary_render_settings(cleanup, lambda: _set_use(layers, False), lambda: _set_use(layers, True))
    log("final_render_skip_view_layers", scene=scene.name, layers=[layer.name for layer in layers])


def restore_render_settings():
    for restore in tuple(_restorations):
        restore()

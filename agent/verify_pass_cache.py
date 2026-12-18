# SPDX-License-Identifier: GPL-3.0-or-later

"""Check typed render-pass caching in Blender 5.2 LTS."""

from pathlib import Path
import os
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import sys

import bpy
import numpy as np

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))
from verify_cache import addon, direct_source, exr_channels, file_output, new_tree, pixels


def socket_by_id(sockets, identifier):
    return next(socket for socket in sockets if socket.identifier == identifier)


def editor(tree, group=None):
    window = bpy.context.window
    area = next(area for area in window.screen.areas if area.type in ("VIEW_3D", "NODE_EDITOR"))
    area.type = "NODE_EDITOR"
    area.ui_type = "CompositorNodeTree"
    area.spaces.active.path.start(tree)
    if group:
        area.spaces.active.path.append(group.node_tree, node=group)
    return bpy.context.temp_override(window=window, area=area)


def check_menu_and_resize(root, group):
    # Inspect the callback Blender attaches to the compositor-specific Add contents.
    menu = bpy.types.NODE_MT_compositor_node_add_all
    draw = next(fn for fn in menu.draw._draw_funcs if fn.__module__ == addon.__name__)
    entries = []

    def operator(idname, *, text, text_ctxt):
        item = SimpleNamespace(
            idname=idname,
            label=bpy.app.translations.pgettext_iface(text, text_ctxt),
        )
        entries.append(item)
        return item

    layout = SimpleNamespace(operator=operator, separator=lambda: None)
    old_language = bpy.context.preferences.view.language
    try:
        for locale, expected in (
            ("en_US", ("Compositor Frame Cache",)),
            ("zh_HANS", ("合成器帧缓存",)),
            ("zh_HANT", ("合成器影格快取",)),
        ):
            bpy.context.preferences.view.language = locale
            entries.clear()
            draw(SimpleNamespace(layout=layout), bpy.context)
            assert tuple(item.label for item in entries) == expected
            assert all(item.idname == "node.add_node" and item.use_transform for item in entries)
            with editor(root, group):
                assert bpy.ops.node.add_node(type=entries[0].type, use_transform=False) == {"FINISHED"}
                cache = group.node_tree.nodes.active
                assert cache.bl_idname == addon.PASS_CACHE_NODE_ID
                assert cache.draw_label() == expected[0]
                assert cache.mode == "BYPASS" and len(cache.inputs) == len(cache.outputs) == 1
                assert bpy.ops.node.add_pass_cache_channel(node_name=cache.name) == {"FINISHED"}
                assert len(cache.inputs) == len(cache.outputs) == 2
                assert bpy.ops.node.remove_pass_cache_channel(node_name=cache.name) == {"FINISHED"}
                assert len(cache.inputs) == len(cache.outputs) == 1
                group.node_tree.nodes.remove(cache)
    finally:
        bpy.context.preferences.view.language = old_language
    print("ADD_MENU_AND_RESIZE_OK=en_US,zh_HANS,zh_HANT", flush=True)


def setup_case(shot):
    scene = bpy.context.scene
    if shot:
        nested = bpy.data.node_groups[os.environ["CACHE_SHOT_SOURCE_GROUP"]]
        source = next(node for node in nested.nodes if node.bl_idname == "CompositorNodeRLayers")
        sockets = [socket_by_id(source.outputs, key) for key in ("Shadow", os.environ["CACHE_SHOT_AOV"])]
        legacy = next(node for node in bpy.data.node_groups[os.environ["CACHE_SHOT_LEGACY_GROUP"]].nodes
                      if node.bl_idname == addon.PASS_CACHE_NODE_ID)
        assert legacy.mode == "MANUAL" and legacy.playback_nodes()[0].image.packed_file
        print(f"LEGACY_VOLUME_CACHE_OK={legacy.captured_frame}", flush=True)
        return scene, nested, source, sockets

    scene.render.resolution_x = scene.render.resolution_y = 96
    scene.render.resolution_percentage = 100
    scene.eevee.taa_render_samples = 8
    if "--test-render-cycles" in sys.argv:
        scene.render.engine = "CYCLES"
        scene.cycles.device = "CPU"
        scene.cycles.samples = 4
        scene.cycles.use_denoising = False
    layer = scene.view_layers[0]
    layer.use_pass_normal = True
    aov = layer.aovs.add()
    aov.name = "Probe — signed/HDR"
    aov.type = "VALUE"
    material = bpy.data.materials.new("Probe")
    bpy.data.objects["Cube"].data.materials.clear()
    bpy.data.objects["Cube"].data.materials.append(material)
    writer = material.node_tree.nodes.new("ShaderNodeOutputAOV")
    writer.aov_name = aov.name
    value_port = socket_by_id(writer.inputs, "Value")
    value_port.default_value = -2.1234567
    value_port.keyframe_insert(data_path="default_value", frame=1)
    value_port.default_value = 13.876543
    value_port.keyframe_insert(data_path="default_value", frame=2)
    scene.frame_set(1)

    nested = new_tree("Nested")
    source = direct_source(nested, scene, layer.name)
    sockets = [socket_by_id(source.outputs, name) for name in ("Image", aov.name, "Normal")]
    for socket in sockets:
        target = nested.nodes.new("NodeReroute")
        nested.links.new(socket, target.inputs[0])
    root = new_tree("Main")
    group = root.nodes.new("CompositorNodeGroup")
    group.node_tree = nested
    root.links.new(group.outputs[0], root.nodes.get("Group Output").inputs[0])
    scene.compositing_node_group = root
    check_menu_and_resize(root, group)
    return scene, nested, source, sockets


def output_routes(nested, cache):
    output = next(node for node in nested.nodes if node.bl_idname == "NodeGroupOutput" and node.is_active_output)
    ids = []
    for index, port in enumerate(cache.outputs):
        interface = nested.interface.new_socket(
            name=f"Proof {index}", in_out="OUTPUT", socket_type=port.bl_idname,
        )
        ids.append(interface.identifier)
        nested.links.new(port, socket_by_id(output.inputs, interface.identifier))
    return ids


def render_exports(scene, layer, nested, output_ids, directory, *, direct_ids=()):
    tree = new_tree("Pass Cache Proof")
    group = tree.nodes.new("CompositorNodeGroup")
    group.node_tree = nested
    ports = [socket_by_id(group.outputs, key) for key in output_ids]
    if direct_ids:
        source = direct_source(tree, scene, layer.name)
        ports.extend(socket_by_id(source.outputs, key) for key in direct_ids)
    tree.links.new(ports[0], tree.nodes.get("Group Output").inputs[0])
    for index, port in enumerate(ports):
        subdir = directory / str(index)
        subdir.mkdir(parents=True)
        file_output(tree, port, subdir)
    original = scene.compositing_node_group
    settings = scene.render.use_compositing, scene.render.use_sequencer, scene.render.compositor_precision
    enabled = layer.use
    try:
        scene.compositing_node_group = tree
        scene.render.use_compositing = True
        scene.render.use_sequencer = False
        scene.render.compositor_precision = "FULL"
        layer.use = True
        assert bpy.ops.render.render(scene=scene.name, layer=layer.name, write_still=False) == {"FINISHED"}
    finally:
        scene.compositing_node_group = original
        scene.render.use_compositing, scene.render.use_sequencer, scene.render.compositor_precision = settings
        layer.use = enabled
        bpy.data.node_groups.remove(tree)
    data = []
    for index in range(len(ports)):
        path, = (directory / str(index)).glob("*.exr")
        image = bpy.data.images.load(str(path), check_existing=False)
        data.append(pixels(image))
        bpy.data.images.remove(image)
    return data


def assert_equal(left, right):
    for index, (got, expected) in enumerate(zip(left, right, strict=True)):
        assert np.array_equal(got, expected), (index, np.max(np.abs(got - expected)))


def check_automatic_type(cache, nested, source):
    current_pairs = len(cache.inputs)
    added = addon.add_cache_channel(cache)
    socket_id = added.identifier
    value = source.outputs[1]  # Built-in Alpha. Resolve connection type from its RNA.
    nested.links.new(value, added)
    addon._queue_channel_sync(cache)
    bpy.app.timers.unregister(addon._sync_pending_channels)
    addon._sync_pending_channels()
    assert len(cache.inputs) == current_pairs + 1
    current = socket_by_id(cache.inputs, socket_id)
    assert current.bl_idname == value.bl_idname == cache.outputs[-1].bl_idname
    assert current.links[0].from_socket == value and current.name == value.name
    addon.remove_cache_channel(cache)
    assert len(cache.inputs) == len(cache.outputs) == current_pairs


def run(directory, *, shot=False):
    scene, nested, source, sockets = setup_case(shot)
    layer = scene.view_layers[source.layer]
    original = scene.compositing_node_group
    source_ids = tuple(socket.identifier for socket in sockets)
    targets = [socket.links[0].to_socket for socket in sockets]
    cache = addon.migrate_pass_cache(nested, sockets)
    assert addon.migrate_pass_cache(nested, sockets) == cache
    assert cache.mode == "BYPASS"
    assert [socket.bl_idname for socket in cache.outputs] == [socket.bl_idname for socket in sockets]
    if shot:
        shadow_target = nested.nodes[os.environ["CACHE_SHOT_SHADOW_TARGET"]].inputs[1]
        mask_target = nested.nodes[os.environ["CACHE_SHOT_MASK_TARGET"]].inputs[0]
        for index, target in enumerate((shadow_target, mask_target)):
            assert target.links[0].from_socket == cache.outputs[index]
        if cache.has_cache():
            addon.set_pass_cache_mode(cache, "CACHE")
            addon.set_pass_cache_mode(cache, "BYPASS")
            print("EXISTING_MULTI_PASS_CACHE_REUSED", flush=True)
    else:
        assert all(target.links[0].from_node == cache for target in targets)
    check_automatic_type(cache, nested, source)
    ids = output_routes(nested, cache)
    count = len(ids)
    frame = scene.frame_current
    baseline = render_exports(scene, layer, nested, ids, directory / "frame1", direct_ids=source_ids)
    assert_equal(baseline[:count], baseline[count:])
    assert np.isfinite(baseline[1]).all()
    if not shot:
        assert baseline[1][..., 0].min() < -2.0
    print(f"LIVE_DIRECT_FRAME_{frame}_MAX_ABS_ERROR=0", flush=True)

    render_count = []

    def started(render_scene):
        render_count.append((render_scene.name, render_scene.frame_current))

    original_language = bpy.context.preferences.view.language
    bpy.context.preferences.view.language = "zh_HANS"
    layer.use = False
    bpy.app.handlers.render_pre.append(started)
    original_capture_tree = addon._capture_tree

    def add_same_render_exports(tree, capture_scene, capture_layer, workdir, passes):
        original_capture_tree(tree, capture_scene, capture_layer, workdir, passes)
        capture_source = next(node for node in tree.nodes if node.bl_idname == "CompositorNodeRLayers")
        for index, item in enumerate(passes):
            folder = directory / "same-render" / str(index)
            folder.mkdir(parents=True)
            file_output(tree, socket_by_id(capture_source.outputs, item.identifier), folder)

    if shot:
        addon._capture_tree = add_same_render_exports
    try:
        images = addon.refresh_pass_cache(cache)
    finally:
        addon._capture_tree = original_capture_tree
        bpy.app.handlers.render_pre.remove(started)
        bpy.context.preferences.view.language = original_language
    assert render_count == [(scene.name, frame)], render_count
    assert tuple(images) == source_ids
    assert not layer.use and scene.compositing_node_group == original
    assert cache.mode == "BYPASS" and cache.has_cache()
    for index, image in enumerate(images.values()):
        channels = exr_channels(image)
        assert set(channels.values()) == {2}, channels  # OpenEXR FLOAT
        assert len(channels) == (1 if sockets[index].type == "VALUE" else 4), channels
    print("CAPTURED_ALL_PASSES_IN_ONE_RENDER=1", flush=True)

    captured_reference = baseline[count:]
    if shot:
        captured_reference = []
        for index in range(count):
            path, = (directory / "same-render" / str(index)).glob("*.exr")
            reference_image = bpy.data.images.load(str(path), check_existing=False)
            captured_reference.append(pixels(reference_image))
            bpy.data.images.remove(reference_image)
        errors = [float(np.max(np.abs(a - b))) for a, b in zip(captured_reference, baseline[count:], strict=True)]
        print(f"INDEPENDENT_RENDER_MAX_ABS_ERROR={errors}", flush=True)

    scene.frame_set(frame + (11 if shot else 1))
    addon.set_pass_cache_mode(cache, "CACHE")
    if shot:
        playback_scene = bpy.data.scenes.new("Playback Proof Scene")
        playback_scene.camera = scene.camera
        playback_scene.collection.objects.link(scene.camera)
        playback_scene.render.resolution_x = scene.render.resolution_x
        playback_scene.render.resolution_y = scene.render.resolution_y
        playback_scene.render.resolution_percentage = scene.render.resolution_percentage
        playback_scene.eevee.taa_render_samples = 1
        record = addon.storage.records(cache, scene)[frame]
        addon.storage.store(cache, playback_scene, frame, record.images, full_resolution=True)
        display = playback_scene.view_layers[0]
    else:
        playback_scene = scene
        display = scene.view_layers.new("Playback")
    replay = render_exports(playback_scene, display, nested, ids, directory / "replay")
    assert_equal(replay, captured_reference)
    assert not layer.use
    print("CACHE_REPLAY_MAX_ABS_ERROR=0", flush=True)

    addon.set_pass_cache_mode(cache, "BYPASS")
    new_live = render_exports(scene, layer, nested, ids, directory / "frame2", direct_ids=source_ids)
    assert_equal(new_live[:count], new_live[count:])
    dynamic = 0 if shot else 1
    assert not np.array_equal(baseline[dynamic], new_live[dynamic])
    print(f"LIVE_DIRECT_FRAME_{scene.frame_current}_MAX_ABS_ERROR=0", flush=True)
    if shot:
        return

    import importlib
    capture = importlib.import_module(f"{addon.__name__}.capture")
    load_exr = capture._load_packed_exr

    def fail_second(path, captured_frame, render_pass):
        if render_pass.identifier == source_ids[1]:
            raise RuntimeError("Simulated failure packing the second pass")
        return load_exr(path, captured_frame, render_pass)

    capture._load_packed_exr = fail_second
    try:
        try:
            addon.refresh_pass_cache(cache)
        except RuntimeError as error:
            assert str(error) == "Simulated failure packing the second pass"
        else:
            raise AssertionError("Partial capture unexpectedly succeeded")
        assert tuple(addon.storage.records(cache, scene)[frame].images.values()) == tuple(images.values())
        assert cache.captured_frame == frame
    finally:
        capture._load_packed_exr = load_exr

    # The packed images and mode survive saving and reopening without sidecar EXRs.
    addon.set_pass_cache_mode(cache, "CACHE")
    cache_name = cache.name
    path = directory / "packed.blend"
    bpy.ops.wm.save_as_mainfile(filepath=str(path))
    bpy.ops.wm.open_mainfile(filepath=str(path))
    nested = bpy.data.node_groups["Nested"]
    reopened = nested.nodes[cache_name]
    assert reopened.mode == "MANUAL" and reopened.has_cache()
    scene = bpy.context.scene
    replay = render_exports(scene, scene.view_layers["Playback"], nested, ids, directory / "reopened")
    assert_equal(replay, baseline[count:])
    print("PACKED_SAVE_REOPEN_MAX_ABS_ERROR=0", flush=True)


with TemporaryDirectory(prefix="render-pass-cache-test-") as temp:
    run(Path(temp), shot="--shot" in sys.argv)
print("RENDER_PASS_CACHE_TESTS_PASSED", flush=True)

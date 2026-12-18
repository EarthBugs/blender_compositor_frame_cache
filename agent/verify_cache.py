# SPDX-License-Identifier: GPL-3.0-or-later

"""Background integration checks for Blender 5.2 LTS."""

import importlib
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from time import perf_counter

import bpy
import numpy as np


sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
installed_module = os.getenv("COMPOSITOR_FRAME_CACHE_TEST_MODULE") or os.getenv("VOLUME_CACHE_TEST_MODULE")
addon = importlib.import_module(installed_module or "extension")
if not installed_module:
    addon.register()

legacy_api = hasattr(addon, "CompositorNodeVolumeCache")
cache_type = addon.NODE_ID if legacy_api else addon.PASS_CACHE_NODE_ID


def playback_node(cache):
    return cache.playback_node() if legacy_api else cache.playback_nodes()[0]


def new_tree(name, *, output=True):
    tree = bpy.data.node_groups.new(name, "CompositorNodeTree")
    if output:
        tree.interface.new_socket(name="Image", in_out="OUTPUT", socket_type="NodeSocketColor")
        tree.nodes.new("NodeGroupOutput")
    return tree


def file_output(tree, socket, directory):
    node = tree.nodes.new("CompositorNodeOutputFile")
    node.directory = str(directory)
    node.file_name = "Proof"
    node.save_as_render = False
    node.format.media_type = "IMAGE"
    node.format.file_format = "OPEN_EXR"
    node.format.color_depth = "32"
    node.format.color_mode = "RGBA"
    node.file_output_items.new("RGBA", "Image")
    tree.links.new(socket, node.inputs[0])


def pixels(image):
    width, height = image.size
    assert image.is_float and image.channels == 4
    data = np.empty(width * height * 4, dtype=np.float32)
    image.pixels.foreach_get(data)
    return data.reshape(height, width, 4)


def exr_channels(image):
    import struct

    raw = image.packed_file.data
    assert raw[:4] == bytes.fromhex("762f3101")
    pos = 8
    while raw[pos]:
        end = raw.index(b"\0", pos)
        name = raw[pos:end]
        end = raw.index(b"\0", end + 1)
        size = struct.unpack_from("<I", raw, end + 1)[0]
        pos = end + 5
        if name == b"channels":
            channels = {}
            channel_pos = pos
            while raw[channel_pos]:
                end = raw.index(b"\0", channel_pos)
                channel = raw[channel_pos:end].decode()
                channels[channel] = struct.unpack_from("<I", raw, end + 1)[0]
                channel_pos = end + 17
            return channels
        pos += size
    raise AssertionError("No channel list in packed EXR")


def direct_source(tree, scene, layer_name):
    source = tree.nodes.new("CompositorNodeRLayers")
    source.scene = scene
    source.layer = layer_name
    return source


def render_proof(scene, layer, tree, socket, directory):
    directory.mkdir()
    tree.links.new(socket, tree.nodes["Group Output"].inputs[0])
    file_output(tree, socket, directory)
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
        layer.use = enabled
        scene.render.use_compositing, scene.render.use_sequencer, scene.render.compositor_precision = settings
        scene.compositing_node_group = original
    path, = directory.glob("*.exr")
    image = bpy.data.images.load(str(path), check_existing=False)
    try:
        return pixels(image)
    finally:
        bpy.data.images.remove(image)


def set_up_synthetic():
    scene = bpy.context.scene
    scene.world.color = (0.0, 0.0, 0.0)
    scene.render.engine = "BLENDER_EEVEE"
    scene.render.resolution_x = scene.render.resolution_y = 64
    scene.render.resolution_percentage = 100
    scene.eevee.taa_render_samples = 8
    bpy.data.objects.remove(bpy.data.objects["Cube"], do_unlink=True)
    bpy.ops.mesh.primitive_cube_add()
    volume = bpy.context.object
    material = bpy.data.materials.new("Volume")
    volume.data.materials.append(material)
    nodes = material.node_tree.nodes
    shader = nodes.new("ShaderNodeVolumePrincipled")
    shader.inputs["Density"].default_value = 0.4
    material.node_tree.links.new(shader.outputs["Volume"], nodes["Material Output"].inputs["Volume"])
    lamp = bpy.data.objects["Light"]
    lamp.location = (0, -1.7, 1.2)
    lamp.data.energy = 1600
    lamp.data.keyframe_insert(data_path="energy", frame=1)
    lamp.data.energy = 60
    lamp.data.keyframe_insert(data_path="energy", frame=2)
    scene.frame_set(1)

    display = bpy.context.view_layer
    reference = scene.view_layers.new("Reference Volume")
    reference.eevee.use_pass_volume_direct = True
    nested = new_tree("Nested")
    source = direct_source(nested, scene, reference.name)
    sink = nested.nodes.new("ShaderNodeMath")
    sink.operation = "SUBTRACT"
    nested.links.new(source.outputs["Volume Direct"], sink.inputs[0])
    nested.links.new(sink.outputs[0], nested.nodes["Group Output"].inputs[0])
    middle = new_tree("Middle")
    group = middle.nodes.new("CompositorNodeGroup")
    group.node_tree = nested
    middle.links.new(group.outputs[0], middle.nodes["Group Output"].inputs[0])
    root = new_tree("Main")
    group = root.nodes.new("CompositorNodeGroup")
    group.node_tree = middle
    root.links.new(group.outputs[0], root.nodes["Group Output"].inputs[0])
    scene.compositing_node_group = root
    return scene, display, reference, nested, source, sink


def verify_shot_or_synthetic(directory, *, shot):
    if shot:
        scene = bpy.data.scenes["Scene"]
        nested = bpy.data.node_groups[os.environ["CACHE_SHOT_LEGACY_GROUP"]]
        source = nested.nodes[os.environ["CACHE_SHOT_VOLUME_SOURCE"]]
        sink = nested.nodes[os.environ["CACHE_SHOT_VOLUME_TARGET"]]
        assert source.scene == scene and source.layer == os.environ["CACHE_SHOT_VOLUME_LAYER"]
        reference = scene.view_layers[source.layer]
        reference.eevee.use_pass_volume_direct = True
        display = scene.view_layers[os.environ["CACHE_SHOT_DISPLAY_LAYER"]]
    else:
        scene, display, reference, nested, source, sink = set_up_synthetic()

    original = scene.compositing_node_group
    sentinel = directory / "untouched"
    sentinel.mkdir()
    if not shot:
        file_output(original, original.nodes["Group Output"].inputs[0].links[0].from_socket, sentinel)
    source_socket = source.outputs["Volume Direct"]
    source_name, sink_name = source.name, sink.name
    reference.use = False
    scene.render.use_compositing = False
    old_layers = [(layer.name, layer.use) for layer in scene.view_layers]
    old_settings = tuple(getattr(scene.render, key) for key in (
        "use_compositing", "use_sequencer", "use_render_cache",
        "use_auto_generate_texture_cache", "compositor_precision", "filepath",
    ))
    old_trees = set(bpy.data.node_groups)
    upstream = sink.inputs[0].links[0].from_node
    already_inserted = upstream.bl_idname == cache_type
    cache = upstream if already_inserted else addon.insert_cache(nested, source_socket, sink.inputs[0])
    assert cache.inputs[0].links[0].from_socket == source_socket
    assert sink.inputs[0].links[0].from_node == cache
    assert source.name == source_name and sink.name == sink_name

    started = perf_counter()
    packed = addon.refresh_cache(cache)
    print(f"CAPTURE_SECONDS={perf_counter() - started:.2f}", flush=True)
    assert scene.compositing_node_group == original
    assert old_layers == [(layer.name, layer.use) for layer in scene.view_layers]
    assert old_settings == tuple(getattr(scene.render, key) for key in (
        "use_compositing", "use_sequencer", "use_render_cache",
        "use_auto_generate_texture_cache", "compositor_precision", "filepath",
    ))
    added_trees = set() if already_inserted else {cache.node_tree}
    assert set(bpy.data.node_groups) - old_trees == added_trees, [
        (tree.name, tree.users, tree.use_fake_user)
        for tree in set(bpy.data.node_groups) - old_trees
    ]
    assert not list(sentinel.iterdir())
    assert cache.captured_frame == scene.frame_current
    assert packed.packed_file
    assert exr_channels(packed) == dict.fromkeys("RGBA", 2)  # OpenEXR FLOAT
    captured = pixels(packed)
    assert np.isfinite(captured).all()
    assert np.count_nonzero(captured[..., :3]) > 0
    print(f"CAPTURE_DIMENSIONS={captured.shape}; RGB_MAX={captured[..., :3].max():.8g}", flush=True)

    proof = new_tree("Direct Proof")
    proof_source = direct_source(proof, scene, reference.name)
    direct = render_proof(scene, reference, proof, proof_source.outputs["Volume Direct"], directory / "direct")
    assert np.array_equal(captured, direct), np.max(np.abs(captured - direct))
    print("DIRECT_RGBA_MAX_ABS_ERROR=0", flush=True)

    # Export the inserted node through its owning group and check the four
    # channels with the source layer off at a different frame.
    assert not reference.use
    nested.interface.new_socket(name="Cache Proof", in_out="OUTPUT", socket_type="NodeSocketColor")
    nested_output = next(node for node in nested.nodes if node.bl_idname == "NodeGroupOutput" and node.is_active_output)
    nested.links.new(cache.outputs[0], nested_output.inputs["Cache Proof"])
    playback = new_tree("Playback Proof")
    group = playback.nodes.new("CompositorNodeGroup")
    group.node_tree = nested
    captured_frame = cache.captured_frame
    scene.frame_set(captured_frame + 1)

    if shot:
        # Isolate playback from the shot renderer. The nested group and custom
        # node remain the ones inserted on the actual shot's link.
        playback_scene = bpy.data.scenes.new("Playback Verification")
        playback_scene.camera = scene.camera
        playback_scene.collection.objects.link(scene.camera)
        playback_scene.render.engine = "BLENDER_EEVEE"
        playback_scene.render.resolution_x = scene.render.resolution_x
        playback_scene.render.resolution_y = scene.render.resolution_y
        playback_scene.render.resolution_percentage = scene.render.resolution_percentage
        playback_scene.eevee.taa_render_samples = 1
        playback_scene.frame_set(scene.frame_current)
        display = playback_scene.view_layers[0]
    else:
        playback_scene = scene
    replay = render_proof(playback_scene, display, playback, group.outputs["Cache Proof"], directory / "replay")
    assert np.array_equal(captured, replay), np.max(np.abs(captured - replay))
    print("DISABLED_LAYER_NEXT_FRAME_RGBA_MAX_ABS_ERROR=0", flush=True)

    nested.links.remove(cache.inputs[0].links[0])
    try:
        addon.refresh_cache(cache)
    except ValueError:
        pass
    else:
        raise AssertionError("Refresh with disconnected input unexpectedly succeeded")
    assert playback_node(cache).image == packed
    assert cache.captured_frame == captured_frame
    if shot:
        return

    # Exercise failure after changing temporary render settings.
    nested.links.new(source_socket, cache.inputs[0])
    original_camera = scene.camera
    scene.camera = None
    try:
        try:
            addon.refresh_cache(cache)
        except RuntimeError:
            pass
        else:
            raise AssertionError("Refresh with no camera unexpectedly succeeded")
        assert scene.compositing_node_group == original
        assert not reference.use
        assert not list(sentinel.iterdir())
        assert playback_node(cache).image == packed
        assert cache.captured_frame == captured_frame
    finally:
        scene.camera = original_camera

    # Copying a group creates another cache node with its own playback tree.
    duplicate_tree = nested.copy()
    duplicate = duplicate_tree.nodes[cache.name]
    assert playback_node(duplicate).image == packed
    assert duplicate.node_tree != cache.node_tree

    window = bpy.context.window
    area = next(area for area in window.screen.areas if area.type == "VIEW_3D")
    area.type = "NODE_EDITOR"
    area.ui_type = "CompositorNodeTree"
    space = area.spaces.active
    root_group = original.nodes["Group"]
    middle = root_group.node_tree
    space.path.start(original)
    space.path.append(middle, node=root_group)
    space.path.append(nested, node=middle.nodes["Group"])
    nested.nodes.active = sink
    with bpy.context.temp_override(window=window, area=area):
        assert bpy.context.space_data.edit_tree == nested
        assert bpy.ops.node.refresh_volume_cache(node_name=cache.name) == {"FINISHED"}
    refreshed = playback_node(cache).image
    assert not np.array_equal(captured, pixels(refreshed))
    assert playback_node(duplicate).image == packed
    assert cache.captured_frame == captured_frame + 1
    assert not list(sentinel.iterdir())

    filename = directory / "saved.blend"
    refreshed_pixels = pixels(refreshed)
    cache_name = cache.name
    bpy.ops.wm.save_as_mainfile(filepath=str(filename))
    bpy.ops.wm.open_mainfile(filepath=str(filename))
    reopened = bpy.data.node_groups["Nested"].nodes[cache_name]
    assert reopened.bl_idname == cache_type
    reopened_image = playback_node(reopened).image
    assert reopened_image.packed_file
    assert np.array_equal(refreshed_pixels, pixels(reopened_image))
    assert reopened.captured_frame == captured_frame + 1
    scene = bpy.context.scene
    proof = new_tree("Reopened Playback Proof")
    group = proof.nodes.new("CompositorNodeGroup")
    group.node_tree = reopened.id_data
    reopened_pixels = render_proof(
        scene, scene.view_layers[0], proof, group.outputs["Cache Proof"], directory / "reopened"
    )
    assert np.array_equal(refreshed_pixels, reopened_pixels)
    print("SAVE_REOPEN_RGBA_MAX_ABS_ERROR=0", flush=True)


if __name__ == "__main__":
    with TemporaryDirectory(prefix="volume-cache-test-") as temp:
        verify_shot_or_synthetic(Path(temp), shot="--shot" in sys.argv)
    print("VOLUME_CACHE_TESTS_PASSED", flush=True)

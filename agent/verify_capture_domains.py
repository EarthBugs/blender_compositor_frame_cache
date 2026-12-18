# SPDX-License-Identifier: GPL-3.0-or-later

"""Verify sampled input domains through real EXRs from Blender 5.2."""

from pathlib import Path
import sys
from tempfile import TemporaryDirectory

import bpy
import numpy as np

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))
from verify_cache import addon, direct_source, file_output, new_tree, pixels

capture = addon.capture
storage = addon.storage


def socket(sockets, identifier):
    return next(port for port in sockets if port.identifier == identifier)


def settings(scene, width, height, percentage):
    scene.render.resolution_x = width
    scene.render.resolution_y = height
    scene.render.resolution_percentage = percentage
    scene.render.film_transparent = True
    scene.eevee.taa_render_samples = 8


def configure():
    scene = bpy.context.scene
    settings(scene, 131, 87, 75)
    other = scene.copy()
    settings(other, 88, 52, 100)
    alternate_camera = other.camera.copy()
    other.collection.objects.link(alternate_camera)
    alternate_camera.location.x += 1.5
    other.camera = alternate_camera
    layer = scene.view_layers[0]
    layer.use_pass_normal = True
    aov = layer.aovs.add()
    aov.name = "Signed scalar"
    aov.type = "VALUE"
    cube = bpy.data.objects["Cube"]
    material = bpy.data.materials.new("Signed float proof")
    cube.data.materials.clear()
    cube.data.materials.append(material)
    writer = material.node_tree.nodes.new("ShaderNodeOutputAOV")
    writer.aov_name = aov.name
    writer.inputs["Value"].default_value = -2.75

    root = new_tree("Resolution proof")
    scene.compositing_node_group = root
    primary = direct_source(root, scene, layer.name)
    secondary = direct_source(root, other, other.view_layers[0].name)
    image = socket(primary.outputs, "Image")
    second_image = socket(secondary.outputs, "Image")

    scale = root.nodes.new("CompositorNodeScale")
    scale.inputs["X"].default_value = 0.5
    scale.inputs["Y"].default_value = 0.75
    root.links.new(image, scale.inputs["Image"])
    relative = scale.outputs["Image"]
    crop = root.nodes.new("CompositorNodeCrop")
    root.links.new(relative, crop.inputs["Image"])
    crop.inputs["X"].default_value = 3
    crop.inputs["Y"].default_value = 4
    crop.inputs["Width"].default_value = 28
    crop.inputs["Height"].default_value = 24

    mix = root.nodes.new("ShaderNodeMix")
    mix.data_type = "RGBA"
    socket(mix.inputs, "Factor_Float").default_value = 0.25
    root.links.new(crop.outputs[0], socket(mix.inputs, "A_Color"))
    root.links.new(second_image, socket(mix.inputs, "B_Color"))
    mixed = socket(mix.outputs, "Result_Color")

    ports = (
        image, socket(primary.outputs, aov.name), socket(primary.outputs, "Normal"),
        second_image, relative, crop.outputs[0], mixed,
    )
    cache = root.nodes.new(addon.PASS_CACHE_NODE_ID)
    for index, port in enumerate(ports):
        if index:
            addon.add_cache_channel(cache)
        root.links.new(port, cache.inputs[index])
    addon.sync_cache_channels(cache)
    root.links.new(cache.outputs[0], root.nodes.get("Group Output").inputs[0])
    return scene, other, root, cache, ports


def report_size(image, item):
    return tuple(image.size), pixels(image).reshape(-1, 4), item.socket_type


def export(scene, tree, ports):
    """Read EXRs written from actual sockets, including cache playback outputs."""
    result = []
    original_nodes = set(tree.nodes)
    with TemporaryDirectory(prefix="cache-domain-proof-") as folder:
        try:
            items = [addon._Pass(str(index), port.type) for index, port in enumerate(ports)]
            for port, item in zip(ports, items, strict=True):
                directory = Path(folder) / item.identifier
                directory.mkdir()
                addon._capture_file_output(tree, port, directory, item)
            assert bpy.ops.render.render(scene=scene.name, write_still=False) == {"FINISHED"}
            for item in items:
                path, = (Path(folder) / item.identifier).glob("*.exr")
                image = addon._load_packed_exr(path, scene.frame_current, item)
                result.append(report_size(image, item))
                bpy.data.images.remove(image)
        finally:
            for node in set(tree.nodes) - original_nodes:
                tree.nodes.remove(node)
    return tuple(result)


def test_domains():
    scene, other, root, cache, ports = configure()
    native = export(scene, root, ports)
    native_sizes = [record[0] for record in native]
    assert native_sizes[:4] == [(98, 65)] * 4, native_sizes
    assert np.max(native[3][1][:, 3]) > 0, "The secondary scene did not render"
    assert not np.array_equal(native[0][1], native[3][1]), "The secondary scene camera was not used"
    assert native_sizes[5] == (28, 24), native_sizes
    assert native_sizes[4] != native_sizes[5], native_sizes
    capture.set_source_resolution(scene, scene.view_layers[0], 25)
    capture.set_source_resolution(other, other.view_layers[0], 50)
    cache.mode = "MANUAL"
    samples = []
    original = capture._render_passes

    def render_passes(source, layer, directory, passes, *, output_size=None):
        samples.append((source.name, source.render.resolution_percentage,
                        storage.render_output_size(source), output_size))
        return original(source, layer, directory, passes, output_size=output_size)

    capture._render_passes = render_passes
    try:
        packed = tuple(capture.refresh(cache, scene=scene).values())
        assert {item for item in samples} == {
            (scene.name, 100, (24, 16), None),
            (other.name, 100, (49, 32), None),
        }, samples
        assert len(samples) == 2, samples
        assert storage.render_output_size(other) == (88, 52)
        assert not storage.full_resolution_frames(cache, scene)
        assert [tuple(image.get("cache_original_size", image.size)) for image in packed] == native_sizes
        assert tuple(packed[0].size) == (24, 16) and tuple(packed[3].size) == (49, 32)
        cached = export(scene, root, cache.outputs)
        assert [record[0] for record in cached] == native_sizes
        transparent = cached[0][1][:, 3]
        assert np.min(transparent) == 0
        assert np.max(transparent) == 1
        assert np.any((0 < transparent) & (transparent < 1))
        assert np.isclose(np.min(cached[1][1][:, 0]), -2.75)
        assert np.min(cached[2][1][:, :3]) < -0.5
        assert not np.array_equal(cached[0][1], native[0][1]), "Reduced sampling produced the native pixels"
        print("OUTPUT_EXRS_KEEP_NATIVE_DOMAINS_RGB_ALPHA_SIGNED_VALUE_AND_VECTOR", native_sizes, flush=True)

        samples.clear()
        capture.prepare_final(scene)
        assert {item for item in samples} == {
            (scene.name, 75, (98, 65), None), (other.name, 75, (98, 65), None),
        }, samples
        assert len(samples) == 2, samples
        assert storage.full_resolution_frames(cache, scene) == (scene.frame_current,)
        full = export(scene, root, cache.outputs)
        assert np.array_equal(full[0][1], native[0][1])
        assert np.array_equal(full[1][1], native[1][1])
        assert np.array_equal(full[2][1], native[2][1])
        assert np.array_equal(full[3][1], native[3][1])
        capture._finish()
        print("FORMAL_RENDER_RESAMPLES_NATIVE_PIXELS_ONCE_PER_SOURCE", flush=True)
    finally:
        capture._render_passes = original


def test_border():
    scene = bpy.context.scene
    settings(scene, 131, 87, 75)
    layer = scene.view_layers[0]
    root = scene.compositing_node_group = new_tree("Render Border proof")
    image = socket(direct_source(root, scene, layer.name).outputs, "Image")
    cache = root.nodes.new(addon.PASS_CACHE_NODE_ID)
    root.links.new(image, cache.inputs[0])
    root.links.new(cache.outputs[0], root.nodes.get("Group Output").inputs[0])
    scene.render.use_border = scene.render.use_crop_to_border = True
    scene.render.border_min_x, scene.render.border_max_x = 0.2, 0.83
    scene.render.border_min_y, scene.render.border_max_y = 0.15, 0.91
    assert storage.render_output_size(scene) == (62, 50)
    capture.set_source_resolution(scene, scene.view_layers[0], 30)
    cache.mode = "MANUAL"
    images = capture.refresh(cache, scene=scene)
    assert [tuple(image.size) for image in images.values()] == [(19, 15)]
    assert export(scene, root, cache.outputs)[0][0] == (62, 50)
    print("CROPPED_RENDER_BORDER_DOMAIN_OK", flush=True)


def test_layer_resolution():
    scene = bpy.context.scene
    settings(scene, 120, 72, 75)
    other = scene.copy()
    settings(other, 96, 64, 100)
    other.render.pixel_aspect_x = 1.25
    primary = scene.view_layers[0]
    second = scene.view_layers.new("Second layer of the same source scene")
    foreign = other.view_layers[0]
    for layer, percent in ((primary, 61), (second, 40), (foreign, 80)):
        layer[capture._SOURCE_PERCENT] = percent
    scene.pop(capture._SCENE_PERCENT, None)
    other.pop(capture._SCENE_PERCENT, None)

    root = scene.compositing_node_group = new_tree("Selectable resolution reference")
    a = direct_source(root, scene, primary.name)
    b = direct_source(root, scene, second.name)
    c = direct_source(root, other, foreign.name)
    crop = root.nodes.new("CompositorNodeCrop")
    crop.inputs["Width"].default_value = 28
    crop.inputs["Height"].default_value = 24
    root.links.new(c.outputs["Image"], crop.inputs["Image"])
    cache = root.nodes.new(addon.PASS_CACHE_NODE_ID)
    for index, source in enumerate((a.outputs["Image"], b.outputs["Image"], c.outputs["Image"], crop.outputs[0])):
        if index:
            addon.add_cache_channel(cache)
        root.links.new(source, cache.inputs[index])
    addon.sync_cache_channels(cache)
    root.links.new(cache.outputs[0], root.nodes["Group Output"].inputs[0])
    cache.mode = "MANUAL"
    assert capture.Graph(scene).resolution_scenes(cache) == (scene, other)
    assert capture.source_resolution(scene, primary) == capture.source_resolution(scene, second) == 40
    assert capture.scene_resolution(other) == 80
    graph = capture.Graph(scene)
    assert graph.split_resolution(cache) and not foreign.compositor_cache_keep_resolution
    cache.resolution_percent = 15
    assert graph.cache_percent(cache, scene) == 40 and graph.cache_percent(cache, other) == 80
    other.render.resolution_x, other.render.resolution_y = 90, 54
    assert not graph.split_resolution(cache) and graph.cache_percent(cache, other) == 15
    other.render.resolution_x, other.render.resolution_y = 96, 64
    assert graph.split_resolution(cache)

    calls = []
    original = capture._render_passes

    def render_passes(source, layer, directory, passes, *, output_size=None):
        calls.append((source, layer, storage.render_output_size(source), source.render.pixel_aspect_x, output_size))
        return original(source, layer, directory, passes, output_size=output_size)

    def verify_size(images, size):
        assert [tuple(image.get("cache_original_size", image.size)) for image in images] == [
            (90, 54), (90, 54), size, (28, 24),
        ]

    capture._render_passes = render_passes
    try:
        verify_size(capture.refresh(cache, scene=scene).values(), (90, 54))
        foreign.compositor_cache_keep_resolution = True
        assert not storage.has_valid_frame(cache, scene, scene.frame_current)
        assert graph.layer_base(cache, other, foreign) == other
        calls.clear()
        verify_size(capture.refresh(cache, scene=scene).values(), (96, 64))
        assert set(calls) == {
            (scene, primary, (36, 21), 1.0, None),
            (scene, second, (36, 21), 1.0, None),
            (other, foreign, (76, 51), 1.25, None),
        }, calls

        scene.compositor_cache_split_percent = 55
        assert graph.cache_percent(cache, scene) == 55 and graph.cache_percent(cache, other) == 80
        assert cache.resolution_percent == 15
        assert not storage.has_valid_frame(cache, scene, scene.frame_current)
        calls.clear()
        formal_sizes = []

        def observe_formal(render_scene):
            if not capture._busy and not capture._preparing:
                formal_sizes.append(storage.render_output_size(render_scene))

        bpy.app.handlers.render_pre.append(observe_formal)
        try:
            with TemporaryDirectory(prefix="cache-dual-scene-final-") as folder:
                file_output(root, cache.outputs[2], Path(folder))
                assert capture.render_final() == {"FINISHED"}
                path, = Path(folder).glob("*.exr")
                out = addon._load_packed_exr(path, scene.frame_current, addon._Pass("Image", "RGBA"))
                assert tuple(out.size) == (96, 64)
                assert np.any(pixels(out)[..., 3] > 0.5)
                bpy.data.images.remove(out)
        finally:
            bpy.app.handlers.render_pre.remove(observe_formal)
        assert formal_sizes == [(90, 54)]
        assert len(calls) == 3
        assert set(calls) == {
            (scene, primary, (90, 54), 1.0, None),
            (scene, second, (90, 54), 1.0, None),
            (other, foreign, (96, 64), 1.25, None),
        }, calls
        assert storage.render_output_size(scene) == (90, 54)
        assert storage.render_output_size(other) == (96, 64)
        assert scene.render.pixel_aspect_x == 1.0
        assert storage.full_resolution_frames(cache, scene) == (scene.frame_current,)
        for inlet in cache.inputs[2:]:
            root.links.remove(inlet.links[0])
        assert capture.Graph(scene).resolution_scenes(cache) == (scene,)
        assert not capture.Graph(scene).split_resolution(cache)
        root.links.new(c.outputs["Image"], cache.inputs[2])
        root.links.new(crop.outputs[0], cache.inputs[3])
        cache.show_resolution_settings = True
        owner_name, other_name, node_name = scene.name, other.name, cache.name
        with TemporaryDirectory(prefix="cache-scene-resolution-save-") as folder:
            path = str(Path(folder) / "scene-resolution.blend")
            assert bpy.ops.wm.save_as_mainfile(filepath=path) == {"FINISHED"}
            assert bpy.ops.wm.open_mainfile(filepath=path) == {"FINISHED"}
            restored = bpy.data.scenes[owner_name]
            node = restored.compositing_node_group.nodes[node_name]
            assert node.show_resolution_settings
            source = bpy.data.scenes[other_name]
            restored_graph = capture.Graph(restored)
            assert restored_graph.layer_base(node, source, source.view_layers[0]) == source
            assert restored_graph.cache_percent(node, restored) == 55
            assert node.resolution_percent == 15
    finally:
        capture._render_passes = original
    print("MULTI_SCENE_LAYER_SIZES_AND_FORMAL_OUTPUT_OK", flush=True)


def test_independent_layers():
    owner = bpy.context.scene
    settings(owner, 160, 90, 100)
    source = owner.copy()
    settings(source, 120, 120, 100)
    first = source.view_layers[0]
    second = source.view_layers.new("Other framing")
    tree = owner.compositing_node_group = new_tree("Per-layer framing")
    cache = tree.nodes.new(addon.PASS_CACHE_NODE_ID)
    for index, (scene, layer) in enumerate(((owner, owner.view_layers[0]), (source, first), (source, second))):
        render = direct_source(tree, scene, layer.name)
        inlet = addon.add_cache_channel(cache) if index else cache.inputs[0]
        tree.links.new(render.outputs["Image"], inlet)
    tree.links.new(cache.outputs[0], tree.nodes["Group Output"].inputs[0])
    cache.mode = "MANUAL"
    cache.resolution_percent = 30
    owner.compositor_cache_split_percent = 50
    source.compositor_cache_split_percent = 25
    first.compositor_cache_keep_resolution = True
    assert not second.compositor_cache_keep_resolution
    images = capture.refresh(cache, scene=owner).values()
    assert [tuple(image.size) for image in images] == [(80, 45), (30, 30), (40, 22)]
    assert [item[0] for item in export(owner, tree, cache.outputs)] == [(160, 90), (120, 120), (160, 90)]
    storage._poll_scene_sizes()
    settings(source, 320, 180, 50)
    assert storage._poll_scene_sizes()
    assert not storage.has_valid_frame(cache, owner, owner.frame_current)
    assert not capture.Graph(owner).split_resolution(cache)
    assert all(tuple(image.size) == (48, 27) for image in capture.refresh(cache, scene=owner).values())
    print("TWO_LAYERS_ONE_SCALE_SEPARATE_FRAMING_AND_DYNAMIC_RESIZE_OK", flush=True)


def test_odd_dimensions():
    scene = bpy.context.scene
    settings(scene, 101, 67, 75)
    scene.render.use_border = scene.render.use_crop_to_border = False
    layer = scene.view_layers[0]
    root = scene.compositing_node_group = new_tree("Odd width proof")
    image = socket(direct_source(root, scene, layer.name).outputs, "Image")
    cache = root.nodes.new(addon.PASS_CACHE_NODE_ID)
    root.links.new(image, cache.inputs[0])
    root.links.new(cache.outputs[0], root.nodes.get("Group Output").inputs[0])
    assert storage.render_output_size(scene, percentage=35) == (35, 23)
    assert storage.render_output_size(scene, percentage=95) == (95, 63)
    cache.mode = "MANUAL"
    for percentage in (35, 95):
        capture.set_source_resolution(scene, layer, percentage)
        capture.refresh(cache, scene=scene)
        assert export(scene, root, cache.outputs)[0][0] == (75, 50)
        assert not storage.full_resolution_frames(cache, scene)
    print("ODD_WIDTH_DOMAIN_RESTORED_EXACTLY_OK", flush=True)


test_domains()
test_layer_resolution()
test_border()
test_odd_dimensions()
test_independent_layers()
print("CAPTURE_DOMAIN_TESTS_PASSED", flush=True)

# SPDX-License-Identifier: GPL-3.0-or-later

"""Integration checks for persisted frames and compositor dependency invalidation."""

from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import sys

import numpy as np

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))
from verify_cache import addon, bpy, direct_source, file_output, new_tree, pixels


storage = addon.storage


def branch(tree, source):
    target = tree.nodes.new("NodeReroute").inputs[0]
    tree.links.new(source, target)
    return addon.insert_pass_cache(tree, ((source, target),))


def active_image(cache):
    return cache.playback_nodes()[0].image


def test_viewport_capture_isolation(scene, directory):
    capture = addon.capture
    domain_module = capture.viewport_domain
    tree, source = setup(scene, "Viewport capture isolation")
    scene.render.resolution_x, scene.render.resolution_y = 96, 72
    scene.render.resolution_percentage = 100
    native_layer = scene.view_layers[0]
    native_layer.use = False
    scene.frame_set(20)

    invert = tree.nodes.new("CompositorNodeInvert")
    tree.links.new(source.outputs["Image"], invert.inputs["Color"])
    cache = branch(tree, invert.outputs[0])
    cache.mode = "LIVE"
    cache.follow_viewport = True
    downstream = branch(tree, cache.outputs[0])
    downstream.mode = "MANUAL"
    tree.links.new(cache.outputs[0], tree.nodes["Group Output"].inputs[0])
    regular = next(iter(addon.refresh_pass_cache(cache).values()))
    history = storage.records(cache, scene)
    graph = capture.Graph(scene)
    viewport = SimpleNamespace(camera=scene.camera, signature=("test-camera",))
    camera = scene.camera
    projection = camera.calc_matrix_camera(bpy.context.evaluated_depsgraph_get(), x=64, y=44)
    crop = domain_module.Domain(
        128, 96, 24, 12, (64, 44), domain_module.matrix_rows(camera.matrix_world.inverted()),
        domain_module.matrix_rows(projection), camera.name, (camera.data.clip_start, camera.data.clip_end),
    )
    request = capture.Request(cache, graph, scene.frame_current, viewport=viewport)
    original_domain_for = domain_module.domain_for
    try:
        domain_module.domain_for = lambda _viewport, _percent: crop
        _, cropped_images = capture._capture_and_store((request,))[cache]
        cropped, = cropped_images.values()
        assert tuple(cropped.size) == crop.sample_size
        assert storage.viewport_valid(cache, scene, scene.frame_current, viewport)
        assert storage.records(cache, scene) == history and not native_layer.use
        storage.apply(cache, scene, viewport=True)
        assert active_image(cache) == cropped

        # Manual refresh evaluates Live upstream at the ordinary project size.
        taken, = addon.refresh_pass_cache(downstream).values()
        assert taken != cropped and tuple(taken.size) == (96, 72)
        assert np.array_equal(pixels(taken), pixels(regular))

        final_output = directory / "viewport-formal"
        final_output.mkdir()
        file_output(tree, cache.outputs[0], final_output)
        scene.frame_start, scene.frame_end = 20, 21
        scene.render.filepath = str(directory / "viewport-formal-native-")
        assert capture.render_final(animation=True) == {"FINISHED"}
        files = sorted(final_output.glob("*.exr"))
        assert len(files) == 2
        for path in files:
            image = bpy.data.images.load(str(path), check_existing=False)
            assert tuple(image.size) == (96, 72)
            bpy.data.images.remove(image)
        assert not native_layer.use and not capture.render_paused()
        assert storage.records(cache, scene) == history

        # File serialization can run while formal preparation is paused at
        # its UI redraw. Force that lifecycle state with an active ROI image.
        scene.frame_set(request.frame)
        storage.apply(cache, scene, viewport=True)
        assert active_image(cache) == cropped
        saved = directory / "viewport-formal-preparing.blend"
        capture._preparing = True
        try:
            assert bpy.ops.wm.save_as_mainfile(filepath=str(saved), copy=True) == {"FINISHED"}
        finally:
            capture._preparing = False
        with bpy.data.libraries.load(str(saved)) as (contents, _requested):
            assert cropped.name not in contents.images
            assert regular.name in contents.images

        # A viewport that becomes unusable after scheduling must not republish
        # the ordinary record at the launch frame or call the renderer.
        domain_module.domain_for = lambda _viewport, _percent: None
        assert capture._capture_and_store((request,)) == {}
        assert not storage.viewport_valid(cache, scene, request.frame, viewport)
        assert storage.records(cache, scene) == history
    finally:
        domain_module.domain_for = original_domain_for
        native_layer.use = True
    print("VIEWPORT_CROP_STAYS_OUT_OF_DOWNSTREAM_CAPTURE_AND_FORMAL_ANIMATION", flush=True)


def setup(scene, name):
    scene.render.resolution_x = scene.render.resolution_y = 32
    scene.eevee.taa_render_samples = 1
    tree = new_tree(name)
    scene.compositing_node_group = tree
    source = direct_source(tree, scene, scene.view_layers[0].name)
    return tree, source


def test_placeholder_domain(scene, directory):
    tree = new_tree("Missing Input Domain")
    original = scene.compositing_node_group
    try:
        scene.compositing_node_group = tree
        image = bpy.data.images.new("Domain Image", 11, 7, alpha=True)
        image.generated_color = (0.0, 0.5, 0.0, 0.0)
        source = tree.nodes.new("CompositorNodeImage")
        source.image = image
        cache = branch(tree, source.outputs[0])
        cache.mode = "MANUAL"
        output = tree.nodes.get("Group Output")
        tree.links.new(cache.outputs[0], output.inputs[0])
        file_output(tree, cache.outputs[0], directory)
        bpy.ops.render.render(write_still=False)
        filename, = directory.glob("*.exr")
        result = bpy.data.images.load(str(filename))
        assert tuple(result.size) == (11, 7)
        assert tuple(result.pixels[:4]) == (1.0, 0.0, 1.0, 1.0)
    finally:
        scene.compositing_node_group = original
    print("MISSING_PLACEHOLDER_MATCHES_LINKED_INPUT_DOMAIN_OK", flush=True)


def test_legacy_playback_size(scene, other, directory):
    original = scene.compositing_node_group
    original_resolution = (
        scene.render.resolution_x, scene.render.resolution_y, scene.render.resolution_percentage,
    )
    tree = new_tree("Cached Domain")
    scene.compositing_node_group = tree
    old_texture = bpy.data.images.new("Legacy Preview", 4, 3, alpha=True)
    old_texture.generated_color = (0.25, 0.5, 0.75, 1.0)
    image_node = tree.nodes.new("CompositorNodeImage")
    image_node.image = old_texture
    output = tree.nodes.get("Group Output").inputs[0]
    reference = scene.view_layers.new("Disabled Source")
    other_layer = other.view_layers[0]
    other_enabled = other_layer.use

    def viewport_switch(cache):
        return next(node for node in cache.node_tree.nodes if node.get("cache_viewport_switch"))

    def exported(socket, name):
        subdirectory = directory / name
        subdirectory.mkdir()
        tree.links.new(socket, output)
        file_output(tree, socket, subdirectory)
        writer = [node for node in tree.nodes if node.bl_idname == "CompositorNodeOutputFile"][-1]
        try:
            bpy.ops.render.render(write_still=False)
            filename, = subdirectory.glob("*.exr")
            return addon._load_packed_exr(filename, 2, addon._Pass("Image", "RGBA"))
        finally:
            tree.nodes.remove(writer)

    try:
        packed = exported(image_node.outputs[0], "legacy")
        assert tuple(packed.size) == (4, 3)
        expected_pixel = tuple(packed.pixels[:4])
        source = direct_source(tree, scene, reference.name)
        reference.use = False
        cache = branch(tree, source.outputs[0])
        scene.render.resolution_x = 101
        scene.render.resolution_y = 67
        scene.render.resolution_percentage = 75
        storage.store(cache, scene, 2, {cache.inputs[0].identifier: packed})
        cache.mode = "MANUAL"
        scene.frame_set(12)
        storage.apply(cache, scene, viewport=True)
        switch = viewport_switch(cache)
        assert switch.inputs["Switch"].default_value
        fit = switch.inputs["On"].links[0].from_node
        assert fit.inputs["Type"].default_value == "Render Size"
        assert fit.inputs["Frame Type"].default_value == "Fit"
        restored = exported(cache.outputs[0], "disabled")
        assert not switch.inputs["Switch"].default_value
        assert not reference.use
        message, fields = storage.status(cache, scene)
        assert fields == {"frame": 12, "source": 2}
        old_language = bpy.context.preferences.view.language
        try:
            for locale, expected in (
                ("en_US", "Current: 12F · Output: cached 2F"),
                ("zh_HANS", "当前12F，输出已缓存的2F"),
                ("zh_HANT", "目前12F，輸出已快取的2F"),
            ):
                bpy.context.preferences.view.language = locale
                assert addon.i18n.interface_text(message).format(**fields) == expected
        finally:
            bpy.context.preferences.view.language = old_language
        print("MANUAL_FRAME_FALLBACK_STATUS_THREE_LOCALES_OK", flush=True)
        assert tuple(restored.size) == (75, 50)
        assert all(abs(a - b) < 0.001 for a, b in zip(restored.pixels[:4], expected_pixel, strict=True))

        source.scene = other
        source.layer = other_layer.name
        other_layer.use = False
        storage.apply(cache, scene)
        assert storage.render_output_size(other) != (75, 50)
        cross_scene = exported(cache.outputs[0], "cross-scene")
        assert tuple(cross_scene.size) == (75, 50) and not other_layer.use

        explicit = tree.nodes.new("CompositorNodeScale")
        explicit.inputs["Type"].default_value = "Render Size"
        explicit.inputs["Frame Type"].default_value = "Fit"
        tree.links.new(cache.outputs[0], explicit.inputs["Image"])
        tree.links.new(explicit.outputs[0], output)
        with storage.internal():
            bpy.context.view_layer.update()
        storage.apply(cache, scene, viewport=True)
        assert not switch.inputs["Switch"].default_value
        tree.nodes.remove(explicit)
        storage.apply(cache, scene, viewport=True)
        assert switch.inputs["Switch"].default_value

        group = new_tree("Fit Outside Cache")
        interface = group.interface.new_socket(name="Image", in_out="INPUT", socket_type="NodeSocketColor")
        group_input = group.nodes.new("NodeGroupInput")
        nested_fit = group.nodes.new("CompositorNodeScale")
        nested_fit.inputs["Type"].default_value = "Render Size"
        nested_fit.inputs["Frame Type"].default_value = "Fit"
        group.links.new(next(socket for socket in group_input.outputs if socket.identifier == interface.identifier),
                        nested_fit.inputs["Image"])
        group.links.new(nested_fit.outputs[0], group.nodes.get("Group Output").inputs[0])
        instance = tree.nodes.new("CompositorNodeGroup")
        instance.node_tree = group
        tree.links.new(cache.outputs[0], instance.inputs[0])
        tree.links.new(instance.outputs[0], output)
        with storage.internal():
            bpy.context.view_layer.update()
        storage.apply(cache, scene, viewport=True)
        assert not switch.inputs["Switch"].default_value
        tree.nodes.remove(instance)

        source_image = bpy.data.images.new("Non-render Image", 11, 7)
        image_node.image = source_image
        scale = tree.nodes.new("CompositorNodeScale")
        scale.inputs["X"].default_value = 1.5
        scale.inputs["Y"].default_value = 1.5
        tree.links.new(image_node.outputs[0], scale.inputs[0])
        tree.links.new(scale.outputs[0], cache.inputs[0])
        storage.apply(cache, scene, viewport=True)
        assert not switch.inputs["Switch"].default_value
        direct = exported(scale.outputs[0], "direct")
        restored = exported(cache.outputs[0], "dynamic")
        assert tuple(direct.size) == tuple(restored.size) == (18, 12)
        assert tuple(packed.size) == (4, 3)
    finally:
        other_layer.use = other_enabled
        scene.compositing_node_group = original
        scene.view_layers.remove(reference)
        (
            scene.render.resolution_x, scene.render.resolution_y, scene.render.resolution_percentage,
        ) = original_resolution
    print("LEGACY_CACHED_DOMAIN_RESTORED_WITHOUT_RECAPTURE_OK", flush=True)
    print("CAMERA_FIT_VIEWPORT_ONLY_AND_EXPLICIT_FIT_REUSED_OK", flush=True)


def test_budget(scene, cache, preview, high):
    limit = storage._limit
    key = cache.inputs[0].identifier
    try:
        storage.clear_all()
        storage._limit = lambda: preview.packed_file.size + high.packed_file.size
        storage.store(cache, scene, 1, {key: preview})
        storage._limit = lambda: max(preview.packed_file.size, high.packed_file.size)
        storage.store(cache, scene, 2, {key: high})
        assert storage.frames(cache, scene) == (2,)
        assert storage.records(cache, scene)[2].images[key] == high
        storage._limit = lambda: preview.packed_file.size - 1
        try:
            storage.store(cache, scene, 3, {key: preview})
        except ValueError as error:
            assert "limit" in str(error)
        else:
            raise AssertionError("The over-budget frame should fail")
        assert storage.frames(cache, scene) == (2,)
        assert storage.records(cache, scene)[2].images[key] == high
        storage.store(cache, scene, 2, {key: preview}, full_resolution=True, temporary=True)
        assert storage.images_at(cache, scene, 2)[key] == high
        assert storage.images_at(cache, scene, 2, final=True)[key] == preview
        assert not storage.can_store_upgrades(((cache, scene, 2, {key: preview}),))
        storage.clear_temporary()
        assert storage.images_at(cache, scene, 2, final=True)[key] == high
    finally:
        storage._limit = limit
    print("WHOLE_FRAME_EVICTION_AND_TEMPORARY_HD_OK", flush=True)


def test_camera_channel_contract(scene):
    Graph = addon.capture.Graph

    previous = scene.compositing_node_group
    tree = scene.compositing_node_group = new_tree("Camera domain classification")
    layers = direct_source(tree, scene, scene.view_layers[0].name)
    invert = tree.nodes.new("CompositorNodeInvert")
    tint = tree.nodes.new("CompositorNodeColorCorrection")
    tree.links.new(layers.outputs["Image"], invert.inputs["Color"])
    tree.links.new(invert.outputs[0], tint.inputs["Image"])
    cache = branch(tree, tint.outputs[0])

    def fitted_channel():
        graph = Graph(scene)
        return storage._camera_channel(graph, graph.path(cache), cache.inputs[0])

    try:
        assert fitted_channel()
        mask = tree.links.new(layers.outputs["Alpha"], tint.inputs["Mask"])
        assert not fitted_channel()
        mask.is_muted = True
        assert fitted_channel()
        for node_type in ("CompositorNodeCrop", "CompositorNodeScale"):
            operation = tree.nodes.new(node_type)
            tree.links.new(tint.outputs[0], operation.inputs["Image"])
            tree.links.new(operation.outputs[0], cache.inputs[0])
            assert not fitted_channel()
        tree.links.new(tree.nodes.new("CompositorNodeImage").outputs[0], cache.inputs[0])
        assert not fitted_channel()
    finally:
        scene.compositing_node_group = previous
    print("CAMERA_FIT_RECOGNIZES_SINGLE_IMAGE_COLOR_DOMAIN_ONLY", flush=True)


def run(directory):
    scene = bpy.context.scene
    tree, source = setup(scene, "Frame Cache Test")
    a = branch(tree, source.outputs[0])
    b = branch(tree, a.outputs[0])
    c = branch(tree, source.outputs[0])
    other = bpy.data.scenes.new("Independent Scene")
    other_tree, other_source = setup(other, "Independent Compositor")
    d = branch(other_tree, other_source.outputs[0])
    a.mode = "MANUAL"
    assert tuple(active_image(a).size) == (32, 32)
    assert tuple(active_image(a).pixels[:4]) == (1.0, 0.0, 1.0, 1.0)
    b.mode = c.mode = d.mode = "LIVE"
    bpy.context.view_layer.update()
    scene.frame_set(2)
    first = addon.refresh_pass_cache(a)["Image"]
    scene.frame_set(10)
    last = addon.refresh_pass_cache(a)["Image"]
    assert storage.frames(a, scene) == (2, 10)
    scene.frame_set(6)
    assert active_image(a) == first
    assert storage.status(a, scene)[1] == {"frame": 6, "source": 2}
    scene.frame_set(7)
    assert active_image(a) == last
    storage.store(b, scene, 7, {b.inputs[0].identifier: last})
    storage.store(c, scene, 7, {c.inputs[0].identifier: last})
    storage.store(d, other, 7, {d.inputs[0].identifier: last})
    assert storage.frames(b, scene, valid_only=True) == (7,)
    scene.frame_set(8)
    scene.frame_set(7)
    assert storage.frames(c, scene, valid_only=True) == (7,)
    assert active_image(b) == last
    bpy.data.objects["Cube"].location.x += 0.5
    bpy.context.view_layer.update()
    assert storage.frames(a, scene, valid_only=True) == ()
    assert storage.frames(a, scene) == (2, 10) and active_image(a) == last
    assert storage.frames(b, scene, valid_only=True) == (7,)
    assert storage.frames(c, scene) == (), storage.frames(c, scene)
    assert storage.frames(d, other, valid_only=True) == (7,)
    print("NEAREST_FRAME_CUTOFF_AND_INDEPENDENT_SCENE_OK", flush=True)

    channel = c.inputs[0].identifier
    storage.store(c, scene, 7, {channel: last})
    storage.store(c, scene, 8, {channel: first})
    original_hold = addon.capture.hold_live
    addon.capture.hold_live = lambda node: node == c
    try:
        bpy.data.objects["Cube"].location.x += 0.25
        bpy.context.view_layer.update()
        assert storage.frames(c, scene) == (7,)
        assert storage.frames(c, scene, valid_only=True) == ()
        assert active_image(c) == last and storage.images_at(c, scene, 7)[channel] == last
        assert not storage.images_at(c, scene, 8)
    finally:
        addon.capture.hold_live = original_hold
    assert active_image(c) == last
    storage.store(c, scene, 7, {channel: first})
    assert storage.has_valid_frame(c, scene, 7) and active_image(c) == first
    print("HELD_LIVE_FRAME_REMAINS_VISIBLE_UNTIL_REPLACED_OK", flush=True)
    placeholder = directory / "placeholder"
    placeholder.mkdir()
    test_placeholder_domain(scene, placeholder)
    legacy = directory / "legacy"
    legacy.mkdir()
    test_legacy_playback_size(scene, other, legacy)
    test_camera_channel_contract(scene)

    addon.refresh_pass_cache(a)
    assert storage.frames(a, scene) == (2, 10, 12)
    assert storage.frames(b, scene, valid_only=True) == ()
    first.use_fake_user = True
    last.use_fake_user = True
    test_budget(scene, a, first, last)
    assert not storage.frames(b, scene) and not storage.frames(d, other)

    filename = directory / "frames.blend"
    tree_name, node_name = tree.name, a.name
    scene.frame_set(20)
    expected_name = active_image(a).name
    bpy.ops.wm.save_as_mainfile(filepath=str(filename))
    bpy.ops.wm.open_mainfile(filepath=str(filename))
    scene = bpy.context.scene
    cache = bpy.data.node_groups[tree_name].nodes[node_name]
    assert cache.mode == "MANUAL" and storage.frames(cache, scene) == (2,)
    assert active_image(cache).name == expected_name and active_image(cache).packed_file
    print("PERSISTED_FRAME_SAVE_REOPEN_OK", flush=True)


if __name__ == "__main__":
    with TemporaryDirectory(prefix="frame-cache-test-") as temp:
        run(Path(temp))
        test_viewport_capture_isolation(bpy.context.scene, Path(temp))
    print("FRAME_CACHE_TESTS_PASSED", flush=True)

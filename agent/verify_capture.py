# SPDX-License-Identifier: GPL-3.0-or-later

"""Run compositor capture integration checks in an independent Blender 5.2."""

from contextlib import ExitStack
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
ui = addon.ui


def configure():
    scene = bpy.context.scene
    scene.render.resolution_x = scene.render.resolution_y = 96
    scene.render.resolution_percentage = 100
    scene.eevee.taa_render_samples = 4
    layer = scene.view_layers[0]
    layer.use_pass_normal = True
    root = new_tree("Capture test")
    scene.compositing_node_group = root
    return scene, layer, root


def add_cache(tree, source, mode):
    node = tree.nodes.new(addon.PASS_CACHE_NODE_ID)
    tree.links.new(source, node.inputs[0])
    node.mode = mode
    return node


def one_image(cache, scene, frame, *, final=False):
    image, = storage.images_at(cache, scene, frame, final=final).values()
    return image


def backdrop(scene, layer, root):
    source = direct_source(root, scene, layer.name)
    source_image = next(socket for socket in source.outputs if socket.identifier == "Image")
    source_normal = next(socket for socket in source.outputs if socket.identifier == "Normal")
    return source_image, source_normal


def test_batch():
    scene, layer, root = configure()
    source_image, source_normal = backdrop(scene, layer, root)
    group = new_tree("Process pass")
    inlet = group.interface.new_socket(name="Image", in_out="INPUT", socket_type="NodeSocketColor")
    inputs = group.nodes.new("NodeGroupInput")
    instance = root.nodes.new("CompositorNodeGroup")
    instance.node_tree = group
    root.links.new(source_image, instance.inputs[0])
    invert = group.nodes.new("CompositorNodeInvert")
    group.links.new(next(socket for socket in inputs.outputs if socket.identifier == inlet.identifier),
                    invert.inputs["Color"])
    a = add_cache(group, invert.outputs[0], "LIVE")
    reroute = group.nodes.new("NodeReroute")
    group.links.new(invert.outputs[0], reroute.inputs[0])
    sibling = add_cache(group, reroute.outputs[0], "LIVE")
    group.links.new(a.outputs[0], group.nodes.get("Group Output").inputs[0])
    b = add_cache(root, source_normal, "LIVE")
    c = add_cache(root, source_image, "LIVE")
    root.links.new(instance.outputs[0], root.nodes.get("Group Output").inputs[0])
    calls = []
    composites = []
    original = capture._read_passes
    evaluate = capture._evaluate

    def render_passes(source, passes):
        calls.append(tuple(item.identifier for item in passes))
        return original(source, passes)

    def evaluate_composite(plan, resolved, channels):
        composites.append(tuple(channels))
        return evaluate(plan, resolved, channels)

    with TemporaryDirectory(prefix="cache-side-effect-test-") as folder:
        file_output(group, invert.outputs[0], folder)
        capture._read_passes = render_passes
        capture._evaluate = evaluate_composite
        try:
            graph = capture.Graph(scene)
            capture._capture_and_store(tuple(capture.Request(node, graph, scene.frame_current)
                                             for node in (a, b, c, sibling)))
        finally:
            capture._read_passes = original
            capture._evaluate = evaluate
        assert not list(Path(folder).glob("*.exr")), "The production File Output ran during capture"

    assert len(calls) == 1 and set(calls[0]) == {"Image", "Normal"}, calls
    assert len(composites) == 1 and len(composites[0]) == 1, composites
    assert one_image(a, scene, scene.frame_current) == one_image(sibling, scene, scene.frame_current)
    original_pixels = pixels(one_image(c, scene, scene.frame_current)).reshape(-1, 4)
    inverted_pixels = pixels(one_image(a, scene, scene.frame_current)).reshape(-1, 4)
    assert np.allclose(original_pixels[:, :3] + inverted_pixels[:, :3], 1.0, atol=1e-6)
    assert one_image(b, scene, scene.frame_current).colorspace_settings.is_data
    print("NESTED_COMPOSITE_BATCH_AND_FILE_OUTPUT_OK", flush=True)

    other = root.nodes.new("CompositorNodeGroup")
    other.node_tree = group
    root.links.new(source_normal, other.inputs[0])
    try:
        capture.refresh(a, scene=scene)
    except ValueError as error:
        assert "shared group" in str(error)
    else:
        raise AssertionError("Ambiguous group instance inputs were accepted")
    print("AMBIGUOUS_GROUP_REJECTED", flush=True)
    root.links.new(source_image, other.inputs[0])
    assert capture.refresh(a, scene=scene)
    print("SHARED_GROUP_WITH_MATCHING_INPUTS_OK", flush=True)


def test_composite_publication():
    scene, layer, tree = configure()
    source, _ = backdrop(scene, layer, tree)
    invert = tree.nodes.new("CompositorNodeInvert")
    tree.links.new(source, invert.inputs["Color"])
    a = add_cache(tree, invert.outputs[0], "LIVE")
    b = add_cache(tree, invert.outputs[0], "LIVE")
    addon.add_cache_channel(b)
    tree.links.new(a.outputs[0], b.inputs[1])

    original = capture._evaluate
    observed = []

    def evaluate(plan, resolved, channels):
        observed.append((plan.request.cache, tuple(channels)))
        return original(plan, resolved, channels)

    graph = capture.Graph(scene)
    capture._evaluate = evaluate
    try:
        capture._capture_and_store(tuple(capture.Request(cache, graph, scene.frame_current)
                                         for cache in (b, a)))
    finally:
        capture._evaluate = original
    assert observed == [(a, (a.inputs[0].identifier,)), (b, (b.inputs[0].identifier,))], observed
    upstream = one_image(a, scene, scene.frame_current)
    downstream = storage.images_at(b, scene, scene.frame_current)
    assert downstream[b.inputs[1].identifier] == upstream
    assert downstream[b.inputs[0].identifier] != upstream
    assert np.array_equal(pixels(downstream[b.inputs[0].identifier]), pixels(upstream))
    assert all(not image.use_fake_user for image in downstream.values())

    failed = []

    def fail_once(plan, resolved, channels):
        failed.append(plan.request.cache)
        if len(failed) == 1:
            raise RuntimeError("Simulated first compositor evaluation failure")
        return original(plan, resolved, channels)

    c = add_cache(tree, invert.outputs[0], "LIVE")
    graph = capture.Graph(scene)
    capture._evaluate = fail_once
    try:
        capture._capture_and_store(tuple(capture.Request(cache, graph, scene.frame_current)
                                         for cache in (a, c)), continue_on_error=True)
    finally:
        capture._evaluate = original
    assert failed == [a, c], failed
    assert one_image(a, scene, scene.frame_current) == upstream
    assert np.array_equal(pixels(one_image(c, scene, scene.frame_current)), pixels(upstream))
    print("COMPOSITE_REUSE_STAGE_AND_FAILURE_SCOPE_OK", flush=True)


def setup_final():
    scene, layer, root = configure()
    capture.set_source_resolution(scene, layer, 50)
    source_image, _ = backdrop(scene, layer, root)
    a = add_cache(root, source_image, "MANUAL")
    b = add_cache(root, a.outputs[0], "MANUAL")
    a.auto_fill_render_frames = b.auto_fill_render_frames = False
    root.links.new(b.outputs[0], root.nodes.get("Group Output").inputs[0])
    for frame in (20, 60):
        scene.frame_set(frame)
        capture.refresh(a, scene=scene)
    scene.frame_set(55)
    capture.refresh(b, scene=scene)
    assert storage.frames(a, scene) == (20, 60)
    assert storage.frames(b, scene) == (55,)
    assert one_image(a, scene, 55) == one_image(a, scene, 60)
    assert tuple(one_image(b, scene, 55).size) == (48, 48)
    assert not storage.full_resolution_frames(a, scene)
    assert not storage.full_resolution_frames(b, scene)
    return scene, a, b


def test_final():
    scene, a, b = setup_final()
    original = ui.cache_limit_bytes
    preview = one_image(a, scene, 55)
    ui.cache_limit_bytes = lambda: 1
    try:
        capture.prepare_final(scene)
        assert scene.frame_current == 55 and scene.render.resolution_percentage == 100
        assert one_image(a, scene, 55) == preview
        assert one_image(a, scene, 55, final=True) != preview
        assert tuple(one_image(a, scene, 55, final=True).size) == (96, 96)
        assert tuple(preview.size) == (48, 48)
        assert one_image(b, scene, 55, final=True) == one_image(a, scene, 60, final=True)
        assert tuple(one_image(a, scene, 20, final=True).size) == (96, 96)
        capture._finish()
        assert one_image(a, scene, 55, final=True) == preview
    finally:
        ui.cache_limit_bytes = original
    print("TEMPORARY_HQ_AND_NEAREST_FRAME_CASCADE_OK", flush=True)

    assert capture.render_final() == {"FINISHED"}
    assert scene.frame_current == 55 and not capture.render_paused()
    assert storage.full_resolution_frames(a, scene) == (20, 60)
    assert storage.full_resolution_frames(b, scene) == (55,)
    assert tuple(one_image(b, scene, 55).size) == (96, 96)
    print("FORMAL_RENDER_AND_PERSISTED_HQ_OK", flush=True)
    scene.render.resolution_percentage = 75
    capture.prepare_final(scene)
    assert tuple(one_image(a, scene, 55).size) == (72, 72)
    assert tuple(one_image(b, scene, 55).size) == (72, 72)
    assert scene.render.resolution_percentage == 75
    capture._finish()
    print("HQ_TARGET_SIZE_CHANGE_OK", flush=True)


def test_final_live_layer(cross_scene=False):
    scene, _, root = configure()
    owner = scene.copy() if cross_scene else scene
    if cross_scene:
        owner.compositing_node_group = None
    layer = owner.view_layers.new("Disabled source")
    layer.use = False
    source = direct_source(root, owner, layer.name)
    cache = add_cache(root, next(socket for socket in source.outputs if socket.identifier == "Image"), "LIVE")
    root.links.new(cache.outputs[0], root.nodes.get("Group Output").inputs[0])
    capture.set_source_resolution(owner, layer, 50)
    capture.refresh(cache, scene=scene)
    assert tuple(one_image(cache, scene, scene.frame_current).size) == (48, 48)
    assert not storage.full_resolution_frames(cache, scene)
    assert not layer.use
    with TemporaryDirectory(prefix="formal-live-layer-") as folder:
        file_output(root, cache.outputs[0], folder)
        assert capture.render_final() == {"FINISHED"}
        path, = Path(folder).glob("*.exr")
        render = bpy.data.images.load(str(path), check_existing=False)
        assert tuple(render.size) == (96, 96)
        assert np.ptp(pixels(render)) > 0.25, "The disabled source layer did not render"
        bpy.data.images.remove(render)
    assert not layer.use and not capture.render_paused()
    print("FORMAL_LIVE_SOURCE_ENABLED_AND_RESTORED_OK", cross_scene, flush=True)


def test_auto_fill_chain():
    from importlib import import_module

    animation = import_module(f"{addon.__name__}.animation")
    scene, layer, root = configure()
    capture.set_source_resolution(scene, layer, 50)
    source, _ = backdrop(scene, layer, root)
    upstream = add_cache(root, source, "MANUAL")
    downstream = add_cache(root, upstream.outputs[0], "MANUAL")
    sibling = add_cache(root, source, "MANUAL")
    unused = add_cache(root, source, "MANUAL")
    assert all(cache.auto_fill_render_frames for cache in (upstream, downstream, sibling, unused))
    root.links.new(downstream.outputs[0], root.nodes["Group Output"].inputs[0])
    scene.frame_set(2)
    old_source = next(iter(capture.refresh(upstream).values()))
    capture.refresh(unused)
    scene.frame_set(5)
    assert not storage.records(downstream, scene)
    original = capture._read_passes
    calls = []

    def observed(source, passes):
        calls.append((source.frame, source.subframe, source.percent))
        return original(source, passes)

    capture._read_passes = observed
    try:
        with TemporaryDirectory(prefix="formal-auto-fill-chain-") as directory:
            folder = Path(directory)
            file_output(root, sibling.outputs[0], folder)
            assert capture.render_final() == {"FINISHED"}
            assert calls == [(5, 0.0, 100)], calls
            exact = one_image(upstream, scene, 5)
            assert exact != old_source and one_image(downstream, scene, 5) == exact == one_image(sibling, scene, 5)
            assert storage.full_resolution_frames(upstream, scene) == (5,)
            assert storage.frames(upstream, scene) == (2, 5) and storage.frames(unused, scene) == (2,)
            assert next(iter(storage.records(unused, scene).values())).full_resolution is False
            assert capture.render_final() == {"FINISHED"} and calls == [(5, 0.0, 100)]

            storage.mark_stale(sibling, scene, frame=5)
            assert not storage.records(sibling, scene)[5].valid
            assert capture.render_final() == {"FINISHED"}
            assert calls == [(5, 0.0, 100)] * 2 and storage.records(sibling, scene)[5].valid
            assert one_image(downstream, scene, 5) == one_image(upstream, scene, 5) == exact

            scene.frame_set(5, subframe=0.25)
            assert capture.render_final() == {"FINISHED"}
            assert calls[-1] == (5, 0.25, 100) and len(calls) == 3, calls
            assert all(storage.records(cache, scene)[5].subframe == 0.25
                       for cache in (upstream, downstream, sibling))

            scene.frame_start = scene.frame_end = 11
            scene.render.filepath = str(folder / "animation-")
            normal_nodes = set(downstream.node_tree.nodes.keys())
            bind = animation.prepare

            def fail_after_binding(scene, cleanup):
                bind(scene, cleanup)
                assert animation.owns(downstream)
                assert 11 in storage.records(downstream, scene, final=True)
                raise RuntimeError("Simulated new auto-fill animation route failure")

            animation.prepare = fail_after_binding
            try:
                try:
                    capture.render_final(animation=True)
                except RuntimeError as error:
                    assert str(error) == "Simulated new auto-fill animation route failure"
                else:
                    raise AssertionError("The injected route failure did not reach the caller")
            finally:
                animation.prepare = bind
            assert not storage._temporary and not animation.owns(downstream) and not capture.render_paused()
            assert set(downstream.node_tree.nodes.keys()) == normal_nodes
            assert all(11 not in storage.records(cache, scene) for cache in (upstream, downstream, sibling))

            assert capture.render_final(animation=True) == {"FINISHED"}
            assert (scene.frame_current, scene.frame_subframe) == (5, 0.25)
            assert calls[-2:] == [(11, 0.0, 100)] * 2
            assert all(storage.records(cache, scene)[11].full_resolution for cache in (upstream, downstream, sibling))
            assert len(tuple(folder.glob("animation-*"))) == 1
    finally:
        capture._read_passes = original
    print("AUTO_FILL_EXACT_CASCADE_SHARING_VALID_REUSE_SUBFRAME_AND_ROUTE_ROLLBACK_OK", flush=True)


def test_animated_manual(engine, *, temporary):
    from importlib import import_module

    animation = import_module(f"{addon.__name__}.animation")
    scene, layer, root = configure()
    scene.render.engine = engine
    scene.cycles.samples = 2
    scene.cycles.use_denoising = False
    capture.set_source_resolution(scene, layer, 50)
    cube = bpy.data.objects["Cube"]
    cube.animation_data_clear()
    for frame, x in ((1, -1.1), (5, 1.1)):
        cube.location.x = x
        cube.keyframe_insert("location", frame=frame)
    group = new_tree("Animated Manual")
    source, _ = backdrop(scene, layer, group)
    cache = add_cache(group, source, "MANUAL")
    cache.auto_fill_render_frames = False
    group.links.new(cache.outputs[0], group.nodes.get("Group Output").inputs[0])
    instance = root.nodes.new("CompositorNodeGroup")
    instance.node_tree = group
    root.links.new(instance.outputs[0], root.nodes.get("Group Output").inputs[0])
    scene.view_layers.new("Animation Playback")
    layer.use = False
    for frame in (1, 5):
        scene.frame_set(frame)
        capture.refresh(cache, scene=scene)
    scene.frame_set(5)
    scene.frame_start, scene.frame_end = 1, 5
    scene.render.image_settings.file_format = "OPEN_EXR"
    scene.render.image_settings.color_depth = "32"
    scene.render.image_settings.color_mode = "RGBA"
    preview = storage.records(cache, scene)
    assert not any(record.full_resolution for record in preview.values())
    old_limit = ui.cache_limit_bytes
    normal_nodes = set(cache.node_tree.nodes.keys())

    anchors = {}

    def record_hq(render_scene):
        if render_scene == scene and capture._formal:
            for frame in preview:
                anchors[frame] = pixels(one_image(cache, scene, frame, final=True))

    bpy.app.handlers.render_init.append(record_hq)
    try:
        if temporary:
            ui.cache_limit_bytes = lambda: 1
        with TemporaryDirectory(prefix="formal-animation-") as directory:
            folder = Path(directory)
            linear = folder / "linear"
            linear.mkdir()
            file_output(root, instance.outputs[0], linear)
            scene.render.filepath = str(folder / "Render")
            assert capture.render_final(animation=True) == {"FINISHED"}
            assert set(anchors) == {1, 5} and not np.array_equal(anchors[1], anchors[5])
            for paths in (sorted(folder.glob("Render*.exr")), sorted(linear.glob("*.exr"))):
                assert len(paths) == 5, paths
                for path, frame in zip(paths, (1, 1, 1, 5, 5), strict=True):
                    image = bpy.data.images.load(str(path), check_existing=False)
                    assert np.array_equal(pixels(image), anchors[frame]), path.name
    finally:
        bpy.app.handlers.render_init.remove(record_hq)
        ui.cache_limit_bytes = old_limit

    def clean():
        assert not animation.owns(cache) and not storage._temporary and not capture.render_paused()
        assert scene.compositing_node_group == root and not layer.use
        assert set(cache.node_tree.nodes.keys()) == normal_nodes

    clean()
    if temporary:
        after = storage.records(cache, scene)
        assert after == preview, (preview, after)
    else:
        assert storage.full_resolution_frames(cache, scene) == (1, 5)
    print("FORMAL_ANIMATION_HQ_NEAREST_TIE_AND_CLEANUP_OK", engine, temporary, flush=True)

    if not temporary:
        original_prepare = animation.prepare

        def fail_after_binding(scene, cleanup):
            original_prepare(scene, cleanup)
            assert animation.owns(cache)
            raise RuntimeError("Simulated animation route failure")

        animation.prepare = fail_after_binding
        try:
            try:
                capture.render_final(animation=True)
            except RuntimeError as error:
                assert "Simulated animation route failure" in str(error)
            else:
                raise AssertionError("Animation route failure was not reported")
        finally:
            animation.prepare = original_prepare
        clean()

        # Render cancel and complete share this cleanup handler.
        capture._formal_restore = ExitStack()
        with storage.internal():
            animation.prepare(scene, capture._formal_restore)
        capture._formal = True
        assert animation.owns(cache)
        capture._render_done(scene)
        clean()
        print("FORMAL_ANIMATION_SETUP_FAILURE_AND_CANCEL_CLEANUP_OK", flush=True)


test_batch()
test_composite_publication()
test_final()
test_auto_fill_chain()
test_final_live_layer()
test_final_live_layer(cross_scene=True)
test_animated_manual("BLENDER_EEVEE", temporary=False)
test_animated_manual("CYCLES", temporary=True)
print("CAPTURE_TESTS_PASSED", flush=True)

# SPDX-License-Identifier: GPL-3.0-or-later

"""Check native View Layer work and linear outputs on the formal render path."""

from contextlib import ExitStack, contextmanager
from importlib import import_module
from pathlib import Path
from statistics import median
import sys
from tempfile import TemporaryDirectory
from time import perf_counter

import bpy
import numpy as np

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))
from verify_cache import addon, direct_source, file_output, new_tree, pixels


capture, storage = addon.capture, addon.storage
SAMPLES = 8
ENGINE = "CYCLES" if "--test-render-cycles" in sys.argv else "BLENDER_EEVEE"


def layers_in_use(scene):
    return frozenset(layer.name for layer in scene.view_layers if layer.use)


def read_exr(path):
    image = bpy.data.images.load(str(path), check_existing=False)
    try:
        return pixels(image)
    finally:
        bpy.data.images.remove(image)


def add_writer(tree, source, folder):
    file_output(tree, source, folder)
    return tree.nodes[-1]


class Fixture:
    def __init__(self, folder):
        self.folder = folder
        self.scene = scene = bpy.context.scene
        scene.render.engine = ENGINE
        scene.render.resolution_x = scene.render.resolution_y = 160
        scene.render.resolution_percentage = 100
        scene.render.use_compositing = True
        scene.render.use_sequencer = False
        scene.render.compositor_precision = "FULL"
        scene.eevee.taa_render_samples = SAMPLES
        scene.cycles.samples = SAMPLES
        scene.cycles.use_adaptive_sampling = False
        scene.cycles.use_denoising = False
        scene.cycles.use_animated_seed = False
        self.main = main = scene.view_layers[0]
        main.name = "Main Contribution"
        self.frozen = frozen = scene.view_layers.new("Cached Contribution")
        scene.view_layers.new("User Disabled").use = False

        # Different scene content makes comparison with the cached source meaningful.
        only_frozen = bpy.data.collections.new("Visible only to cached source")
        scene.collection.children.link(only_frozen)
        original = bpy.data.objects["Cube"]
        marker = original.copy()
        marker.data = original.data
        marker.location.x += 2
        only_frozen.objects.link(marker)
        main.layer_collection.children[only_frozen.name].exclude = True

        self.root = root = new_tree("Formal layer skip")
        scene.compositing_node_group = root
        self.sink = root.nodes["Group Output"].inputs[0]
        self.direct_main = direct_source(root, scene, main.name).outputs["Image"]
        self.direct_frozen = direct_source(root, scene, frozen.name).outputs["Image"]
        root.links.new(self.direct_main, self.sink)

        nested = new_tree("Nested Manual capture")
        nested.interface.new_socket(name="Source", in_out="INPUT", socket_type="NodeSocketColor")
        inlet = nested.nodes.new("NodeGroupInput")
        self.cache = cache = nested.nodes.new(addon.PASS_CACHE_NODE_ID)
        nested.links.new(inlet.outputs["Source"], cache.inputs[0])
        nested.links.new(cache.outputs[0], nested.nodes["Group Output"].inputs[0])
        instance = root.nodes.new("CompositorNodeGroup")
        instance.node_tree = nested
        root.links.new(self.direct_frozen, instance.inputs[0])
        self.cached_output = instance.outputs[0]
        cache.mode = "MANUAL"
        cache.auto_fill_render_frames = False
        scene.frame_set(4)
        addon.refresh_pass_cache(cache)
        assert storage.full_resolution_frames(cache, scene) == (4,)

        scene.frame_set(10)
        storage.mark_stale(cache, scene)
        stored = storage.records(cache, scene)[4]
        assert stored.full_resolution and not stored.valid
        self.saved_pixels = pixels(next(iter(stored.images.values())))

        self.raw_state = self.settings()
        self.writers = {
            "main": add_writer(root, self.direct_main, folder),
            "cached": add_writer(root, self.cached_output, folder),
        }

    def settings(self):
        scene = self.scene
        return (scene.compositing_node_group, scene.render.use_single_layer,
                scene.render.use_compositing, scene.render.use_sequencer, scene.render.use_render_cache,
                tuple((layer.name, layer.use) for layer in scene.view_layers))

    @contextmanager
    def observe(self):
        before = []
        sampled = []

        def pre(scene):
            if scene == self.scene and not (capture._busy or capture._preparing):
                before.append(layers_in_use(scene))

        def stats(message):
            if not (capture._busy or capture._preparing) and (
                message == f"Rendering {SAMPLES} / {SAMPLES} samples"
                or message.endswith(f"| Sample {SAMPLES}/{SAMPLES}")
            ):
                sampled.append(message)

        bpy.app.handlers.render_pre.append(pre)
        bpy.app.handlers.render_stats.append(stats)
        try:
            yield before, sampled
        finally:
            bpy.app.handlers.render_stats.remove(stats)
            bpy.app.handlers.render_pre.remove(pre)

    def render(self, label, expected, *, raw=False, animation=False):
        scene = self.scene
        previous = self.settings()
        outputs = self.folder / label
        for name, node in self.writers.items():
            directory = outputs / name
            directory.mkdir(parents=True)
            node.directory = str(directory)
        operation = bpy.ops.render.render if raw else capture.render_final
        with self.observe() as (before, sampled):
            start = perf_counter()
            result = operation(animation=animation)
            duration = perf_counter() - start
        assert result == {"FINISHED"}
        frame_count = len(range(scene.frame_start, scene.frame_end + 1, scene.frame_step)) if animation else 1
        assert before == [expected] * frame_count, (label, before, expected)
        assert len(sampled) == frame_count * len(expected), (label, len(sampled), before)
        assert self.settings() == previous and not capture.render_paused(), label

        images = {}
        for name, writer in self.writers.items():
            paths = sorted((outputs / name).glob("*.exr"))
            assert len(paths) == frame_count, (label, name, paths)
            if writer.format.media_type == "IMAGE":
                images[name] = tuple(read_exr(path) for path in paths)
        print("FORMAL_LAYER_CASE", label, sorted(expected), len(sampled), round(duration, 4), flush=True)
        return duration, images


def test_layer_skip(f):
    scene, root, frozen = f.scene, f.root, f.frozen
    both = frozenset((f.main.name, frozen.name))
    main_only = frozenset((f.main.name,))
    f.render("warmup", both, raw=True)
    native, skipped = [], []
    for index in range(3):
        duration, raw = f.render(f"native-{index}", both, raw=True)
        native.append(duration)
        duration, optimized = f.render(f"optimized-{index}", main_only)
        skipped.append(duration)
        for name in raw:
            assert np.array_equal(raw[name][0], optimized[name][0]), name
        assert np.array_equal(f.saved_pixels, optimized["cached"][0])
        assert np.max(np.abs(raw["cached"][0] - raw["main"][0])) > 0.1
    print("FULL_RES_STALE_NEAREST_PACKED_AND_NATIVE_PIXELS_IDENTICAL",
          ENGINE, round(median(native), 4), round(median(skipped), 4), flush=True)

    window = bpy.context.window
    active = window.view_layer
    try:
        window.view_layer = frozen
        f.render("active-layer-is-cached-only", main_only)
        assert window.view_layer == frozen
    finally:
        window.view_layer = active

    root.links.new(f.direct_frozen, f.sink)
    f.render("native-compositor-output", both)
    root.links.new(f.direct_main, f.sink)

    other_source = direct_source(root, scene, frozen.name).outputs["Image"]
    f.writers["other"] = add_writer(root, other_source, f.folder)
    _, reference = f.render("other-file-output-native", both, raw=True)
    _, outputs = f.render("other-file-output", both)
    for name in reference:
        assert np.array_equal(reference[name][0], outputs[name][0]), name
    root.nodes.remove(f.writers.pop("other"))
    root.nodes.remove(other_source.node)

    viewer = root.nodes.new("CompositorNodeViewer")
    root.links.new(f.direct_frozen, viewer.inputs[0])
    f.render("raw-viewer", both)
    root.nodes.remove(viewer)

    for mode in ("BYPASS", "LIVE", "MANUAL"):
        side = root.nodes.new(addon.PASS_CACHE_NODE_ID)
        side.mode = mode
        side.auto_fill_render_frames = False
        root.links.new(f.direct_frozen, side.inputs[0])
        f.writers["other"] = add_writer(root, side.outputs[0], f.folder)
        case = "empty-manual" if mode == "MANUAL" else "additional-" + mode.lower()
        f.render(case, both)
        root.nodes.remove(f.writers.pop("other"))
        root.nodes.remove(side)

    # Native cached render results preserve both layers in the same EXR.
    render_cache_folder = f.folder / "native-render-cache"
    render_cache_folder.mkdir()
    filepaths = bpy.context.preferences.filepaths
    old_cache_folder = filepaths.render_cache_directory
    try:
        filepaths.render_cache_directory = str(render_cache_folder)
        scene.render.use_render_cache = True
        f.render("raw-render-cache", both)
        path, = render_cache_folder.glob("cached_RR_*.exr")
        with path.open("rb") as stream:
            header = stream.read(4096)
        assert all((name + ".Combined.R").encode() in header for name in both), header
    finally:
        scene.render.use_render_cache = False
        filepaths.render_cache_directory = old_cache_folder
    print("NATIVE_MULTILAYER_RENDER_CACHE_HAS_BOTH_LAYERS", flush=True)

    external_scene = bpy.data.scenes.new("Another compositor")
    external_tree = new_tree("Another compositor root")
    external_scene.compositing_node_group = external_tree
    foreign_source = direct_source(external_tree, scene, frozen.name)
    external_tree.links.new(foreign_source.outputs["Image"], external_tree.nodes["Group Output"].inputs[0])
    try:
        f.render("referenced-by-another-scene", both)
    finally:
        bpy.data.scenes.remove(external_scene)

    # A layer rendered on its own must not have its render flags rewritten.
    scene.render.use_single_layer = True
    with f.observe() as (before, _sampled):
        assert capture.render_final() == {"FINISHED"}
    assert before == [both], before
    assert scene.render.use_single_layer and layers_in_use(scene) == both
    scene.render.use_single_layer = False

    camera = scene.camera
    scene.camera = None
    try:
        try:
            capture.render_final()
        except RuntimeError as error:
            assert "camera" in str(error).lower()
        else:
            raise AssertionError("Rendering without a camera did not report failure")
        assert f.settings() == f.raw_state and not capture.render_paused()
    finally:
        scene.camera = camera
    print("FORMAL_LAYER_SETTINGS_RESTORED_ON_NATIVE_FAILURE", flush=True)

    layer_policy = import_module(f"{addon.__name__}.render_layers")
    capture._formal_restore = ExitStack()
    try:
        layer_policy.skip_cached_layers(scene, capture._formal_restore, animation=False)
        assert layers_in_use(scene) == main_only
        capture._render_init(scene)
        # Blender reports cancellation through this same registered callback.
        assert capture._render_done in bpy.app.handlers.render_cancel
        capture._render_done(scene)
        assert f.settings() == f.raw_state and not capture.render_paused()
    finally:
        capture._finish()
    print("FORMAL_LAYER_SETTINGS_RESTORED_BY_CANCEL_CALLBACK", flush=True)

    scene.frame_start = 8
    scene.frame_end = 10
    scene.render.image_settings.file_format = "PNG"
    scene.render.filepath = str(f.folder / "framework-")
    _, animation = f.render("animation", main_only, animation=True)
    for image in animation["cached"]:
        assert np.array_equal(f.saved_pixels, image)
    print("FORMAL_ANIMATION_LAYER_SKIP_AND_FRAME_REPLAY_OK", flush=True)


def test_reopened(f):
    filename = f.folder / "cold-cache.blend"
    root_name = f.root.name
    cache_tree_name, cache_name = f.cache.id_data.name, f.cache.name
    writer_names = {name: writer.name for name, writer in f.writers.items()}
    assert bpy.ops.wm.save_as_mainfile(filepath=str(filename)) == {"FINISHED"}
    assert bpy.ops.wm.open_mainfile(filepath=str(filename), use_scripts=False) == {"FINISHED"}
    f.scene = bpy.context.scene
    f.root = bpy.data.node_groups[root_name]
    f.writers = {name: f.root.nodes[writer] for name, writer in writer_names.items()}
    cache = bpy.data.node_groups[cache_tree_name].nodes[cache_name]
    stored, = storage.records(cache, f.scene).values()
    image, = stored.images.values()
    lazy_load = not image.has_data
    assert image.packed_file and stored.full_resolution

    _, reopened = f.render("reopened-packed-cache", frozenset(("Main Contribution",)))
    assert np.array_equal(f.saved_pixels, reopened["cached"][0])
    print("REOPENED_PACKED_CACHE_SKIPS_LAYER_BEFORE_PREVIEW", lazy_load, flush=True)


def test_unreferenced_layers(f):
    scene, root, main, frozen = f.scene, f.root, f.main, f.frozen
    policy = import_module(f"{addon.__name__}.render_layers")
    untouched = scene.view_layers.new("Unreferenced contribution")
    all_layers = frozenset((main.name, frozen.name, untouched.name))
    main_only = frozenset((main.name,))
    main_and_reference = frozenset((main.name, untouched.name))
    try:
        _, baseline = f.render("unused-native-baseline", all_layers, raw=True)
        _, reduced = f.render("unused-and-manual-both-omitted", main_only)
        assert all(np.array_equal(baseline[name][0], reduced[name][0]) for name in baseline)

        source = direct_source(root, scene, untouched.name)
        f.render("disconnected-render-layers-reference", main_only)
        slot = root.interface.new_socket(name="Secondary result", in_out="OUTPUT", socket_type="NodeSocketColor")
        output = root.nodes["Group Output"]
        root.links.new(source.outputs["Image"], capture._socket(output.inputs, slot.identifier))
        f.render("additional-compositor-output-reference", main_and_reference)
        root.interface.remove(slot)

        passthrough = new_tree("Shared instance layer routing")
        passthrough.interface.new_socket(name="Source", in_out="INPUT", socket_type="NodeSocketColor")
        inlet = passthrough.nodes.new("NodeGroupInput")
        passthrough.links.new(inlet.outputs["Source"], passthrough.nodes["Group Output"].inputs[0])
        instances = []
        for outlet in (f.direct_main, source.outputs["Image"]):
            instance = root.nodes.new("CompositorNodeGroup")
            instance.node_tree = passthrough
            root.links.new(outlet, instance.inputs[0])
            instances.append(instance)
        root.links.new(instances[0].outputs[0], f.sink)
        f.render("only-first-instance-is-used", main_only)
        root.links.new(instances[1].outputs[0], f.sink)
        f.render("second-instance-now-used", main_and_reference)
        root.links.new(f.direct_main, f.sink)
        for instance in instances:
            root.nodes.remove(instance)
        root.nodes.remove(source)

        foreign = bpy.data.scenes.new("Foreign unused layer reference")
        try:
            other = new_tree("Hidden external reference to the unused layer")
            foreign.compositing_node_group = other
            direct_source(other, scene, untouched.name)
            f.render("unused-layer-referenced-by-a-different-scene", main_and_reference)
        finally:
            bpy.data.scenes.remove(foreign)

        class CompositorNodeOpaqueLayerProof(bpy.types.CompositorNodeCustomGroup):
            bl_idname = "CompositorNodeOpaqueLayerProof"
            bl_label = "Opaque compositor layer fixture"

        bpy.utils.register_class(CompositorNodeOpaqueLayerProof)
        opaque = root.nodes.new(CompositorNodeOpaqueLayerProof.bl_idname)
        try:
            assert not policy.skippable_layers(scene, animation=False)
        finally:
            root.nodes.remove(opaque)
            bpy.utils.unregister_class(CompositorNodeOpaqueLayerProof)

        original_layer = bpy.context.window.view_layer
        try:
            bpy.context.window.view_layer = frozen
            main.use = False
            root.links.new(f.cached_output, f.sink)
            root.links.new(f.cached_output, f.writers["main"].inputs[0])
            f.render("all-candidates-keep-one-render-engine-layer", frozenset((frozen.name,)))
        finally:
            main.use = True
            bpy.context.window.view_layer = original_layer
            root.links.new(f.direct_main, f.sink)
            root.links.new(f.direct_main, f.writers["main"].inputs[0])

        f.cache.mode = "LIVE"
        f.render("unused-omitted-without-manual-records", frozenset((main.name, frozen.name)))
        f.cache.mode = "BYPASS"
        assert not capture.RENDER_OT_pass_cache_render.poll(bpy.context)
        f.render("all-bypassed-caches-preserve-native-render", all_layers)
        f.cache.mode = "MANUAL"
    finally:
        scene.view_layers.remove(untouched)
    print("UNREFERENCED_LAYER_NATIVE_OUTPUT_REFERENCE_AND_OPT_IN_GUARDS_OK", flush=True)


def test_detached_manual_and_live(f):
    scene, root = f.scene, f.root
    playback = import_module(f"{addon.__name__}.animation")
    layer = scene.view_layers.new("Detached group source")
    main_only = frozenset((f.main.name,))
    main_and_layer = main_only | {layer.name}
    nested = new_tree("Detached cached output")
    source = direct_source(nested, scene, layer.name).outputs["Image"]
    cache = nested.nodes.new(addon.PASS_CACHE_NODE_ID)
    cache.mode = "MANUAL"
    cache.auto_fill_render_frames = False
    nested.links.new(source, cache.inputs[0])
    nested.links.new(cache.outputs[0], nested.nodes["Group Output"].inputs[0])
    instance = root.nodes.new("CompositorNodeGroup")
    instance.node_tree = nested
    dangling = root.nodes.new("CompositorNodeInvert")
    root.links.new(instance.outputs[0], dangling.inputs["Color"])
    capture.set_source_resolution(scene, layer, 50)
    for frame in (8, 10):
        scene.frame_set(frame)
        addon.refresh_pass_cache(cache)
    old = storage.records(cache, scene)
    assert set(old) == {8, 10} and not storage.full_resolution_frames(cache, scene)
    work = []
    animation_bindings = []
    original_read = capture._read_passes

    def read(source, passes):
        work.append((source.layer.name, source.frame, source.percent))
        return original_read(source, passes)

    def detached_animation(owner):
        if owner == scene and capture._formal and not capture._preparing:
            animation_bindings.append(playback.owns(cache))

    capture._read_passes = read
    try:
        f.render("detached-manual-no-upgrade", main_only)
        bpy.app.handlers.render_pre.append(detached_animation)
        try:
            f.render("detached-manual-animation-no-upgrade", main_only, animation=True)
        finally:
            bpy.app.handlers.render_pre.remove(detached_animation)
        assert animation_bindings == [False] * (scene.frame_end - scene.frame_start + 1)
        assert not work and storage.records(cache, scene) == old

        # A nested File Output remains actionable with no connected external
        # group output. It can consume either a native pass or Manual cache.
        writer = f.writers["detached"] = add_writer(nested, source, f.folder)
        f.render("detached-group-direct-file-output-keeps-native", main_and_layer)
        assert not work and storage.records(cache, scene) == old
        nested.links.new(cache.outputs[0], writer.inputs[0])
        _, file_images = f.render("detached-group-cached-file-output-needs-upgrade", main_only)
        assert sorted(work) == [(layer.name, 8, 100), (layer.name, 10, 100)]
        assert storage.full_resolution_frames(cache, scene) == (8, 10)
        assert np.max(file_images["detached"][0]) > 0.1
        nested.nodes.remove(f.writers.pop("detached"))
        work.clear()

        cache.mode = "LIVE"
        layer.use = False
        f.render("detached-live-does-not-enable-source", main_only)
        assert not layer.use and not work
        viewer = nested.nodes.new("CompositorNodeViewer")
        nested.links.new(cache.outputs[0], viewer.inputs[0])
        f.render("detached-group-viewer-preserves-source", main_and_layer)
        assert not layer.use and not work
        instance.mute = True
        f.render("muted-group-viewer-does-not-enable-source", main_only)
        instance.mute = False

        root.links.new(instance.outputs[0], f.sink)
        f.writers["detached"] = add_writer(root, instance.outputs[0], f.folder)
        _, connected = f.render("reconnected-live-enables-native-source", main_and_layer)
        assert np.max(connected["detached"][0]) > 0.1 and not layer.use and not work
        root.nodes.remove(f.writers.pop("detached"))
    finally:
        capture._read_passes = original_read
        root.links.new(f.direct_main, f.sink)
        root.nodes.remove(dangling)
        root.nodes.remove(instance)
        scene.view_layers.remove(layer)
    print("DETACHED_GROUP_REACHABILITY_FILTERS_NATIVE_HQ_AND_LIVE_OK", flush=True)


def test_scene_animation(f):
    scene = f.scene
    policy = import_module(f"{addon.__name__}.render_layers")
    scene["signal"] = 1.0
    scene.keyframe_insert(data_path='["signal"]', frame=1)
    assert policy.skippable_layers(scene, animation=False) == (f.frozen,)
    scene.animation_data_clear()
    scene.driver_add('["signal"]')
    assert not policy.skippable_layers(scene, animation=False)
    scene.animation_data_clear()
    del scene["signal"]
    original_engine = scene.render.engine
    scene.render.engine = "BLENDER_WORKBENCH"
    assert not policy.skippable_layers(scene, animation=False)
    scene.render.engine = original_engine
    print("FORMAL_LAYER_ENGINE_AND_SCALAR_SCENE_ANIMATION_GUARD_OK", flush=True)


def test_cross_scene_compositor_device(f):
    scene, root = f.scene, f.root
    policy = import_module(f"{addon.__name__}.render_layers")
    original_device = scene.render.compositor_device
    other = bpy.data.scenes.new("External compositor source")
    source = direct_source(root, other, other.view_layers[0].name)
    cache_input = f.cached_output.node.inputs[0]
    assert cache_input.links[0].from_socket == f.direct_frozen
    try:
        scene.render.compositor_device = "GPU"
        with ExitStack() as cleanup:
            policy.use_safe_compositor_device(scene, cleanup)
            assert scene.render.compositor_device == "GPU"

        # The source is consumed through a nested Manual cache, not directly.
        root.links.new(source.outputs["Image"], cache_input)
        source.mute = True
        with ExitStack() as cleanup:
            policy.use_safe_compositor_device(scene, cleanup)
            assert scene.render.compositor_device == "GPU"
        source.mute = False

        capture._formal_restore = ExitStack()
        policy.use_safe_compositor_device(scene, capture._formal_restore)
        assert scene.render.compositor_device == "CPU" and scene.render.engine == ENGINE
        handlers = bpy.app.handlers
        handlers.save_pre[-1]("")
        assert scene.render.compositor_device == "GPU"
        handlers.save_post_fail[-1]("")
        assert scene.render.compositor_device == "CPU"
        assert bpy.ops.wm.save_as_mainfile(
            filepath=str(f.folder / "active-formal-device.blend"), copy=True) == {"FINISHED"}
        assert scene.render.compositor_device == "CPU"
        capture._render_init(scene)
        capture._render_done(scene)
        assert scene.render.compositor_device == "GPU" and not capture.render_paused()

        path = f.folder / "active-formal-device.blend"
        with bpy.data.libraries.load(str(path), link=True) as (_, incoming):
            incoming.scenes = [scene.name]
        saved, = incoming.scenes
        assert saved.render.compositor_device == "GPU"
        bpy.data.libraries.remove(saved.library)
    finally:
        capture._finish()
        scene.render.compositor_device = original_device
        root.nodes.remove(source)
        root.links.new(f.direct_frozen, cache_input)
        bpy.data.scenes.remove(other)
    print("FORMAL_CROSS_SCENE_CPU_SAVES_AND_RESTORES_ORIGINAL_GPU", flush=True)


if __name__ == "__main__":
    with TemporaryDirectory(prefix="formal-layer-integration-") as directory:
        fixture = Fixture(Path(directory))
        test_layer_skip(fixture)
        test_unreferenced_layers(fixture)
        test_detached_manual_and_live(fixture)
        test_scene_animation(fixture)
        test_cross_scene_compositor_device(fixture)
        test_reopened(fixture)
    print("FORMAL_LAYER_SKIP_TESTS_PASSED", flush=True)

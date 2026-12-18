# SPDX-License-Identifier: GPL-3.0-or-later

"""Keep Live images out of both final outputs, Manual captures and layer-major renders."""

from collections import namedtuple
from contextlib import ExitStack
from pathlib import Path
import sys
from tempfile import TemporaryDirectory

import bpy
import numpy as np

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))
from verify_cache import addon, direct_source, file_output, new_tree, pixels
from extension import batch_render, capture, storage, ui


def _read(path):
    image = bpy.data.images.load(str(path), check_existing=False)
    try:
        return tuple(image.size), pixels(image)
    finally:
        bpy.data.images.remove(image, do_unlink=False)


def setup():
    scene = bpy.context.scene
    scene.render.engine = "CYCLES" if "--test-live-cycles" in sys.argv else "BLENDER_EEVEE"
    scene.eevee.taa_render_samples = 2
    scene.cycles.device = "CPU"
    scene.cycles.samples = 2
    scene.cycles.use_adaptive_sampling = False
    scene.cycles.use_denoising = False
    scene.render.resolution_x, scene.render.resolution_y = 1920, 1080
    scene.render.resolution_percentage = 50
    scene.render.compositor_device = "CPU"
    scene.render.compositor_precision = "FULL"
    scene.render.use_sequencer = False
    scene.render.use_compositing = True
    main = scene.view_layers[0]
    main.name = "Main"
    shadow = scene.view_layers.new("Reference")
    scene.compositing_node_group = tree = new_tree("Batch verification")
    main_source = direct_source(tree, scene, main.name)
    other = direct_source(tree, scene, shadow.name)
    tree.links.new(main_source.outputs["Image"], tree.nodes["Group Output"].inputs[0])
    cache = tree.nodes.new(addon.PASS_CACHE_NODE_ID)
    tree.links.new(other.outputs["Image"], cache.inputs[0])
    addon.set_pass_cache_mode(cache, "LIVE")
    prefs_slot = bpy.context.preferences.addons.new()
    prefs_slot.module = addon.__name__
    prefs = ui.preferences()
    assert prefs is not None
    return scene, tree, shadow, cache, other, prefs


def expect_layers(scene, expected, *, fn):
    events = []

    def rendered(current):
        if not capture._busy and not capture._preparing and current == scene:
            events.append(tuple(layer.name for layer in current.view_layers if layer.use))

    bpy.app.handlers.render_pre.append(rendered)
    try:
        assert fn() == {"FINISHED"}
    finally:
        bpy.app.handlers.render_pre.remove(rendered)
    assert events == expected, (events, expected)


def one_frame(scene, tree, shadow, cache, other, directory):
    scene.frame_set(4)
    cache.mode = "MANUAL"
    manual, = addon.refresh_pass_cache(cache).values()
    cache.mode = "LIVE"
    scene.frame_set(7)
    cache.resolution_percent = 50
    low, = addon.refresh_pass_cache(cache).values()
    assert tuple(low.size) == (480, 270), low.size[:]
    assert tuple(low["cache_original_size"]) == (960, 540)
    assert not storage._saved_frame(cache, scene, 7).full_resolution
    writer = file_output(tree, cache.outputs[0], directory)
    if writer is None:
        writer = tree.nodes[-1]
    expect_layers(scene, [("Main", "Reference")], fn=capture.render_final)
    still, = directory.glob("*.exr")
    assert _read(still)[0] == (960, 540)

    scene.render.resolution_x, scene.render.resolution_y = 129, 101
    scene.render.resolution_percentage = 93
    addon.refresh_pass_cache(cache)
    relative, = storage.records(cache, scene)[7].images.values()
    assert tuple(relative.size) == (59, 46), relative.size[:]
    cache.resolution_percent = 1
    smallest, = addon.refresh_pass_cache(cache).values()
    assert tuple(smallest.size) == (1, 1)
    cache.resolution_percent = 100
    full, = addon.refresh_pass_cache(cache).values()
    saved = storage._saved_frame(cache, scene, 7)
    assert saved.valid and saved.full_resolution and saved.live
    assert tuple(full.size) == (119, 93), full.size[:]
    expect_layers(scene, [("Main", "Reference")], fn=capture.render_final)
    _, formal = _read(still)
    assert np.max(np.abs(formal - pixels(full))) < 2.0e-5

    cache.use_resident_renderer = True
    expect_layers(scene, [("Main", "Reference")], fn=capture.render_final)
    cache.use_resident_renderer = False
    with storage.internal():
        scene.frame_set(8)
    expect_layers(scene, [("Main", "Reference")], fn=capture.render_final)
    with storage.internal():
        scene.frame_set(7, subframe=0.25)
    expect_layers(scene, [("Main", "Reference")], fn=capture.render_final)
    with storage.internal():
        scene.frame_set(7)
    extra = file_output(tree, other.outputs["Image"], directory / "independent")
    if extra is None:
        extra = tree.nodes[-1]
    expect_layers(scene, [("Main", "Reference")], fn=capture.render_final)
    tree.nodes.remove(extra)

    sibling = tree.nodes.new(addon.PASS_CACHE_NODE_ID)
    tree.links.new(other.outputs["Image"], sibling.inputs[0])
    sibling.mode = "LIVE"
    sibling.resolution_percent = 100
    file_output(tree, sibling.outputs[0], directory / "covered-sibling")
    sibling_writer = tree.nodes[-1]
    expect_layers(scene, [("Main", "Reference")], fn=capture.render_final)
    addon.refresh_pass_cache(sibling)
    expect_layers(scene, [("Main", "Reference")], fn=capture.render_final)
    tree.nodes.remove(sibling_writer)
    tree.nodes.remove(sibling)

    # Deliberately keep a valid cached image whose pixels differ from the
    # sources. Both final sinks and a new downstream Manual must use native.
    output = tree.nodes["Group Output"].inputs[0]
    original = output.links[0].from_socket
    cube = bpy.data.objects["Cube"]
    scene.render.image_settings.file_format = "OPEN_EXR"
    scene.render.image_settings.color_depth = "32"
    scene.render.save_output = True
    scene.render.filepath = str(directory / "scene" / "output")
    with storage.internal():
        cube.hide_render = True
        tree.links.new(cache.outputs[0], output)
        capture._update_view_layer()
        assert storage._saved_frame(cache, scene, 7).valid
        assert bpy.ops.render.render(write_still=True) == {"FINISHED"}
        _, written = _read(still)
        composite, = (directory / "scene").glob("*.exr")
        _, scene_output = _read(composite)
        assert np.max(np.abs(written[:, :, :3] - scene_output[:, :, :3])) < 2.0e-5
        assert np.max(np.abs(written - pixels(full))) > 0.1
        downstream = tree.nodes.new(addon.PASS_CACHE_NODE_ID)
        tree.links.new(cache.outputs[0], downstream.inputs[0])
        downstream.mode = "MANUAL"
        image, = addon.refresh_pass_cache(downstream).values()
        assert np.max(np.abs(written - pixels(image))) < 2.0e-5
        tree.nodes.remove(downstream)
        tree.links.new(original, output)
        cube.hide_render = False
        scene.render.save_output = False
        capture._update_view_layer()

    cache.mode = "MANUAL"
    assert storage.frames(cache, scene) == (4,)
    assert storage._saved_frame(cache, scene, 4).images[cache.inputs[0].identifier] == manual
    assert storage._LIVE_RECORDS not in cache
    cache.mode = "LIVE"
    assert storage.frames(cache, scene) == ()
    print("LIVE_BYPASSED_IN_BOTH_F12_SINKS_AND_MANUAL_CAPTURE_HISTORY_ISOLATED", flush=True)
    return writer


def animation(scene, tree, shadow, cache, writer, prefs, directory):
    scene.frame_start, scene.frame_end, scene.frame_step = 5, 9, 2
    scene.render.save_output = False
    scene.render.use_file_extension = True
    # Stage the tested animation before re-capturing its one available frame.
    cube = bpy.data.objects["Cube"]
    cube.location.x = -0.75
    cube.keyframe_insert(data_path="location", frame=5)
    cube.location.x = 0.75
    cube.keyframe_insert(data_path="location", frame=9)
    scene.frame_set(7)
    addon.refresh_pass_cache(cache)
    writer.directory = str(directory / "normal")
    assert capture.render_final(animation=True) == {"FINISHED"}
    snapshots = [_read(path) for path in sorted((directory / "normal").glob("*.exr"))]
    assert len(snapshots) == 3
    assert np.max(np.abs(snapshots[0][1] - snapshots[-1][1])) > 0.02

    calls = []
    original_log = batch_render.log
    batch_render.log = lambda event, **data: calls.append((data["layer"], data["frame"])) if (
        event == "batch_layer_frame"
    ) else None
    prefs.batch_render_by_view_layer = True
    writer.directory = str(directory / "layer-major")
    try:
        assert capture.render_final(animation=True) == {"FINISHED"}
    finally:
        batch_render.log = original_log
    for name in ("Main", "Reference"):
        indices = [index for index, (layer, _) in enumerate(calls) if layer == name]
        assert indices and indices == list(range(indices[0], indices[-1] + 1)), calls
    assert [frame for layer, frame in calls if layer == "Main"] == [5, 7, 9], calls
    assert [frame for layer, frame in calls if layer == "Reference"] == [5, 7, 9], calls
    batched = [_read(path) for path in sorted((directory / "layer-major").glob("*.exr"))]
    assert len(batched) == 3
    for (size, actual), (expected_size, reference) in zip(batched, snapshots, strict=True):
        assert size == expected_size
        assert np.max(np.abs(actual - reference)) < 2.0e-5
    assert scene.compositing_node_group == tree and all(layer.use for layer in scene.view_layers)

    before = (scene.frame_current, scene.frame_subframe, scene.render.filepath, set(bpy.data.node_groups.keys()))
    original_disk = batch_render.disk_usage
    usage = namedtuple("Usage", "total used free")
    batch_render.disk_usage = lambda _path: usage(256, 255, 1)
    try:
        try:
            capture.render_final(animation=True)
        except RuntimeError as error:
            assert "Turn off Render Each View Layer Before Compositing the Animation" in str(error)
        else:
            raise AssertionError("Low disk render did not stop")
    finally:
        batch_render.disk_usage = original_disk
    assert before == (scene.frame_current, scene.frame_subframe, scene.render.filepath,
                      set(bpy.data.node_groups.keys()))
    assert scene.compositing_node_group == tree and not capture.render_paused()

    original_stage = batch_render._stage

    def canceled(*args):
        raise RuntimeError("The capture render did not finish")

    batch_render._stage = canceled
    try:
        try:
            capture.render_final(animation=True)
        except RuntimeError as error:
            assert "did not finish" in str(error)
        else:
            raise AssertionError("Canceled staging continued to composition")
    finally:
        batch_render._stage = original_stage
    assert scene.compositing_node_group == tree and not capture.render_paused()
    assert before == (scene.frame_current, scene.frame_subframe, scene.render.filepath,
                      set(bpy.data.node_groups.keys()))
    print("LAYER_MAJOR_SEQUENCE_EXRS_DISK_AND_RESTORE_OK", calls, flush=True)


def legacy_buckets(scene, tree, cache, folder):
    source = direct_source(tree, scene, scene.view_layers[0].name)
    manual = tree.nodes.new(addon.PASS_CACHE_NODE_ID)
    tree.links.new(source.outputs[0], manual.inputs[0])
    manual.mode = "MANUAL"
    addon.refresh_pass_cache(manual)
    cache[storage._RECORDS] = cache[storage._LIVE_RECORDS].to_dict()
    del cache[storage._LIVE_RECORDS]
    cache[storage._VERSION] = manual[storage._VERSION] = 1
    tree_name, live_name, manual_name = tree.name, cache.name, manual.name
    path = str(folder / "old-single-bucket.blend")
    assert bpy.ops.wm.save_as_mainfile(filepath=path) == {"FINISHED"}
    assert bpy.ops.wm.open_mainfile(filepath=path, use_scripts=False) == {"FINISHED"}
    scene = bpy.context.scene
    tree = bpy.data.node_groups[tree_name]
    live, manual = tree.nodes[live_name], tree.nodes[manual_name]
    assert storage.frames(live, scene) == (7,)
    assert storage.records(live, scene, final=True) == {}
    assert len(storage.frames(manual, scene)) == 1 and not next(iter(storage.records(manual, scene).values())).live
    live.mode = "MANUAL"
    assert not storage.frames(live, scene)
    print("LEGACY_BLEND_LIVE_AND_MANUAL_BUCKET_MIGRATION_OK", flush=True)


with TemporaryDirectory(prefix="frame-cache-formal-batch-") as root:
    output = Path(root)
    still = output / "still"
    still.mkdir()
    scene, tree, shadow, cache, other, prefs = setup()
    writer = one_frame(scene, tree, shadow, cache, other, still)
    animation(scene, tree, shadow, cache, writer, prefs, output)
    legacy_buckets(scene, tree, cache, output)
print("LIVE_FORMAL_BATCH_TESTS_PASSED", flush=True)

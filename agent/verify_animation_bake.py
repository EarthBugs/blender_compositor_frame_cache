# SPDX-License-Identifier: GPL-3.0-or-later

"""Check a real single-node animation bake in a disposable Blender process."""

from pathlib import Path
import sys
from tempfile import TemporaryDirectory

import bpy
import numpy as np

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))
from verify_cache import addon, direct_source, file_output, new_tree, pixels


bake, capture, storage = addon.bake, addon.capture, addon.storage


def cache_at(tree, port):
    node = tree.nodes.new(addon.PASS_CACHE_NODE_ID)
    tree.links.new(port, node.inputs[0])
    return node


def fixture(folder):
    scene = bpy.context.scene
    scene.render.engine = "BLENDER_EEVEE"
    scene.eevee.taa_render_samples = 1
    scene.render.resolution_x, scene.render.resolution_y = 96, 64
    scene.render.resolution_percentage = 75
    scene.frame_start, scene.frame_end, scene.frame_step = 2, 8, 3
    layer = scene.view_layers[0]
    tree = scene.compositing_node_group = new_tree("Animation Bake Proof")
    port = direct_source(tree, scene, layer.name).outputs["Image"]
    node = cache_at(tree, port)
    spare = cache_at(tree, port)
    spare.mode = "LIVE"
    tree.links.new(node.outputs[0], tree.nodes["Group Output"].inputs[0])
    file_output(tree, node.outputs[0], folder)
    cube = bpy.data.objects["Cube"]
    for frame, x in ((2, -1.4), (5, 0.0), (8, 1.4)):
        cube.location.x = x
        cube.keyframe_insert("location", frame=frame)
    scene.frame_set(17, subframe=.25)
    capture.set_source_resolution(scene, layer, 50)
    layer.use = False
    return scene, tree, layer, node, spare


def state(scene, layer):
    return (
        scene.frame_current, scene.frame_subframe, scene.compositing_node_group,
        scene.render.use_compositing, scene.render.use_sequencer, scene.render.resolution_percentage,
        scene.render.use_single_layer, layer.use, scene.camera,
    )


def test_complete(scene, layer, node, spare, folder):
    initial = state(scene, layer)
    samples = []
    record_checks = []
    read = capture._read_passes
    check_records = storage._bake_reusable_frames

    def observed(source, passes):
        samples.append((source.frame, source.subframe, source.percent, state(scene, layer)[:2]))
        return read(source, passes)

    def observed_check(cache, owner, frames, **expected):
        numbers = tuple(frames)
        record_checks.append(numbers)
        return check_records(cache, owner, numbers, **expected)

    capture._read_passes = observed
    storage._bake_reusable_frames = observed_check
    job = bake.begin_bake(node, scene=scene)
    assert bake.active_bake() is job and capture.render_paused()
    try:
        assert tuple(job.frames) == (2, 5, 8) and job.next_frame == 2
        for operation in (lambda: addon.refresh_pass_cache(spare), capture.render_final,
                          lambda: bake.begin_bake(spare)):
            try:
                operation()
            except RuntimeError as error:
                assert "caching job" in str(error)
            else:
                raise AssertionError("Capture or render ran during the animation bake")
        capture.request(scene)
        assert capture._tick() == 0.15
        for remaining in (True, True, False):
            assert job.step() is remaining
            assert state(scene, layer) == initial
    finally:
        capture._read_passes = read
        storage._bake_reusable_frames = check_records
        job.close()

    assert job.completed == (2, 5, 8) and job.next_frame is None and not job.step()
    assert bake.active_bake() is None and not capture.render_paused()
    assert samples == [(frame, 0.0, 50, (frame, 0.0)) for frame in (2, 5, 8)]
    assert record_checks == [(2, 5, 8), (2, 5, 8)]
    assert not list(folder.glob("*.exr")), "A user File Output ran during bake capture"
    assert node.mode == "BYPASS" and not storage.frames(spare, scene)
    records = storage.records(node, scene)
    assert tuple(records) == (2, 5, 8)
    images = [next(iter(record.images.values())) for record in records.values()]
    assert all(tuple(image.size) == (36, 24) and image.packed_file for image in images)
    assert all(tuple(image["cache_original_size"]) == (72, 48) for image in images)
    assert not np.array_equal(pixels(images[0]), pixels(images[-1]))
    print("BAKE_STEPPED_ANIMATION_RANGE_AND_RENDER_RESTORATION_OK", flush=True)
    return records


def test_cancel_and_failure(scene, layer, node):
    initial = state(scene, layer)
    storage.mark_stale(node, scene)
    existing = storage.records(node, scene)
    calls = iter((False, True))
    assert bake.bake_animation(node, should_cancel=lambda: next(calls)) == (2,)
    assert state(scene, layer) == initial
    assert storage.records(node, scene)[5] == existing[5]
    assert storage.records(node, scene)[8] == existing[8]
    storage.mark_stale(node, scene, frame=2)

    read = capture._read_passes

    def fail_on_middle(source, passes):
        if source.frame != 5:
            return read(source, passes)
        camera = source.scene.camera
        source.scene.camera = None
        try:
            return read(source, passes)
        finally:
            source.scene.camera = camera

    capture._read_passes = fail_on_middle
    try:
        try:
            bake.bake_animation(node, scene=scene)
        except bake.BakeError as error:
            assert error.frame == 5 and error.completed == (2,), (error.frame, error.completed)
            assert "camera" in str(error).lower()
        else:
            raise AssertionError("Native engine failure was not reported")
    finally:
        capture._read_passes = read
    assert bake.active_bake() is None and state(scene, layer) == initial
    saved = storage.records(node, scene)
    assert saved[5] == existing[5] and saved[8] == existing[8] and saved[2].valid
    print("BAKE_PARTIAL_CANCEL_AND_NATIVE_RENDER_FAILURE_KEEP_OLD_FRAME_OK", flush=True)


def test_budget(scene, layer, node, records):
    sizes = [next(iter(records[frame].images.values())).packed_file.size for frame in (2, 5)]
    bound = max(sizes)
    assert sum(sizes) > bound
    storage.clear(node)
    initial = state(scene, layer)
    limit = storage._limit
    storage._limit = lambda: bound
    job = bake.begin_bake(node)
    try:
        assert job.step() and job.completed == (2,)
        first = storage.records(node, scene)[2]
        try:
            job.step()
        except bake.BakeError as error:
            assert error.frame == 5 and error.completed == (2,)
            assert "size limit" in str(error)
        else:
            raise AssertionError("Budget should stop before evicting the first baked frame")
        assert storage.records(node, scene) == {2: first}
        assert state(scene, layer) == initial and bake.active_bake() is None
    finally:
        job.close()
        storage._limit = limit
    print("BAKE_CAPACITY_PROTECTS_ALREADY_COMPLETED_FRAMES_OK", flush=True)


def test_skipped_budget(scene, layer, node):
    first = storage.records(node, scene)[2]
    bound = max(image.packed_file.size for image in first.images.values())
    storage.clear(node)
    with storage.internal():
        with capture._at_frame(scene, 8, 0.0):
            addon.refresh_pass_cache(node, scene=scene)
        capture._update_view_layer()
    retained = storage.records(node, scene)[8]
    bound = max(bound, *(image.packed_file.size for image in retained.images.values()))
    initial = state(scene, layer)
    limit = storage._limit
    storage._limit = lambda: bound
    try:
        job = bake.begin_bake(node)
        assert job.skipped == (8,) and job.next_frame == 2
        try:
            job.step()
        except bake.BakeError as error:
            assert error.frame == 2 and error.completed == ()
            assert "size limit" in str(error)
        else:
            raise AssertionError("Budget evicted a frame the preflight reported as reusable")
        finally:
            job.close()
    finally:
        storage._limit = limit
    assert storage.records(node, scene) == {8: retained} and state(scene, layer) == initial
    print("INCREMENTAL_BUDGET_PROTECTS_FUTURE_SKIPPED_FRAME_OK", flush=True)


def test_cross_scene(scene, tree, layer):
    other = scene.copy()
    other.compositing_node_group = None
    other.frame_set(31, subframe=.375)
    reference = other.view_layers[layer.name]
    port = direct_source(tree, other, reference.name).outputs["Image"]
    node = cache_at(tree, port)
    node.mode = "MANUAL"
    initial, source = state(scene, layer), state(other, reference)
    job = bake.begin_bake(node, scene=scene)
    try:
        assert job.step() and job.completed == (2,)
        job.cancel()
        assert not job.step()
        assert node.mode == "MANUAL" and storage.frames(node, scene) == (2,)
        assert state(scene, layer) == initial and state(other, reference) == source
    finally:
        job.close()
    print("BAKE_CROSS_SCENE_FRAME_AND_SUBFRAME_RESTORED_OK", flush=True)


def test_upstream_budget(scene, tree, layer):
    storage.clear_all()
    scene.frame_end = 5
    upstream = cache_at(tree, direct_source(tree, scene, layer.name).outputs["Image"])
    upstream.mode = "MANUAL"
    invert = tree.nodes.new("CompositorNodeInvert")
    tree.links.new(upstream.outputs[0], invert.inputs["Color"])
    target = cache_at(tree, invert.outputs["Color"])
    target.mode = "LIVE"
    assert bake.bake_animation(upstream) == (2, 5)
    assert bake.bake_animation(target) == (2, 5)

    def size(cache, frame):
        record = storage.records(cache, scene)[frame]
        return sum(image.packed_file.size for image in record.images.values())

    upstream_sizes = [size(upstream, frame) for frame in (2, 5)]
    output_sizes = [size(target, frame) for frame in (2, 5)]
    budget = sum(upstream_sizes) + max(output_sizes)
    storage.clear(target)
    limit = storage._limit
    storage._limit = lambda: budget
    try:
        try:
            bake.bake_animation(target)
        except bake.BakeError as error:
            assert error.frame == 5 and error.completed == (2,)
            assert "size limit" in str(error)
        else:
            raise AssertionError("Budget must keep the upstream frame used by the completed output")
    finally:
        storage._limit = limit
    assert storage.frames(upstream, scene) == (2, 5)
    assert storage.frames(target, scene, valid_only=True) == (2,)
    print("BAKE_CAPACITY_PROTECTS_UPSTREAM_USED_BY_COMPLETED_OUTPUT_OK", flush=True)


def test_edited_while_active(scene, tree, layer):
    node = cache_at(tree, direct_source(tree, scene, layer.name).outputs["Image"])
    node.mode = "MANUAL"
    job = bake.begin_bake(node)
    assert job.step() and job.completed == (2,)
    storage.mark_stale(node, scene)
    try:
        job.step()
    except bake.BakeError as error:
        assert error.frame == 5 and error.completed == (2,)
        assert "no longer valid" in str(error)
    else:
        raise AssertionError("An edit invalidated the baked frame but the bake continued")
    finally:
        job.close()
    records = storage.records(node, scene)
    assert tuple(records) == (2,) and not records[2].valid
    print("BAKE_CLEAN_PATH_CHECKS_ONCE_AND_USER_INVALIDATION_STOPS_AT_NEXT_STEP_OK", flush=True)


def test_incremental(scene, tree, layer):
    scene.frame_start, scene.frame_end, scene.frame_step = 2, 12, 2
    source = direct_source(tree, scene, layer.name)
    node = cache_at(tree, source.outputs["Image"])
    addon.add_cache_channel(node, "VALUE")
    tree.links.new(source.outputs["Alpha"], node.inputs[1])
    capture.set_source_resolution(scene, layer, 60)
    initial = state(scene, layer)
    assert bake.bake_animation(node) == (2, 4, 6, 8, 10, 12)
    saved = storage.records(node, scene)
    assert not saved[2].full_resolution and len(saved[2].images) == 2
    bucket = storage._scene_bucket(node, scene)
    with storage.internal():
        del bucket["4"]
        storage.mark_stale(node, scene, frame=6)
        del bucket["8"]["images"][node.inputs[1].identifier]
        del bucket["12"]["bake_signature"]
        del bucket["12"]["subframe"]
        with capture._at_frame(scene, 10, .5):
            addon.refresh_pass_cache(node, scene=scene)
        capture._update_view_layer()
    assert storage.records(node, scene)[10].subframe == .5
    legacy = storage.records(node, scene)[12]
    samples = []
    read = capture._read_passes

    def observed(source, passes):
        samples.append((source.frame, source.subframe, source.percent))
        return read(source, passes)

    capture._read_passes = observed
    try:
        job = bake.begin_bake(node, scene=scene)
        assert job.skipped == (2, 12) and job.pending_frames == (4, 6, 8, 10)
        assert job.next_frame == 4
        while job.step():
            assert state(scene, layer) == initial
        assert job.completed == (4, 6, 8, 10)
        assert bake.bake_animation(node) == ()
    finally:
        capture._read_passes = read
    records = storage.records(node, scene)
    assert records[2] == saved[2] and records[12] == legacy
    assert samples == [(frame, 0.0, 60) for frame in (4, 6, 8, 10)]
    assert all(len(record.images) == 2 and not record.subframe for record in records.values())
    print("INCREMENTAL_MISSING_STALE_INCOMPLETE_SUBFRAME_AND_LEGACY_OK", flush=True)


def test_reopen_signature(scene, tree, layer, folder):
    scene.frame_start, scene.frame_end = 2, 2
    capture.set_source_resolution(scene, layer, 50)
    source = direct_source(tree, scene, layer.name)
    unchanged = cache_at(tree, source.outputs["Image"])
    moved = cache_at(tree, source.outputs["Image"])
    other = scene.copy()
    second = other.view_layers[0]
    capture.set_scene_resolution(other, 65)
    changed_percent = cache_at(tree, direct_source(tree, other, second.name).outputs["Image"])
    for node in (unchanged, moved, changed_percent):
        assert bake.bake_animation(node) == (2,)
    names = unchanged.name, moved.name, changed_percent.name
    with storage.internal():
        # Mimic an edit made with the add-on disabled: validity metadata
        # remains optimistic, but links and sampling settings are different.
        invert = tree.nodes.new("CompositorNodeInvert")
        tree.links.new(source.outputs["Image"], invert.inputs["Color"])
        tree.links.new(invert.outputs["Color"], moved.inputs[0])
        other[capture._SCENE_PERCENT] = 35
        capture._update_view_layer()
    for node in (unchanged, moved, changed_percent):
        assert storage.records(node, scene)[2].valid and node.mode == "BYPASS"
    path = folder / "sampling-and-topology.blend"
    bpy.ops.wm.save_as_mainfile(filepath=str(path))
    bpy.ops.wm.open_mainfile(filepath=str(path))
    scene = bpy.context.scene
    tree = scene.compositing_node_group
    derived = tuple(tree.nodes[name] for name in names)
    assert all(storage.records(node, scene)[2].valid for node in derived)
    assert tuple(bake.bake_animation(node) for node in derived) == ((), (2,), (2,))
    print("INCREMENTAL_REOPEN_VALID_RECORDS_VERIFY_SOURCE_TOPOLOGY_AND_SAMPLE_PERCENT_OK", flush=True)


if __name__ == "__main__":
    with TemporaryDirectory(prefix="one-node-animation-bake-") as temporary:
        folder = Path(temporary)
        scene, tree, layer, node, spare = fixture(folder)
        records = test_complete(scene, layer, node, spare, folder)
        test_budget(scene, layer, node, records)
        test_skipped_budget(scene, layer, node)
        # Refill the range so the next failure can prove that its prior frame
        # and the later unvisited frame survive.
        assert bake.bake_animation(node) == (2, 5)
        test_cancel_and_failure(scene, layer, node)
        test_cross_scene(scene, tree, layer)
        test_upstream_budget(scene, tree, layer)
        test_edited_while_active(scene, tree, layer)
        test_incremental(scene, tree, layer)
        test_reopen_signature(scene, tree, layer, folder)
    print("ANIMATION_BAKE_TESTS_PASSED", flush=True)

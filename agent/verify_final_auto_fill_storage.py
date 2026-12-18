# SPDX-License-Identifier: GPL-3.0-or-later

"""Verify formal-only frames, their budget, and their Blender render output."""

from importlib import import_module
from pathlib import Path
import sys
from tempfile import TemporaryDirectory

import bpy
import numpy as np

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))
from verify_cache import addon, direct_source, new_tree, pixels


animation = import_module(f"{addon.__name__}.animation")
capture, storage = addon.capture, addon.storage


def fixture():
    scene = bpy.context.scene
    scene.render.engine = "BLENDER_EEVEE"
    scene.eevee.taa_render_samples = 1
    scene.render.resolution_x, scene.render.resolution_y = 64, 48
    scene.render.resolution_percentage = 100
    scene.frame_start, scene.frame_end, scene.frame_step = 2, 6, 2
    for frame, position in ((2, -1.2), (4, 0.0), (6, 1.2)):
        cube = bpy.data.objects["Cube"]
        cube.location.x = position
        cube.keyframe_insert("location", frame=frame)
    root = scene.compositing_node_group = new_tree("Formal automatic cache proof")
    layer = scene.view_layers.get("Independent Cache Source") or scene.view_layers.new("Independent Cache Source")
    layer.use = False
    source = direct_source(root, scene, layer.name)
    scene.render.image_settings.file_format = "OPEN_EXR"
    scene.render.image_settings.color_depth = "32"
    scene.render.image_settings.color_mode = "RGBA"
    scene.frame_set(4, subframe=.25)
    return scene, root, layer, source.outputs["Image"]


def cache_at(root, port, *, connected=False):
    cache = root.nodes.new(addon.PASS_CACHE_NODE_ID)
    cache.mode = "MANUAL"
    root.links.new(port, cache.inputs[0])
    if connected:
        root.links.new(cache.outputs[0], root.nodes["Group Output"].inputs[0])
    return cache


def image_at(cache, scene, frame, *, final=False):
    image, = storage.images_at(cache, scene, frame, final=final).values()
    return image


def test_stage_and_atomic_publish():
    scene, root, _layer, port = fixture()
    source = cache_at(root, port)
    replacement = cache_at(root, port)
    empty = cache_at(root, port)
    old = cache_at(root, port)
    for cache, frame in ((source, 2), (replacement, 4), (old, 6)):
        scene.frame_set(frame)
        addon.refresh_pass_cache(cache, scene=scene)
    preview = storage.records(replacement, scene)
    untouched = storage.records(old, scene)
    image = image_at(source, scene, 2)
    empty_images = {empty.inputs[0].identifier: image}
    replacement_images = {replacement.inputs[0].identifier: image}
    upgrades = [
        (empty, scene, 2, empty_images),
        (replacement, scene, 4, replacement_images),
        (empty, scene, 6, empty_images),
    ]
    try:
        for cache, owner, frame, images in upgrades:
            storage.store(cache, owner, frame, images, temporary=True, full_resolution=True)
        assert storage.frames(empty, scene) == () and storage.images_at(empty, scene, 4) == {}
        assert storage.frames(replacement, scene) == (4,) and storage.records(replacement, scene) == preview
        assert set(storage.records(empty, scene, final=True)) == {2, 6}
        assert storage._chosen(empty, scene, 4, final=True)[0] == 2
        assert storage._chosen(empty, scene, 5, final=True)[0] == 6
        assert image_at(replacement, scene, 4, final=True) == image
        storage.apply(empty, scene, final=True)
        assert empty.playback_nodes()[0].image == image
        assert storage.can_store_upgrades(upgrades)

        put = storage._put

        def fail_after_addition_and_replacement(bucket, frame, record):
            if frame == 6:
                raise RuntimeError("Simulated storage publication failure")
            return put(bucket, frame, record)

        storage._put = fail_after_addition_and_replacement
        try:
            try:
                storage.promote_upgrades(upgrades)
            except RuntimeError as error:
                assert "Simulated storage publication failure" in str(error)
            else:
                raise AssertionError("A partially published batch was reported successful")
        finally:
            storage._put = put
        assert storage.frames(empty, scene) == ()
        assert storage.records(replacement, scene) == preview
        assert storage.records(old, scene) == untouched

        storage.promote_upgrades(upgrades)
    finally:
        storage.clear_temporary()
    published = storage.records(empty, scene)
    assert set(published) == {2, 6} and all(record.full_resolution for record in published.values())
    assert published[6].serial > published[2].serial > untouched[6].serial
    assert image_at(replacement, scene, 4) == image
    assert storage.records(replacement, scene)[4].serial == preview[4].serial
    assert not storage._temporary
    print("FORMAL_STAGE_NEW_FRAMES_AND_ATOMIC_MIXED_PROMOTION_OK", flush=True)


def test_render_from_empty(folder, *, animated, budget_exceeded):
    scene, root, layer, port = fixture()
    cache = cache_at(root, port, connected=True)
    assert cache.auto_fill_render_frames and not storage.records(cache, scene)
    scene.render.filepath = str(folder / "Formal.exr")
    old_frame = scene.frame_current, scene.frame_subframe
    nodes = set(cache.node_tree.nodes.keys())
    layer_usage = tuple((item.name, item.use) for item in scene.view_layers)
    expected = (2, 4, 6) if animated else (4,)
    native = {}

    def inspect_render(owner):
        if owner == scene and capture._formal and not capture._busy and not capture._preparing:
            native["frames"] = tuple(sorted(storage.records(cache, scene, final=True)))
            native["preview"] = tuple(sorted(storage.records(cache, scene)))
            native["pixels"] = {frame: pixels(image_at(cache, scene, frame, final=True)) for frame in expected}
            native["route"] = animation.owns(cache)

    limit = storage._limit
    bpy.app.handlers.render_init.append(inspect_render)
    if budget_exceeded:
        storage._limit = lambda: 1
    try:
        result = capture.render_final(animation=animated, write_still=not animated)
    finally:
        storage._limit = limit
        bpy.app.handlers.render_init.remove(inspect_render)
    assert result == {"FINISHED"} and native["frames"] == expected
    assert native["preview"] == (() if budget_exceeded else expected) and native["route"] == animated
    if animated:
        assert not np.array_equal(native["pixels"][2], native["pixels"][6])
    for path, frame in zip(sorted(folder.glob("*.exr")), expected, strict=True):
        image = bpy.data.images.load(str(path), check_existing=False)
        try:
            assert np.array_equal(pixels(image), native["pixels"][frame]), path
        finally:
            bpy.data.images.remove(image)
    assert tuple(sorted(storage.records(cache, scene))) == (() if budget_exceeded else expected)
    assert tuple((item.name, item.use) for item in scene.view_layers) == layer_usage and not layer.use
    assert scene.compositing_node_group == root and set(cache.node_tree.nodes.keys()) == nodes
    assert not capture.render_paused() and not animation.owns(cache) and not storage._temporary
    assert (scene.frame_current, scene.frame_subframe) == old_frame
    if not animated:
        name = cache.name
        saved_file = folder / "SavedAfterFormal.blend"
        bpy.ops.wm.save_as_mainfile(filepath=str(saved_file))
        bpy.ops.wm.open_mainfile(filepath=str(saved_file))
        restored_scene = bpy.context.scene
        restored_cache = restored_scene.compositing_node_group.nodes[name]
        after_reopen = storage.records(restored_cache, restored_scene)
        assert tuple(after_reopen) == (() if budget_exceeded else expected)
        if after_reopen:
            assert np.array_equal(pixels(image_at(restored_cache, restored_scene, 4)), native["pixels"][4])
    print("FORMAL_RENDER_EMPTY_CACHE_PERSISTED_OR_TEMPORARY_REPLAY_OK", animated, budget_exceeded, flush=True)


def test_preparation_failure(folder):
    scene, root, layer, port = fixture()
    cache = cache_at(root, port, connected=True)
    capture.set_source_resolution(scene, layer, 50)
    addon.refresh_pass_cache(cache, scene=scene)
    previous = storage.records(cache, scene)
    assert not previous[4].full_resolution
    source_frame = scene.frame_current, scene.frame_subframe
    scene.render.filepath = str(folder / "MustNotRender.exr")
    stored = []
    store = storage.store

    def fail_after_first_staging(node, owner, frame, images, **options):
        if not options.get("temporary"):
            return store(node, owner, frame, images, **options)
        if stored:
            assert storage.records(cache, scene, final=True) != previous
            raise ValueError("Simulated failure after a formal frame was staged")
        stored.append(frame)
        return store(node, owner, frame, images, **options)

    storage.store = fail_after_first_staging
    try:
        try:
            capture.render_final(animation=True)
        except ValueError as error:
            assert "Simulated failure after a formal frame was staged" in str(error)
        else:
            raise AssertionError("An incomplete formal frame batch proceeded to native render")
    finally:
        storage.store = store
    assert len(stored) == 1 and not list(folder.glob("*.exr"))
    assert storage.records(cache, scene) == storage.records(cache, scene, final=True) == previous
    assert not storage._temporary and not animation.owns(cache) and not capture.render_paused()
    assert scene.compositing_node_group == root and not layer.use
    assert (scene.frame_current, scene.frame_subframe) == source_frame
    print("FORMAL_PREPARATION_FAILURE_CLEARS_STAGED_FRAMES_AND_RETAINS_OLD_CACHE_OK", flush=True)


if __name__ == "__main__":
    test_stage_and_atomic_publish()
    if "--storage-only" not in sys.argv:
        with TemporaryDirectory(prefix="formal-auto-fill-") as directory:
            for animated, budget_exceeded in ((False, False), (False, True), (True, False), (True, True)):
                folder = Path(directory) / f"{animated}-{budget_exceeded}"
                folder.mkdir()
                test_render_from_empty(folder, animated=animated, budget_exceeded=budget_exceeded)
            test_preparation_failure(Path(directory))
    print("FORMAL_AUTO_FILL_STORAGE_TESTS_PASSED", flush=True)

# SPDX-License-Identifier: GPL-3.0-or-later

"""Exercise shared processed frame ownership, the byte budget, and blend round trips."""

from collections import Counter
from hashlib import sha256
from pathlib import Path
import sys
from tempfile import TemporaryDirectory

import bpy
import numpy as np

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))
from verify_cache import addon, direct_source, new_tree, pixels


capture, storage, ui = addon.capture, addon.storage, addon.ui


def saved_image(cache, scene):
    image, = storage.images_at(cache, scene, scene.frame_current).values()
    assert image.packed_file and not image.use_fake_user
    return image


def render_batch(scene, caches):
    renders = Counter()

    def started(scene):
        kind = "composites" if scene.name.startswith("Cache Compositor Evaluation") else "sources"
        renders[kind] += 1

    graph = capture.Graph(scene)
    bpy.app.handlers.render_init.append(started)
    try:
        result = capture._capture_and_store(tuple(
            capture.Request(cache, graph, scene.frame_current) for cache in caches
        ))
    finally:
        bpy.app.handlers.render_init.remove(started)
    assert set(result) == set(caches)
    return renders


def make_fixture():
    scene = bpy.context.scene
    scene.render.engine = "BLENDER_EEVEE"
    scene.render.resolution_x, scene.render.resolution_y = 96, 64
    scene.render.resolution_percentage = 100
    scene.eevee.taa_render_samples = 1
    scene.frame_set(4)
    tree = scene.compositing_node_group = new_tree("Shared Processed Image Proof")
    source = direct_source(tree, scene, scene.view_layers[0].name).outputs["Image"]
    for _ in range(5):
        invert = tree.nodes.new("CompositorNodeInvert")
        tree.links.new(source, invert.inputs["Color"])
        source = invert.outputs[0]
    alternate = tree.nodes.new("CompositorNodeInvert")
    tree.links.new(source, alternate.inputs["Color"])

    caches = []
    for index in range(7):
        cache = tree.nodes.new(addon.PASS_CACHE_NODE_ID)
        cache.name = f"Parallel Cache {index + 1}"
        cache.mode = "MANUAL"
        tree.links.new(source if index < 6 else alternate.outputs[0], cache.inputs[0])
        caches.append(cache)
    tree.links.new(caches[0].outputs[0], tree.nodes["Group Output"].inputs[0])
    return scene, caches


def check_first_batch(scene, caches, *, baseline):
    sibling_caches = caches[:6]
    renders = render_batch(scene, sibling_caches)
    images = [saved_image(cache, scene) for cache in sibling_caches]
    expected_jobs = 6 if baseline else 1
    assert renders == {"sources": 1, "composites": expected_jobs}, renders
    assert len(set(images)) == expected_jobs
    expected = pixels(images[0])
    assert all(np.array_equal(expected, pixels(image)) for image in images)
    print("SHARED_PROCESSED_FRAME", expected_jobs, sha256(expected.tobytes()).hexdigest(), flush=True)
    return images[0]


def check_budget_and_reopen(scene, caches, image, folder):
    siblings = caches[:6]
    old_name = image.name
    limit = image.packed_file.size
    expected = pixels(image)

    # Refresh a single node again to prove sharing expires at batch end.
    render_batch(scene, (siblings[0],))
    assert saved_image(siblings[0], scene) != image
    assert saved_image(siblings[1], scene) == image
    storage.clear_all()
    assert bpy.data.images.get(old_name) is None

    default_limit = ui.cache_limit_bytes
    try:
        ui.cache_limit_bytes = lambda: limit
        assert render_batch(scene, siblings) == {"sources": 1, "composites": 1}
        saved = saved_image(siblings[0], scene)
        assert all(saved_image(cache, scene) == saved for cache in siblings)
        assert saved.packed_file.size == limit
        assert storage._byte_count(storage._images(storage._entries())) == limit
        data = saved.packed_file.data
        names = [cache.name for cache in caches]
        filename = folder / "shared-processed.blend"
        assert bpy.ops.wm.save_as_mainfile(filepath=str(filename)) == {"FINISHED"}
        assert bpy.ops.wm.open_mainfile(filepath=str(filename), use_scripts=False) == {"FINISHED"}
        scene = bpy.context.scene
        tree = scene.compositing_node_group
        caches = [tree.nodes[name] for name in names]
        shared = saved_image(caches[0], scene)
        assert all(saved_image(cache, scene) == shared for cache in caches[:6])
        assert np.array_equal(expected, pixels(shared))
        assert shared.packed_file.data == data
        assert storage._byte_count(storage._images(storage._entries())) == limit
        print("SHARED_IMAGE_SINGLE_BUDGET_CHARGE_AND_PACKED_REOPEN_OK", limit, flush=True)

        shared_name = shared.name
        storage.clear(caches[0])
        tree.nodes.remove(caches[1])
        storage.prune_backing_trees()
        assert all(saved_image(cache, scene) == shared for cache in caches[2:6])
        assert storage._byte_count(storage._images(storage._entries())) == limit
        assert bpy.data.images.get(shared_name) == shared
        storage.clear_all()
        assert bpy.data.images.get(shared_name) is None
        assert storage._byte_count(storage._images(storage._entries())) == 0
        print("SHARED_IMAGE_SURVIVES_CLEAR_AND_DELETE_OF_OTHER_OWNERS", flush=True)
    finally:
        ui.cache_limit_bytes = default_limit
    return scene, caches


def check_interleaved_eviction(scene, caches):
    first, last, alternate = caches[2], caches[3], caches[6]
    render_batch(scene, (first, alternate))
    image, other = saved_image(first, scene), saved_image(alternate, scene)
    assert image != other and not np.array_equal(pixels(image), pixels(other))
    bound = max(image.packed_file.size, other.packed_file.size)
    assert image.packed_file.size + other.packed_file.size > bound
    reference = pixels(image)
    storage.clear_all()

    default_limit = ui.cache_limit_bytes
    try:
        # The second publish evicts the first, but the third still reuses the
        # computed image. The shared result must survive until publication.
        ui.cache_limit_bytes = lambda: bound
        stats = render_batch(scene, (first, alternate, last))
        assert stats == {"sources": 1, "composites": 2}, stats
        assert storage.frames(first, scene) == storage.frames(alternate, scene) == ()
        survivor = saved_image(last, scene)
        assert np.array_equal(reference, pixels(survivor))
        assert storage._byte_count(storage._images(storage._entries())) == survivor.packed_file.size
    finally:
        ui.cache_limit_bytes = default_limit
    print("INTERLEAVED_SHARED_IMAGE_EVICTION_AND_REUSE_OK", flush=True)


def check_deleted_cache_releases_history(scene, cache, *, render=True):
    storage.clear_all()
    for frame in (3, 9):
        scene.frame_set(frame)
        if render:
            render_batch(scene, (cache,))
        else:
            image = bpy.data.images.new(f"Packed deletion proof {frame}", 8, 8)
            image.pixels.foreach_set([0.25, 0.5, 0.75, 1.0] * 64)
            image.pack()
            image["volume_cache_owned"] = True
            channel = cache.playback_nodes()[0]["cache_input"]
            storage.store(cache, scene, frame, {channel: image})
    history = storage.records(cache, scene)
    assert set(history) == {3, 9}
    old, current = (next(iter(history[frame].images.values())) for frame in (3, 9))
    tree = cache.id_data
    playback_name = cache.node_tree.name
    old_name = old.name
    reader = tree.nodes.new("CompositorNodeImage")
    reader.image = current
    pointer = cache.as_pointer()
    capture._failed[(pointer, 3)] = 0.0
    capture._record_error(capture.Request(cache, capture.Graph(scene), 9), RuntimeError("Deletion proof"))
    assert (pointer, 3) not in capture._failed and capture.capture_error(cache)
    tree.nodes.remove(cache)
    storage.prune_backing_trees()
    assert playback_name not in bpy.data.node_groups
    assert old_name not in bpy.data.images and reader.image == current
    assert pointer not in capture._errors and (pointer, 9) not in capture._failed
    print("DELETED_CACHE_RECLAIMS_UNREFERENCED_HISTORY_OK", flush=True)


def check_deleted_shader_snapshots():
    dependency = storage.dependency
    assets = set(dependency._asset_states)
    trees = set(dependency._shader_states)
    for index in range(20):
        material = bpy.data.materials.new(f"Temporary cache test material {index}")
        dependency._remember_shader_asset(material)
        bpy.data.materials.remove(material)
    dependency.prune_shader_tracking()
    assert set(dependency._asset_states) <= assets
    assert set(dependency._shader_states) <= trees
    print("DELETED_SHADER_SNAPSHOTS_RECLAIMED_OK", flush=True)


if __name__ == "__main__":
    scene, caches = make_fixture()
    if "--test-node-deletion" in sys.argv:
        check_deleted_cache_releases_history(scene, caches[0], render=False)
        check_deleted_shader_snapshots()
    else:
        baseline = "--shared-baseline" in sys.argv
        first_image = check_first_batch(scene, caches, baseline=baseline)
        if not baseline:
            with TemporaryDirectory(prefix="shared-processed-cache-") as folder:
                scene, caches = check_budget_and_reopen(scene, caches, first_image, Path(folder))
                check_interleaved_eviction(scene, caches)
                check_deleted_cache_releases_history(scene, caches[0])
                check_deleted_shader_snapshots()
            print("SHARED_CACHE_LIFECYCLE_TESTS_PASSED", flush=True)

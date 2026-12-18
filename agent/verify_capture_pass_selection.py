# SPDX-License-Identifier: GPL-3.0-or-later

"""Check Cycles render-pass pruning and disconnected Live channels."""

from pathlib import Path
import os
import sys
from tempfile import TemporaryDirectory
from time import monotonic
import traceback
from types import SimpleNamespace

import bpy
import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
from verify_cache import addon, direct_source, new_tree, pixels
from extension import capture, live_refresh, resident, storage
from extension.cycles_passes import narrowed_source


scene = bpy.context.scene
scene.render.engine = "CYCLES"
scene.cycles.device = "CPU"
scene.cycles.samples = 1
scene.render.resolution_x = scene.render.resolution_y = 32
layer = bpy.context.view_layer
layer.use_pass_z = layer.use_pass_normal = True
for name in ("Needed AOV", "Unused AOV"):
    layer.aovs.add().name = name
assert bpy.ops.scene.view_layer_add_lightgroup(name="Unused lights") == {"FINISHED"}
material = bpy.data.materials.new("AOV test material")
material.use_nodes = True
signal = material.node_tree.nodes.new("ShaderNodeOutputAOV")
signal.aov_name = "Needed AOV"
signal.inputs["Color"].default_value = (0.7, 0.2, 0.4, 1)
bpy.data.objects["Cube"].data.materials.clear()
bpy.data.objects["Cube"].data.materials.append(material)
tree = scene.compositing_node_group = new_tree("Live channel selection")
source = direct_source(tree, scene, layer.name)
cache = tree.nodes.new(addon.PASS_CACHE_NODE_ID)
cache.mode = "LIVE"
cache.show_output_preview = False
addon.add_cache_channel(cache)
tree.links.new(source.outputs["Needed AOV"], cache.inputs[0])
tree.links.new(source.outputs["Normal"], cache.inputs[1])
tree.links.new(cache.outputs[0], tree.nodes["Group Output"].inputs[0])
addon.sync_cache_channels(cache)

graph = capture.Graph(scene)
plan = capture.Plan(capture.Request(cache, graph, 1, automatic=True))
assert list(plan.channels) == [cache.inputs[0].identifier]
passes = [item for _, item in plan.leaves.values()]
assert [item.identifier for item in passes] == ["Needed AOV"]
with narrowed_source(scene, layer, passes) as (render_scene, isolated):
    assert render_scene == scene
    assert isolated != layer
    assert not isolated.use_pass_normal and not isolated.use_pass_z
    assert [aov.name for aov in isolated.aovs] == ["Needed AOV"]
    assert not len(isolated.lightgroups)
with TemporaryDirectory() as directory:
    path, = addon._render_passes(scene, layer, Path(directory), passes)
    packed = addon._load_packed_exr(path, 1, passes[0])
with TemporaryDirectory() as directory:
    path, = addon._render_capture_passes(scene, layer, Path(directory), passes)
    unpruned = addon._load_packed_exr(path, 1, passes[0])
assert np.max(pixels(unpruned)[:, :, :3]) > .6
assert np.allclose(pixels(unpruned), pixels(packed), rtol=0, atol=1e-6)
assert len(scene.view_layers) == 1 and layer.use_pass_z and layer.use_pass_normal
assert [aov.name for aov in layer.aovs] == ["Needed AOV", "Unused AOV"]
assert [group.name for group in layer.lightgroups] == ["Unused lights"]
assert cache.inputs[0].links[0].from_socket == source.outputs["Needed AOV"]
assert cache.inputs[1].links[0].from_socket == source.outputs["Normal"]

# The native layer-copy operator otherwise copies the default layer when
# the active window belongs to a different scene.
other = bpy.data.scenes.new("Cross-scene pass owner")
other.render.engine = "CYCLES"
other.cycles.device = "CPU"
other.cycles.samples = 1
other.render.resolution_x = other.render.resolution_y = 32
other.camera = scene.camera
for collection in scene.collection.children:
    other.collection.children.link(collection)
inactive = other.view_layers.new("Requested non-default layer")
inactive.use_pass_z = True
inactive.aovs.add().name = "Needed AOV"
inactive.aovs.add().name = "Unused AOV"
owners = tuple(bpy.data.scenes)
with TemporaryDirectory() as directory:
    path, = addon._render_passes(other, inactive, Path(directory), passes)
    cross_scene = addon._load_packed_exr(path, 1, passes[0])
assert np.allclose(pixels(unpruned), pixels(cross_scene), rtol=0, atol=1e-6)
assert tuple(bpy.data.scenes) == owners
assert bpy.context.window.scene == scene and bpy.context.window.view_layer == layer
assert [aov.name for aov in inactive.aovs] == ["Needed AOV", "Unused AOV"] and inactive.use_pass_z
print("INACTIVE_CYCLES_LAYER_AND_ORIGINAL_AOV_PIXELS_OK", flush=True)

cross_layer = direct_source(tree, other, inactive.name)
tree.links.new(cross_layer.outputs["Image"], cache.inputs[1])
cache.follow_viewport = True
graph = capture.Graph(scene)
assert not storage.viewport_eligible(cache, scene, graph=graph)
assert storage.viewport_eligible(cache, scene, graph=graph, channels={cache.inputs[0].identifier})
cache.follow_viewport = False
tree.links.new(source.outputs["Normal"], cache.inputs[1])

cache.mode = "MANUAL"
storage.store(cache, scene, 1, {cache.inputs[0].identifier: packed})
downstream = tree.nodes.new(addon.PASS_CACHE_NODE_ID)
addon.add_cache_channel(downstream)
tree.links.new(cache.outputs[0], downstream.inputs[0])
tree.links.new(source.outputs["Normal"], downstream.inputs[1])
addon.sync_cache_channels(downstream)
plan = capture.Plan(capture.Request(downstream, capture.Graph(scene), 1))
assert packed in plan.leaves.values()
assert [item.identifier for uses in capture._pass_union([plan]).values() for item in uses] == ["Normal"]


first, second = [socket.identifier for socket in downstream.inputs]
old_preview = bpy.data.images.new("Earlier incomplete result", 4, 4, float_buffer=True)
storage.store_resident(downstream, scene, 8, 0.0, {first: old_preview}, complete=False)
job = resident.Job(
    cache=downstream, owner=scene, source=scene, layer=layer, frame=8, subframe=0.0,
    full_size=(8, 8), size=(8, 8), aspect=(1.0, 1.0), channels=(
        (first, "Needed AOV", "RGBA"), (second, "Normal", "VECTOR"),
    ), engine="CYCLES", device=None, viewport=None, domain=None, generation=0,
)
worker = SimpleNamespace(job=job, partial_images=None, buffer=SimpleNamespace(buf=bytearray(8 * 8 * 4 * 4 * 2 * 2)))
resident._publish(worker, complete=False)
stage = storage.resident_record(downstream, scene, 8, complete=False)
assert stage.images.keys() == {first, second} and stage.images[first] != old_preview
resident._publish(worker, complete=True)
assert storage.resident_record(downstream, scene, 8).images == stage.images
print("RESIDENT_CHANNEL_CHANGE_REPLACES_PARTIAL_OK", flush=True)


def later(callback, interval=0.1):
    def run():
        try:
            return callback()
        except BaseException:
            traceback.print_exc()
            sys.stderr.flush()
            os._exit(1)

    bpy.app.timers.register(run, first_interval=interval)


if not bpy.app.background:
    view = next(area.spaces.active for area in bpy.context.window.screen.areas if area.type == "VIEW_3D")
    view.shading.type = "RENDERED"
    view.shading.use_compositor = "ALWAYS"
    downstream.mode = "LIVE"
    downstream.show_output_preview = False
    tree.links.new(downstream.outputs[0], tree.nodes["Group Output"].inputs[0])
    for name in ("Image", "Alpha"):
        tree.links.new(source.outputs[name], downstream.inputs[0])
        graph = capture.Graph(scene)
        assert graph.live_channels(downstream) == (set(), {downstream.inputs[0].identifier})
    mixed_views = frozenset({(layer, "RENDERED"), (layer, "MATERIAL")}), frozenset()
    assert capture.Graph(scene).live_channels(downstream, context=mixed_views) == ({first}, set())
    other.compositing_node_group = tree
    assert capture.Graph(scene).live_channels(downstream) == ({first}, set())
    other.compositing_node_group = None
    viewer = tree.nodes.new("CompositorNodeViewer")
    tree.links.new(downstream.outputs[0], viewer.inputs["Image"])
    graph = capture.Graph(scene)
    assert graph.live_channels(downstream) == ({downstream.inputs[0].identifier}, set())
    print("NATIVE_VIEWPORT_IMAGE_AND_ALPHA_PASSTHROUGH_OK", flush=True)

    deadline = monotonic() + 40

    def start_automatic():
        view.shading.type = "MATERIAL"
        downstream.mode = "BYPASS"
        tree.links.remove(viewer.inputs["Image"].links[0])
        cache.mode = "LIVE"
        cache.on_mouse_up = False
        tree.links.new(cache.outputs[0], tree.nodes["Group Output"].inputs[0])
        capture.request(scene)
        later(wait_for_first)

    def wait_for_first():
        assert monotonic() < deadline, capture.capture_error(cache)
        frame = scene.frame_current
        if not storage.has_valid_frame(cache, scene, frame):
            return 0.1
        assert set(storage.images_at(cache, scene, frame)) == {cache.inputs[0].identifier}
        later(connect_consumer, 0.45)

    def connect_consumer():
        # Change only the output consumer, leaving all upstream inputs and
        # the timeline untouched.
        assert scene not in capture._edits and scene not in capture._queues
        tree.links.new(cache.outputs[1], viewer.inputs["Image"])
        later(wait_for_second)

    def wait_for_second():
        assert monotonic() < deadline, capture.capture_error(cache)
        frame = scene.frame_current
        if not storage.has_valid_frame(cache, scene, frame, channels={socket.identifier for socket in cache.inputs}):
            return 0.1
        assert len(storage.images_at(cache, scene, frame)) == 2
        print("DOWNSTREAM_CONNECTION_RECAPTURES_WITHOUT_FRAME_CHANGE_OK", flush=True)
        scene.frame_set(frame, subframe=0.5)
        assert not storage.has_valid_frame(cache, scene, frame, subframe=0.5)
        later(wait_for_subframe)

    def wait_for_subframe():
        assert monotonic() < deadline, capture.capture_error(cache)
        if not storage.has_valid_frame(cache, scene, scene.frame_current, subframe=0.5):
            return 0.1
        print("PACKED_LIVE_RECAPTURES_AT_DIFFERENT_SUBFRAME_OK", flush=True)
        tree.links.new(cross_layer.outputs["Needed AOV"], cache.inputs[0])
        scene.frame_set(2)
        later(edit_while_rendering)

    def edit_while_rendering():
        assert monotonic() < deadline, capture.capture_error(cache)
        old_job = live_refresh._job
        if not old_job or not any(req.cache == cache and req.frame == 2 for req in old_job.requests):
            return 0.05
        assert old_job.process.pid != os.getpid()
        commit = live_refresh._commit

        def check_stale(job, valid, response):
            assert job != old_job or all(req.cache != cache for req in valid.values())
            return commit(job, valid, response)

        live_refresh._commit = check_stale
        signal.inputs["Color"].default_value = (0.08, 0.86, 0.19, 1)
        other.view_layers[0].update()
        scene.view_layers[0].update()
        later(wait_for_changed_scene)

    def wait_for_changed_scene():
        assert monotonic() < deadline, capture.capture_error(cache)
        if not storage.has_valid_frame(cache, scene, 2):
            return 0.1
        image = storage.images_at(cache, scene, 2)[cache.inputs[0].identifier]
        assert float(pixels(image)[:, :, 1].max()) > 0.7
        assert scene.view_layers[0] == layer and other.view_layers[1] == inactive
        print("BACKGROUND_CROSS_SCENE_AOV_DISCARDS_OBSOLETE_RESULT_OK", flush=True)
        begin_preview_input()

    def begin_preview_input():
        color = np.array((1.25, 0.125, 0.875, 1.0), dtype=np.float32)
        with storage.internal():
            tree.links.new(cache.outputs[0], downstream.inputs[0])
            tree.links.remove(downstream.inputs[1].links[0])
            cache.use_resident_renderer = True
            downstream.mode = "LIVE"
            preview = bpy.data.images.new("In-memory scene signal", 32, 32, alpha=True, float_buffer=True)
            preview.pixels.foreach_set(np.tile(color, 32 * 32))
            preview["cache_viewport_image"] = True
            preview.update()
            storage.store_resident(cache, scene, 2, 0.0, {cache.inputs[0].identifier: preview})
            capture._update_view_layer()
        request = capture.Request(downstream, capture.Graph(scene), 2)
        assert live_refresh.start((request,))
        later(lambda: wait_for_preview_input(color))

    def wait_for_preview_input(color):
        assert monotonic() < deadline, capture.capture_error(downstream)
        record = storage._saved_frame(downstream, scene, 2)
        if not record or not record.valid:
            return 0.1
        image, = record.images.values()
        assert not record.full_resolution and np.allclose(pixels(image)[16, 16], color, atol=1e-5)
        print("BACKGROUND_LIVE_REUSES_RESIDENT_FLOAT_PIXELS_OK", flush=True)
        bpy.ops.wm.quit_blender()

    later(start_automatic)
print("CAPTURE_PASS_SELECTION_OK", flush=True)

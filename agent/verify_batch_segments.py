# SPDX-License-Identifier: GPL-3.0-or-later
"""Compare actual multi-scene EXRs and native job counts against per-frame capture."""
from contextlib import ExitStack
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from time import perf_counter
from unittest.mock import patch

import bpy
import numpy as np

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))
from verify_cache import addon, pixels, new_tree
from extension import batch_render as batch, capture, storage, ui, i18n

scene = bpy.context.scene
scene.render.engine = "CYCLES" if "--test-cycles" in sys.argv else "BLENDER_EEVEE"
scene.cycles.samples = scene.eevee.taa_render_samples = 2
scene.cycles.device = "CPU"
scene.cycles.use_denoising = False
scene.cycles.use_adaptive_sampling = False
scene.render.resolution_x, scene.render.resolution_y = 256, 144
scene.render.resolution_percentage = 100
scene.render.compositor_device = "CPU"
scene.render.use_persistent_data = False
scene.frame_start, scene.frame_end, scene.frame_step = 3, 13, 2
cube = bpy.data.objects["Cube"]
for frame, x in ((3, -1.4), (13, 1.4)):
    cube.location.x = x
    cube.keyframe_insert("location", frame=frame)
scene.view_layers.new("Second")
other = scene.copy()
other.render.use_persistent_data = True
other.frame_start, other.frame_end, other.frame_step = 41, 49, 4
other.frame_set(46)
scene.frame_set(3)
sources = (scene, other)
rgba = addon._Pass("Image", "RGBA")
alpha = addon._Pass("Alpha", "VALUE")
plan = {}
for owner in sources:
    for index, layer in enumerate(owner.view_layers):
        layer.use_pass_normal = True
        plan[owner, layer] = {(frame, 0.0): {rgba: None} if index else {rgba: None, alpha: None}
                              for frame in range(3, 14, 2) if not (index and frame == 7)}
events = []


def observe(owner):
    events.append((owner.name, owner.render.use_persistent_data))


def state():
    return [(s.frame_current, s.frame_subframe, s.frame_start, s.frame_end, s.frame_step,
             s.render.filepath, s.render.save_output, s.render.use_persistent_data,
             s.compositing_node_group, tuple(v.name for v in s.view_layers)) for s in sources]


def reference(folder):
    results = {}
    with ExitStack() as stack:
        for owner in sources:
            stack.callback(owner.frame_set, owner.frame_current, subframe=owner.frame_subframe)
        for group, requests in plan.items():
            owner, layer = group
            for (frame, _), items in requests.items():
                scene.frame_set(frame)
                if owner != scene:
                    owner.frame_set(frame)
                path = folder / str(len(results))
                path.mkdir()
                for item, file in zip(items, addon._render_passes(owner, layer, path, tuple(items)), strict=True):
                    results[group, item, frame] = file
    return results


def read(file):
    image = bpy.data.images.load(str(file), check_existing=False)
    try:
        return pixels(image)
    finally:
        bpy.data.images.remove(image)


def verify(root):
    first = state()
    with TemporaryDirectory(dir=root) as warm:
        addon._render_passes(scene, scene.view_layers[0], Path(warm), (rgba,))
    events.clear()
    begin = perf_counter()
    expected = reference(root)
    old_time, old_calls = perf_counter() - begin, len(events)
    assert state() == first
    events.clear()
    begin = perf_counter()
    staged = batch._stage(scene, plan, 3, root)
    elapsed = perf_counter() - begin
    assert state() == first, (state(), first)
    assert old_calls == 22 and len(events) == 6, (old_calls, events)
    if scene.render.engine == "CYCLES":
        assert all(persistent for _, persistent in events)
    actual = {(group, item, frame): file for (group, item), frames in staged.items()
              for frame, file in frames.items()}
    assert actual.keys() == expected.keys()
    error = max(float(np.max(np.abs(read(file) - read(expected[key])))) for key, file in actual.items())
    assert error < 2e-5, error
    assert np.max(np.abs(read(staged[(scene, scene.view_layers[0]), rgba][3]) -
                         read(staged[(scene, scene.view_layers[0]), rgba][13]))) > .01
    print("BATCH_BENCH", scene.render.engine, old_time, elapsed, old_calls, len(events), error, flush=True)
    for owner in sources:
        for error in (RuntimeError("interrupted"), None):
            with TemporaryDirectory(dir=root) as part, patch.object(bpy.ops, "render") as renderer:
                renderer.render.return_value = {"CANCELLED"}
                renderer.render.side_effect = error
                try:
                    batch._stage(scene, {(owner, owner.view_layers[0]): plan[owner, owner.view_layers[0]]},
                                 3, Path(part))
                except RuntimeError:
                    assert renderer.render.called
                else:
                    raise AssertionError("Cancellation not propagated")
                assert state() == first


tree = scene.compositing_node_group = new_tree("Settings")
cache = tree.nodes.new(addon.PASS_CACHE_NODE_ID)
assert not cache.freeze_render_frames and cache.auto_fill_render_frames
cache.freeze_render_frames = True
assert not cache.auto_fill_render_frames
cache.auto_fill_render_frames = True
assert not cache.freeze_render_frames
assert not ui.debug_log_enabled()
for language in ("zh_HANS", "en_US", "zh_HANT"):
    bpy.context.preferences.view.language = language
    info = addon.get_cache_node_info(cache)
    assert info["usage"] == addon.get_cache_node_info() == i18n.usage_text() and len(info["usage"].splitlines()) == 21
    assert info["settings"]["freeze_render_frames"]["value"] is False
bpy.context.preferences.view.language = "en_US"
scene.compositing_node_group = None
bpy.app.handlers.render_init.append(observe)
capture._preparing = True
try:
    with TemporaryDirectory() as work, storage.internal():
        verify(Path(work))
finally:
    capture._preparing = False
    bpy.app.handlers.render_init.remove(observe)
print("BATCH_SEGMENTS_AND_RESTORATION_OK", flush=True)

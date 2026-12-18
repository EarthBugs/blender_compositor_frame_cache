# SPDX-License-Identifier: GPL-3.0-or-later

"""Exercise F12 dispatch and Manual resolution preparation in Blender 5.2."""

from pathlib import Path
from tempfile import TemporaryDirectory
import sys
import traceback

import bpy


sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))
from verify_cache import addon, direct_source, new_tree
from extension import capture, storage, ui


scene = None
cache = None
dispatches = []
samples = []
final_frames = []
layer_states = []
animation_output = TemporaryDirectory(prefix="frame-cache-f12-gui-")
bpy.context.preferences.view.show_splash = False


def stop():
    animation_output.cleanup()
    bpy.ops.wm.quit_blender()
    return None


def step(action):
    def run():
        try:
            return action()
        except Exception:
            traceback.print_exc()
            bpy.app.timers.register(stop, first_interval=0.1)
            return None
    return run


def watch_render(render_scene):
    if not capture._preparing and not capture._busy and capture.render_paused():
        frame, record = storage._chosen(cache, render_scene, render_scene.frame_current, final=True)
        final_frames.append((render_scene.frame_current, frame, next(iter(record.images.values())).size[:]))
        layer_states.append(tuple(layer.use for layer in render_scene.view_layers))


def ready(count):
    return len(final_frames) >= count and not bpy.app.is_job_running("RENDER") and not capture.render_paused()


def check_legacy():
    if not ready(1):
        return 0.25
    assert dispatches == [("F12", 5)], dispatches
    assert final_frames == [(5, 7, (48, 48))], final_frames
    assert layer_states == [(True, False)], layer_states
    assert all(layer.use for layer in scene.view_layers)
    assert sorted(samples) == [(2, 25), (2, 100), (7, 25), (7, 100)], samples
    assert storage.full_resolution_frames(cache, scene) == (2, 7), storage.full_resolution_frames(cache, scene)
    assert scene.frame_current == 5
    print("F12_GUI_PREPARED_BOTH_FRAME_SNAPSHOTS_AT_PROJECT_RESOLUTION", flush=True)
    print("F12_GUI_SKIPPED_MANUAL_REFERENCE_LAYER_AND_RESTORED", flush=True)
    cache.freeze_render_frames = False
    assert cache.auto_fill_render_frames
    bpy.app.timers.register(step(lambda: dispatch(check_auto)), first_interval=0.15)
    return None


def check_auto():
    if not ready(2):
        return 0.25
    assert dispatches[-1] == ("F12", 5) and final_frames[-1] == (5, 5, (48, 48)), (dispatches, final_frames)
    assert samples[-1] == (5, 100) and len(samples) == 5
    assert storage.full_resolution_frames(cache, scene) == (2, 5, 7)
    print("F12_GUI_AUTOFILL_CURRENT_FRAME_USES_EXACT_SNAPSHOT", flush=True)
    scene.frame_start, scene.frame_end, scene.frame_step = 2, 8, 3
    scene.render.filepath = str(Path(animation_output.name) / "render-")
    bpy.app.timers.register(step(lambda: dispatch(check_animation, animation=True)), first_interval=0.15)
    return None


def check_animation():
    if not ready(5):
        return 0.25
    assert dispatches == [("F12", 5), ("F12", 5), ("Ctrl+F12", 5)], dispatches
    assert final_frames[-3:] == [(frame, frame, (48, 48)) for frame in (2, 5, 8)], final_frames
    assert samples[-1] == (8, 100) and len(samples) == 6, samples
    assert storage.full_resolution_frames(cache, scene) == (2, 5, 7, 8)
    assert layer_states == [(True, False)] * 5, layer_states
    assert all(layer.use for layer in scene.view_layers)
    assert len(tuple(Path(animation_output.name).glob("render-*"))) == 3
    print("CTRL_F12_GUI_AUTOFILL_RESPECTS_FRAME_STEP_AND_REUSES_EXACT_FRAMES", flush=True)
    bpy.app.timers.register(stop, first_interval=0.1)
    return None


def dispatch(check, *, animation=False):
    win = bpy.context.window
    area = next(area for area in win.screen.areas if area.type == "NODE_EDITOR")
    x, y = area.x + area.width // 2, area.y + area.height // 2
    win.event_simulate(type="MOUSEMOVE", value="NOTHING", x=x, y=y)
    win.event_simulate(type="F12", value="PRESS", x=x, y=y, ctrl=animation)
    win.event_simulate(type="F12", value="RELEASE", x=x, y=y, ctrl=animation)
    bpy.app.timers.register(step(check), first_interval=0.3)


def setup():
    global scene, cache
    addon_entry = bpy.context.preferences.addons.new()
    addon_entry.module = ui.__package__
    ui.preferences().debug_log = False
    bpy.context.preferences.view.render_display_type = "NONE"
    scene = bpy.context.scene
    assert "EEVEE" in scene.render.engine
    scene.render.resolution_x = scene.render.resolution_y = 64
    scene.render.resolution_percentage = 75
    scene.eevee.taa_render_samples = 2
    scene.compositing_node_group = tree = new_tree("F12 Proof")
    layer = scene.view_layers.new("Fully cached reference")
    scene.render.use_compositing = True
    scene.render.use_sequencer = False
    source = direct_source(tree, scene, layer.name)
    tree.links.new(source.outputs[0], tree.nodes.get("Group Output").inputs[0])
    cache = addon.migrate_pass_cache(tree, (source.outputs[0],))
    addon.set_pass_cache_mode(cache, "MANUAL")
    assert cache.auto_fill_render_frames
    assert not cache.freeze_render_frames
    cache.freeze_render_frames = True
    assert not cache.auto_fill_render_frames
    capture.set_source_resolution(scene, layer, 25)
    read_passes = capture._read_passes

    def observe_sampling(render_source, passes):
        samples.append((render_source.frame, render_source.percent))
        return read_passes(render_source, passes)

    capture._read_passes = observe_sampling
    for frame in (2, 7):
        scene.frame_set(frame)
        addon.refresh_pass_cache(cache)
        stored = storage.images_at(cache, scene, frame)
        assert tuple(next(iter(stored.values())).size) == (12, 12)
    assert storage.frames(cache, scene) == (2, 7)
    assert not storage.full_resolution_frames(cache, scene)
    scene.frame_set(5)
    assert storage.status(cache, scene)[1] == {"frame": 5, "source": 7}

    original = capture.render_final

    def observed(**kwargs):
        dispatches.append(("Ctrl+F12" if kwargs.get("animation") else "F12", scene.frame_current))
        return original(**kwargs)

    capture.render_final = observed
    bpy.app.handlers.render_pre.append(watch_render)
    area = max(bpy.context.screen.areas, key=lambda area: area.width * area.height)
    area.type = "NODE_EDITOR"
    area.ui_type = "CompositorNodeTree"
    area.spaces.active.path.start(tree)
    bpy.app.timers.register(step(lambda: dispatch(check_legacy)), first_interval=0.6)


bpy.app.timers.register(step(setup), first_interval=0.5)
bpy.app.timers.register(stop, first_interval=45.0)

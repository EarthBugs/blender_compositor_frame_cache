# SPDX-License-Identifier: GPL-3.0-or-later

"""Verify the viewport text is actually drawn before blocking cache renders."""

import os
from pathlib import Path
import sys
import traceback

import blf
import bpy
import numpy as np

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))
from verify_cache import addon, direct_source, new_tree

capture = addon.capture
viewport_status = capture.viewport_status
out = Path(os.environ["CACHE_TEST_DIR"])
phase = ""
painted = set()
rendered = []
native_render = []
cleared_before_final = []

bpy.context.preferences.view.show_splash = False
bpy.context.preferences.view.language = language = os.getenv("CACHE_TEST_CLICK") or "en_US"
bpy.context.preferences.view.render_display_type = "NONE"
message = {
    "en_US": "Computing compositor cache…",
    "zh_HANS": "正在计算合成器缓存…",
    "zh_HANT": "正在計算合成器快取…",
}[language]


def quit_blender():
    bpy.ops.wm.quit_blender()


def schedule(action, delay=0.45):
    def guarded():
        try:
            action()
        except Exception:
            traceback.print_exc()
            quit_blender()
        return None
    bpy.app.timers.register(guarded, first_interval=delay)


def snapshot(name):
    path = out / (name + ".png")
    bpy.ops.screen.screenshot(filepath=str(path))
    image = bpy.data.images.load(str(path), check_existing=False)
    try:
        width, height = image.size
        data = np.empty(width * height * 4, dtype=np.float32)
        image.pixels.foreach_get(data)
        return data.reshape(height, width, 4)[crop].copy()
    finally:
        bpy.data.images.remove(image)


def setup():
    global scene, tree, cache, editor, view
    scene = bpy.context.scene
    scene.render.resolution_x = scene.render.resolution_y = 64
    scene.eevee.taa_render_samples = 1
    scene.compositing_node_group = tree = new_tree("Viewport Cache Status")
    source = direct_source(tree, scene, scene.view_layers[0].name)
    output = next(node for node in tree.nodes if node.bl_idname == "NodeGroupOutput").inputs[0]
    tree.links.new(source.outputs[0], output)
    cache = addon.insert_pass_cache(tree, ((source.outputs[0], output),))
    cache.mode = "MANUAL"
    capture.set_source_resolution(scene, scene.view_layers[0], 50)

    screen = bpy.context.screen
    view = next(area for area in screen.areas if area.type == "VIEW_3D")
    view.spaces.active.shading.type = "SOLID"
    editor = next(area for area in screen.areas if area.type == "PROPERTIES")
    editor.type = "NODE_EDITOR"
    editor.ui_type = "CompositorNodeTree"
    editor.spaces.active.path.start(tree)
    original_draw = blf.draw
    original_paint = viewport_status._paint_viewports
    original_read = capture._read_passes

    def watch_draw(font, text):
        if viewport_status._computing and text == message:
            painted.add(phase)
        return original_draw(font, text)

    def watch_read(source, passes):
        assert viewport_status._computing
        assert phase in painted, "The render started before Blender drew the viewport message"
        during = snapshot("computing-" + phase + "-" + str(source.frame))
        delta = np.abs(during[..., :3] - baseline[..., :3]).max(axis=2)
        assert np.count_nonzero(delta > 0.35) > 25, "The viewport text was absent from the screenshot"
        rendered.append((phase, source.frame, source.percent))
        if phase == "failure":
            raise ValueError("simulated source capture error")
        return original_read(source, passes)

    def watch_native_render(_scene):
        if capture._busy or capture._preparing:
            return
        assert not viewport_status._computing
        native_render.append(True)

    def watch_paint():
        original_paint()
        if phase == "final-preparation" and not viewport_status._computing:
            assert np.max(np.abs(snapshot("idle-before-final-render") - baseline)) < 0.05
            cleared_before_final.append(True)

    blf.draw = watch_draw
    viewport_status._paint_viewports = watch_paint
    capture._read_passes = watch_read
    bpy.app.handlers.render_init.append(watch_native_render)
    schedule(manual)


def manual():
    global crop, baseline, phase
    region = next(region for region in view.regions if region.type == "WINDOW")
    toolbar = next(region for region in view.regions if region.type == "TOOLS")
    scale = bpy.context.preferences.system.ui_scale
    x = max(region.x, toolbar.x + toolbar.width) + int(12 * scale)
    y = region.y + region.height - int(57 * scale)
    crop = (slice(y - 4, y + int(14 * scale)), slice(x, x + int(230 * scale)))
    baseline = snapshot("idle-before")
    phase = "manual"
    with bpy.context.temp_override(area=editor):
        assert bpy.ops.node.refresh_volume_cache(node_name=cache.name) == {"FINISHED"}
    assert not viewport_status._computing
    assert rendered == [("manual", 1, 50)], rendered
    schedule(live)


def live():
    global phase
    unchanged = snapshot("idle-after-manual")
    assert np.max(np.abs(unchanged - baseline)) < 0.05, "Manual HUD did not clear"
    phase = "live"
    # Keep the main viewport in Solid for stable pixel comparisons, while
    # permitting Live work through a second viewport of the same scene.
    extra_view = next(area for area in bpy.context.screen.areas if area.type == "OUTLINER")
    extra_view.type = "VIEW_3D"
    extra_view.spaces.active.shading.type = "MATERIAL"
    cache.mode = "LIVE"
    scene.frame_set(2)
    schedule(final, 0.85)


def final():
    global phase
    assert not viewport_status._computing
    assert ("live", 2, 50) in rendered
    assert np.max(np.abs(snapshot("idle-after-live") - baseline)) < 0.05, "Live HUD did not clear"
    phase = "final-preparation"
    cache.mode = "MANUAL"
    cache.auto_fill_render_frames = False
    if language == "en_US":
        x, y = editor.x + editor.width // 2, editor.y + editor.height // 2
        window = bpy.context.window
        window.event_simulate(type="MOUSEMOVE", value="NOTHING", x=x, y=y)
        window.event_simulate(type="F12", value="PRESS", x=x, y=y)
        window.event_simulate(type="F12", value="RELEASE", x=x, y=y)
        schedule(after_final, 0.85)
    else:
        capture.render_final()
        after_final()


def after_final():
    if bpy.app.is_job_running("RENDER") or capture.render_paused():
        schedule(after_final, 0.25)
        return
    assert not viewport_status._computing
    assert {item[1:] for item in rendered if item[0] == phase} == {(1, 100), (2, 100)}, rendered
    assert cleared_before_final == [True], cleared_before_final
    assert native_render == [True], native_render
    schedule(failure)


def failure():
    global phase
    assert np.max(np.abs(snapshot("idle-after-final") - baseline)) < 0.05, "Final preparation HUD did not clear"
    phase = "failure"
    try:
        addon.refresh_pass_cache(cache)
    except ValueError as error:
        assert str(error) == "simulated source capture error"
    else:
        raise AssertionError("The simulated failure did not reach the caller")
    assert not viewport_status._computing
    schedule(check)


def check():
    assert np.max(np.abs(snapshot("idle-after-failure") - baseline)) < 0.05, "Failure left the HUD on screen"
    print("VIEWPORT_STATUS_DRAWN_BEFORE_MANUAL_LIVE_AND_FINAL_PREPARATION", language, rendered, flush=True)
    quit_blender()


schedule(setup, 0.8)
bpy.app.timers.register(quit_blender, first_interval=33)

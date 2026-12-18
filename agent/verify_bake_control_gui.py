# SPDX-License-Identifier: GPL-3.0-or-later

"""Drive the grouped cache controls, incremental baking and window cleanup."""

import os
from importlib import import_module
from pathlib import Path
import sys
import traceback

import bpy

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))
from verify_cache import addon, direct_source, new_tree

capture, storage = addon.capture, addon.storage
bake = capture.bake
bake_ui = import_module(addon.__name__ + ".bake_ui")
out = Path(os.environ["CACHE_TEST_DIR"])
bpy.context.preferences.view.show_splash = False
phase = "escape"
renders = []
jobs = []


def stop():
    bpy.ops.wm.quit_blender()


def schedule(action, delay=.35):
    def run():
        try:
            action()
        except Exception:
            traceback.print_exc()
            stop()
        return None
    bpy.app.timers.register(run, first_interval=delay)


def setup():
    global scene, primary, area, tree, cache, sibling, original_frame
    scene, primary = bpy.context.scene, bpy.context.window
    scene.render.resolution_x = scene.render.resolution_y = 48
    scene.eevee.taa_render_samples = 1
    scene.frame_start, scene.frame_end, scene.frame_step = 2, 8, 2
    scene.use_preview_range = True
    scene.frame_preview_start, scene.frame_preview_end = 10, 11
    scene.frame_set(17, subframe=.375)
    original_frame = scene.frame_current, scene.frame_subframe
    tree = new_tree("Bake from node")
    scene.compositing_node_group = tree
    source = direct_source(tree, scene, scene.view_layers[0].name)
    source.location = (-340, 120)
    cache, sibling = (tree.nodes.new(addon.PASS_CACHE_NODE_ID) for _ in range(2))
    cache.name, sibling.name = "Bake target", "Sibling"
    cache.location, sibling.location = (0, 120), (350, 120)
    cache.width = sibling.width = 200
    for node in (cache, sibling):
        tree.links.new(source.outputs["Image"], node.inputs[0])
        assert node.mode == "BYPASS"
    cache.mode = "MANUAL"
    area = next(item for item in primary.screen.areas if item.type == "VIEW_3D")
    area.ui_type = "CompositorNodeTree"
    area.spaces.active.show_region_ui = False
    reader, step = capture._read_passes, bake.BakeJob.step

    def read(source, passes):
        assert not bake.active_bake(), "Editor attempted to render a range frame"
        return reader(source, passes)

    def witnessed_step(job):
        if not jobs or jobs[-1] is not job:
            jobs.append(job)
        before = len(job.completed)
        more = step(job)
        if before == len(job.completed):
            return more
        assert job._process.pid != os.getpid()
        renders.append(job.completed[-1])
        if more and len(job.completed) == 1:
            if phase == "escape":
                schedule(escape_after_first_frame, .025)
            elif phase == "close-window":
                schedule(close_origin, .025)
        return more

    capture._read_passes = read
    bake.BakeJob.step = witnessed_step
    schedule(initial_view)


def zoom(window, editor):
    region = next(item for item in editor.regions if item.type == "WINDOW")
    with bpy.context.temp_override(window=window, area=editor, region=region):
        bpy.ops.node.view_all()


def initial_view():
    zoom(primary, area)
    schedule(launch)


def cache_point(editor, *, from_top=None, from_bottom=None):
    region = next(item for item in editor.regions if item.type == "WINDOW")
    scale = bpy.context.preferences.system.ui_scale or bpy.context.preferences.view.ui_scale
    left, top = cache.location_absolute
    height = top * scale - cache.dimensions.y
    y = (top - from_top) * scale if from_top is not None else height + from_bottom * scale
    x, y = region.view2d.view_to_region((left + cache.width / 2) * scale, y)
    return region.x + x, region.y + y


def click_control(window, editor, *, from_top=None, from_bottom=None):
    x, y = cache_point(editor, from_top=from_top, from_bottom=from_bottom)
    print("BAKE_CLICK_TARGET", x, y, flush=True)
    window.event_simulate(type="MOUSEMOVE", value="NOTHING", x=x, y=y)

    def click():
        window.event_simulate(type="LEFTMOUSE", value="PRESS", x=x, y=y)
        window.event_simulate(type="LEFTMOUSE", value="RELEASE", x=x, y=y)

    schedule(click, .15)


def click_node(window, editor):
    click_control(window, editor, from_bottom=95)


def launch():
    bpy.ops.screen.screenshot(filepath=str(out / "bake-button.png"))
    click_node(primary, area)
    schedule(assert_escaped, 6.0)


def escape_after_first_frame():
    job = bake.active_bake()
    assert job is not None and job.cache == cache and job.completed == (2,)
    assert tuple(job.frames) == (2, 4, 6, 8) and job.next_frame == 4
    assert capture.render_paused() and scene.frame_current == original_frame[0]
    assert not bpy.ops.node.clear_all_compositor_caches.poll()
    for blocked in (capture.prepare_final, lambda _scene: addon.refresh_pass_cache(sibling)):
        try:
            blocked(scene)
        except RuntimeError as error:
            assert "current caching job" in str(error), str(error)
        else:
            raise AssertionError("A concurrent cache capture or final render was accepted")
    with bpy.context.temp_override(window=primary, area=area):
        bpy.ops.wm.redraw_timer(type="DRAW_WIN_SWAP", iterations=1)
        bpy.ops.screen.screenshot(filepath=str(out / "bake-progress.png"))
    primary.event_simulate(type="ESC", value="PRESS", x=region_center(area)[0], y=region_center(area)[1])


def region_center(editor):
    return editor.x + editor.width // 2, editor.y + editor.height // 2


def assert_escaped():
    global phase
    assert bake.active_bake() is None and bake_ui._modal is None and not capture.render_paused()
    assert storage.frames(cache, scene) == (2,) and not storage.frames(sibling, scene)
    assert cache.mode == "MANUAL" and (scene.frame_current, scene.frame_subframe) == original_frame
    assert renders == [2], renders
    phase = "complete"
    click_node(primary, area)
    schedule(assert_completed, 6.0)


def assert_completed():
    assert bake.active_bake() is None and bake_ui._modal is None
    assert storage.frames(cache, scene) == (2, 4, 6, 8)
    assert (scene.frame_current, scene.frame_subframe) == original_frame
    assert jobs[-1].skipped == (2,) and jobs[-1].completed == (4, 6, 8)
    assert renders == [2, 4, 6, 8], renders
    click_node(primary, area)
    schedule(assert_already_cached, .9)


def assert_already_cached():
    global phase, secondary, other_area
    assert bake.active_bake() is None and bake_ui._modal is None
    assert storage.frames(cache, scene) == (2, 4, 6, 8)
    assert jobs[-1].skipped == (2, 4, 6, 8) and jobs[-1].completed == ()
    assert renders == [2, 4, 6, 8], renders
    scene.frame_start, scene.frame_end = 20, 24
    phase = "close-window"
    before = set(bpy.context.window_manager.windows)
    with bpy.context.temp_override(window=primary):
        assert bpy.ops.wm.window_new_main("EXEC_DEFAULT") == {"FINISHED"}
    secondary, = set(bpy.context.window_manager.windows) - before
    other_area = next(item for item in secondary.screen.areas if item.ui_type == "CompositorNodeTree")
    zoom(secondary, other_area)
    schedule(launch_second_window)


def launch_second_window():
    click_node(secondary, other_area)
    schedule(assert_window_closed, 6.0)


def close_origin():
    job = bake.active_bake()
    assert job is not None and job.completed == (20,)
    with bpy.context.temp_override(window=secondary):
        assert bpy.ops.wm.window_close() == {"FINISHED"}


def assert_window_closed():
    assert len(bpy.context.window_manager.windows) == 1
    assert bake.active_bake() is None and bake_ui._modal is None and not capture.render_paused()
    assert not bpy.app.timers.is_registered(bake_ui._watch_window)
    assert storage.frames(cache, scene) == (2, 4, 6, 8, 20) and not storage.frames(sibling, scene)
    assert cache.mode == "MANUAL" and (scene.frame_current, scene.frame_subframe) == original_frame
    assert renders == [2, 4, 6, 8, 20], renders
    print("BAKE_NATIVE_BUTTON_PROGRESS_ESC_COMPLETE_AND_WINDOW_CLOSE_OK", renders, flush=True)
    addon.refresh_pass_cache(sibling, scene=scene)
    assert storage.frames(sibling, scene) == (17,)
    schedule(lambda: screenshot_language(0))


def screenshot_language(index):
    view = bpy.context.preferences.view
    view.use_translate_interface = True
    view.use_translate_tooltips = True
    states = (("zh_HANS", "zh-narrow"), ("zh_HANT", "zh-hant-narrow"))
    view.language, filename = states[index]
    area.tag_redraw()

    def take():
        with bpy.context.temp_override(window=primary, area=area):
            assert bpy.ops.screen.screenshot(filepath=str(out / (filename + ".png"))) == {"FINISHED"}
        if index + 1 < len(states):
            screenshot_language(index + 1)
        else:
            view.language = "en_US"
            schedule(show_frames)

    schedule(take)


def show_frames():
    tree.nodes.active = sibling
    sibling.select = True
    cache.select = False
    click_control(primary, area, from_bottom=35)
    schedule(assert_show_frames, .55)


def assert_show_frames():
    assert tree.nodes.active == cache and cache.select
    assert len(bpy.context.window_manager.windows) == 1
    click_control(primary, area, from_bottom=75)
    schedule(assert_clear_this, .55)


def assert_clear_this():
    assert storage.frames(cache, scene) == ()
    assert storage.frames(sibling, scene) == (17,)
    click_control(primary, area, from_bottom=55)
    schedule(confirm_clear_all, .55)


def confirm_clear_all():
    assert storage.frames(sibling, scene) == (17,)
    x, y = cache_point(area, from_bottom=55)
    for value in ("PRESS", "RELEASE"):
        primary.event_simulate(type="RET", value=value, x=x, y=y)
    schedule(assert_clear_all)


def assert_clear_all():
    assert storage.frames(cache, scene) == () and storage.frames(sibling, scene) == ()
    cache.width = 620
    sibling.location.x = 700
    zoom(primary, area)
    schedule(screenshot_wide)


def screenshot_wide():
    with bpy.context.temp_override(window=primary, area=area):
        assert bpy.ops.screen.screenshot(filepath=str(out / "en-wide.png")) == {"FINISHED"}
    print("BAKE_NATIVE_GROUPED_CONTROLS_AND_INCREMENTAL_REUSE_OK", flush=True)
    stop()


schedule(setup, .7)
bpy.app.timers.register(stop, first_interval=45)

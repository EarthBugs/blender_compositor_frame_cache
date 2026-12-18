# SPDX-License-Identifier: GPL-3.0-or-later

"""Exercise the Timeline command in a disposable Blender GUI process."""

import importlib
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import traceback

import addon_utils
import bpy
import numpy as np


sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
session_temp = TemporaryDirectory(prefix="cache-timeline-test-")


def guarded(fn):
    def check():
        try:
            return fn()
        except Exception:
            traceback.print_exc()
            sys.stderr.flush()
            os._exit(1)
    return check


def run():
    installed_module = os.getenv("COMPOSITOR_FRAME_CACHE_TEST_MODULE") or os.getenv("VOLUME_CACHE_TEST_MODULE")
    if installed_module:
        assert addon_utils.check(installed_module) == (True, True)
        addon = importlib.import_module(installed_module)
    else:
        addon = addon_utils.enable("extension", default_set=True)
    assert addon is not None
    timeline, ui, window_focus = addon.timeline, addon.ui, addon.window_focus

    prefs = ui.preferences()
    assert prefs is not None
    scene = bpy.context.scene
    scene.render.resolution_x, scene.render.resolution_y = 32, 32
    scene.eevee.taa_render_samples = 1
    parent = bpy.data.node_groups.new("Compositor root", "CompositorNodeTree")
    child = bpy.data.node_groups.new("Nested cache setup", "CompositorNodeTree")
    for tree in (parent, child):
        tree.interface.new_socket(name="Image", in_out="OUTPUT", socket_type="NodeSocketColor")
        tree.nodes.new("NodeGroupOutput")
    parent_node = parent.nodes.new("CompositorNodeGroup")
    parent_node.node_tree = child
    parent.links.new(parent_node.outputs[0], parent.nodes.get("Group Output").inputs[0])
    scene.compositing_node_group = parent

    # A packed frame on the second node exercises its standalone overlay.
    first = child.nodes.new(addon.PASS_CACHE_NODE_ID)
    second = child.nodes.new(addon.PASS_CACHE_NODE_ID)
    second.mode = "MANUAL"
    child.links.new(second.outputs[0], child.nodes.get("Group Output").inputs[0])
    scene.frame_set(10)
    # Keep the marker away from the playhead when reading rendered pixels.
    image = bpy.data.images.new("Cached frame", 3, 2, alpha=True)
    image.pixels.foreach_set(np.ones(3 * 2 * 4, dtype=np.float32))
    image.pack()
    addon.storage.store(second, scene, 24, {second.inputs[0].identifier: image})

    wm = bpy.context.window_manager
    source = bpy.context.window
    source_area = next(area for area in source.screen.areas if area.type == "VIEW_3D")
    existing = next(area for area in source.screen.areas if area.ui_type == "TIMELINE")
    source_area.ui_type = "CompositorNodeTree"
    space = source_area.spaces.active
    space.pin = True
    space.path.start(parent)
    space.path.append(child, node=parent_node)
    assert space.edit_tree == child
    original_areas = {area.as_pointer() for area in source.screen.areas}

    def show(cache, window=source, area=source_area):
        region = next(item for item in area.regions if item.type == "WINDOW")
        with bpy.context.temp_override(window=window, area=area, region=region):
            return bpy.ops.node.show_compositor_cache_frames(node_name=cache.name)

    prefs.show_cache_overlay = False
    windows = {window.as_pointer() for window in wm.windows}
    assert show(first) == {"FINISHED"}
    assert {window.as_pointer() for window in wm.windows} == windows
    assert prefs.show_cache_overlay and child.nodes.active == first and first.select
    assert timeline.selected_cache(source) == first
    assert {area.as_pointer() for area in source.screen.areas} == original_areas
    print("EXISTING_TIMELINE_SELECTED_NESTED_CACHE_OK", flush=True)

    existing.ui_type = "TEXT_EDITOR"
    prefs.show_cache_overlay = False
    assert show(second) == {"FINISHED"}
    new_window, = (window for window in wm.windows if window.as_pointer() not in windows)
    detached, = new_window.screen.areas
    assert detached.ui_type == "TIMELINE"
    assert new_window.scene == source.scene
    assert child.nodes.active == second and second.select and prefs.show_cache_overlay
    assert timeline.selected_cache(new_window) == second
    assert ui._window_cache(new_window) == second
    assert source_area.ui_type == "CompositorNodeTree" and source_area.spaces.active.edit_tree == child
    assert {area.as_pointer() for area in source.screen.areas} == original_areas
    assert show(second) == {"FINISHED"} and show(first) == {"FINISHED"}
    assert len(wm.windows) == len(windows) + 1
    assert ui._window_cache(new_window) == first
    assert show(second) == {"FINISHED"}
    assert len(wm.windows) == len(windows) + 1
    print("DETACHED_TIMELINE_REUSED_AND_TRACKS_SELECTION_OK", flush=True)

    def check_overlay():
        region = next(item for item in detached.regions if item.type == "WINDOW")
        path = Path(session_temp.name) / "timeline.png"
        with bpy.context.temp_override(window=new_window, area=detached, region=region):
            assert bpy.ops.screen.screenshot_area(filepath=str(path)) == {"FINISHED"}
        screenshot = bpy.data.images.load(str(path), check_existing=False)
        data = np.empty(np.prod(screenshot.size) * 4, dtype=np.float32)
        screenshot.pixels.foreach_get(data)
        pixels = data.reshape(-1, 4)
        teal = (pixels[:, 1] > 0.65) & (pixels[:, 0] < 0.45) & (pixels[:, 2] > 0.48)
        assert np.count_nonzero(teal) > 0
        print("DETACHED_TIMELINE_CACHE_MARKER_VISIBLE_OK", flush=True)

        native = window_focus._windows
        if native is not None:
            source_handle = native.find(source)
            timeline_handle = native.find(new_window)
            assert native.is_blender_window(source_handle) and native.is_blender_window(timeline_handle)
            assert source_handle != timeline_handle
            assert native.drawn_handles[new_window.as_pointer()] == timeline_handle
            assert native.raise_window(source)
            assert native.user.GetActiveWindow() == source_handle

            def click_after_activation():
                state = show(second)
                assert state == {"FINISHED"}, (
                    state, source_area.ui_type, source_area.spaces.active.edit_tree.name,
                    child.name, second.name, tuple(node.name for node in source_area.spaces.active.edit_tree.nodes),
                )

                def confirm_activation():
                    assert native.user.GetActiveWindow() == timeline_handle
                    foreground = native.user.GetForegroundWindow()
                    if native.is_blender_window(foreground):
                        assert foreground == timeline_handle
                    assert len(wm.windows) == len(windows) + 1
                    print("WINDOWS_TIMELINE_ACTIVATED_FROM_BEHIND_OK", flush=True)
                    return check_other_scene()

                bpy.app.timers.register(guarded(confirm_activation), first_interval=0.2)
                return None

            bpy.app.timers.register(guarded(click_after_activation), first_interval=0.2)
            return None
        return check_other_scene()

    def check_other_scene():
        # A node editor in another window must not bind its cache to a Timeline
        # whose frame ruler belongs to the first scene.
        primary_windows = {item.as_pointer() for item in wm.windows}
        with bpy.context.temp_override(window=source):
            assert bpy.ops.wm.window_new_main("EXEC_DEFAULT") == {"FINISHED"}
        secondary, = (item for item in wm.windows if item.as_pointer() not in primary_windows)
        secondary_area = max(secondary.screen.areas, key=lambda item: item.width * item.height)
        for item in secondary.screen.areas:
            if item.ui_type == "TIMELINE":
                item.ui_type = "TEXT_EDITOR"
        secondary_area.ui_type = "CompositorNodeTree"
        other_scene = bpy.data.scenes.new("Other scene")
        other_tree = bpy.data.node_groups.new("Other compositor", "CompositorNodeTree")
        other_scene.compositing_node_group = other_tree
        other_node = other_tree.nodes.new(addon.PASS_CACHE_NODE_ID)
        secondary.scene = other_scene
        secondary_area.spaces.active.path.start(other_tree)
        assert source.scene == new_window.scene == scene
        assert show(other_node, secondary, secondary_area) == {"FINISHED"}
        other_timeline, = (item for item in wm.windows
                           if item.as_pointer() not in primary_windows and item != secondary)
        assert other_timeline.scene == other_scene
        assert timeline.selected_cache(other_timeline) == other_node
        assert timeline.selected_cache(new_window) == second
        assert secondary_area.ui_type == "CompositorNodeTree"
        print("TIMELINE_WINDOWS_TRACK_THEIR_OWN_SCENES_OK", flush=True)

        native = window_focus._windows
        if native is not None:
            count = len(wm.windows)

            def start_multiple_timeline_check():
                assert native.raise_window(source)

                def show_requested_scene():
                    assert show(second) == {"FINISHED"}

                    def verify_exact_window():
                        assert len(wm.windows) == count
                        primary_handle = native.find(new_window)
                        secondary_handle = native.find(other_timeline)
                        assert primary_handle and secondary_handle and primary_handle != secondary_handle
                        assert native.user.GetActiveWindow() == primary_handle
                        print("WINDOWS_FOCUS_SELECTS_CORRECT_TIMELINE_AMONG_MULTIPLE_WINDOWS_OK", flush=True)
                        bpy.ops.wm.quit_blender()
                        return None

                    bpy.app.timers.register(guarded(verify_exact_window), first_interval=0.25)
                    return None

                bpy.app.timers.register(guarded(show_requested_scene), first_interval=0.25)
                return None

            bpy.app.timers.register(guarded(start_multiple_timeline_check), first_interval=0.25)
            return None

        bpy.ops.wm.quit_blender()
        return None

    bpy.app.timers.register(guarded(check_overlay), first_interval=0.5)


bpy.context.preferences.use_preferences_save = False
bpy.context.preferences.view.show_splash = False
bpy.context.preferences.filepaths.use_auto_save_temporary_files = False
bpy.context.preferences.filepaths.temporary_directory = session_temp.name
bpy.app.timers.register(guarded(run), first_interval=0.15)

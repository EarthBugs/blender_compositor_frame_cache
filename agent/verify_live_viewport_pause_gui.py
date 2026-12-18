# SPDX-License-Identifier: GPL-3.0-or-later

"""Verify real viewport modes, edits and cross-window Live capture in Blender."""

from pathlib import Path
import sys
import traceback

import bpy

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))
from verify_cache import addon, direct_source, new_tree

capture, preview, storage = addon.capture, addon.preview, addon.storage
renders = []
bpy.context.preferences.view.show_splash = False


def stop():
    bpy.ops.wm.quit_blender()


def schedule(action, delay=0.7):
    def run():
        try:
            action()
        except Exception:
            traceback.print_exc()
            stop()
        return None
    bpy.app.timers.register(run, first_interval=delay)


def assert_frozen(source_frame, expected):
    assert capture.live_viewports_paused(scene)
    assert renders == expected, renders
    assert preview.displayed_frame(cache, scene) == source_frame
    assert not capture._queues.get(scene) and scene not in capture._edits


def setup():
    global primary, view, scene, cache, color, original_image
    primary = bpy.context.window
    scene = primary.scene
    view = next(area for area in primary.screen.areas if area.type == "VIEW_3D")
    view.spaces.active.shading.type = "SOLID"
    scene.render.resolution_x = scene.render.resolution_y = 48
    scene.eevee.taa_render_samples = 1
    scene.compositing_node_group = tree = new_tree("Live viewport scheduling")
    source = direct_source(tree, scene, scene.view_layers[0].name)
    cache = tree.nodes.new(addon.PASS_CACHE_NODE_ID)
    tree.links.new(source.outputs["Image"], cache.inputs[0])
    tree.links.new(cache.outputs[0], tree.nodes.get("Group Output").inputs[0])
    cache.on_mouse_up = False
    cache.mode = "LIVE"
    color = scene.world.node_tree.nodes.get("Background").inputs["Color"]
    old_read = capture._read_passes

    def read(source, passes):
        renders.append(source.frame)
        return old_read(source, passes)

    capture._read_passes = read
    assert capture.live_viewports_paused(scene)
    original_image = addon.refresh_pass_cache(cache)["Image"]
    assert preview.displayed_frame(cache, scene) == 1
    scene.frame_set(2)
    scene.frame_set(3)
    color.default_value = (0.13, 0.21, 0.44, 1)
    bpy.context.view_layer.update()
    schedule(after_solid)


def after_solid():
    global extra, extra_view
    assert_frozen(1, [1])
    assert cache.playback_nodes()[0].image == original_image
    assert not storage.has_valid_frame(cache, scene, 1)
    assert storage.status(cache, scene)[1] == {"frame": 3, "source": 1}
    view.spaces.active.shading.type = "WIREFRAME"
    manager = bpy.context.window_manager
    existing = {window.as_pointer() for window in manager.windows}
    with bpy.context.temp_override(window=primary):
        assert bpy.ops.wm.window_new_main("EXEC_DEFAULT") == {"FINISHED"}
    extra, = (window for window in manager.windows if window.as_pointer() not in existing)
    extra_view = next(area for area in extra.screen.areas if area.type == "VIEW_3D")
    extra.scene = bpy.data.scenes.new("Unrelated viewport")
    extra_view.spaces.active.shading.type = "MATERIAL"
    assert primary.scene == scene and extra.scene != scene
    schedule(other_scene)


def other_scene():
    assert_frozen(1, [1])
    extra.scene = scene
    assert not capture.live_viewports_paused(scene)
    schedule(resumed_material, 1.2)


def resumed_material():
    assert renders == [1, 3], renders
    assert storage.has_valid_frame(cache, scene, 3)
    assert preview.displayed_frame(cache, scene) == 3
    assert not storage.has_valid_frame(cache, scene, 2)
    extra_view.spaces.active.shading.type = "WIREFRAME"
    scene.frame_set(4)
    scene.frame_set(5)
    schedule(before_rendered)


def before_rendered():
    assert_frozen(3, [1, 3])
    extra_view.spaces.active.shading.use_compositor = "DISABLED"
    extra_view.spaces.active.shading.type = "RENDERED"
    schedule(resumed_rendered, 1.2)


def resumed_rendered():
    assert renders == [1, 3, 5], renders
    assert preview.displayed_frame(cache, scene) == 5
    assert not storage.has_valid_frame(cache, scene, 4)
    extra_view.spaces.active.shading.type = "WIREFRAME"
    scene.frame_set(3)
    schedule(return_to_cached)


def return_to_cached():
    assert_frozen(5, [1, 3, 5])
    assert storage.has_valid_frame(cache, scene, 3)
    for area in (view, extra_view):
        area.type = "NODE_EDITOR"
        area.ui_type = "CompositorNodeTree"
    assert not capture.live_viewports_paused(scene)
    schedule(resumed_cached)


def resumed_cached():
    assert renders == [1, 3, 5], renders
    assert preview.displayed_frame(cache, scene) == 3
    scene.frame_set(6)
    schedule(no_viewport, 1.2)


def no_viewport():
    assert renders == [1, 3, 5, 6], renders
    assert storage.has_valid_frame(cache, scene, 6)
    assert preview.displayed_frame(cache, scene) == 6
    assert scene not in capture._viewport_deferred
    print("LIVE_VIEWPORT_PAUSE_EDIT_FRAME_AND_CROSS_WINDOW_RESUME_OK", flush=True)
    stop()


schedule(setup)
bpy.app.timers.register(stop, first_interval=30)

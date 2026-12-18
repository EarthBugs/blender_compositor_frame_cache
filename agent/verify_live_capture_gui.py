# SPDX-License-Identifier: GPL-3.0-or-later

"""Dispatch a real Timeline drag to test both Live scheduling settings."""

from pathlib import Path
import sys
import traceback

import bpy

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))
from verify_cache import addon, direct_source, new_tree

capture = addon.capture
storage = addon.storage
scene = None
on_release = None
every_frame = None
bpy.context.preferences.view.show_splash = False


def stop():
    bpy.ops.wm.quit_blender()
    return None


def schedule(action, delay=0.35):
    def run():
        try:
            action()
        except Exception:
            traceback.print_exc()
            bpy.app.timers.register(stop, first_interval=0.1)
        return None
    bpy.app.timers.register(run, first_interval=delay)


def timeline_event(frame, event_type, value):
    window = bpy.context.window
    area = next(area for area in window.screen.areas
                if area.type == "DOPESHEET_EDITOR" and area.spaces.active.mode == "TIMELINE")
    window_region = next(region for region in area.regions if region.type == "WINDOW")
    x, _ = window_region.view2d.view_to_region(frame, 0, clip=False)
    y = window_region.y + window_region.height - 5
    window.event_simulate(type=event_type, value=value, x=window_region.x + x, y=y)


def setup():
    global scene, on_release, every_frame
    scene = bpy.context.scene
    view = next(area for area in bpy.context.screen.areas if area.type == "VIEW_3D")
    view.spaces.active.shading.type = "MATERIAL"
    scene.render.resolution_x = scene.render.resolution_y = 48
    scene.eevee.taa_render_samples = 1
    scene.compositing_node_group = tree = new_tree("Live scheduling")
    source = direct_source(tree, scene, scene.view_layers[0].name)
    on_release = tree.nodes.new(addon.PASS_CACHE_NODE_ID)
    every_frame = tree.nodes.new(addon.PASS_CACHE_NODE_ID)
    for cache in (on_release, every_frame):
        tree.links.new(source.outputs[0], cache.inputs[0])
        cache.mode = "LIVE"
    every_frame.on_mouse_up = False
    capture.request(scene)
    schedule(mouse_down, 3.0)


def mouse_down():
    assert storage.frames(on_release, scene) == (1,)
    assert storage.frames(every_frame, scene) == (1,)
    timeline_event(16, "MOUSEMOVE", "NOTHING")
    timeline_event(16, "LEFTMOUSE", "PRESS")
    schedule(drag)


def drag():
    assert bpy.context.screen.is_scrubbing, "Timeline did not start scrubbing"
    assert scene.frame_current == 16, scene.frame_current
    assert storage.frames(on_release, scene) == (1,)
    assert storage.has_valid_frame(every_frame, scene, 16)
    timeline_event(24, "MOUSEMOVE", "NOTHING")
    schedule(release)


def release():
    assert bpy.context.screen.is_scrubbing
    assert scene.frame_current == 24, scene.frame_current
    assert storage.frames(on_release, scene) == (1,)
    assert storage.has_valid_frame(every_frame, scene, 24)
    timeline_event(24, "LEFTMOUSE", "RELEASE")
    schedule(landing)


def landing():
    assert not bpy.context.screen.is_scrubbing
    assert storage.frames(on_release, scene) == (1, 24)
    assert storage.frames(every_frame, scene) == (1, 16, 24)
    scene.frame_set(28)
    schedule(jump)


def jump():
    assert storage.has_valid_frame(on_release, scene, 28)
    assert storage.has_valid_frame(every_frame, scene, 28)
    assert not capture._queues and not capture._scrub, "An idle scene kept requesting frames"
    print("LIVE_REAL_DRAG_MOUSE_UP_EVERY_FRAME_AND_IDLE_OK", flush=True)
    stop()


schedule(setup, 0.7)
bpy.app.timers.register(stop, first_interval=20)

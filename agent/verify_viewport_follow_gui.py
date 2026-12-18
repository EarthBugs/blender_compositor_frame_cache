# SPDX-License-Identifier: GPL-3.0-or-later

"""Drive real camera viewports and assert the Live request scheduler's policy."""

from pathlib import Path
import os
import sys
import traceback

import bpy

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))
from verify_cache import addon, direct_source, new_tree

capture, storage = addon.capture, addon.storage
viewport_follow = capture.viewport_follow

bpy.context.preferences.view.show_splash = False
requests = []
transient = {}
held = False


def stop():
    bpy.ops.wm.quit_blender()


def schedule(action, delay=.45):
    def run():
        try:
            action()
        except Exception:
            traceback.print_exc()
            stop()
        return None
    bpy.app.timers.register(run, first_interval=delay)


def simulate_capture(batch, **_options):
    ordinary = tuple(req for req in batch if req.viewport is None)
    result = original_batch(ordinary, **_options) if ordinary else {}
    for req in batch:
        if req.viewport is not None:
            transient[req.cache] = (req.frame, req.viewport.signature)
        requests.append((req.cache.name, req.frame, req.viewport))
    return result


def setup():
    global scene, window, area, cache, original_batch
    scene = bpy.context.scene
    window = bpy.context.window
    area = next(a for a in window.screen.areas if a.type == "VIEW_3D")
    scene.render.resolution_x = scene.render.resolution_y = 32
    scene.eevee.taa_render_samples = 1
    tree = new_tree("Camera viewport scheduler")
    scene.compositing_node_group = tree
    indicator = tree.nodes.new("CompositorNodeImage")
    image = bpy.data.images.new("Native compositor color probe", 16, 16)
    image.pixels = (1.0, 0.0, 1.0, 1.0) * 256
    image.update()
    indicator.image = image
    fit = tree.nodes.new("CompositorNodeScale")
    fit.inputs["Type"].default_value = "Render Size"
    fit.inputs["Frame Type"].default_value = "Fit"
    tree.links.new(indicator.outputs[0], fit.inputs["Image"])
    tree.links.new(fit.outputs[0], tree.nodes.get("Group Output").inputs[0])
    source = direct_source(tree, scene, scene.view_layers[0].name)
    fallback_source = direct_source(tree, scene, scene.view_layers.new("Independent").name)
    cache, ordinary = (tree.nodes.new(addon.PASS_CACHE_NODE_ID) for _ in range(2))
    cache.name = "Camera cache"
    ordinary.name = "Ordinary cache"
    original_batch = capture._capture_and_store
    capture._capture_and_store = simulate_capture
    capture.interaction.mouse_held = lambda: held
    storage.viewport_eligible = lambda *_args, **_kwargs: True
    storage.viewport_valid = lambda node, _scene, frame, view: transient.get(node) == (frame, view.signature)
    storage.clear_viewport = lambda node, **_kwargs: transient.pop(node, None)
    configure(area, "RENDERED")
    with storage.internal():
        for node, upstream in ((cache, source), (ordinary, fallback_source)):
            tree.links.new(upstream.outputs["Image"], node.inputs[0])
            assert not node.follow_viewport
            node.mode = "LIVE"
        bpy.context.view_layer.update()
    storage._observe(scene)
    capture.request(scene)
    schedule(first_frame, 1.0)


def configure(target, shading):
    with storage.internal():
        space = target.spaces.active
        space.shading.type = shading
        space.shading.use_compositor = "CAMERA"
        space.region_3d.view_perspective = "CAMERA"
        space.lock_camera = False
        space.overlay.show_overlays = False
        bpy.context.view_layer.update()


def captures(name="Camera cache"):
    return [(frame, viewport) for node, frame, viewport in requests if node == name]


def first_frame():
    assert captures() == [(1, None)], requests
    assert captures("Ordinary cache") == [(1, None)], requests
    assert storage.has_valid_frame(cache, scene, 1)
    cache.follow_viewport = True
    schedule(enabled)


def enabled():
    history = captures()
    assert len(history) == 2 and history[1][1].scene == scene, history
    assert history[1][1].area == area
    assert captures("Ordinary cache") == [(1, None)]
    global held, original_zoom
    held = True
    control = area.spaces.active.region_3d
    original_zoom = control.view_camera_zoom
    region = next(r for r in area.regions if r.type == "WINDOW")
    x, y = region.x + region.width // 2, region.y + region.height // 2
    window.event_simulate(type="MOUSEMOVE", value="NOTHING", x=x, y=y)
    window.event_simulate(type="WHEELUPMOUSE", value="PRESS", x=x, y=y)
    schedule(pan)


def pan():
    assert area.spaces.active.region_3d.view_camera_zoom != original_zoom
    assert len(captures()) == 2, captures()
    assert cache not in transient and storage.has_valid_frame(cache, scene, 1)
    area.spaces.active.region_3d.view_camera_offset = (.13, -.08)
    schedule(release)


def release():
    global held
    assert len(captures()) == 2, captures()
    held = False
    schedule(after_release)


def after_release():
    history = captures()
    assert len(history) == 3 and history[-1][1].offset[0] > .12, history
    assert captures("Ordinary cache") == [(1, None)]
    global other, other_area
    manager = bpy.context.window_manager
    before = set(manager.windows)
    with bpy.context.temp_override(window=window):
        assert bpy.ops.wm.window_new_main("EXEC_DEFAULT") == {"FINISHED"}
    other, = set(manager.windows) - before
    other_area = next(item for item in other.screen.areas if item.type == "VIEW_3D")
    configure(other_area, "RENDERED")
    original = area.spaces.active.region_3d
    duplicate = other_area.spaces.active.region_3d
    duplicate.view_camera_zoom = original.view_camera_zoom
    duplicate.view_camera_offset = original.view_camera_offset
    schedule(matching)


def matching():
    assert len(captures()) == 3 and cache in transient, captures()
    assert viewport_follow._candidates((window, other))[scene] is not None
    other_area.spaces.active.region_3d.view_camera_zoom += 23
    schedule(conflict)


def conflict():
    assert len(captures()) == 3 and cache not in transient, captures()
    assert storage.has_valid_frame(cache, scene, 1)
    configure(area, "SOLID")
    configure(other_area, "WIREFRAME")
    other_area.spaces.active.region_3d.view_camera_zoom += 20
    schedule(solid)


def solid():
    assert len(captures()) == 3 and cache not in transient
    configure(other_area, "MATERIAL")
    schedule(material)


def material():
    history = captures()
    assert len(history) == 4 and history[-1][1].area == other_area, history
    assert storage.has_valid_frame(cache, scene, 1)
    region = next(item for item in other_area.regions if item.type == "WINDOW")
    screenshot = Path(os.environ["CACHE_TEST_DIR"]) / "material-runs-native-compositor.png"
    with bpy.context.temp_override(window=other, area=other_area, region=region):
        bpy.ops.wm.redraw_timer(type="DRAW_WIN_SWAP", iterations=1)
        assert bpy.ops.screen.screenshot(filepath=str(screenshot)) == {"FINISHED"}
    image = bpy.data.images.load(str(screenshot), check_existing=False)
    start = ((region.y + region.height // 2) * image.size[0] + region.x + region.width // 2) * 4
    r, g, b = image.pixels[start:start + 3]
    bpy.data.images.remove(image)
    assert r > g + .2 and b > g + .2, (r, g, b)
    scene.frame_set(2)
    schedule(frame)


def frame():
    history = captures()
    assert len(history) == 5 and history[-1][0] == 2 and history[-1][1]
    assert storage.frames(cache, scene) == (1,)
    assert captures("Ordinary cache") == [(1, None), (2, None)]
    cache.mode = "MANUAL"
    assert cache not in transient and not viewport_follow.watching()
    assert storage.frames(cache, scene) == ()
    cache.mode = "LIVE"
    schedule(disable)


def disable():
    assert cache in transient
    cache.follow_viewport = False
    assert cache not in transient and not viewport_follow.watching()
    other_area.spaces.active.region_3d.view_camera_offset = (.04, .11)
    schedule(finished)


def finished():
    assert len(captures()) == 7
    assert storage.frames(cache, scene) == (2,)
    print("CAMERA_FOLLOW_NATIVE_WHEEL_PAN_RELEASE_MATERIAL_CONFLICT_AND_PACKED_HISTORY_OK", flush=True)
    stop()


schedule(setup, .7)
bpy.app.timers.register(stop, first_interval=32)

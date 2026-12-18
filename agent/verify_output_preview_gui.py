# SPDX-License-Identifier: GPL-3.0-or-later

"""Verify visible compositor cache previews with real rendered, packed frames."""

import os
from pathlib import Path
import sys
import traceback

import bpy
import numpy as np

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))
from verify_cache import addon, direct_source, new_tree

capture, preview = addon.capture, addon.preview
out = Path(os.environ["CACHE_TEST_DIR"])
bpy.context.preferences.view.show_splash = False
render_count = 0


def stop():
    bpy.ops.wm.quit_blender()


def schedule(action, delay=0.5):
    def run():
        try:
            action()
        except Exception:
            traceback.print_exc()
            stop()
        return None
    bpy.app.timers.register(run, first_interval=delay)


def setup():
    global scene, tree, cache, area, world_color
    scene = bpy.context.scene
    scene.render.resolution_x = 96
    scene.render.resolution_y = 64
    scene.eevee.taa_render_samples = 1
    scene.objects["Cube"].hide_render = True
    world_color = scene.world.node_tree.nodes.get("Background").inputs["Color"]
    tree = new_tree("Packed Preview Test")
    scene.compositing_node_group = tree
    source = direct_source(tree, scene, scene.view_layers[0].name)
    source.location = (-345, 140)
    output = tree.nodes.get("Group Output")
    output.location = (400, 140)
    tree.links.new(source.outputs[0], output.inputs[0])
    cache = addon.insert_pass_cache(tree, ((source.outputs[0], output.inputs[0]),))
    cache.location = (0, 140)
    assert cache.auto_fill_render_frames and not cache.is_property_set("auto_fill_render_frames")
    cache.mode = "MANUAL"
    original_read = capture._read_passes

    def record(source, passes):
        global render_count
        render_count += 1
        return original_read(source, passes)

    capture._read_passes = record
    scene.frame_set(2)
    world_color.default_value = (0.81, 0.014, 0.025, 1)
    addon.refresh_pass_cache(cache)
    scene.frame_set(7)
    world_color.default_value = (0.035, 0.73, 0.025, 1)
    addon.refresh_pass_cache(cache)

    area = next(area for area in bpy.context.screen.areas if area.type == "VIEW_3D")
    area.type = "NODE_EDITOR"
    area.ui_type = "CompositorNodeTree"
    area.spaces.active.overlay.show_previews = True
    area.spaces.active.show_region_ui = False
    schedule(zoom)


def zoom():
    global region
    region = next(region for region in area.regions if region.type == "WINDOW")
    with bpy.context.temp_override(area=area, region=region):
        bpy.ops.node.view_all()
    scene.frame_set(4)
    schedule(red)


def color_sample(name):
    path = out / (name + ".png")
    bpy.ops.screen.screenshot(filepath=str(path))
    snap = bpy.data.images.load(str(path), check_existing=False)
    width, height = snap.size
    data = np.empty(width * height * 4, dtype=np.float32)
    snap.pixels.foreach_get(data)
    bpy.data.images.remove(snap)
    scale = bpy.context.preferences.system.ui_scale
    left, bottom, right, top = preview.bounds(cache, region, scale)
    x, y = region.x + (left + right) // 2, region.y + int((bottom + top) * 0.5 + 8)
    rgb = data.reshape(height, width, 4)[y, x, :3]
    print(name, render_count, rgb.tolist(), flush=True)
    return rgb


def red():
    assert render_count == 2 and preview.selection(cache, scene)[1] == 2
    assert cache.show_output_preview and not cache.show_preview
    r, g, b = color_sample("preview-replays-nearest-red")
    assert r > g + 0.3 and r > b + 0.3
    scene.frame_set(6)
    schedule(green)


def green():
    assert render_count == 2 and preview.selection(cache, scene)[1] == 7
    r, g, b = color_sample("preview-replays-nearest-green")
    assert g > r + 0.3 and g > b + 0.3
    cache.select = False
    click_preview(collapsed)


def node_point(horizontal, *, from_top=None, from_bottom=None):
    scale = bpy.context.preferences.system.ui_scale or bpy.context.preferences.view.ui_scale
    left, top = cache.location_absolute
    y = (top - from_top) * scale if from_top is not None else top * scale - cache.dimensions.y + from_bottom * scale
    return region.view2d.view_to_region((left + cache.width * horizontal) * scale, y)


def click_preview(result):
    click_at(node_point(20 / cache.width, from_top=55), result)


def zoom_view(zoom, steps, result):
    def pixel_width():
        return node_point(1, from_top=0)[0] - node_point(0, from_top=0)[0]

    before = pixel_width()
    with bpy.context.temp_override(area=area, region=region):
        for _ in range(steps):
            zoom()

    def check():
        after = pixel_width()
        assert abs(after - before) >= 12, (before, after)
        print("NATIVE_PREVIEW_NODE_PIXEL_WIDTH", before, after, flush=True)
        result()

    schedule(check)


def click_at(position, result):
    x, y = region.x + position[0], region.y + position[1]
    window = bpy.context.window
    window.event_simulate(type="MOUSEMOVE", value="NOTHING", x=x, y=y)

    def click():
        window.event_simulate(type="LEFTMOUSE", value="PRESS", x=x, y=y)
        window.event_simulate(type="LEFTMOUSE", value="RELEASE", x=x, y=y)
        schedule(result)

    schedule(click, 0.15)


def collapsed():
    r, g, b = color_sample("preview-collapsed")
    assert not cache.show_output_preview
    assert render_count == 2 and max(r, g, b) < 0.25
    cache.select = False
    click_at(node_point(0.5, from_top=10), verify_normal_click)


def verify_normal_click():
    assert cache.select and not cache.show_output_preview
    click_at(node_point(0.065, from_top=35), verify_old_spot)


def verify_old_spot():
    assert not cache.show_output_preview
    click_at(node_point(0.76, from_top=55), verify_status_click)


def verify_status_click():
    assert not cache.show_output_preview
    zoom_view(bpy.ops.view2d.zoom_out, 3, lambda: click_preview(reopened_small))


def reopened_small():
    assert cache.show_output_preview
    r, g, b = color_sample("preview-reopened-small")
    assert render_count == 2 and g > r + 0.3 and g > b + 0.3
    zoom_view(bpy.ops.view2d.zoom_in, 6, lambda: click_preview(collapsed_large))


def collapsed_large():
    assert not cache.show_output_preview and render_count == 2
    click_preview(reopened)


def reopened():
    assert cache.show_output_preview and not cache.show_preview
    r, g, b = color_sample("preview-reopened")
    assert render_count == 2 and g > r + 0.3 and g > b + 0.3
    print("OUTPUT_PREVIEW_NATIVE_HEADER_MULTI_ZOOM_CLICKS_AND_SELECTION_OK", flush=True)
    global viewer
    viewer = tree.nodes.new("CompositorNodeViewer")
    viewer.location = (400, -120)
    tree.nodes.active = viewer
    tree.links.new(cache.outputs[0], viewer.inputs[0])
    area.spaces.active.show_backdrop = True
    schedule(with_viewer)


def with_viewer():
    assert render_count == 2 and not cache.show_preview
    r, g, b = color_sample("preview-with-viewer")
    assert g > r + 0.3 and g > b + 0.3
    area.spaces.active.show_backdrop = False
    cache.mode = "BYPASS"
    schedule(bypassed)


def bypassed():
    r, g, b = color_sample("preview-bypass-no-old-image")
    assert render_count == 2 and max(r, g, b) < 0.25
    assert preview.selection(cache, scene) is None and cache.show_preview
    print("OUTPUT_PREVIEW_PACKED_NEAREST_COLLAPSE_VIEWER_AND_BYPASS_OK", flush=True)
    cache.mode = "MANUAL"
    schedule(click_auto_fill)


def click_auto_fill():
    assert cache.auto_fill_render_frames
    bpy.ops.screen.screenshot(filepath=str(out / "manual-auto-fill-default.png"))
    click_at(node_point(22 / cache.width, from_top=172), verify_auto_fill_unchecked)


def verify_auto_fill_unchecked():
    assert not cache.auto_fill_render_frames and cache.is_property_set("auto_fill_render_frames")
    with addon.storage.internal():
        cache.mode = "LIVE"
    view = bpy.context.preferences.view
    view.language = "zh_HANS"
    view.use_translate_interface = True
    schedule(snapshot_live)


def snapshot_live():
    assert not cache.auto_fill_render_frames
    bpy.ops.screen.screenshot(filepath=str(out / "live-camera-viewport-scale-zh.png"))
    with addon.storage.internal():
        cache.mode = "MANUAL"
    schedule(snapshot_manual)


def snapshot_manual():
    assert not cache.auto_fill_render_frames
    bpy.ops.screen.screenshot(filepath=str(out / "manual-auto-fill-unchecked-zh.png"))
    print("MANUAL_AUTO_FILL_DEFAULT_NATIVE_CLICK_AND_MODE_SWITCH_OK", flush=True)
    stop()


schedule(setup, 0.8)
bpy.app.timers.register(stop, first_interval=25)

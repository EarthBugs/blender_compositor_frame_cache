# SPDX-License-Identifier: GPL-3.0-or-later

"""Smoke-test the GPU strips in an isolated Blender 5.2 window."""

from pathlib import Path
import sys
import traceback
from types import SimpleNamespace

import bpy


sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))
from verify_cache import addon, direct_source, new_tree
from extension import i18n, storage, ui


ROOT = Path(__file__).resolve().parent / "temp"
ROOT.mkdir(exist_ok=True)
cache = None
prefs = None
bpy.context.preferences.view.show_splash = False


def capture(label):
    assert bpy.ops.screen.screenshot(filepath=str(ROOT / f"frame_overlay_{label}.png")) == {"FINISHED"}


def stop():
    bpy.ops.wm.quit_blender()
    return None


def step(action):
    def run():
        try:
            action()
        except Exception:
            traceback.print_exc()
            bpy.app.timers.register(stop, first_interval=0.1)
        return None
    return run


def done():
    capture("disabled")
    print("OVERLAY_GUI_CAPTURED", flush=True)
    bpy.app.timers.register(stop, first_interval=0.1)


def toggled():
    capture("enabled")
    prefs.show_cache_overlay = False
    bpy.app.timers.register(step(done), first_interval=0.7)


def setup():
    global cache, prefs
    extension_entry = bpy.context.preferences.addons.new()
    extension_entry.module = ui.__package__
    prefs = ui.preferences()
    assert prefs is not None and prefs.show_cache_overlay and not prefs.debug_log
    assert ui.cache_limit_bytes() == 1024**3
    prefs.debug_log = False
    for language, expected in (("zh_HANS", "显示合成器缓存帧"), ("zh_HANT", "顯示合成器快取影格")):
        bpy.context.preferences.view.language = language
        assert i18n.interface_text("Show Compositor Cache Frames") == expected
    bpy.context.preferences.view.language = "en_US"
    menu_props = []
    menu = SimpleNamespace(layout=SimpleNamespace(prop=lambda p, key, **opts: menu_props.append((p, key))))
    ui._draw_cache_toggle(menu, bpy.context)
    ui.GRAPH_MT_compositor_cache.draw(menu, bpy.context)
    assert menu_props == [(prefs, "show_cache_overlay")] * 2

    scene = bpy.context.scene
    scene.render.resolution_x = scene.render.resolution_y = 48
    scene.eevee.taa_render_samples = 2
    scene.compositing_node_group = new_tree("Overlay Proof")
    window = bpy.context.window
    screen = window.screen
    views = sorted(
        (area for area in screen.areas if area.type == "VIEW_3D"),
        key=lambda area: area.width,
        reverse=True,
    )
    views[0].type = "NODE_EDITOR"
    views[0].ui_type = "CompositorNodeTree"
    views[0].spaces.active.path.start(scene.compositing_node_group)
    views[0].spaces.active.show_region_ui = False
    views[0].spaces.active.show_region_asset_shelf = False
    views[1].type = "GRAPH_EDITOR"
    views[1].spaces.active.show_region_channels = False
    views[1].spaces.active.show_region_ui = False
    time = next(area for area in screen.areas if area.type == "DOPESHEET_EDITOR")
    time.ui_type = "TIMELINE"
    assert time.spaces.active.mode == "TIMELINE"
    tree = scene.compositing_node_group
    source = direct_source(tree, scene, scene.view_layers[0].name)
    source.location = (-250, 0)
    output = tree.nodes.get("Group Output")
    output.location = (340, 0)
    tree.links.new(source.outputs[0], output.inputs[0])
    cache = addon.migrate_pass_cache(tree, (source.outputs[0],))
    addon.set_pass_cache_mode(cache, "MANUAL")
    for frame in (40, 41, 65):
        scene.frame_set(frame)
        addon.refresh_pass_cache(cache)
    assert storage.frames(cache, scene) == (40, 41, 65)
    scene.frame_set(50)
    tree.nodes.active = cache
    cache.select = True
    assert ui._selected_cache(screen) == cache
    region = next(region for region in views[0].regions if region.type == "WINDOW")
    with bpy.context.temp_override(window=window, area=views[0], region=region):
        if bpy.ops.node.view_all.poll():
            bpy.ops.node.view_all()
    ui.redraw()
    bpy.app.timers.register(step(toggled), first_interval=1.0)


def switch_workspace():
    bpy.context.window.workspace = bpy.data.workspaces["Animation"]
    bpy.app.timers.register(step(setup), first_interval=0.5)


bpy.app.timers.register(step(switch_workspace), first_interval=0.4)
bpy.app.timers.register(stop, first_interval=10.0)

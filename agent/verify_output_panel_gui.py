# SPDX-License-Identifier: GPL-3.0-or-later
"""Check bilingual guide, shared preference and placement in Output Properties."""
from pathlib import Path
import os
import sys
from types import SimpleNamespace
import bpy

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))
from verify_cache import addon, new_tree
from extension import ui, i18n

out = Path(os.environ["CACHE_TEST_DIR"])
view = bpy.context.preferences.view
view.show_splash = False
view.use_translate_interface = view.use_translate_tooltips = True
slot = bpy.context.preferences.addons.new()
slot.module = addon.__name__
prefs = ui.preferences()
assert not prefs.debug_log and not prefs.batch_render_by_view_layer
prefs.debug_log = True
assert ui.debug_log_enabled()
panel = ui.OUTPUT_PT_compositor_frame_cache
seen = []
panel.draw(SimpleNamespace(layout=SimpleNamespace(prop=lambda p, k, **kw: seen.append((p, k)))), bpy.context)
assert seen == [(prefs, "batch_render_by_view_layer")]
prefs.batch_render_by_view_layer = True
tree = bpy.context.scene.compositing_node_group = new_tree("Guide")
cache = tree.nodes.new(addon.PASS_CACHE_NODE_ID)
for lang, label, phrase in (("zh_HANS", "正式渲染时定格帧", "渲染动画时先逐渲染层渲染再合成"),
                            ("en_US", "Freeze Frames in Final Render", "Render Each View Layer Before Compositing the Animation"),
                            ("zh_HANT", "正式算繪時定格影格", "算繪動畫時先逐層算繪再合成")):
    view.language = lang
    text = addon.get_cache_node_info()
    assert addon.get_cache_node_info(cache)["usage"] == text
    assert label in text and phrase in text, text
    assert i18n.interface_text(cache.bl_rna.properties["freeze_render_frames"].name) == label
    prop = prefs.bl_rna.properties["batch_render_by_view_layer"]
    assert i18n.interface_text(prop.name) == phrase
    assert len(bpy.app.translations.pgettext_tip(prop.description).splitlines()) == 4
    op = addon.bake_ui.NODE_OT_bake_compositor_cache
    assert op.description(bpy.context, None) == i18n.interface_text(op.bl_description)
view.language = "zh_HANS"


def take():
    bpy.ops.screen.screenshot(filepath=str(out / "output.png"))
    print("OUTPUT_PANEL_AND_GUIDE_OK", flush=True)
    bpy.ops.wm.quit_blender()


def show():
    area = max(bpy.context.screen.areas, key=lambda a: a.width * a.height)
    area.type = "PROPERTIES"
    area.spaces.active.context = "OUTPUT"
    def scroll():
        win = bpy.context.window
        x, y = area.x + 190, area.y + 105
        win.event_simulate(type="MOUSEMOVE", value="NOTHING", x=x, y=y)
        for _ in range(10):
            win.event_simulate(type="WHEELDOWNMOUSE", value="PRESS", x=x, y=y)
        bpy.app.timers.register(take, first_interval=0.7)

    bpy.app.timers.register(scroll, first_interval=0.7)


bpy.app.timers.register(show, first_interval=1.0)

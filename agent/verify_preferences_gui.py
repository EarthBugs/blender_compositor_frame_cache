# SPDX-License-Identifier: GPL-3.0-or-later

"""Open the installed add-on's actual Preferences panel in three languages."""

from importlib import import_module
from inspect import signature
import os
from pathlib import Path
from shutil import copytree, ignore_patterns
from types import SimpleNamespace
import traceback

import addon_utils
import bpy


ROOT = Path(__file__).resolve().parents[1]
OUT = Path(os.environ["CACHE_TEST_DIR"]).resolve()
EXTENSION = "compositor_frame_cache"
MODULE = f"bl_ext.user_default.{EXTENSION}"
LANGUAGES = (
    ("en_US", "Using Compositor Frame Cache", "Copy Python Example"),
    ("zh_HANS", "合成器帧缓存使用说明", "复制 Python 示例"),
    ("zh_HANT", "合成器影格快取使用說明", "複製 Python 範例"),
)
bpy.context.preferences.view.show_splash = False
window = bpy.context.window
area = max(window.screen.areas, key=lambda item: item.width * item.height)
counters = {}
ui = None


def install():
    repository = next(repo for repo in bpy.context.preferences.extensions.repos if repo.module == "user_default")
    folder = Path(repository.directory).resolve()
    assert folder.is_relative_to(OUT), folder
    copytree(ROOT / "extension", folder / EXTENSION, ignore=ignore_patterns("__pycache__"))
    addon_utils.extensions_refresh()
    assert bpy.ops.preferences.addon_enable(module=MODULE) == {"FINISHED"}
    return import_module(MODULE)


def verify_example(addon):
    for suffix, entries in ui._API:
        module = import_module(MODULE + suffix)
        for entry in entries:
            name = entry.partition("(")[0]
            assert name + str(signature(getattr(module, name))) == entry, entry

    manager = SimpleNamespace(clipboard="")
    context = SimpleNamespace(window_manager=manager)
    assert ui.PREFERENCES_OT_copy_compositor_cache_api.execute(None, context) == {"FINISHED"}
    assert f"import {MODULE} as cache_api" in manager.clipboard

    scene = bpy.context.scene
    scene.render.engine = "BLENDER_EEVEE"
    scene.eevee.taa_render_samples = 1
    scene.render.resolution_x, scene.render.resolution_y = 40, 32
    tree = scene.compositing_node_group = bpy.data.node_groups.new("Preferences Example", "CompositorNodeTree")
    tree.interface.new_socket(name="Image", in_out="OUTPUT", socket_type="NodeSocketColor")
    output = tree.nodes.new("NodeGroupOutput")
    layers = tree.nodes.new("CompositorNodeRLayers")
    tree.links.new(layers.outputs["Image"], output.inputs[0])
    cache = addon.insert_pass_cache(tree, ((layers.outputs["Image"], output.inputs[0]),))
    tree.nodes.active = cache
    cache.select = True
    namespace = {}
    exec(compile(manager.clipboard, "<Cache Preferences Example>", "exec"), namespace)
    assert namespace["cache"] == cache and cache.mode == "MANUAL"
    assert namespace["images"]["Image"].packed_file.size > 0
    print("PREFERENCES_REAL_IMPORTS_AND_COPIED_EXAMPLE_EXECUTE_OK", flush=True)


def show_preferences():
    global ui
    addon = install()
    ui = addon.ui
    verify_example(addon)
    original = ui._preferences_text

    def observe(layout, context, message, *, translate=True):
        locale = bpy.app.translations.locale
        counters.setdefault(locale, set()).add((message, ui.interface_text(message) if translate else message))
        return original(layout, context, message, translate=translate)

    ui._preferences_text = observe
    area.type = "PREFERENCES"
    bpy.context.window_manager.addon_search = "Compositor Frame Cache"
    preferences = bpy.context.preferences
    preferences.active_section = "ADDONS"
    assert bpy.ops.preferences.addon_expand(module=MODULE) == {"FINISHED"}


def set_language(language):
    view = bpy.context.preferences.view
    view.language = language
    view.use_translate_interface = True


def screenshot(language, title, copy_action, *, api=False):
    assert ui.interface_text("Using Compositor Frame Cache") == title
    assert ui.interface_text("Copy Python Example") == copy_action
    drawn = counters.get(language, set())
    assert drawn, (language, counters.keys())
    for text in ui._USAGE:
        translated = ui.interface_text(text)
        assert (text, translated) in drawn
        assert language == "en_US" or text != translated
    for suffix, entries in ui._API:
        assert (MODULE + suffix, MODULE + suffix) in drawn
        assert all((entry, entry) in drawn for entry in entries)
    region = next(item for item in area.regions if item.type == "WINDOW")
    suffix = "-api" if api else ""
    filename = OUT / f"cache-preferences-{language}{suffix}.png"
    with bpy.context.temp_override(window=window, area=area, region=region):
        assert bpy.ops.screen.screenshot_area(filepath=str(filename)) == {"FINISHED"}
    image = bpy.data.images.load(str(filename), check_existing=False)
    assert min(image.size) > 400, tuple(image.size)
    print("PREFERENCES_LOCALIZED_VISIBLE", language, "API" if api else "guide", tuple(image.size), filename, flush=True)
    bpy.data.images.remove(image, do_unlink=False)


def scroll(direction):
    region = next(item for item in area.regions if item.type == "WINDOW")
    with bpy.context.temp_override(window=window, area=area, region=region):
        operator = bpy.ops.view2d.scroll_down if direction == "down" else bpy.ops.view2d.scroll_up
        assert operator(page=True) == {"FINISHED"}


def run():
    steps = [show_preferences]
    for language, title, caption in LANGUAGES:
        steps.extend((lambda locale=language: set_language(locale),
                      lambda args=(language, title, caption): screenshot(*args),
                      lambda: scroll("down"),
                      lambda args=(language, title, caption): screenshot(*args, api=True),
                      lambda: scroll("up")))
    actions = iter(steps)

    def tick():
        try:
            action = next(actions, None)
            if action is None:
                print("ADDON_PREFERENCES_THREE_LANGUAGES_AND_PYTHON_API_OK", flush=True)
                bpy.ops.wm.quit_blender()
                return None
            action()
            area.tag_redraw()
            return 0.85
        except BaseException:
            traceback.print_exc()
            os._exit(1)

    bpy.app.timers.register(tick, first_interval=.5)


run()

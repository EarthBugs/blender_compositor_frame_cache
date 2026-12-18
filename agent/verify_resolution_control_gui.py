# SPDX-License-Identifier: GPL-3.0-or-later

"""Drive the native cache percentage widget in a private Blender window."""

from pathlib import Path
import os
import sys

import bpy

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))
from verify_cache import addon, direct_source, new_tree

capture, storage = addon.capture, addon.storage
output = Path(os.environ["CACHE_TEST_DIR"])
renders = []
held = False
bpy.context.preferences.view.show_splash = False


def stop():
    bpy.ops.wm.quit_blender()


def schedule(action, delay=0.45):
    from verify_camera_cache_zoom_gui import later

    later(delay, action)


def resolve():
    scene = bpy.data.scenes["Scene"]
    other = bpy.data.scenes["Independent source scene"]
    tree = scene.compositing_node_group
    return scene, other, tree.nodes["Manual ratio"], tree.nodes["Shared ratio"], tree.nodes["Two sources"]


def watch_render(source, passes):
    renders.append((source.scene.name, source.layer.name, source.percent))
    return original_read(source, passes)


def watch_live(requests):
    for req in requests:
        renders.append((req.graph.scene.name, req.cache.name, req.cache.resolution_percent))
    return original_start(requests)


def setup():
    global area, original_read, original_start
    scene = bpy.context.scene
    other = bpy.data.scenes.new("Independent source scene")
    bpy.data.scenes.new("Unrelated scene")
    scene.render.resolution_x = scene.render.resolution_y = 64
    scene.eevee.taa_render_samples = 1
    owner_layer = scene.view_layers[0]
    second_layer = scene.view_layers.new("Second layer")
    other_layer = other.view_layers[0]
    assert owner_layer.name == other_layer.name
    owner_layer[capture._SOURCE_PERCENT] = 50
    second_layer[capture._SOURCE_PERCENT] = 65
    other_layer[capture._SOURCE_PERCENT] = 71
    tree = new_tree("Native cache ratio control")
    scene.compositing_node_group = tree
    a = direct_source(tree, scene, owner_layer.name)
    duplicate = direct_source(tree, scene, second_layer.name)
    b = direct_source(tree, other, other_layer.name)
    a.location, b.location = (-320, 150), (-320, -210)
    duplicate.location = (-320, -25)
    for index, name in enumerate(("Manual ratio", "Shared ratio", "Two sources")):
        cache = tree.nodes.new(addon.PASS_CACHE_NODE_ID)
        cache.name = name
        cache.location = (80 + 320 * index, 150)
        cache.width = 260
        tree.links.new(a.outputs["Image"], cache.inputs[0])
        cache.mode = "MANUAL"
        if name == "Two sources":
            tree.links.new(duplicate.outputs["Image"], addon.add_cache_channel(cache))
            tree.links.new(b.outputs["Image"], addon.add_cache_channel(cache))
    original_read = capture._read_passes
    capture._read_passes = watch_render
    original_start = addon.live_refresh.start
    addon.live_refresh.start = watch_live
    capture.interaction.mouse_held = lambda: held
    area = next(item for item in bpy.context.screen.areas if item.type == "VIEW_3D")
    area.ui_type = "CompositorNodeTree"
    area.spaces.active.show_region_ui = False
    schedule(zoom)


def zoom():
    global region
    region = next(item for item in area.regions if item.type == "WINDOW")
    with bpy.context.temp_override(area=area, region=region):
        bpy.ops.node.view_all()
    scene, other, manual, shared, multi = resolve()
    graph = capture.Graph(scene)
    assert len(capture.resolution_sources(multi, scene)) == 3
    assert graph.resolution_scenes(multi) == (other, scene)
    assert graph.resolution_scenes(manual) == graph.resolution_scenes(shared) == (scene,)
    assert_percent(50)
    addon.refresh_pass_cache(manual)
    assert renders == [("Scene", scene.view_layers[0].name, 50)]
    assert storage.has_valid_frame(manual, scene, 1)
    schedule(typed_begin)


def point(node, offset=169, fraction=.56):
    scale = bpy.context.preferences.system.ui_scale or bpy.context.preferences.view.ui_scale
    x, y = node.location_absolute
    cx, cy = region.view2d.view_to_region((x + node.width * fraction) * scale, (y - offset) * scale)
    return region.x + cx, region.y + cy


def event(kind, value, x, y, *, ctrl=False, character=""):
    key_text = {"unicode": character} if character else {}
    bpy.context.window.event_simulate(type=kind, value=value, x=int(x), y=int(y),
                                      ctrl=ctrl, **key_text)


def typed_begin():
    with bpy.context.temp_override(area=area, region=region):
        assert bpy.ops.ed.undo_push(message="Fixture setup") == {"FINISHED"}
    bpy.ops.screen.screenshot(filepath=str(output / "native-ratio-before.png"))
    text_entry(point(resolve()[2]), (("THREE", "3"), ("SEVEN", "7")), assert_typed)


def text_entry(position, digits, after, *, ctrl=True):
    x, y = position
    event("MOUSEMOVE", "NOTHING", x, y)

    def begin():
        event("LEFTMOUSE", "PRESS", x, y, ctrl=ctrl)
        event("LEFTMOUSE", "RELEASE", x, y, ctrl=ctrl)
        schedule(type_value, .2)

    def type_value():
        event("A", "PRESS", x, y, ctrl=True)
        for kind, character in digits:
            event(kind, "PRESS", x, y, character=character)
        event("RET", "PRESS", x, y)
        schedule(after)

    schedule(begin, .15)


def assert_percent(value):
    scene, other, manual, shared, multi = resolve()
    assert (manual.resolution_percent, shared.resolution_percent) == (value, value)
    assert capture.scene_resolution(other) == 71
    assert all(capture.cache_resolution(node, owner) == value
               for node in (manual, shared)
               for owner, _layer in capture.resolution_sources(node, scene))
    graph = capture.Graph(scene)
    assert graph.cache_percent(multi, scene) == 50 and graph.cache_percent(multi, other) == 71
    return scene, manual, shared


def assert_typed():
    scene, manual, shared = assert_percent(37)
    assert len(renders) == 1, renders
    assert storage.frames(manual, scene) == (1,)
    assert not storage.has_valid_frame(manual, scene, 1)
    with bpy.context.temp_override(area=area, region=region):
        assert bpy.ops.ed.undo() == {"FINISHED"}
    schedule(assert_undo)


def assert_undo():
    assert_percent(50)
    with bpy.context.temp_override(area=area, region=region):
        assert bpy.ops.ed.redo() == {"FINISHED"}
    schedule(start_live)


def start_live():
    scene, manual, shared = assert_percent(37)
    shared.on_mouse_up = True
    shared.mode = "LIVE"
    schedule(drag_start, 1.0)


def drag_start():
    global x, y, held, held_image
    scene, manual, shared = assert_percent(37)
    if not storage.has_valid_frame(shared, scene, 1):
        return .2
    assert storage.has_valid_frame(shared, scene, 1)
    assert len(renders) == 2, renders
    held_image = shared.playback_nodes()[0].image
    x, y = point(manual)
    held = True
    event("MOUSEMOVE", "NOTHING", x, y)
    event("LEFTMOUSE", "PRESS", x, y)
    schedule(first_move, 0.16)


def first_move():
    event("MOUSEMOVE", "NOTHING", x + 24, y)
    schedule(second_move, 0.3)


def second_move():
    assert len(renders) == 2, renders
    event("MOUSEMOVE", "NOTHING", x + 59, y)
    schedule(third_move, 0.3)


def third_move():
    global intermediate_ratio
    scene, _other, _manual, shared, _multi = resolve()
    intermediate_ratio = shared.resolution_percent
    assert intermediate_ratio != 37 and len(renders) == 2, (intermediate_ratio, renders)
    assert shared.playback_nodes()[0].image == held_image
    assert not storage.has_valid_frame(shared, scene, 1)
    event("MOUSEMOVE", "NOTHING", x + 83, y)
    schedule(release_drag, 0.4)


def release_drag():
    global final_ratio, held
    final_ratio = resolve()[3].resolution_percent
    assert final_ratio != intermediate_ratio, final_ratio
    assert len(renders) == 2, renders
    held = False
    event("LEFTMOUSE", "RELEASE", x + 83, y)
    schedule(done, 1.0)


def done():
    scene, manual, shared = assert_percent(final_ratio)
    if not storage.has_valid_frame(shared, scene, 1):
        return .2
    assert len(renders) == 3 and renders[-1][2] == final_ratio, renders
    assert storage.has_valid_frame(shared, scene, 1)
    assert storage.frames(manual, scene) == (1,)
    assert not storage.has_valid_frame(manual, scene, 1)
    _, other, _, _, multi = resolve()
    assert not multi.show_resolution_settings
    multi.width = 220
    multi.show_resolution_settings = True
    other.view_layers[0].compositor_cache_keep_resolution = True
    assert capture.Graph(scene).layer_base(multi, other, other.view_layers[0]) == other
    interface = bpy.context.preferences.view
    prop = multi.bl_rna.properties["resolution_percent"]
    follow = multi.bl_rna.properties["follow_viewport"]
    for language, label, follow_label in (("en_US", "Cache Resolution Scale", "Follow Viewport Zoom"),
                                          ("zh_HANS", "缓存分辨率比例", "跟随视口缩放"),
                                          ("zh_HANT", "快取解析度比例", "跟隨視窗縮放")):
        interface.language = language
        interface.use_translate_interface = True
        interface.use_translate_tooltips = True
        assert bpy.app.translations.pgettext_iface(prop.name, prop.translation_context) == label
        assert bpy.app.translations.pgettext_iface(follow.name, follow.translation_context) == follow_label
        tooltips = [prop.description, follow.description, multi.bl_rna.properties["resident_preview_checkbox"].description,
                    other.view_layers[0].bl_rna.properties["compositor_cache_keep_resolution"].description]
        for op in (bpy.ops.node.add_pass_cache_channel, bpy.ops.node.remove_pass_cache_channel,
                   bpy.ops.node.refresh_volume_cache, bpy.ops.node.bake_compositor_cache,
                   bpy.ops.node.clear_compositor_cache, bpy.ops.node.clear_all_compositor_caches):
            tooltips.append(op.get_rna_type().description)
        for tooltip in tooltips:
            assert tooltip
            localized = bpy.app.translations.pgettext_tip(tooltip)
            assert (localized == tooltip) == (language == "en_US"), (language, tooltip, localized)
        area.tag_redraw()
        bpy.ops.wm.redraw_timer(type="DRAW_WIN_SWAP", iterations=1)
        bpy.ops.screen.screenshot(filepath=str(output / f"native-ratio-{language}.png"))
    other.render.resolution_x = other.render.resolution_y = 128
    other.render.resolution_percentage = 50
    schedule(check_equal_size)


def check_equal_size():
    scene, other, _, _, multi = resolve()
    graph = capture.Graph(scene)
    assert not graph.split_resolution(multi)
    assert graph.cache_percent(multi, other) == final_ratio
    assert graph.layer_base(multi, other, other.view_layers[0]) is None
    bpy.ops.screen.screenshot(filepath=str(output / "equal-sizes.png"))
    other.render.resolution_percentage = 100
    schedule(check_split_size)


def check_split_size():
    scene, other, _, _, multi = resolve()
    graph = capture.Graph(scene)
    assert graph.split_resolution(multi)
    assert graph.cache_percent(multi, other) == 71
    assert graph.layer_base(multi, other, other.view_layers[0]) == other
    print("NATIVE_CACHE_RESOLUTION_TEXT_DRAG_UNDO_GROUP_SYNC_AND_TRANSLATION_OK",
          renders, "held changed", intermediate_ratio, final_ratio, flush=True)
    stop()


schedule(setup, .7)
bpy.app.timers.register(stop, first_interval=32)

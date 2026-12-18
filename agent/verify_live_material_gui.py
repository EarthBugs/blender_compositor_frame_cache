# SPDX-License-Identifier: GPL-3.0-or-later

"""Exercise cache refresh through Blender's RGB slider on a private Windows desktop.

Window.event_simulate drives the actual control and selection. Win32 does not
update asynchronous physical button state for a simulated Blender event. Inject
only that state and the private foreground HWND at the OS boundary, exercising
the production process-id check, invalidation, scheduling and EEVEE capture.
"""

import ctypes
from ctypes import wintypes
import os
from pathlib import Path
import sys
from time import monotonic
import traceback

import bpy
from bpy_extras.view3d_utils import location_3d_to_region_2d


def private_window():
    user32 = ctypes.WinDLL("user32")
    kernel32 = ctypes.WinDLL("kernel32")
    user32.GetThreadDesktop.argtypes = (wintypes.DWORD,)
    user32.GetThreadDesktop.restype = wintypes.HANDLE
    user32.GetUserObjectInformationW.argtypes = (
        wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD, wintypes.LPDWORD,
    )
    desktop = user32.GetThreadDesktop(kernel32.GetCurrentThreadId())
    name = ctypes.create_unicode_buffer(256)
    assert user32.GetUserObjectInformationW(desktop, 2, name, ctypes.sizeof(name), None)
    assert name.value.startswith("CacheQATest_"), name.value
    user32.FindWindowW.argtypes = (wintypes.LPCWSTR, wintypes.LPCWSTR)
    user32.FindWindowW.restype = wintypes.HWND
    hwnd = user32.FindWindowW("GHOST_WindowClass", None)
    assert hwnd
    return user32, hwnd


user32, hwnd = private_window()
sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))
from verify_cache import addon, direct_source, new_tree, pixels
from extension import live_refresh

capture = addon.capture
interaction = capture.interaction
storage = addon.storage
window = bpy.context.window
scene = bpy.context.scene
area = next(area for area in window.screen.areas if area.type == "VIEW_3D")
cube = scene.objects["Cube"]
button_down = False
renders = []
deadline = monotonic() + 70

bpy.context.preferences.view.show_splash = False
bpy.context.preferences.inputs.use_mouse_continuous = False


class VIEW3D_PT_cache_material_test(bpy.types.Panel):
    bl_space_type = "VIEW_3D"
    bl_region_type = "UI"
    bl_label = "Cache QA Material"
    bl_category = "Cache QA"

    def draw(self, _context):
        self.layout.prop(color, "default_value", index=0, slider=True, text="Red")


def start_private_input():
    pid = wintypes.DWORD()
    assert interaction._window_process(hwnd, ctypes.byref(pid))
    assert pid.value == os.getpid()
    # Activate UI handlers in the test window without setting the OS foreground.
    user32.PostMessageW.argtypes = (wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)
    assert user32.PostMessageW(hwnd, 0x0006, 1, 0)  # WM_ACTIVATE / WA_ACTIVE
    interaction._foreground = lambda: hwnd
    interaction._key_state = lambda button: -32768 if button == 1 and button_down else 0


def stop():
    bpy.ops.wm.quit_blender()
    return None


def next_step(action, delay=0.35):
    def run():
        try:
            return action()
        except Exception:
            traceback.print_exc()
            sys.stderr.flush()
            os._exit(1)
    bpy.app.timers.register(run, first_interval=delay)


def after_capture(action, *caches):
    def ready():
        if not all(storage.has_valid_frame(cache, scene, 1) for cache in caches):
            assert monotonic() < deadline, [capture.capture_error(cache) for cache in caches]
            return 0.08
        action()
        return None
    next_step(ready, 0.08)


def image(cache):
    return storage.images_at(cache, scene, scene.frame_current).get(cache.inputs[0].identifier)


def rgb(cache):
    packed = image(cache)
    assert packed is not None, cache.name
    width, height = packed.size
    return tuple(float(v) for v in pixels(packed)[height // 2, width // 2, :3])


def event(x, y, kind="MOUSEMOVE", value="NOTHING"):
    global button_down
    if kind == "LEFTMOUSE":
        button_down = value == "PRESS"
    window.event_simulate(type=kind, value=value, x=int(x), y=int(y))


def setup():
    global color, waiting, immediate
    start_private_input()
    area.spaces.active.shading.type = "MATERIAL"
    material = bpy.data.materials.new("Cache material test emission")
    if material.node_tree is None:
        material.use_nodes = True
    shader = material.node_tree
    emission = shader.nodes.new("ShaderNodeEmission")
    swatch = shader.nodes.new("ShaderNodeRGB")
    swatch.location = (-220, 160)
    emission.location = (20, 160)
    color = swatch.outputs[0]
    color.default_value = (0.25, 0.35, 0.5, 1)
    output = shader.nodes.get("Material Output")
    output.location = (235, 160)
    shader.links.new(emission.outputs[0], output.inputs[0])
    shader.links.new(color, emission.inputs[0])
    cube.data.materials.clear()
    cube.data.materials.append(material)
    cube.select_set(True)

    scene.render.resolution_x = scene.render.resolution_y = 48
    scene.eevee.taa_render_samples = 1
    tree = new_tree("Live material inputs")
    scene.compositing_node_group = tree
    waiting = tree.nodes.new(addon.PASS_CACHE_NODE_ID)
    immediate = tree.nodes.new(addon.PASS_CACHE_NODE_ID)
    for cache, layer in ((waiting, scene.view_layers[0]), (immediate, scene.view_layers.new("Immediate"))):
        source = direct_source(tree, scene, layer.name)
        tree.links.new(source.outputs[0], cache.inputs[0])
        cache.mode = "LIVE"
    tree.links.new(waiting.outputs[0], tree.nodes.get("Group Output").inputs[0])
    tree.links.new(immediate.outputs[0], tree.nodes.new("CompositorNodeViewer").inputs[0])
    immediate.on_mouse_up = False
    original_start = live_refresh.start

    def record(requests):
        started = original_start(requests)
        if started:
            renders.append((frozenset(req.cache for req in requests), float(color.default_value[0])))
        return started

    live_refresh.start = record
    bpy.utils.register_class(VIEW3D_PT_cache_material_test)
    area.spaces.active.show_region_ui = True
    capture.request(scene)
    after_capture(show_slider, waiting, immediate)


def show_slider():
    global slider_x, slider_y, selected_point, initial_image
    sidebar = next(region for region in area.regions if region.type == "UI")
    sidebar.active_panel_category = "Cache QA"
    slider_x = sidebar.x + 85
    slider_y = sidebar.y + sidebar.height - 56
    main = next(region for region in area.regions if region.type == "WINDOW")
    projected = location_3d_to_region_2d(main, area.spaces.active.region_3d, cube.location)
    selected_point = (main.x + projected.x, main.y + projected.y)
    initial_image = image(waiting)
    assert storage.has_valid_frame(waiting, scene, 1) and storage.has_valid_frame(immediate, scene, 1)
    assert len(renders) == 1, renders
    assert abs(rgb(waiting)[0] - 0.25) < 0.01, rgb(waiting)
    click(main.x + 140, main.y + 150, deselected)


def click(x, y, after):
    event(x, y)
    next_step(lambda: event(x, y, "LEFTMOUSE", "PRESS"), 0.15)
    next_step(lambda: event(x, y, "LEFTMOUSE", "RELEASE"), 0.28)
    next_step(after, 0.60)


def deselected():
    assert not cube.select_get(), "The empty viewport click must actually deselect the cube"
    assert len(renders) == 1 and image(waiting) == initial_image, renders
    click(*selected_point, selected)


def selected():
    assert cube.select_get(), "The viewport click must actually reselect the cube"
    assert len(renders) == 1 and image(waiting) == initial_image, renders
    event(slider_x, slider_y)
    next_step(lambda: event(slider_x, slider_y, "LEFTMOUSE", "PRESS"), 0.18)
    # Blender's first movement beyond the click threshold begins numeric drag.
    next_step(lambda: event(slider_x + 25, slider_y), 0.35)
    next_step(lambda: event(slider_x + 65, slider_y), 0.53)
    next_step(lambda: after_capture(first_change, immediate), 0.72)


def first_change():
    verify_held(expected_renders=2, minimum_red=0.30)
    event(slider_x + 117, slider_y)
    after_capture(second_change, immediate)


def second_change():
    verify_held(expected_renders=3, minimum_red=0.45)
    event(slider_x + 117, slider_y, "LEFTMOUSE", "RELEASE")
    after_capture(released, waiting, immediate)


def verify_held(*, expected_renders, minimum_red):
    red = color.default_value[0]
    assert red > minimum_red, red
    assert interaction.mouse_held()
    assert len(renders) == expected_renders, renders
    assert renders[-1][0] == {immediate}
    assert image(waiting) == initial_image, "The old cached frame did not survive the drag"
    assert not storage.has_valid_frame(waiting, scene, 1), "A retained display is not a valid hit"
    assert storage.has_valid_frame(immediate, scene, 1)
    assert abs(rgb(waiting)[0] - 0.25) < 0.01
    assert abs(rgb(immediate)[0] - red) < 0.01, (red, rgb(immediate))


def released():
    assert not interaction.mouse_held()
    assert len(renders) == 4, renders
    assert storage.has_valid_frame(waiting, scene, 1)
    assert storage.has_valid_frame(immediate, scene, 1)
    assert rgb(waiting) == rgb(immediate), (rgb(waiting), rgb(immediate))
    color.default_value[0] = 0.83
    bpy.context.view_layer.update()
    after_capture(scripted, waiting, immediate)


def scripted():
    assert len(renders) == 5, renders
    assert storage.has_valid_frame(waiting, scene, 1) and storage.has_valid_frame(immediate, scene, 1)
    assert abs(rgb(waiting)[0] - 0.83) < 0.01 and rgb(waiting) == rgb(immediate)
    assert not capture._queues and not capture._edits and not capture._scrub
    print("LIVE_MATERIAL_REAL_SLIDER_SELECTION_RELEASE_AND_SCRIPT_OK", renders, flush=True)
    area.type = "NODE_EDITOR"
    area.ui_type = "ShaderNodeTree"
    area.spaces.active.shader_type = "OBJECT"
    next_step(shader_view)


def shader_view():
    region = next(region for region in area.regions if region.type == "WINDOW")
    with bpy.context.temp_override(window=window, area=area, region=region):
        bpy.ops.node.view_all()
    next_step(open_color_popup)


def open_color_popup():
    global swatch_x, swatch_y
    region = next(region for region in area.regions if region.type == "WINDOW")
    scale = bpy.context.preferences.system.ui_scale
    node = color.node
    nx, ny = node.location_absolute * scale
    x, y = region.view2d.view_to_region(
        nx + node.dimensions.x * 0.5, ny - node.dimensions.y + 19, clip=False
    )
    swatch_x, swatch_y = region.x + x, region.y + y
    click(swatch_x, swatch_y, popup_linear)


def popup_linear():
    assert len(renders) == 5, renders
    click(swatch_x - 10, swatch_y - 238, popup_rgb)


def popup_rgb():
    click(swatch_x - 10, swatch_y - 273, popup_drag)


def popup_drag():
    global popup_x, popup_y, popup_old
    # Offsets target the RGB red slider in Blender's own color popover at the
    # factory UI scale, using the swatch position rather than desktop coords.
    assert len(renders) == 5, renders
    popup_x, popup_y = swatch_x + 44, swatch_y - 298
    popup_old = image(waiting)
    event(popup_x, popup_y)
    next_step(lambda: event(popup_x, popup_y, "LEFTMOUSE", "PRESS"), 0.18)
    next_step(lambda: event(popup_x - 25, popup_y), 0.35)
    next_step(lambda: event(popup_x - 65, popup_y), 0.53)
    next_step(lambda: after_capture(popup_first, immediate), 0.72)


def popup_first():
    popup_held(expected_renders=6, maximum_red=0.8)
    event(popup_x - 102, popup_y)
    after_capture(popup_second, immediate)


def popup_second():
    popup_held(expected_renders=7, maximum_red=0.65)
    event(popup_x - 102, popup_y, "LEFTMOUSE", "RELEASE")
    after_capture(popup_released, waiting, immediate)


def popup_held(*, expected_renders, maximum_red):
    red = color.default_value[0]
    assert red < maximum_red, red
    assert len(renders) == expected_renders, renders
    assert renders[-1][0] == {immediate}
    assert image(waiting) == popup_old
    assert not storage.has_valid_frame(waiting, scene, 1)
    assert abs(rgb(immediate)[0] - red) < 0.01, (red, rgb(immediate))


def popup_released():
    assert len(renders) == 8, renders
    assert storage.has_valid_frame(waiting, scene, 1)
    assert rgb(waiting) == rgb(immediate), (rgb(waiting), rgb(immediate))
    print("LIVE_MATERIAL_NATIVE_COLOR_POPOVER_OK", renders[5:], flush=True)
    stop()


next_step(setup, 0.7)

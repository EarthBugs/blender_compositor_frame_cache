# SPDX-License-Identifier: GPL-3.0-or-later

"""Show a selected compositor cache in a Timeline without replacing its editor."""

from typing import NamedTuple

import bpy
from bpy.app.handlers import persistent
from bpy.props import StringProperty

from . import window_focus
from .i18n import CONTEXT, report_text
from .storage import PASS_CACHE, VOLUME_CACHE


class _Binding(NamedTuple):
    scene: bpy.types.Scene
    screen: bpy.types.Screen
    source_window: int
    source_area: int
    cache: bpy.types.Node


_bindings = {}
_pending_window = None


def remember_window(window):
    """Associate a native window while its timeline is being drawn."""
    window_focus.remember(window)


def _has_timeline(window):
    return bool(window.screen and any(area.ui_type == "TIMELINE" for area in window.screen.areas))


def _cache_tree(area):
    if area is not None and area.type == "NODE_EDITOR":
        space = area.spaces.active
        if space.tree_type == "CompositorNodeTree":
            return space.edit_tree
    return None


def _is_cache(node):
    return node is not None and node.bl_idname in (PASS_CACHE, VOLUME_CACHE)


def selected_cache(window):
    """Return the cache selection associated with this Timeline window, if any."""
    if window is None:
        return None
    binding = _bindings.get(window.as_pointer())
    if binding is None or binding.scene != window.scene or binding.screen != window.screen:
        return None
    for source in bpy.context.window_manager.windows:
        if (source.as_pointer() != binding.source_window or source.scene != window.scene
                or source.screen is None):
            continue
        area = next((item for item in source.screen.areas
                     if item.as_pointer() == binding.source_area), None)
        tree = _cache_tree(area)
        if tree is not None:
            active = tree.nodes.active
            if _is_cache(active) and active.select:
                return active
        break
    try:
        cache = binding.cache
        if cache.select and cache.id_data.nodes.get(cache.name) == cache:
            return cache
    except ReferenceError:
        pass
    return None


def _find_timeline(manager, source):
    if _has_timeline(source):
        return source
    candidates = [
        window for window in manager.windows
        if window.scene == source.scene and _has_timeline(window)
    ]
    for window in candidates:
        binding = _bindings.get(window.as_pointer())
        if binding is not None and binding.source_window == source.as_pointer():
            return window
    return candidates[0] if candidates else None


def _open_timeline(context):
    # Blender has an invoke-only operator which duplicates just the active
    # editor into a native window. Only the duplicate changes editor type.
    manager = context.window_manager
    before = {window.as_pointer() for window in manager.windows}
    if not bpy.ops.screen.area_dupli.poll() or "FINISHED" not in bpy.ops.screen.area_dupli("INVOKE_DEFAULT"):
        return None
    target = next((window for window in manager.windows if window.as_pointer() not in before), None)
    if target is None:
        return None
    areas = target.screen.areas if target.screen is not None else ()
    area = next((area for area in areas if area.type == "NODE_EDITOR"), None)
    if area is None:
        return None
    area.ui_type = "TIMELINE"
    return target


def _raise_pending():
    global _pending_window
    pointer, _pending_window = _pending_window, None
    manager = getattr(bpy.context, "window_manager", None)
    for window in manager.windows if manager else ():
        if window.as_pointer() == pointer and _has_timeline(window):
            window_focus.raise_window(window)
            break
    return None


def _schedule_raise(window):
    global _pending_window
    _pending_window = window.as_pointer()
    # Native OS activation can change the editor context. Do it after the
    # node operator has returned and Blender has released its event context.
    if not bpy.app.timers.is_registered(_raise_pending):
        bpy.app.timers.register(_raise_pending)


class NODE_OT_show_compositor_cache_frames(bpy.types.Operator):
    bl_idname = "node.show_compositor_cache_frames"
    bl_label = "Show Cached Frames"
    bl_description = "Selecting a cache node shows its cached frames on the Timeline. Click to select this node and open a Timeline if needed"
    bl_translation_context = CONTEXT
    bl_options = {"INTERNAL"}

    node_name: StringProperty(options={"HIDDEN", "SKIP_SAVE"})

    @classmethod
    def poll(cls, context):
        tree = _cache_tree(context.area)
        return context.window is not None and tree is not None and tree.is_editable

    def execute(self, context):
        from . import ui

        tree = _cache_tree(context.area)
        cache = tree.nodes.get(self.node_name) if self.node_name else tree.nodes.active
        if not _is_cache(cache):
            self.report({"WARNING"}, report_text("Cache node was not found in the current group"))
            return {"CANCELLED"}
        cache.select = True
        tree.nodes.active = cache
        prefs = ui.preferences(context)
        if prefs is not None:
            prefs.show_cache_overlay = True

        source = context.window
        source_area = context.area.as_pointer()
        scene = source.scene
        manager = context.window_manager
        current_windows = {window.as_pointer() for window in manager.windows}
        for pointer in set(_bindings) - current_windows:
            del _bindings[pointer]
        target = _find_timeline(manager, source)
        if target == source:
            message = "Check the Timeline for cached frames"
        elif target is not None:
            message = "Check the Timeline in the other window for cached frames"
        else:
            try:
                target = _open_timeline(context)
            except RuntimeError:
                target = None
            if target is None:
                self.report({"WARNING"}, report_text("Could not open a Timeline window"))
                return {"CANCELLED"}
            message = "Opened a Timeline window for cached frames"
        _bindings[target.as_pointer()] = _Binding(scene, target.screen, source.as_pointer(), source_area, cache)
        if target != source:
            _schedule_raise(target)
        ui.redraw()
        self.report({"INFO"}, report_text(message))
        return {"FINISHED"}


@persistent
def _clear_bindings(_unused):
    global _pending_window
    _bindings.clear()
    _pending_window = None
    window_focus.clear()


def register():
    bpy.utils.register_class(NODE_OT_show_compositor_cache_frames)
    bpy.app.handlers.load_pre.append(_clear_bindings)


def unregister():
    bpy.app.handlers.load_pre.remove(_clear_bindings)
    if bpy.app.timers.is_registered(_raise_pending):
        bpy.app.timers.unregister(_raise_pending)
    _clear_bindings(None)
    bpy.utils.unregister_class(NODE_OT_show_compositor_cache_frames)

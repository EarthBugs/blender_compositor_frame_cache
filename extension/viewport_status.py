# SPDX-License-Identifier: GPL-3.0-or-later

"""Show a short-lived message in 3D viewports while a cache is computing."""

from contextlib import contextmanager

import blf
import bpy

from .i18n import interface_text


_handler = None
_computing = False


def _draw():
    from . import live_refresh

    if not _computing and not live_refresh.working():
        return
    context = bpy.context
    area, region = context.area, context.region
    scale = context.preferences.system.ui_scale or context.preferences.view.ui_scale
    toolbar = next((item for item in area.regions if item.type == "TOOLS"), None)
    inset = max(0, toolbar.x + toolbar.width - region.x) if toolbar else 0
    font = 0
    blf.size(font, 13 * scale)
    blf.position(font, inset + 12 * scale, max(4, region.height - 57 * scale), 0)
    blf.color(font, 1.0, 1.0, 1.0, 1.0)
    blf.enable(font, blf.SHADOW)
    try:
        blf.shadow(font, 3, 0.0, 0.0, 0.0, 0.9)
        blf.shadow_offset(font, 1, -1)
        blf.draw(font, interface_text("Computing compositor cache…"))
    finally:
        blf.disable(font, blf.SHADOW)


def _tag_viewports():
    manager = getattr(bpy.context, "window_manager", None)
    drawable = []
    for window in manager.windows if manager else ():
        if window.screen is None:
            continue
        areas = [area for area in window.screen.areas if area.type == "VIEW_3D"]
        for area in areas:
            area.tag_redraw()
        if areas:
            drawable.append(window)
    return drawable


def _paint_viewports():
    windows = _tag_viewports()
    if not windows:
        return
    window = bpy.context.window
    if window not in windows:
        window = windows[0]
    # Source capture runs synchronously on the main thread. Tagging a redraw
    # alone would leave the busy message undisplayed until rendering returns.
    try:
        with bpy.context.temp_override(window=window):
            if bpy.ops.wm.redraw_timer.poll():
                bpy.ops.wm.redraw_timer(type="DRAW_WIN_SWAP", iterations=1)
    except RuntimeError:
        # A viewport or its window may become unavailable during this draw.
        pass


@contextmanager
def computing(enabled=True, *, clear_before_render=False):
    global _computing
    if _handler is None or _computing or not enabled:
        yield
        return
    _computing = True
    try:
        _paint_viewports()
        yield
    finally:
        _computing = False
        if clear_before_render:
            _paint_viewports()
        else:
            _tag_viewports()


def register():
    global _handler
    if not bpy.app.background:
        _handler = bpy.types.SpaceView3D.draw_handler_add(_draw, (), "WINDOW", "POST_PIXEL")


def unregister():
    global _handler, _computing
    if _handler is not None:
        bpy.types.SpaceView3D.draw_handler_remove(_handler, "WINDOW")
        _handler = None
    _computing = False
    _tag_viewports()

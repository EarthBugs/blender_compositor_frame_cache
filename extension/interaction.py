# SPDX-License-Identifier: GPL-3.0-or-later

"""Observe edits without intercepting Blender's input."""

import os
import sys


def transforming(windows):
    """A keyboard transform can stay active without any mouse button down."""
    return any(operator.bl_idname.startswith("TRANSFORM_OT_") for window in windows
               for operator in window.modal_operators)


if sys.platform == "win32":
    import ctypes
    from ctypes import wintypes

    _user32 = ctypes.WinDLL("user32")
    _foreground = _user32.GetForegroundWindow
    _foreground.restype = wintypes.HWND
    _window_process = _user32.GetWindowThreadProcessId
    _window_process.argtypes = (wintypes.HWND, ctypes.POINTER(wintypes.DWORD))
    _window_process.restype = wintypes.DWORD
    _key_state = _user32.GetAsyncKeyState
    _key_state.argtypes = (ctypes.c_int,)
    _key_state.restype = ctypes.c_short

    def mouse_held():
        # Popovers and modal tools can consume either event before Python sees it.
        # Read button state only when the foreground belongs to this Blender process.
        window = _foreground()
        if not window:
            return False
        pid = wintypes.DWORD()
        _window_process(window, ctypes.byref(pid))
        if pid.value != os.getpid():
            return False
        return any(_key_state(button) < 0 for button in (1, 2, 4, 5, 6))
else:
    def mouse_held():
        return None

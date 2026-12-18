# SPDX-License-Identifier: GPL-3.0-or-later

"""Identify and activate existing Blender windows on Windows."""

import os
import sys


_VIRTUAL_SCREEN_HEIGHT = 79  # SM_CYVIRTUALSCREEN
_RESTORE_MINIMIZED = 9  # SW_RESTORE


class _Windows:
    def __init__(self):
        import ctypes
        from ctypes import wintypes

        self.ctypes = ctypes
        self.types = wintypes
        self.user = ctypes.WinDLL("user32")
        gl = ctypes.WinDLL("opengl32")
        self.enumerate_callback = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
        self.pid = os.getpid()
        hwnd = wintypes.HWND
        calls = (
            (self.user.EnumWindows, wintypes.BOOL, self.enumerate_callback, wintypes.LPARAM),
            (self.user.GetWindowThreadProcessId, wintypes.DWORD, hwnd, ctypes.POINTER(wintypes.DWORD)),
            (self.user.GetClassNameW, ctypes.c_int, hwnd, wintypes.LPWSTR, ctypes.c_int),
            (self.user.GetClientRect, wintypes.BOOL, hwnd, ctypes.POINTER(wintypes.RECT)),
            (self.user.ClientToScreen, wintypes.BOOL, hwnd, ctypes.POINTER(wintypes.POINT)),
            (self.user.GetSystemMetrics, ctypes.c_int, ctypes.c_int),
            (self.user.IsWindowVisible, wintypes.BOOL, hwnd),
            (self.user.IsIconic, wintypes.BOOL, hwnd),
            (self.user.WindowFromDC, hwnd, wintypes.HDC),
            (self.user.ShowWindow, wintypes.BOOL, hwnd, ctypes.c_int),
            (self.user.SetForegroundWindow, wintypes.BOOL, hwnd),
            (self.user.GetForegroundWindow, hwnd),
            (self.user.GetActiveWindow, hwnd),
            (self.user.BringWindowToTop, wintypes.BOOL, hwnd),
            (gl.wglGetCurrentDC, wintypes.HDC),
        )
        for function, restype, *argtypes in calls:
            function.argtypes = argtypes
            function.restype = restype
        self.current_dc = gl.wglGetCurrentDC
        self.drawn_handles = {}

    def is_blender_window(self, handle):
        pid = self.types.DWORD()
        if not handle or not self.user.GetWindowThreadProcessId(handle, self.ctypes.byref(pid)):
            return False
        if pid.value != self.pid or not self.user.IsWindowVisible(handle):
            return False
        name = self.ctypes.create_unicode_buffer(64)
        return bool(self.user.GetClassNameW(handle, name, len(name)) and name.value == "GHOST_WindowClass")

    def remember(self, window):
        key = window.as_pointer()
        if key in self.drawn_handles:
            return
        dc = self.current_dc()
        handle = self.user.WindowFromDC(dc) if dc else None
        if not self.is_blender_window(handle):
            return
        desktop_height = self.user.GetSystemMetrics(_VIRTUAL_SCREEN_HEIGHT)
        if self.client_bounds(handle, desktop_height) == (window.x, window.y, window.width, window.height):
            self.drawn_handles[key] = handle

    def client_bounds(self, handle, desktop_height):
        rect = self.types.RECT()
        top_left = self.types.POINT()
        if (not self.user.GetClientRect(handle, self.ctypes.byref(rect))
                or not self.user.ClientToScreen(handle, self.ctypes.byref(top_left))):
            return None
        width, height = rect.right - rect.left, rect.bottom - rect.top
        return top_left.x, desktop_height - top_left.y - height, width, height

    def find(self, window):
        key = window.as_pointer()
        drawn = self.drawn_handles.get(key)
        if self.is_blender_window(drawn):
            return drawn
        self.drawn_handles.pop(key, None)
        desktop_height = self.user.GetSystemMetrics(_VIRTUAL_SCREEN_HEIGHT)
        bounds = window.x, window.y, window.width, window.height
        if not desktop_height or not (window.width and window.height):
            return None
        matches = []

        @self.enumerate_callback
        def collect(handle, _unused):
            if self.is_blender_window(handle) and self.client_bounds(handle, desktop_height) == bounds:
                matches.append(handle)
            return True

        self.user.EnumWindows(collect, 0)
        return matches[0] if len(matches) == 1 else None

    def raise_window(self, window):
        handle = self.find(window)
        if not self.is_blender_window(handle):
            return False
        if self.user.GetForegroundWindow() == handle:
            return True
        if self.user.IsIconic(handle):
            self.user.ShowWindow(handle, _RESTORE_MINIMIZED)
        if self.user.SetForegroundWindow(handle):
            return True
        # Windows can deny global activation while another application owns
        # the foreground. Try the native raise inside this Blender session.
        return bool(self.user.BringWindowToTop(handle) and self.user.GetActiveWindow() == handle)


_windows = _Windows() if sys.platform == "win32" else None


def remember(window):
    if _windows is not None and window is not None:
        _windows.remember(window)


def raise_window(window):
    return _windows is not None and _windows.raise_window(window)


def clear():
    if _windows is not None:
        _windows.drawn_handles.clear()

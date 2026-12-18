# SPDX-License-Identifier: GPL-3.0-or-later

"""Start a Blender worker on a private Windows desktop."""

import ctypes as c
from ctypes import wintypes as w
import subprocess
from uuid import uuid4


_kernel = c.WinDLL("kernel32", use_last_error=True)
_user = c.WinDLL("user32", use_last_error=True)


class _StartupInfo(c.Structure):
    _fields_ = [
        ("cb", w.DWORD), ("reserved", w.LPWSTR), ("desktop", w.LPWSTR), ("title", w.LPWSTR),
        ("x", w.DWORD), ("y", w.DWORD), ("width", w.DWORD), ("height", w.DWORD),
        ("columns", w.DWORD), ("lines", w.DWORD), ("fill", w.DWORD), ("flags", w.DWORD),
        ("show", w.WORD), ("reserved_size", w.WORD), ("reserved_bytes", c.c_void_p),
        ("stdin", w.HANDLE), ("stdout", w.HANDLE), ("stderr", w.HANDLE),
    ]


class _ProcessInfo(c.Structure):
    _fields_ = [("process", w.HANDLE), ("thread", w.HANDLE), ("pid", w.DWORD), ("thread_id", w.DWORD)]


def _api(lib, name, result, *arguments):
    function = getattr(lib, name)
    function.argtypes = arguments
    function.restype = result
    return function


_desktop_open = _api(_user, "CreateDesktopW", w.HANDLE, w.LPCWSTR, w.LPCWSTR, c.c_void_p,
                     w.DWORD, w.DWORD, c.c_void_p)
_desktop_close = _api(_user, "CloseDesktop", w.BOOL, w.HANDLE)
_launch = _api(_kernel, "CreateProcessW", w.BOOL, w.LPCWSTR, w.LPWSTR, c.c_void_p, c.c_void_p,
              w.BOOL, w.DWORD, c.c_void_p, w.LPCWSTR, c.POINTER(_StartupInfo), c.POINTER(_ProcessInfo))
_close = _api(_kernel, "CloseHandle", w.BOOL, w.HANDLE)
_wait = _api(_kernel, "WaitForSingleObject", w.DWORD, w.HANDLE, w.DWORD)
_terminate = _api(_kernel, "TerminateProcess", w.BOOL, w.HANDLE, w.UINT)


class PrivateWorker:
    def __init__(self, args, env, folder):
        name = f"BlenderCachePreview_{uuid4().hex}"
        self.desktop = _desktop_open(name, None, None, 0, 0x10000000, None)
        if not self.desktop:
            raise c.WinError(c.get_last_error())
        self.process = None
        try:
            startup = _StartupInfo()
            startup.cb = c.sizeof(startup)
            startup.desktop = f"WinSta0\\{name}"
            info = _ProcessInfo()
            command = c.create_unicode_buffer(subprocess.list2cmdline(args))
            variables = "\0".join(f"{key}={env[key]}" for key in sorted(env, key=str.upper))
            environment = c.create_unicode_buffer(variables + "\0")
            if not _launch(args[0], command, None, None, False, 0x400, environment, str(folder),
                           c.byref(startup), c.byref(info)):
                raise c.WinError(c.get_last_error())
            self.process = info.process
            _close(info.thread)
        except BaseException:
            self.close()
            raise

    def running(self):
        return bool(self.process and _wait(self.process, 0) == 258)

    def close(self):
        if self.process:
            if self.running():
                _terminate(self.process, 1)
                _wait(self.process, 3000)
            _close(self.process)
            self.process = None
        if self.desktop:
            _desktop_close(self.desktop)
            self.desktop = None

// SPDX-License-Identifier: GPL-3.0-or-later

using System;
using System.ComponentModel;
using System.Collections.Generic;
using System.Diagnostics;
using System.IO;
using System.Runtime.InteropServices;
using System.Text;
using System.Threading;

public static class PrivateDesktopProof {
    [StructLayout(LayoutKind.Sequential)]
    public struct Rect {
        public int Left, Top, Right, Bottom;
        public override string ToString() => $"[{Left},{Top},{Right},{Bottom}]";
    }

    [StructLayout(LayoutKind.Sequential, CharSet = CharSet.Unicode)]
    struct STARTUPINFO {
        public int cb;
        public string lpReserved, lpDesktop, lpTitle;
        public int dwX, dwY, dwXSize, dwYSize, dwXCountChars, dwYCountChars, dwFillAttribute, dwFlags;
        public short wShowWindow, cbReserved2;
        public IntPtr lpReserved2, hStdInput, hStdOutput, hStdError;
    }

    [StructLayout(LayoutKind.Sequential)]
    struct PROCESS_INFORMATION {
        public IntPtr hProcess, hThread;
        public uint dwProcessId, dwThreadId;
    }

    delegate bool MonitorProc(IntPtr monitor, IntPtr hdc, ref Rect rect, IntPtr arg);
    delegate bool WindowProc(IntPtr window, IntPtr arg);

    [DllImport("user32.dll")] static extern IntPtr SetThreadDpiAwarenessContext(IntPtr value);
    [DllImport("user32.dll", SetLastError=true)]
    static extern bool EnumDisplayMonitors(IntPtr hdc, IntPtr clip, MonitorProc callback, IntPtr arg);
    [DllImport("user32.dll", CharSet=CharSet.Unicode, SetLastError=true)]
    static extern IntPtr CreateDesktop(string name, IntPtr device, IntPtr mode, uint flags, uint access, IntPtr security);
    [DllImport("user32.dll", SetLastError=true)] static extern bool CloseDesktop(IntPtr desktop);
    [DllImport("user32.dll", SetLastError=true)] static extern IntPtr OpenInputDesktop(uint flags, bool inherit, uint access);
    [DllImport("user32.dll", CharSet=CharSet.Unicode, SetLastError=true)]
    static extern bool GetUserObjectInformation(IntPtr obj, int index, StringBuilder result, uint length, out uint bytes);
    [DllImport("user32.dll", SetLastError=true)]
    static extern bool EnumDesktopWindows(IntPtr desktop, WindowProc callback, IntPtr arg);
    [DllImport("user32.dll")] static extern bool IsWindowVisible(IntPtr handle);
    [DllImport("user32.dll")] static extern uint GetWindowThreadProcessId(IntPtr handle, out uint process);
    [DllImport("user32.dll")] static extern bool GetWindowRect(IntPtr handle, out Rect rect);
    [DllImport("user32.dll", CharSet=CharSet.Unicode)]
    static extern int GetClassName(IntPtr handle, StringBuilder name, int size);
    [DllImport("user32.dll", CharSet=CharSet.Unicode)]
    static extern int GetWindowText(IntPtr handle, StringBuilder name, int size);
    [DllImport("user32.dll", CharSet=CharSet.Unicode)]
    static extern int GetWindowLong(IntPtr handle, int index);
    [DllImport("kernel32.dll", SetLastError=true)]
    static extern bool SetHandleInformation(IntPtr handle, uint mask, uint flags);
    [DllImport("kernel32.dll", CharSet=CharSet.Unicode, SetLastError=true)]
    static extern bool CreateProcess(string app, StringBuilder args, IntPtr procSecurity, IntPtr threadSecurity,
        bool inheritHandles, uint flags, IntPtr environment, string directory, ref STARTUPINFO startup,
        out PROCESS_INFORMATION process);
    [DllImport("kernel32.dll")] static extern bool CloseHandle(IntPtr handle);
    [DllImport("kernel32.dll", SetLastError=true)]
    static extern bool GetExitCodeProcess(IntPtr handle, out uint exitCode);
    [DllImport("wtsapi32.dll", CharSet=CharSet.Unicode, SetLastError=true)]
    static extern bool WTSQuerySessionInformation(
        IntPtr server, int session, int infoClass, out IntPtr buffer, out int bytes);
    [DllImport("wtsapi32.dll")] static extern void WTSFreeMemory(IntPtr buffer);

    public static Rect[] Monitors() {
        var previous = SetThreadDpiAwarenessContext(new IntPtr(-4));
        try {
            var result = new List<Rect>();
            MonitorProc callback = delegate(IntPtr _, IntPtr __, ref Rect rect, IntPtr ___) {
                result.Add(rect);
                return true;
            };
            if (!EnumDisplayMonitors(IntPtr.Zero, IntPtr.Zero, callback, IntPtr.Zero))
                throw new Win32Exception();
            result.Sort((left, right) => left.Left.CompareTo(right.Left));
            return result.ToArray();
        }
        finally { if (previous != IntPtr.Zero) SetThreadDpiAwarenessContext(previous); }
    }

    static string DesktopName(IntPtr desktop) {
        var name = new StringBuilder(260);
        if (!GetUserObjectInformation(desktop, 2, name, 520, out uint _))
            throw new Win32Exception();
        return name.ToString();
    }

    static bool SessionDisconnected() {
        const int CurrentSession = -1, ConnectState = 8, Disconnected = 4;
        if (!WTSQuerySessionInformation(IntPtr.Zero, CurrentSession, ConnectState, out var value, out var bytes))
            return false;
        try { return bytes >= sizeof(int) && Marshal.ReadInt32(value) == Disconnected; }
        finally { WTSFreeMemory(value); }
    }

    static string CurrentInputDesktop(bool allowDisconnected) {
        IntPtr handle = OpenInputDesktop(0, false, 0x01);
        if (handle == IntPtr.Zero) {
            int error = Marshal.GetLastWin32Error();
            if (error == 5 && allowDisconnected && SessionDisconnected()) return "WTSDisconnected";
            throw new Win32Exception(error);
        }
        try { return DesktopName(handle); }
        finally { CloseDesktop(handle); }
    }

    public static int Run(string app, string args, string working, string logs, Rect allowed,
                          int x, int y, int width, int height, int seconds, bool allowDisconnected) {
        string inputBefore = CurrentInputDesktop(allowDisconnected);
        string name = "CacheQATest_" + Guid.NewGuid().ToString("N");
        IntPtr desktop = CreateDesktop(name, IntPtr.Zero, IntPtr.Zero, 0, 0x01ff, IntPtr.Zero);
        if (desktop == IntPtr.Zero) throw new Win32Exception();
        var previousDpi = SetThreadDpiAwarenessContext(new IntPtr(-4));
        PROCESS_INFORMATION info = default(PROCESS_INFORMATION);
        try {
            string actual = DesktopName(desktop);
            if (actual == inputBefore || actual != name) throw new Exception("Test desktop is not private.");
            Console.WriteLine($"DESKTOP_READY {actual} input={inputBefore} allowed={allowed}");
            using (var stdout = new FileStream(Path.Combine(logs, "stdout.log"), FileMode.CreateNew, FileAccess.Write, FileShare.ReadWrite))
            using (var stderr = new FileStream(Path.Combine(logs, "stderr.log"), FileMode.CreateNew, FileAccess.Write, FileShare.ReadWrite))
            using (var stdin = new FileStream(Path.Combine(logs, "stdin.bin"), FileMode.CreateNew, FileAccess.ReadWrite, FileShare.ReadWrite)) {
                var startup = new STARTUPINFO {
                    cb = Marshal.SizeOf(typeof(STARTUPINFO)), lpDesktop = "WinSta0\\" + name,
                    dwFlags = 0x100 | 0x1 | 0x2 | 0x4, wShowWindow = 4,
                    dwX = x, dwY = y, dwXSize = width, dwYSize = height,
                    hStdInput = stdin.SafeFileHandle.DangerousGetHandle(),
                    hStdOutput = stdout.SafeFileHandle.DangerousGetHandle(),
                    hStdError = stderr.SafeFileHandle.DangerousGetHandle(),
                };
                foreach (IntPtr h in new[]{startup.hStdInput, startup.hStdOutput, startup.hStdError})
                    if (!SetHandleInformation(h, 1, 1)) throw new Win32Exception();
                if (!CreateProcess(app, new StringBuilder("\"" + app + "\" " + args), IntPtr.Zero, IntPtr.Zero, true,
                                   0, IntPtr.Zero, working, ref startup, out info)) {
                    throw new Win32Exception();
                }
            }

            using (var child = Process.GetProcessById((int)info.dwProcessId)) {
                var seen = new HashSet<IntPtr>();
                Exception windowError = null;
                Stopwatch clock = Stopwatch.StartNew();
                WindowProc callback = (handle, _) => {
                    GetWindowThreadProcessId(handle, out uint pid);
                    if (pid != info.dwProcessId || !IsWindowVisible(handle) || !GetWindowRect(handle, out Rect box))
                        return true;
                    var windowClass = new StringBuilder(256);
                    GetClassName(handle, windowClass, windowClass.Capacity);
                    if (windowClass.ToString() == "UAC_InputIndicatorOverlayWnd" ||
                        windowClass.ToString() == "UAC Input Indicator")
                        return true; // Windows IME overlay, not a Blender window.
                    if (seen.Add(handle)) {
                        var text = new StringBuilder(256);
                        GetWindowText(handle, text, text.Capacity);
                        Console.WriteLine($"WINDOW_OBSERVED pid={pid} hwnd={handle} bounds={box} class={windowClass} caption={text} style={GetWindowLong(handle,-16):X} ex={GetWindowLong(handle,-20):X}");
                    }
                    if (box.Left < allowed.Left || box.Top < allowed.Top || box.Right > allowed.Right || box.Bottom > allowed.Bottom)
                        windowError = new Exception("Test window left the permitted monitor: " + box);
                    return windowError == null;
                };
                try {
                    while (!child.WaitForExit(65)) {
                        EnumDesktopWindows(desktop, callback, IntPtr.Zero);
                        if (windowError != null) throw windowError;
                        if (clock.Elapsed.TotalSeconds > seconds) throw new TimeoutException("Private Blender job timed out.");
                    }
                    if (seen.Count == 0) throw new Exception("No test window observed.");
                    if (CurrentInputDesktop(allowDisconnected) != inputBefore) throw new Exception("The input desktop changed.");
                    if (!GetExitCodeProcess(info.hProcess, out uint code)) throw new Win32Exception();
                    Console.WriteLine($"DESKTOP_PROOF windows={seen.Count} input_unchanged={inputBefore} exit={code}");
                    return unchecked((int)code);
                }
                catch {
                    if (!child.HasExited) { child.Kill(); child.WaitForExit(); }
                    throw;
                }
            }
        }
        finally {
            if (info.hThread != IntPtr.Zero) CloseHandle(info.hThread);
            if (info.hProcess != IntPtr.Zero) CloseHandle(info.hProcess);
            if (previousDpi != IntPtr.Zero) SetThreadDpiAwarenessContext(previousDpi);
            CloseDesktop(desktop);
        }
    }
}

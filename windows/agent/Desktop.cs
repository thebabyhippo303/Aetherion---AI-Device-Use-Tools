// Copyright (c) 2026-2027 The Nimbus Project.
// SPDX-License-Identifier: AGPL-3.0-only
// Windows, capture, input and OCR for the Aetherion Windows computer-use agent. Runs in the user's interactive session.
// Coordinates: "desktop pixels" are physical pixels of the virtual screen with (0,0) at its top-left corner, the same
// space as a whole-desktop screenshot. The process is per-monitor DPI aware, so nothing is scaled.
using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.Drawing;
using System.Drawing.Drawing2D;
using System.Drawing.Imaging;
using System.IO;
using System.Linq;
using System.Runtime.InteropServices;
using System.Text;
using System.Threading;
using Windows.Foundation;
using Windows.Graphics.Imaging;
using Windows.Media.Ocr;

namespace AetherionWinCU
{
    public class Win
    {
        public IntPtr Hwnd; public string Title, App, Class; public uint Pid; public bool Focused, Dialog, Minimized, Maximized; public int[] Bounds; public object Elevated;
        public string Id { get { return Desk.IdOf(Hwnd); } }
        public string AppKey { get { return (App ?? "").ToLowerInvariant(); } }
        public Dictionary<string, object> ToJson()
        {
            return new Dictionary<string, object> { { "id", Id }, { "title", Title }, { "app", App }, { "app_key",AppKey }, { "pid", Pid }, { "class", Class },
                { "focused", Focused }, { "dialog", Dialog }, { "minimized", Minimized }, { "maximized", Maximized }, { "bounds", Bounds },
                { "rect", new[] { Bounds[0], Bounds[1], Bounds[2] - Bounds[0], Bounds[3] - Bounds[1] } }, { "elevated", Elevated } };
        }
    }

    public static class Desk
    {
        public static int VX, VY, VW, VH;
        public static string DpiMode = "unknown";

        public static void Init()
        {
            // Per-monitor v2, so capture and pointer use physical pixels on every monitor.
            try { DpiMode = N.SetProcessDpiAwarenessContext(new IntPtr(-4)) ? "per-monitor-v2" : "preset"; }
            catch (EntryPointNotFoundException) { DpiMode = N.SetProcessDPIAware() ? "system" : "preset"; }
            Refresh();
        }

        public static void Refresh()
        {
            VX = N.GetSystemMetrics(76); VY = N.GetSystemMetrics(77); VW = N.GetSystemMetrics(78); VH = N.GetSystemMetrics(79);
        }

        public static string IdOf(IntPtr h) { return "0x" + h.ToInt64().ToString("x"); }

        public static string InputDesktop()
        {
            IntPtr h = N.OpenInputDesktop(0, false, 0x0001);
            if (h == IntPtr.Zero) return "unavailable";
            try { var sb = new StringBuilder(256); int need; return N.GetUserObjectInformation(h, 2, sb, 512, out need) ? sb.ToString() : "unknown"; }
            finally { N.CloseDesktop(h); }
        }

        // Capture and input need the user's normal desktop: the lock screen and UAC prompts are a separate, secure desktop.
        public static void RequireUnlocked()
        {
            string d = InputDesktop();
            if (!string.Equals(d, "Default", StringComparison.OrdinalIgnoreCase))
                throw new UserError("The desktop is locked or a secure prompt (UAC) is showing (input desktop: " + d + "). Capture and input are blocked until someone unlocks it on the machine itself; do not try to bypass it.");
        }

        public static List<Dictionary<string, object>> Screens()
        {
            Refresh();
            var list = new List<Dictionary<string, object>>();
            N.EnumDisplayMonitors(IntPtr.Zero, IntPtr.Zero, delegate (IntPtr m, IntPtr hdc, ref RECT r, IntPtr data) {
                uint dx = 96, dy = 96;
                try { N.GetDpiForMonitor(m, 0, out dx, out dy); } catch (Exception) { }
                list.Add(new Dictionary<string, object> { { "bounds", new[] { r.Left - VX, r.Top - VY, r.Right - VX, r.Bottom - VY } },
                    { "primary", r.Left == 0 && r.Top == 0 }, { "scale_percent", (int)(dx * 100 / 96) } });
                return true;
            }, IntPtr.Zero);
            return list;
        }

        public static double PrimaryScale()
        {
            foreach (var s in Screens()) if ((bool)s["primary"]) return (int)s["scale_percent"] / 100.0;
            return 1.0;
        }

        public static string Text(IntPtr h)
        {
            int n = N.GetWindowTextLength(h);
            if (n <= 0) return "";
            var sb = new StringBuilder(n + 1); N.GetWindowText(h, sb, n + 1); return sb.ToString();
        }

        public static string ClassOf(IntPtr h) { var sb = new StringBuilder(256); N.GetClassName(h, sb, 256); return sb.ToString(); }

        public static bool Cloaked(IntPtr h) { int c; return N.DwmGetWindowAttribute(h, N.DWMWA_CLOAKED, out c, 4) == 0 && c != 0; }

        // Visible frame in desktop pixels (DWM extended frame: no invisible resize borders).
        public static int[] Bounds(IntPtr h)
        {
            RECT r;
            if (N.DwmGetWindowAttribute(h, N.DWMWA_EXTENDED_FRAME_BOUNDS, out r, Marshal.SizeOf(typeof(RECT))) != 0) N.GetWindowRect(h, out r);
            return new[] { r.Left - VX, r.Top - VY, r.Right - VX, r.Bottom - VY };
        }

        public static IntPtr Root(IntPtr h) { return h == IntPtr.Zero ? h : N.GetAncestor(h, N.GA_ROOT); }

        public static IntPtr Foreground() { return Root(N.GetForegroundWindow()); }

        // The window itself or one of its own popups (menus, dialogs it owns) has the foreground.
        public static bool OwnsForeground(IntPtr h)
        {
            IntPtr f = Foreground();
            return f == h || (f != IntPtr.Zero && N.GetAncestor(f, N.GA_ROOTOWNER) == h);
        }

        public static IntPtr Parse(string id)
        {
            if (string.IsNullOrEmpty(id)) throw new UserError("window_id is required");
            string s = id.StartsWith("0x", StringComparison.OrdinalIgnoreCase) ? id.Substring(2) : id;
            long v;
            if (!long.TryParse(s, System.Globalization.NumberStyles.HexNumber, null, out v)) throw new UserError("Not a window ID: " + id + " (use an id from list_windows)");
            IntPtr h = new IntPtr(v);
            if (!N.IsWindow(h)) throw new UserError("Window " + id + " no longer exists; call list_windows again");
            return h;
        }

        public static object Elevated(uint pid)
        {
            IntPtr p = N.OpenProcess(N.PROCESS_QUERY_LIMITED_INFORMATION, false, pid);
            if (p == IntPtr.Zero) return null;
            try
            {
                IntPtr tok;
                if (!N.OpenProcessToken(p, N.TOKEN_QUERY, out tok)) return true;   // a medium-integrity process may not read an elevated token
                try { int v, n; return N.GetTokenInformation(tok, N.TokenElevation, out v, 4, out n) ? (object)(v != 0) : null; }
                finally { N.CloseHandle(tok); }
            }
            finally { N.CloseHandle(p); }
        }

        static readonly Dictionary<uint, string> appNames = new Dictionary<uint, string>();
        static string AppName(uint pid)
        {
            lock (appNames)
            {
                string name;
                if (appNames.TryGetValue(pid, out name)) return name;
                try { name = Process.GetProcessById((int)pid).ProcessName; } catch (Exception) { name = ""; }
                if (appNames.Count > 512) appNames.Clear();
                appNames[pid] = name;
                return name;
            }
        }

        public static Win Describe(IntPtr h)
        {
            Refresh();
            uint pid; N.GetWindowThreadProcessId(h, out pid);
            return new Win { Hwnd = h, Title = Text(h), App = AppName(pid), Pid = pid, Class = ClassOf(h), Focused = Foreground() == h,
                Dialog = N.GetWindow(h, N.GW_OWNER) != IntPtr.Zero, Minimized = N.IsIconic(h), Maximized = N.IsZoomed(h), Bounds = Bounds(h), Elevated = Elevated(pid) };
        }

        public static List<IntPtr> TopLevel()
        {
            var handles = new List<IntPtr>();
            N.EnumWindows(delegate (IntPtr h, IntPtr l) { handles.Add(h); return true; }, IntPtr.Zero);
            return handles;
        }

        public static List<Win> Windows()
        {
            Refresh();
            uint self = (uint)Process.GetCurrentProcess().Id;
            var result = new List<Win>();
            foreach (var h in TopLevel())
            {
                if (!N.IsWindowVisible(h) || Cloaked(h) || N.GetWindowTextLength(h) == 0) continue;
                long ex = N.GetWindowLongPtr(h, N.GWL_EXSTYLE).ToInt64();
                if ((ex & N.WS_EX_TOOLWINDOW) != 0 && (ex & N.WS_EX_APPWINDOW) == 0) continue;
                uint pid; N.GetWindowThreadProcessId(h, out pid);
                if (pid == self) continue;
                string cls = ClassOf(h);
                if (cls == "Progman" || cls == "WorkerW" || cls == "Shell_TrayWnd" || cls == "Shell_SecondaryTrayWnd") continue;
                var w = Describe(h);
                if (w.Bounds[2] - w.Bounds[0] < 2 || w.Bounds[3] - w.Bounds[1] < 2) continue;
                result.Add(w);
            }
            return result;
        }

        // Visible top-level popups that belong to h: windows it owns (dialogs), and menus / tooltips of its thread.
        public static List<IntPtr> Popups(IntPtr h)
        {
            var list = new List<IntPtr>();
            uint pid, thread = N.GetWindowThreadProcessId(h, out pid);
            foreach (var w in TopLevel())
            {
                if (w == h || !N.IsWindowVisible(w) || Cloaked(w)) continue;
                bool owned = N.GetAncestor(w, N.GA_ROOTOWNER) == h;
                uint p2; uint t2 = N.GetWindowThreadProcessId(w, out p2);
                bool menu = t2 == thread && ClassOf(w) == "#32768";
                if (!owned && !menu) continue;
                var b = Bounds(w);
                if (b[2] - b[0] < 2 || b[3] - b[1] < 2) continue;
                list.Add(w);
            }
            return list;
        }

        // Foreground with the usual workarounds: attach to the foreground thread's input, then a zero-length
        // mouse move so this process owns the last input event (Windows only lets that process change the foreground).
        public static bool Focus(IntPtr h,bool raiseForBroadcast=false)
        {
            RequireUnlocked();
            Action preRaise=()=>Presence.Require(BeforeRaise(Presence.Stop(h),raiseForBroadcast));
            preRaise();
            if (!OwnsForeground(h) && (bool)Presence.User()["active"]) throw new UserError("user_active");
            if (OwnsForeground(h)) return true;
            IntPtr fg = N.GetForegroundWindow();
            uint pid, fgThread = N.GetWindowThreadProcessId(fg, out pid), me = N.GetCurrentThreadId();
            bool attached = fgThread != 0 && fgThread != me && N.AttachThreadInput(me, fgThread, true);
            try { N.BringWindowToTop(h); N.SetForegroundWindow(h); }
            finally { if (attached) N.AttachThreadInput(me, fgThread, false); }
            if (WaitForeground(h, 300)) return true;
            if ((bool)Presence.User()["active"]) throw new UserError("user_active");
            preRaise();
            Input.MouseRaw(0, 0, N.MOUSEEVENTF_MOVE, 0);
            N.SetForegroundWindow(h);
            return WaitForeground(h, 700);
        }

        internal static string BeforeRaise(string stop,bool broadcast) {
            return broadcast && stop=="target_covered" ? null : stop;
        }

        static bool WaitForeground(IntPtr h, int ms)
        {
            var sw = Stopwatch.StartNew();
            while (sw.ElapsedMilliseconds < ms) { if (Foreground() == h) { Thread.Sleep(60); return true; } Thread.Sleep(20); }
            return Foreground() == h;
        }

        public static bool Belongs(IntPtr root, IntPtr h)
        {
            return root == h || (root != IntPtr.Zero && N.GetAncestor(root, N.GA_ROOTOWNER) == h);
        }

        // Layered + transparent windows (the Purple Orb overlays) let input through: they never cover a target.
        public static bool ClickThrough(IntPtr w)
        {
            long ex = N.GetWindowLongPtr(w, N.GWL_EXSTYLE).ToInt64();
            return (ex & N.WS_EX_LAYERED) != 0 && (ex & N.WS_EX_TRANSPARENT) != 0;
        }

        public static bool PointBelongs(IntPtr h, int x, int y)
        {
            IntPtr r = Root(N.WindowFromPoint(new POINT { X = VX + x, Y = VY + y }));
            return Belongs(r, h);
        }

        // Share of the boxes (desktop pixels) where the window or one of its own popups is really on top.
        public static double Coverage(IntPtr h, List<int[]> boxes)
        {
            int hit = 0, total = 0;
            foreach (var b in boxes)
                for (int i = 0; i < 9; i++) for (int j = 0; j < 7; j++)
                {
                    int x = b[0] + (b[2] - b[0]) * (2 * i + 1) / 18, y = b[1] + (b[3] - b[1]) * (2 * j + 1) / 14;
                    total++;
                    if (PointBelongs(h, x, y)) hit++;
                }
            return total == 0 ? 0 : (double)hit / total;
        }

        public static int[] Clip(int[] r)
        {
            Refresh();
            int l = Math.Max(0, r[0]), t = Math.Max(0, r[1]), rr = Math.Min(VW, r[2]), bb = Math.Min(VH, r[3]);
            if (rr - l < 1 || bb - t < 1) throw new UserError("Region [" + string.Join(",", r) + "] is outside the desktop (" + VW + "x" + VH + ")");
            return new[] { l, t, rr, bb };
        }

        public static bool Inside(int[] r) { Refresh(); return r[0] >= 0 && r[1] >= 0 && r[2] <= VW && r[3] <= VH && r[0] < r[2] && r[1] < r[3]; }

        // The composed screen through DXGI duplication, GDI BitBlt as the fallback. source: "dxgi" or "gdi".
        public static Bitmap Capture(int[] region, out string source)
        {
            bool fresh;
            return Capture(region, out source, out fresh);
        }

        public static Bitmap Capture(int[] region, out string source, out bool fresh)
        {
            RequireUnlocked();
            int[] r = Clip(region ?? new[] { 0, 0, VW, VH });
            var bmp = Dxgi.Capture(r, VX, VY, out fresh);
            if (bmp != null) { source = "dxgi"; return bmp; }
            fresh = true;
            source = "gdi";
            return CaptureGdi(r);
        }

        public static Bitmap CaptureGdi(int[] r)
        {
            var bmp = new Bitmap(r[2] - r[0], r[3] - r[1], PixelFormat.Format32bppRgb);
            using (var g = Graphics.FromImage(bmp))
            {
                try { g.CopyFromScreen(VX + r[0], VY + r[1], 0, 0, bmp.Size, CopyPixelOperation.SourceCopy); }
                catch (System.ComponentModel.Win32Exception e) { bmp.Dispose(); throw new UserError("Screen capture failed (" + e.Message + "); the desktop may be locked or switched"); }
            }
            return bmp;
        }

        // The window's own rendering, even where other windows cover it (PrintWindow, full content). Cropped to the visible frame.
        public static Bitmap PrintCapture(IntPtr h, int[] frame)
        {
            RequireUnlocked();
            RECT wr; N.GetWindowRect(h, out wr);
            int w = wr.Right - wr.Left, hgt = wr.Bottom - wr.Top;
            if (w < 1 || hgt < 1) throw new UserError("Window has no size");
            using (var full = new Bitmap(w, hgt, PixelFormat.Format32bppRgb))
            {
                using (var g = Graphics.FromImage(full))
                {
                    IntPtr dc = g.GetHdc();
                    bool ok;
                    try { ok = N.PrintWindow(h, dc, N.PW_RENDERFULLCONTENT); } finally { g.ReleaseHdc(dc); }
                    if (!ok) throw new UserError("PrintWindow failed for this window; raise it so a screen capture can be used");
                }
                int ox = frame[0] + VX - wr.Left, oy = frame[1] + VY - wr.Top;
                var rect = Rectangle.Intersect(new Rectangle(ox, oy, frame[2] - frame[0], frame[3] - frame[1]), new Rectangle(0, 0, w, hgt));
                var outp = new Bitmap(frame[2] - frame[0], frame[3] - frame[1], PixelFormat.Format32bppRgb);
                using (var g = Graphics.FromImage(outp)) { g.Clear(Color.Black); g.DrawImage(full, new Rectangle(rect.X - ox, rect.Y - oy, rect.Width, rect.Height), rect, GraphicsUnit.Pixel); }
                return outp;
            }
        }

        public static Bitmap Crop(Bitmap src, int[] r)
        {
            int l = Math.Max(0, r[0]), t = Math.Max(0, r[1]), rr = Math.Min(src.Width, r[2]), bb = Math.Min(src.Height, r[3]);
            if (rr <= l || bb <= t) throw new UserError("Region [" + string.Join(",", r) + "] is outside the " + src.Width + "x" + src.Height + " picture");
            var outp = new Bitmap(rr - l, bb - t, PixelFormat.Format32bppRgb);
            using (var g = Graphics.FromImage(outp)) g.DrawImage(src, new Rectangle(0, 0, outp.Width, outp.Height), new Rectangle(l, t, outp.Width, outp.Height), GraphicsUnit.Pixel);
            return outp;
        }

        public static int UserIdleSeconds()
        {
            var info = new LASTINPUTINFO { cbSize = (uint)Marshal.SizeOf(typeof(LASTINPUTINFO)) };
            if (!N.GetLastInputInfo(ref info)) return -1;
            return (int)(unchecked(N.GetTickCount() - info.dwTime) / 1000);
        }
    }

    public static class Input
    {
        public static readonly object Lock = new object();
        static readonly int Size = Marshal.SizeOf(typeof(INPUT));

        static void Send(params INPUT[] items)
        {
            lock (Presence.Book) {
            var user = Presence.User();
            uint tick=N.GetTickCount();
            for(int n=0;n<items.Length;n++) {
                bool release;
                if(items[n].type==N.INPUT_KEYBOARD) { items[n].U.ki.time=tick; release=(items[n].U.ki.dwFlags & N.KEYEVENTF_KEYUP)!=0; }
                else { items[n].U.mi.time=tick; release=(items[n].U.mi.dwFlags & (N.MOUSEEVENTF_LEFTUP|N.MOUSEEVENTF_RIGHTUP|N.MOUSEEVENTF_MIDDLEUP))!=0; }
                if(!release && !Presence.Override && (bool)user["active"]) throw new UserError("user_active");
            }
            if (N.SendInput((uint)items.Length, items, Size) != items.Length)
                throw new UserError("Windows refused the input (error " + Marshal.GetLastWin32Error() + "); the desktop may be locked or a secure prompt is showing.");
            Presence.Book.Sent(tick);
            }
        }

        public static void MouseRaw(int dx, int dy, uint flags, uint data)
        {
            var i = new INPUT { type = N.INPUT_MOUSE };
            i.U.mi = new MOUSEINPUT { dx = dx, dy = dy, dwFlags = flags, mouseData = data };
            Send(i);
        }

        // Keys go as scan codes (what games read through raw input / DirectInput); Windows derives the virtual key.
        public static void Key(ushort vk, bool down)
        {
            uint sc = N.MapVirtualKey(vk, 4);
            var i = new INPUT { type = N.INPUT_KEYBOARD };
            bool extended = (sc & 0xFF00) == 0xE000 || (sc & 0xFF00) == 0xE100 || IsExtendedVk(vk);
            if (sc == 0) i.U.ki = new KEYBDINPUT { wVk = vk, dwFlags = down ? 0 : N.KEYEVENTF_KEYUP };
            else i.U.ki = new KEYBDINPUT { wScan = (ushort)(sc & 0xFF), dwFlags = N.KEYEVENTF_SCANCODE | (extended ? N.KEYEVENTF_EXTENDEDKEY : 0) | (down ? 0 : N.KEYEVENTF_KEYUP) };
            Send(i);
        }

        static bool IsExtendedVk(ushort vk)
        {
            switch (vk) { case 0x21: case 0x22: case 0x23: case 0x24: case 0x25: case 0x26: case 0x27: case 0x28: case 0x2D: case 0x2E: case 0x5B: case 0x5C: case 0x5D: case 0x6F: case 0xA3: case 0xA5: case 0x90: return true; }
            return false;
        }

        public static void Unicode(char c, bool down)
        {
            var i = new INPUT { type = N.INPUT_KEYBOARD };
            i.U.ki = new KEYBDINPUT { wScan = c, dwFlags = N.KEYEVENTF_UNICODE | (down ? 0 : N.KEYEVENTF_KEYUP) };
            Send(i);
        }

        static readonly Dictionary<string, ushort> Names = BuildNames();
        static Dictionary<string, ushort> BuildNames()
        {
            var d = new Dictionary<string, ushort>(StringComparer.OrdinalIgnoreCase) {
                {"ctrl",0xA2},{"control",0xA2},{"ctl",0xA2},{"control_l",0xA2},{"control_r",0xA3},{"shift",0xA0},{"shift_l",0xA0},{"shift_r",0xA1},
                {"alt",0xA4},{"alt_l",0xA4},{"alt_r",0xA5},{"altgr",0xA5},{"super",0x5B},{"win",0x5B},{"windows",0x5B},{"meta",0x5B},{"cmd",0x5B},{"super_l",0x5B},{"super_r",0x5C},
                {"return",0x0D},{"enter",0x0D},{"escape",0x1B},{"esc",0x1B},{"tab",0x09},{"space",0x20},{"spacebar",0x20},{"backspace",0x08},{"delete",0x2E},{"del",0x2E},
                {"insert",0x2D},{"home",0x24},{"end",0x23},{"page_up",0x21},{"pageup",0x21},{"prior",0x21},{"page_down",0x22},{"pagedown",0x22},{"next",0x22},
                {"left",0x25},{"up",0x26},{"right",0x27},{"down",0x28},{"arrowleft",0x25},{"arrowup",0x26},{"arrowright",0x27},{"arrowdown",0x28},
                {"print",0x2C},{"printscreen",0x2C},{"pause",0x13},{"caps_lock",0x14},{"capslock",0x14},{"num_lock",0x90},{"scroll_lock",0x91},{"menu",0x5D},{"apps",0x5D},
                {"minus",0xBD},{"equal",0xBB},{"comma",0xBC},{"period",0xBE},{"slash",0xBF},{"semicolon",0xBA},{"apostrophe",0xDE},
                {"bracketleft",0xDB},{"backslash",0xDC},{"bracketright",0xDD},{"grave",0xC0},{"plus",0xBB},
                {"kp_add",0x6B},{"kp_subtract",0x6D},{"kp_multiply",0x6A},{"kp_divide",0x6F},{"kp_decimal",0x6E},{"kp_enter",0x0D},
            };
            for (int i = 1; i <= 24; i++) d["f" + i] = (ushort)(0x6F + i);
            for (int i = 0; i <= 9; i++) d["kp_" + i] = (ushort)(0x60 + i);
            foreach(var pair in J.Obj((Dictionary<string,object>)J.Parse(SharedKeys.Json),"aliases"))
                foreach(string alias in (object[])pair.Value) d[alias]=d[pair.Key];
            return d;
        }

        // "ctrl+shift+Escape", "Return", "a", "A" (shift+a), "ArrowUp", "F5", "super+r"; parts may also be separated by spaces.
        public static List<ushort> Chord(string chord)
        {
            if (string.IsNullOrEmpty(chord) || chord.Trim().Length == 0) throw new UserError("Empty key chord");
            var keys = new List<ushort>();
            string c0 = System.Text.RegularExpressions.Regex.Replace(chord.Trim(),@"\bpage\s+(up|down)\b","Page_$1",
                System.Text.RegularExpressions.RegexOptions.IgnoreCase);
            List<string> parts;
            if (c0 == "+") parts = new List<string> { "+" };
            else if (c0.EndsWith("++")) { parts = c0.Substring(0, c0.Length - 2).Split(new[] { '+', ' ' }, StringSplitOptions.RemoveEmptyEntries).ToList(); parts.Add("+"); }
            else parts = c0.Split(new[] { '+', ' ' }, StringSplitOptions.RemoveEmptyEntries).ToList();
            if (parts.Count == 0) throw new UserError("Bad key chord: " + chord);
            foreach (string p in parts)
            {
                ushort vk;
                if (Names.TryGetValue(p, out vk)) { keys.Add(vk); continue; }
                if (p.Length == 1)
                {
                    char c = p[0];
                    if (c >= 'a' && c <= 'z') { keys.Add((ushort)char.ToUpperInvariant(c)); continue; }
                    if (c >= '0' && c <= '9') { keys.Add(c); continue; }
                    short s = N.VkKeyScan(c);
                    if (s == -1) throw new UserError("No key for '" + p + "' on this keyboard layout; use type_text for characters");
                    if ((s & 0x100) != 0) keys.Add(0xA0);
                    if ((s & 0x200) != 0) keys.Add(0xA2);
                    if ((s & 0x400) != 0) keys.Add(0xA4);
                    keys.Add((ushort)(s & 0xFF));
                    continue;
                }
                throw new UserError("Unknown key name '" + p + "' in '" + chord + "' (names: Return, Escape, Tab, space, BackSpace, Delete, Home, End, Page_Up, Page_Down, Left/Up/Right/Down or ArrowUp style, F1-F24, ctrl, shift, alt, super/win, KP_0-KP_9)");
            }
            return keys;
        }

        // Presses a chord, holds it, releases in reverse order. guard() is checked before pressing and while holding.
        public static string PressChord(List<ushort> keys, int holdMs, Func<string> guard)
        {
            string stop = guard == null ? null : guard();
            if (stop != null) return stop;
            var down = new List<ushort>();
            try
            {
                foreach (var k in keys) { Key(k, true); down.Add(k); }
                var sw = Stopwatch.StartNew();
                while (sw.ElapsedMilliseconds < holdMs)
                {
                    Thread.Sleep((int)Math.Min(50, Math.Max(1, holdMs - sw.ElapsedMilliseconds)));
                    if (guard != null && holdMs > 100) { stop = guard(); if (stop != null) break; }
                }
            }
            finally { for (int i = down.Count - 1; i >= 0; i--) Key(down[i], false); }
            return stop;
        }

        public static void Button(string button, bool down)
        {
            uint f;
            switch (button ?? "left")
            {
                case "right": f = down ? N.MOUSEEVENTF_RIGHTDOWN : N.MOUSEEVENTF_RIGHTUP; break;
                case "middle": f = down ? N.MOUSEEVENTF_MIDDLEDOWN : N.MOUSEEVENTF_MIDDLEUP; break;
                case "left": f = down ? N.MOUSEEVENTF_LEFTDOWN : N.MOUSEEVENTF_LEFTUP; break;
                default: throw new UserError("mouse_button must be left, middle or right");
            }
            MouseRaw(0, 0, f, 0);
        }

        public static void MoveTo(double x, double y)
        {
            Desk.Refresh();
            if (x < 0 || y < 0 || x >= Desk.VW || y >= Desk.VH) throw new UserError("Point (" + x + "," + y + ") is outside the desktop (" + Desk.VW + "x" + Desk.VH + ")");
            MouseRaw((int)((x+0.5)*65536/Desk.VW),(int)((y+0.5)*65536/Desk.VH),N.MOUSEEVENTF_MOVE|0x8000|0x4000,0);
        }

        public static int[] Pointer() { POINT p; N.GetCursorPos(out p); return new[] { p.X - Desk.VX, p.Y - Desk.VY }; }
    }

    public class OcrWord { public string Text; public int Left, Top, Width, Height, Line; }
    public class OcrLine { public string Text; public List<OcrWord> Words = new List<OcrWord>(); public List<int> Starts = new List<int>(); }

    public static class Ocr
    {
        static OcrEngine engine;
        static readonly object gate = new object();

        static T Wait<T>(IAsyncOperation<T> op)
        {
            var sw = Stopwatch.StartNew();
            while (op.Status == AsyncStatus.Started) { if (sw.ElapsedMilliseconds > 20000) throw new UserError("Windows OCR timed out"); Thread.Sleep(2); }
            if (op.Status != AsyncStatus.Completed) throw new UserError("Windows OCR failed: " + op.Status);
            return op.GetResults();
        }

        public static string Language { get { lock (gate) return Engine().RecognizerLanguage.LanguageTag; } }

        static OcrEngine Engine()
        {
            if (engine == null) engine = OcrEngine.TryCreateFromUserProfileLanguages();
            if (engine == null) throw new UserError("Windows OCR has no recognizer for this user's languages (install an OCR language pack in Windows settings)");
            return engine;
        }

        // Lines and word boxes in the bitmap's own pixels. scale 2-3 enlarges first (nearest neighbour), boxes are scaled back.
        public static List<OcrLine> Read(Bitmap source, int scale)
        {
            scale = Math.Max(1, Math.Min(3, scale));
            Bitmap work = source;
            int max = (int)OcrEngine.MaxImageDimension;
            if (scale > 1 || source.Width > max || source.Height > max || source.Width < 40 || source.Height < 40)
            {
                double f = Math.Min(Math.Max(scale, Math.Max(40.0 / source.Width, 40.0 / source.Height)), Math.Min((double)max / source.Width, (double)max / source.Height));
                work = new Bitmap(Math.Max(1, (int)(source.Width * f)), Math.Max(1, (int)(source.Height * f)), PixelFormat.Format32bppRgb);
                // Scale 2: smooth (Windows OCR reads enlarged UI text best smoothed). Scale 3: nearest neighbour, for pixel fonts.
                using (var g = Graphics.FromImage(work))
                {
                    g.InterpolationMode = scale >= 3 ? InterpolationMode.NearestNeighbor : InterpolationMode.HighQualityBicubic;
                    g.PixelOffsetMode = scale >= 3 ? PixelOffsetMode.Half : PixelOffsetMode.HighQuality;
                    g.DrawImage(source, 0, 0, work.Width, work.Height);
                }
            }
            double back = (double)source.Width / work.Width;
            byte[] pixels;
            var data = work.LockBits(new Rectangle(0, 0, work.Width, work.Height), ImageLockMode.ReadOnly, PixelFormat.Format32bppArgb);
            try
            {
                pixels = new byte[work.Width * work.Height * 4];
                for (int y = 0; y < work.Height; y++) Marshal.Copy(data.Scan0 + y * data.Stride, pixels, y * work.Width * 4, work.Width * 4);
            }
            finally { work.UnlockBits(data); }
            int ww = work.Width, wh = work.Height;
            if (work != source) work.Dispose();
            OcrResult result;
            lock (gate)
            {
                var writer = new Windows.Storage.Streams.DataWriter();
                writer.WriteBytes(pixels);
                var bitmap = SoftwareBitmap.CreateCopyFromBuffer(writer.DetachBuffer(), BitmapPixelFormat.Bgra8, ww, wh);
                result = Wait(Engine().RecognizeAsync(bitmap));
            }
            var lines = new List<OcrLine>();
            int index = 0;
            foreach (var l in result.Lines)
            {
                var line = new OcrLine();
                var text = new StringBuilder();
                foreach (var w in l.Words)
                {
                    if (text.Length > 0) text.Append(' ');
                    line.Starts.Add(text.Length);
                    text.Append(w.Text);
                    var r = w.BoundingRect;
                    line.Words.Add(new OcrWord { Text = w.Text, Left = (int)(r.X * back), Top = (int)(r.Y * back), Width = (int)Math.Ceiling(r.Width * back), Height = (int)Math.Ceiling(r.Height * back), Line = index });
                }
                line.Text = text.ToString();
                lines.Add(line);
                index++;
            }
            return MergeRows(lines);
        }

        // Windows OCR often splits one visual line into several (around hyphens, digits, wide gaps). Pieces that share a row and
        // sit close together (gap under two text heights) are joined, left to right, so text and matches span the whole line.
        public static List<OcrLine> MergeRows(List<OcrLine> lines)
        {
            var items = lines.Where(l => l.Words.Count > 0).Select(l => Tuple.Create(l, Box(l.Words))).OrderBy(t => t.Item2[0]).ToList();
            var rows = new List<List<Tuple<OcrLine, int[]>>>();
            var boxes = new List<int[]>();
            foreach (var it in items)
            {
                int[] b = it.Item2; int h = b[3] - b[1];
                int found = -1;
                for (int i = 0; i < rows.Count; i++)
                {
                    int[] r = boxes[i]; int rh = r[3] - r[1];
                    int overlap = Math.Min(r[3], b[3]) - Math.Max(r[1], b[1]);
                    int gap = b[0] - r[2];
                    if (overlap >= 0.5 * Math.Min(h, rh) && gap >= -2 && gap < 2 * Math.Max(h, rh)) { found = i; break; }
                }
                if (found < 0) { rows.Add(new List<Tuple<OcrLine, int[]>> { it }); boxes.Add((int[])b.Clone()); }
                else { rows[found].Add(it); var r = boxes[found]; r[0] = Math.Min(r[0], b[0]); r[1] = Math.Min(r[1], b[1]); r[2] = Math.Max(r[2], b[2]); r[3] = Math.Max(r[3], b[3]); }
            }
            var order = Enumerable.Range(0, rows.Count).OrderBy(i => boxes[i][1]).ThenBy(i => boxes[i][0]).ToList();
            var outp = new List<OcrLine>();
            foreach (int i in order)
            {
                var line = new OcrLine();
                var text = new StringBuilder();
                foreach (var piece in rows[i])
                    foreach (var w in piece.Item1.Words)
                    {
                        if (text.Length > 0) text.Append(' ');
                        line.Starts.Add(text.Length);
                        text.Append(w.Text);
                        line.Words.Add(new OcrWord { Text = w.Text, Left = w.Left, Top = w.Top, Width = w.Width, Height = w.Height, Line = outp.Count });
                    }
                line.Text = text.ToString();
                outp.Add(line);
            }
            return outp;
        }

        public static string Joined(List<OcrLine> lines) { return string.Join("\n", lines.Select(l => l.Text)); }

        public static int[] Box(IEnumerable<OcrWord> words)
        {
            int l = int.MaxValue, t = int.MaxValue, r = int.MinValue, b = int.MinValue;
            foreach (var w in words) { l = Math.Min(l, w.Left); t = Math.Min(t, w.Top); r = Math.Max(r, w.Left + w.Width); b = Math.Max(b, w.Top + w.Height); }
            return l == int.MaxValue ? null : new[] { l, t, r, b };
        }

        // Look-alike folding for OCR misreads; keeps the length so indexes still map onto the original line.
        public static string Fold(string s)
        {
            var sb = new StringBuilder();
            foreach (char c in s.ToLowerInvariant())
            {
                char d = c;
                if (c == '0') d = 'o'; else if (c == '1' || c == 'l' || c == '|' || c == '!') d = 'i'; else if (c == '5') d = 's'; else if (c == '8') d = 'b';
                else if (c == '\u2019' || c == '`') d = '\'';
                sb.Append(d);
            }
            return sb.ToString();
        }

        static string Squash(string s) { return string.Join(" ", s.Split((char[])null, StringSplitOptions.RemoveEmptyEntries)); }

        // Index of query in text by mode (substring | whole_word | fuzzy), -1 if absent. len: matched length.
        public static int Find(string text, string query, string mode, double minRatio, out int len)
        {
            string hay = text, needle = Squash(query);
            len = needle.Length;
            if (needle.Length == 0) return -1;
            if (mode == "fuzzy")
            {
                hay = Fold(hay); needle = Fold(needle);
                int at = hay.IndexOf(needle, StringComparison.Ordinal);
                return at >= 0 ? at : FuzzyIndex(hay, needle, minRatio);
            }
            int from = 0;
            while (from <= hay.Length)
            {
                int at = hay.IndexOf(needle, from, StringComparison.OrdinalIgnoreCase);
                if (at < 0) return -1;
                if (mode != "whole_word") return at;
                bool left = at == 0 || !char.IsLetterOrDigit(hay[at - 1]), right = at + needle.Length >= hay.Length || !char.IsLetterOrDigit(hay[at + needle.Length]);
                if (left && right) return at;
                from = at + 1;
            }
            return -1;
        }

        public static double FuzzyRatio(string text, string query)
        {
            string hay = Fold(text), needle = Fold(Squash(query));
            if (needle.Length == 0 || hay.Length == 0) return 0;
            if (hay.Contains(needle)) return 1;
            double best = 0;
            for (int i = 0; i + Math.Max(1, needle.Length - 2) <= hay.Length; i++)
            {
                string window = hay.Substring(i, Math.Min(needle.Length, hay.Length - i));
                best = Math.Max(best, 1.0 - (double)Distance(window, needle) / Math.Max(window.Length, needle.Length));
            }
            return best;
        }

        // Matches query in each line. Returns (line, first word, last word) triples.
        public static List<Tuple<OcrLine, int, int>> Match(List<OcrLine> lines, string query, string mode, double minRatio)
        {
            var hits = new List<Tuple<OcrLine, int, int>>();
            foreach (var line in lines)
            {
                int len, at = Find(line.Text, query, mode ?? "substring", minRatio, out len);
                if (at < 0 || line.Words.Count == 0) continue;
                int first = -1, last = 0;
                for (int i = 0; i < line.Words.Count; i++)
                {
                    int s = line.Starts[i], e = s + line.Words[i].Text.Length;
                    if (first < 0 && e > at) first = i;
                    if (s < at + len) last = i;
                }
                if (first < 0) first = line.Words.Count - 1;
                hits.Add(Tuple.Create(line, first, Math.Max(first, last)));
            }
            return hits;
        }

        static int FuzzyIndex(string hay, string needle, double minRatio)
        {
            if (needle.Length == 0 || hay.Length == 0) return -1;
            int best = -1; double bestRatio = 0;
            for (int i = 0; i + Math.Max(1, needle.Length - 2) <= hay.Length; i++)
            {
                string window = hay.Substring(i, Math.Min(needle.Length, hay.Length - i));
                double ratio = 1.0 - (double)Distance(window, needle) / Math.Max(window.Length, needle.Length);
                if (ratio > bestRatio) { bestRatio = ratio; best = i; }
            }
            return bestRatio >= minRatio ? best : -1;
        }

        static int Distance(string a, string b)
        {
            var d = new int[a.Length + 1, b.Length + 1];
            for (int i = 0; i <= a.Length; i++) d[i, 0] = i;
            for (int j = 0; j <= b.Length; j++) d[0, j] = j;
            for (int i = 1; i <= a.Length; i++) for (int j = 1; j <= b.Length; j++)
                d[i, j] = Math.Min(Math.Min(d[i - 1, j] + 1, d[i, j - 1] + 1), d[i - 1, j - 1] + (a[i - 1] == b[j - 1] ? 0 : 1));
            return d[a.Length, b.Length];
        }
    }

    // Pictures on this machine: %LOCALAPPDATA%\aetherion-screens\computer-use, one ring of AETHERION_CACHE_BYTES (default 10 GB)
    // shared with a device-use folder, oldest evicted first: the same layout as the Linux drivers' ~/.cache/aetherion-screens (or AETHERION_CACHE).
    public static class Ring
    {
        public static string Root = Program.IsDev ? Path.Combine(Program.Home,"screens") :
            Environment.GetEnvironmentVariable("AETHERION_CACHE") ?? Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData), "aetherion-screens");
        public static long Limit = ParseLimit();
        static readonly object gate = new object();
        static List<FileInfo> index;
        static long total, counter;

        // The ring never lets its disk drop below this much free space (default 10 GB): these machines also hold WSL images and
        // host workspaces that must not run out of free space because of screenshots. AETHERION_MIN_FREE_BYTES overrides it.
        public static long MinFree = ParseEnv("AETHERION_MIN_FREE_BYTES", 10000000000L);
        static long ParseLimit() { return ParseEnv("AETHERION_CACHE_BYTES", 10000000000L); }
        static long ParseEnv(string name, long fallback) { long v; return long.TryParse(Environment.GetEnvironmentVariable(name), out v) && v >= 0 ? v : fallback; }

        public static void Reset(string root, long limit) { lock (gate) { Root = root; Limit = limit; index = null; } }

        static long FreeBytes()
        {
            try { return new DriveInfo(Path.GetPathRoot(Path.GetFullPath(Root))).AvailableFreeSpace; } catch (Exception) { return long.MaxValue; }
        }

        static void Scan()
        {
            index = new List<FileInfo>(); total = 0;
            foreach (var folder in new[] { "computer-use", "device-use" })
            {
                var d = new DirectoryInfo(Path.Combine(Root, folder));
                if (!d.Exists) continue;
                foreach (var f in d.GetFiles())
                {
                    string e = f.Extension.ToLowerInvariant();
                    if (e != ".png" && e != ".jpg" && e != ".jpeg" && e != ".webp" && e!=".mp4") continue;
                    index.Add(f); total += f.Length;
                }
            }
            index.Sort((a, b) => a.LastWriteTimeUtc.CompareTo(b.LastWriteTimeUtc));
        }

        static ImageCodecInfo jpegCodec;
        public static byte[] Jpeg(Bitmap bmp, long quality)
        {
            if (jpegCodec == null) jpegCodec = ImageCodecInfo.GetImageEncoders().First(c => c.MimeType == "image/jpeg");
            var p = new EncoderParameters(1); p.Param[0] = new EncoderParameter(System.Drawing.Imaging.Encoder.Quality, quality);
            using (var ms = new MemoryStream()) { bmp.Save(ms, jpegCodec, p); return ms.ToArray(); }
        }

        public static byte[] Png(Bitmap bmp) { using (var ms = new MemoryStream()) { bmp.Save(ms, ImageFormat.Png); return ms.ToArray(); } }

        // lossless: PNG (as the Linux driver's lossless WebP); otherwise JPEG 90 (its lossy WebP).
        public static string Store(Bitmap bmp, string kind, bool lossless)
        {
            byte[] data = lossless ? Png(bmp) : Jpeg(bmp, 90);
            return StoreBytes(data,kind,lossless?".png":".jpg");
        }
        public static string StoreBytes(byte[] data,string kind,string extension)
        {
            lock (gate)
            {
                if (index == null) Scan();
                long free = FreeBytes();
                long cap = free == long.MaxValue ? Limit : Math.Min(Limit, Math.Max(0, total + free - MinFree));
                if (data.Length > cap)
                    throw new UserError(data.Length > Limit ? "Picture larger than the cache limit" : "The disk holding " + Root + " is nearly full (" + (free / 1000000000) +
                        " GB free; the picture ring keeps " + (MinFree / 1000000000) + " GB free): picture not stored. Free space on that machine.");
                while (total + data.Length > cap && index.Count > 0)
                {
                    var old = index[0]; index.RemoveAt(0); total -= old.Length;
                    try { old.Delete(); } catch (IOException) { } catch (UnauthorizedAccessException) { }
                }
                string dir = Path.Combine(Root, "computer-use");
                Directory.CreateDirectory(dir);
                string path = Path.Combine(dir, "win-" + kind + "-" + DateTime.Now.ToString("yyyyMMdd-HHmmss-fff") + "-" + Interlocked.Increment(ref counter) + extension);
                File.WriteAllBytes(path, data);
                var fi = new FileInfo(path); index.Add(fi); total += fi.Length;
                return path;
            }
        }

        public static Dictionary<string, object> Usage()
        {
            lock (gate) { if (index == null) Scan(); return new Dictionary<string, object> { { "folder", Path.Combine(Root, "computer-use") }, { "bytes", total }, { "limit", Limit }, { "pictures", index.Count } }; }
        }

        public static Bitmap Fit(Bitmap bmp, int maxSide)
        {
            double f = Math.Min(1.0, (double)maxSide / Math.Max(bmp.Width, bmp.Height));
            if (f >= 1.0) return bmp;
            var work = new Bitmap(Math.Max(1, (int)Math.Round(bmp.Width * f)), Math.Max(1, (int)Math.Round(bmp.Height * f)), PixelFormat.Format32bppRgb);
            using (var g = Graphics.FromImage(work)) { g.InterpolationMode = InterpolationMode.HighQualityBicubic; g.PixelOffsetMode = PixelOffsetMode.HighQuality; g.DrawImage(bmp, 0, 0, work.Width, work.Height); }
            return work;
        }

        // Inline copy for the model: fits maxSide; PNG, or JPEG 88 when the PNG would be over 900 KB (as the Linux driver does).
        // jpegQuality > 0 forces JPEG (live frames, as the Linux live feed).
        public static Dictionary<string, object> Inline(Bitmap bmp, int maxSide, int jpegQuality, out int width, out int height)
        {
            Bitmap work = Fit(bmp, maxSide);
            try
            {
                width = work.Width; height = work.Height;
                string mime; byte[] data;
                if (jpegQuality > 0) { data = Jpeg(work, jpegQuality); mime = "image/jpeg"; }
                else if ((long)work.Width * work.Height > 1400000) { data = Jpeg(work, 88); mime = "image/jpeg"; }
                else
                {
                    data = Png(work); mime = "image/png";
                    if (data.Length > 900000) { data = Jpeg(work, 88); mime = "image/jpeg"; }
                }
                return new Dictionary<string, object> { { "type", "image" }, { "mimeType", mime }, { "data", Convert.ToBase64String(data) } };
            }
            finally { if (work != bmp) work.Dispose(); }
        }
    }

    // Small pictures for change detection.
    public class Thumb { public int W, H, SourceW, SourceH; public byte[] Px; }

    public static class Diff
    {
        // RGB thumbnail of the region (bitmap pixels), w x h samples (point sampling at cell centres).
        public static Thumb Sample(Bitmap bmp, int[] region, int w, int h)
        {
            int l = 0, t = 0, r = bmp.Width, b = bmp.Height;
            if (region != null) { l = Math.Max(0, region[0]); t = Math.Max(0, region[1]); r = Math.Min(bmp.Width, region[2]); b = Math.Min(bmp.Height, region[3]); }
            var th = new Thumb { W = w, H = h, SourceW = r - l, SourceH = b - t, Px = new byte[w * h * 3] };
            if (r <= l || b <= t) return th;
            var data = bmp.LockBits(new Rectangle(0, 0, bmp.Width, bmp.Height), ImageLockMode.ReadOnly, PixelFormat.Format32bppRgb);
            try
            {
                var row = new byte[data.Stride];
                for (int y = 0; y < h; y++)
                {
                    int sy = t + (int)((y + 0.5) * (b - t) / h);
                    Marshal.Copy(data.Scan0 + sy * data.Stride, row, 0, data.Stride);
                    for (int x = 0; x < w; x++)
                    {
                        int sx = l + (int)((x + 0.5) * (r - l) / w), o = sx * 4, d = (y * w + x) * 3;
                        th.Px[d] = row[o]; th.Px[d + 1] = row[o + 1]; th.Px[d + 2] = row[o + 2];
                    }
                }
                return th;
            }
            finally { bmp.UnlockBits(data); }
        }

        // A sample that keeps the aspect, at most 512 on its long side (the Linux driver's frame_sample).
        public static Thumb Frame(Bitmap bmp, int[] region)
        {
            int rw = region == null ? bmp.Width : region[2] - region[0], rh = region == null ? bmp.Height : region[3] - region[1];
            double f = Math.Min(1.0, 512.0 / Math.Max(rw, rh));
            return Sample(bmp, region, Math.Max(1, (int)(rw * f)), Math.Max(1, (int)(rh * f)));
        }

        // Linux frames_differ: a size change, or at least 4 samples where a channel moved by 24 or more.
        public static bool Differ(Thumb a, Thumb b)
        {
            if (a.SourceW != b.SourceW || a.SourceH != b.SourceH || a.W != b.W || a.H != b.H) return true;
            int[] counts = new int[3];
            for (int i = 0; i < a.Px.Length; i++) if (Math.Abs(a.Px[i] - b.Px[i]) >= 24) counts[i % 3]++;
            return counts.Max() >= 4;
        }

        // Linux visual_delta: largest per-channel mean difference, 0-1.
        public static double Delta(Thumb a, Thumb b)
        {
            if (a == null || b == null || a.Px.Length != b.Px.Length) return 1.0;
            long[] s = new long[3];
            for (int i = 0; i < a.Px.Length; i++) s[i % 3] += Math.Abs(a.Px[i] - b.Px[i]);
            return s.Max() / (255.0 * (a.Px.Length / 3));
        }

        // Bounding box (in region coordinates scaled to area) of samples that moved by 24 or more.
        public static int[] Bounds(Thumb a, Thumb b, int[] area)
        {
            if (a == null || b == null || a.Px.Length != b.Px.Length) return null;
            int l = int.MaxValue, t = int.MaxValue, r = -1, bt = -1;
            for (int y = 0; y < a.H; y++) for (int x = 0; x < a.W; x++)
            {
                int d = (y * a.W + x) * 3;
                if (Math.Abs(a.Px[d] - b.Px[d]) >= 24 || Math.Abs(a.Px[d + 1] - b.Px[d + 1]) >= 24 || Math.Abs(a.Px[d + 2] - b.Px[d + 2]) >= 24)
                { l = Math.Min(l, x); t = Math.Min(t, y); r = Math.Max(r, x + 1); bt = Math.Max(bt, y + 1); }
            }
            if (r < 0) return null;
            int w = area[2] - area[0], h = area[3] - area[1];
            return new[] { area[0] + l * w / a.W, area[1] + t * h / a.H, area[0] + (r * w + a.W - 1) / a.W, area[1] + (bt * h + a.H - 1) / a.H };
        }
    }
}

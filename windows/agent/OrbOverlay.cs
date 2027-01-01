// Copyright (c) 2026-2027 The Nimbus Project.
// SPDX-License-Identifier: AGPL-3.0-only
// Aetherion Orb + Purple Agent Cursor for Windows (matches Linux linux/make_cursor.py
// and desktop/extension/extension.js: #a855f7 purple, #d8b4fe lavender glow, 54px bottom-right orb + arrow/ibeam/hand cursors).
// - Layered click-through topmost window with WS_EX_TRANSPARENT | WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW (never takes focus or blocks clicks)
// - WDA_EXCLUDEFROMCAPTURE (0x11) so screenshots and OCR never see the orb while humans watching the display see it clearly
// - Guaranteed system cursor restore (SPI_SETCURSORS) on idle timeout, Stop/cancel, session disconnect, and ProcessExit
using System;
using System.Diagnostics;
using System.Drawing;
using System.Drawing.Drawing2D;
using System.Drawing.Imaging;
using System.IO.MemoryMappedFiles;
using System.Runtime.InteropServices;
using System.Threading;

namespace AetherionWinCU
{
    public static class OrbOverlay
    {
        // Exact Linux AetherionOrb palette (make_cursor.py & stylesheet.css)
        static readonly Color Purple = Color.FromArgb(255, 0xA8, 0x55, 0xF7);
        static readonly Color Lavender = Color.FromArgb(255, 0xD8, 0xB4, 0xFE);

        const int CanvasSize = 96;      // 54px orb + 21px soft violet glow margin on each side
        const int OrbDiameter = 54;
        const int OrbMargin = 86;       // matches extension.js: monitor.width - 86, monitor.height - 86

        const int WS_POPUP = unchecked((int)0x80000000);
        const int WS_EX_LAYERED = 0x00080000;
        const int WS_EX_TRANSPARENT = 0x00000020;
        const int WS_EX_TOPMOST = 0x00000008;
        const int WS_EX_TOOLWINDOW = 0x00000080;
        const int WS_EX_NOACTIVATE = 0x08000000;
        const int SW_SHOWNOACTIVATE = 4;
        const int SW_HIDE = 0;
        const uint WDA_EXCLUDEFROMCAPTURE = 0x00000011;
        const byte AC_SRC_OVER = 0x00;
        const byte AC_SRC_ALPHA = 0x01;
        const uint ULW_ALPHA = 0x00000002;
        const uint SPI_SETCURSORS = 0x0057;
        const uint OCR_NORMAL = 32512;
        const uint OCR_IBEAM = 32513;
        const uint OCR_HAND = 32649;
        const int SM_CXSCREEN = 0;
        const int SM_CYSCREEN = 1;
        const uint WM_APP_UPDATE = 0x8001;
        const uint WM_TIMER = 0x0113;

        [StructLayout(LayoutKind.Sequential)] struct POINT { public int X, Y; }
        [StructLayout(LayoutKind.Sequential)] struct SIZE { public int cx, cy; }
        [StructLayout(LayoutKind.Sequential, Pack = 1)] struct BLENDFUNCTION { public byte BlendOp, BlendFlags, SourceConstantAlpha, AlphaFormat; }
        [StructLayout(LayoutKind.Sequential)] struct ICONINFO { public bool fIcon; public int xHotspot, yHotspot; public IntPtr hbmMask, hbmColor; }
        [StructLayout(LayoutKind.Sequential)] struct MSG { public IntPtr hwnd; public uint message; public IntPtr wParam, lParam; public uint time; public POINT pt; }
        [StructLayout(LayoutKind.Sequential, CharSet = CharSet.Unicode)]
        struct WNDCLASSEX
        {
            public uint cbSize, style;
            public WndProc lpfnWndProc;
            public int cbClsExtra, cbWndExtra;
            public IntPtr hInstance, hIcon, hCursor, hbrBackground;
            public string lpszMenuName, lpszClassName;
            public IntPtr hIconSm;
        }
        delegate IntPtr WndProc(IntPtr hWnd, uint msg, IntPtr wParam, IntPtr lParam);

        [DllImport("user32.dll", CharSet = CharSet.Unicode, SetLastError = true)] static extern ushort RegisterClassEx(ref WNDCLASSEX wc);
        [DllImport("user32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
        static extern IntPtr CreateWindowEx(int exStyle, string cls, string title, int style, int x, int y, int w, int h,
            IntPtr parent, IntPtr menu, IntPtr inst, IntPtr param);
        [DllImport("user32.dll")] static extern IntPtr DefWindowProc(IntPtr hWnd, uint msg, IntPtr wParam, IntPtr lParam);
        [DllImport("user32.dll")] static extern bool ShowWindow(IntPtr hWnd, int cmd);
        [DllImport("user32.dll")] static extern bool PostMessage(IntPtr hWnd, uint msg, IntPtr wParam, IntPtr lParam);
        [DllImport("user32.dll")] static extern int GetMessage(out MSG msg, IntPtr hWnd, uint min, uint max);
        [DllImport("user32.dll")] static extern bool TranslateMessage(ref MSG msg);
        [DllImport("user32.dll")] static extern IntPtr DispatchMessage(ref MSG msg);
        [DllImport("user32.dll")] static extern UIntPtr SetTimer(IntPtr hWnd, UIntPtr id, uint ms, IntPtr proc);
        [DllImport("user32.dll")] static extern bool UpdateLayeredWindow(IntPtr hwnd, IntPtr hdcDst, ref POINT pptDst, ref SIZE psize,
            IntPtr hdcSrc, ref POINT pptSrc, int crKey, ref BLENDFUNCTION pblend, uint dwFlags);
        [DllImport("user32.dll")] static extern bool SetWindowDisplayAffinity(IntPtr hWnd, uint dwAffinity);
        [DllImport("user32.dll")] static extern int GetSystemMetrics(int idx);
        [DllImport("user32.dll")] static extern IntPtr GetDC(IntPtr hWnd);
        [DllImport("user32.dll")] static extern int ReleaseDC(IntPtr hWnd, IntPtr hDC);
        [DllImport("gdi32.dll")] static extern IntPtr CreateCompatibleDC(IntPtr hDC);
        [DllImport("gdi32.dll")] static extern bool DeleteDC(IntPtr hDC);
        [DllImport("gdi32.dll")] static extern IntPtr SelectObject(IntPtr hDC, IntPtr hObj);
        [DllImport("gdi32.dll")] static extern bool DeleteObject(IntPtr hObj);
        [DllImport("user32.dll")] static extern IntPtr CreateIconIndirect(ref ICONINFO info);
        [DllImport("user32.dll")] static extern bool DestroyIcon(IntPtr hIcon);
        [DllImport("user32.dll")] static extern bool SetSystemCursor(IntPtr hcur, uint id);
        [DllImport("user32.dll")] static extern bool SystemParametersInfo(uint uiAction, uint uiParam, IntPtr pvParam, uint fWinIni);
        [DllImport("kernel32.dll", CharSet = CharSet.Unicode)] static extern IntPtr GetModuleHandle(string name);

        static readonly object Gate = new object();
        static bool Started;
        static IntPtr OrbHwnd;
        static WndProc KeepWndProc;
        static Bitmap OrbBitmap;
        static int ActiveInputs;
        static bool CursorActive;
        static long HoldUntilMs;
        static long FadeStartMs;
        static bool Visible;
        static byte LastAlpha;
        static readonly int MyPid = Process.GetCurrentProcess().Id;
        static MemoryMappedFile SharedOwners;
        static Mutex SharedLease;
        const int OwnerSlots = 8;

        static void EnsureSharedLease()
        {
            if (SharedOwners != null && SharedLease != null) return;
            try
            {
                if (SharedLease == null) SharedLease = new Mutex(false, "Local\\AetherionOrbCursorLease");
                if (SharedOwners == null) SharedOwners = MemoryMappedFile.CreateOrOpen("Local\\AetherionOrbCursorOwners", OwnerSlots * 4);
            }
            catch (Exception e) { Log.Write("orb shared lease init: " + e.Message); }
        }

        static bool IsPidAlive(int pid)
        {
            if (pid <= 0) return false;
            if (pid == MyPid) return true;
            try
            {
                using (var p = Process.GetProcessById(pid)) return !p.HasExited;
            }
            catch { return false; }
        }

        // Cross-process cursor ownership table: purple cursor turns on for first active agent in the desktop
        // session and restores ONLY when the last live agent releases it (dead PIDs auto-pruned).
        static void AcquireSharedCursor()
        {
            EnsureSharedLease();
            if (SharedLease == null || SharedOwners == null) { ApplyPurpleCursors(); return; }
            bool taken = false;
            try
            {
                try { taken = SharedLease.WaitOne(1500); }
                catch (AbandonedMutexException) { taken = true; }
                if (!taken) return;

                int liveBefore = 0;
                bool already = false;
                int freeIdx = -1;
                using (var acc = SharedOwners.CreateViewAccessor(0, OwnerSlots * 4))
                {
                    for (int i = 0; i < OwnerSlots; i++)
                    {
                        int pid = acc.ReadInt32(i * 4);
                        if (pid != 0 && !IsPidAlive(pid)) { acc.Write(i * 4, 0); pid = 0; }
                        if (pid == MyPid) already = true;
                        if (pid != 0) liveBefore++;
                        else if (freeIdx < 0) freeIdx = i;
                    }
                    if (!already && freeIdx >= 0) acc.Write(freeIdx * 4, MyPid);
                }
                if (liveBefore == 0) ApplyPurpleCursors();
            }
            catch (Exception e) { Log.Write("orb acquire shared: " + e.Message); }
            finally { if (taken) try { SharedLease.ReleaseMutex(); } catch { } }
        }

        static void ReleaseSharedCursor()
        {
            EnsureSharedLease();
            if (SharedLease == null || SharedOwners == null) { RestoreSystemCursors(); return; }
            bool taken = false;
            try
            {
                try { taken = SharedLease.WaitOne(1500); }
                catch (AbandonedMutexException) { taken = true; }
                if (!taken) return;

                int liveAfter = 0;
                using (var acc = SharedOwners.CreateViewAccessor(0, OwnerSlots * 4))
                {
                    for (int i = 0; i < OwnerSlots; i++)
                    {
                        int pid = acc.ReadInt32(i * 4);
                        if (pid == MyPid || (pid != 0 && !IsPidAlive(pid))) { acc.Write(i * 4, 0); pid = 0; }
                        if (pid != 0) liveAfter++;
                    }
                }
                if (liveAfter == 0) RestoreSystemCursors();
            }
            catch (Exception e) { Log.Write("orb release shared: " + e.Message); }
            finally { if (taken) try { SharedLease.ReleaseMutex(); } catch { } }
        }

        public static void Init()
        {
            lock (Gate)
            {
                if (Started) return;
                Started = true;
            }
            AppDomain.CurrentDomain.ProcessExit += (_, __) => { try { ClearNow(); } catch { } };
            var t = new Thread(UiThread) { IsBackground = true, Name = "AetherionOrbUI" };
            t.SetApartmentState(ApartmentState.STA);
            t.Start();
        }

        public static void PulseCapture()
        {
            if (!Started) return;
            long now = J.Mono();
            lock (Gate)
            {
                long target = now + 900;
                if (target > HoldUntilMs) HoldUntilMs = target;
                FadeStartMs = HoldUntilMs;
            }
            NotifyUi();
        }

        public static void BeginInput()
        {
            if (!Started) return;
            long now = J.Mono();
            bool applyCur = false;
            lock (Gate)
            {
                ActiveInputs++;
                long target = now + 1800;
                if (target > HoldUntilMs) HoldUntilMs = target;
                FadeStartMs = HoldUntilMs;
                if (!CursorActive)
                {
                    CursorActive = true;
                    applyCur = true;
                }
            }
            if (applyCur) AcquireSharedCursor();
            NotifyUi();
        }

        public static void EndInput()
        {
            if (!Started) return;
            long now = J.Mono();
            lock (Gate)
            {
                if (ActiveInputs > 0) ActiveInputs--;
                if (ActiveInputs == 0)
                {
                    HoldUntilMs = now + 1400;
                    FadeStartMs = HoldUntilMs;
                }
            }
            NotifyUi();
        }

        public static void ClearNow()
        {
            bool restoreCur = false;
            lock (Gate)
            {
                ActiveInputs = 0;
                HoldUntilMs = 0;
                FadeStartMs = 0;
                if (CursorActive)
                {
                    CursorActive = false;
                    restoreCur = true;
                }
            }
            if (restoreCur) ReleaseSharedCursor();
            NotifyUi();
        }

        static void NotifyUi()
        {
            IntPtr h = OrbHwnd;
            if (h != IntPtr.Zero) PostMessage(h, WM_APP_UPDATE, IntPtr.Zero, IntPtr.Zero);
        }

        static void UiThread()
        {
            try
            {
                OrbBitmap = RenderOrbBitmap();
                KeepWndProc = HandleWndProc;
                string cls = "AetherionOrbOverlay_" + Guid.NewGuid().ToString("N");
                var wc = new WNDCLASSEX
                {
                    cbSize = (uint)Marshal.SizeOf(typeof(WNDCLASSEX)),
                    lpfnWndProc = KeepWndProc,
                    hInstance = GetModuleHandle(null),
                    lpszClassName = cls
                };
                if (RegisterClassEx(ref wc) == 0) return;

                IntPtr h = CreateWindowEx(
                    WS_EX_LAYERED | WS_EX_TRANSPARENT | WS_EX_TOPMOST | WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE,
                    cls, "", WS_POPUP, 0, 0, CanvasSize, CanvasSize,
                    IntPtr.Zero, IntPtr.Zero, wc.hInstance, IntPtr.Zero);
                if (h == IntPtr.Zero) return;

                // Keep orb invisible to DXGI/GDI screenshots while vividly visible on the physical monitor
                SetWindowDisplayAffinity(h, WDA_EXCLUDEFROMCAPTURE);
                OrbHwnd = h;
                SetTimer(h, (UIntPtr)1, 33, IntPtr.Zero);

                MSG msg;
                while (GetMessage(out msg, IntPtr.Zero, 0, 0) > 0)
                {
                    TranslateMessage(ref msg);
                    DispatchMessage(ref msg);
                }
            }
            catch (Exception e) { Log.Write("orb ui: " + e.Message); }
        }

        static IntPtr HandleWndProc(IntPtr hWnd, uint msg, IntPtr wParam, IntPtr lParam)
        {
            if (msg == WM_APP_UPDATE || msg == WM_TIMER)
            {
                TickOrb(hWnd);
                return IntPtr.Zero;
            }
            return DefWindowProc(hWnd, msg, wParam, lParam);
        }

        static void TickOrb(IntPtr hWnd)
        {
            long now = J.Mono();
            int active;
            long hold, fade;
            bool restoreCur = false;
            lock (Gate)
            {
                active = ActiveInputs;
                hold = HoldUntilMs;
                fade = FadeStartMs;
                if (active == 0 && CursorActive && hold > 0 && now >= hold)
                {
                    CursorActive = false;
                    restoreCur = true;
                }
            }
            if (restoreCur) ReleaseSharedCursor();

            byte alpha = 0;
            if (active > 0)
            {
                // Subtle breathing pulse while an agent is actively operating
                double wave = 0.88 + 0.12 * Math.Sin(now / 260.0);
                alpha = (byte)Math.Round(255.0 * wave);
            }
            else if (hold > 0)
            {
                if (now < hold) alpha = 255;
                else
                {
                    long elapsed = now - fade;
                    if (elapsed < 240) alpha = (byte)Math.Max(0, Math.Round(255.0 * (1.0 - elapsed / 240.0)));
                    else alpha = 0;
                }
            }

            if (alpha == 0)
            {
                if (Visible)
                {
                    ShowWindow(hWnd, SW_HIDE);
                    Visible = false;
                    LastAlpha = 0;
                }
                return;
            }

            if (!Visible || Math.Abs(alpha - LastAlpha) >= 3)
            {
                PaintLayered(hWnd, OrbBitmap, alpha);
                if (!Visible)
                {
                    ShowWindow(hWnd, SW_SHOWNOACTIVATE);
                    Visible = true;
                }
                LastAlpha = alpha;
            }
        }

        static void PaintLayered(IntPtr hWnd, Bitmap bmp, byte alpha)
        {
            if (bmp == null) return;
            int sw = GetSystemMetrics(SM_CXSCREEN);
            int sh = GetSystemMetrics(SM_CYSCREEN);
            int pad = (CanvasSize - OrbDiameter) / 2;
            int x = Math.Max(0, sw - OrbMargin - pad);
            int y = Math.Max(0, sh - OrbMargin - pad);

            IntPtr screenDc = GetDC(IntPtr.Zero);
            IntPtr memDc = CreateCompatibleDC(screenDc);
            IntPtr hBmp = IntPtr.Zero;
            IntPtr old = IntPtr.Zero;
            try
            {
                hBmp = bmp.GetHbitmap(Color.FromArgb(0));
                old = SelectObject(memDc, hBmp);
                var dst = new POINT { X = x, Y = y };
                var sz = new SIZE { cx = bmp.Width, cy = bmp.Height };
                var src = new POINT { X = 0, Y = 0 };
                var blend = new BLENDFUNCTION { BlendOp = AC_SRC_OVER, BlendFlags = 0, SourceConstantAlpha = alpha, AlphaFormat = AC_SRC_ALPHA };
                UpdateLayeredWindow(hWnd, screenDc, ref dst, ref sz, memDc, ref src, 0, ref blend, ULW_ALPHA);
            }
            finally
            {
                if (old != IntPtr.Zero) SelectObject(memDc, old);
                if (hBmp != IntPtr.Zero) DeleteObject(hBmp);
                DeleteDC(memDc);
                ReleaseDC(IntPtr.Zero, screenDc);
            }
        }

        // Render 96x96 premultiplied ARGB bitmap: 54px #a855f7 orb + 2px #d8b4fe border + radial violet halo
        static Bitmap RenderOrbBitmap()
        {
            var bmp = new Bitmap(CanvasSize, CanvasSize, PixelFormat.Format32bppPArgb);
            using (var g = Graphics.FromImage(bmp))
            {
                g.SmoothingMode = SmoothingMode.AntiAlias;
                g.Clear(Color.Transparent);
                float c = CanvasSize * 0.5f;
                // Soft violet halo (matching box-shadow: 0 0 18px 6px rgba(168,85,247,0.85))
                using (var path = new GraphicsPath())
                {
                    path.AddEllipse(2, 2, CanvasSize - 4, CanvasSize - 4);
                    using (var pgb = new PathGradientBrush(path))
                    {
                        pgb.CenterPoint = new PointF(c, c);
                        pgb.CenterColor = Color.FromArgb(220, 0xA8, 0x55, 0xF7);
                        pgb.SurroundColors = new[] { Color.FromArgb(0, 0xA8, 0x55, 0xF7) };
                        pgb.FocusScales = new PointF(0.45f, 0.45f);
                        g.FillEllipse(pgb, 2, 2, CanvasSize - 4, CanvasSize - 4);
                    }
                }
                float r = OrbDiameter * 0.5f;
                using (var br = new SolidBrush(Purple))
                    g.FillEllipse(br, c - r, c - r, OrbDiameter, OrbDiameter);
                using (var pen = new Pen(Lavender, 2.2f))
                    g.DrawEllipse(pen, c - r + 1f, c - r + 1f, OrbDiameter - 2f, OrbDiameter - 2f);
            }
            return bmp;
        }

        // Build exact Linux AetherionOrb arrow / ibeam / hand cursors (make_cursor.py polygons & hotspots)
        static readonly PointF[] ArrowPoly = {
            new PointF(.19f,.15f), new PointF(.74f,.52f), new PointF(.53f,.54f), new PointF(.67f,.76f),
            new PointF(.56f,.83f), new PointF(.42f,.61f), new PointF(.29f,.77f)
        };
        static readonly PointF[] IbeamPoly = {
            new PointF(.31f,.20f), new PointF(.69f,.20f), new PointF(.69f,.27f), new PointF(.55f,.27f),
            new PointF(.55f,.73f), new PointF(.69f,.73f), new PointF(.69f,.80f), new PointF(.31f,.80f),
            new PointF(.31f,.73f), new PointF(.45f,.73f), new PointF(.45f,.27f), new PointF(.31f,.27f)
        };
        static readonly PointF[] HandPoly = {
            new PointF(.37f,.16f), new PointF(.45f,.16f), new PointF(.50f,.22f), new PointF(.50f,.43f),
            new PointF(.57f,.40f), new PointF(.75f,.48f), new PointF(.80f,.54f), new PointF(.77f,.67f),
            new PointF(.66f,.82f), new PointF(.44f,.82f), new PointF(.25f,.57f), new PointF(.25f,.50f),
            new PointF(.31f,.47f), new PointF(.37f,.53f)
        };

        static IntPtr BuildPurpleCursor(PointF[] normPoly, float hx, float hy, int size)
        {
            var pts = new PointF[normPoly.Length];
            for (int i = 0; i < normPoly.Length; i++)
                pts[i] = new PointF(normPoly[i].X * size, normPoly[i].Y * size);

            using (var colorBmp = new Bitmap(size, size, PixelFormat.Format32bppArgb))
            using (var maskBmp = new Bitmap(size, size, PixelFormat.Format1bppIndexed))
            {
                using (var g = Graphics.FromImage(colorBmp))
                {
                    g.SmoothingMode = SmoothingMode.AntiAlias;
                    g.Clear(Color.Transparent);
                    // Layered soft purple glow halo
                    for (int pass = 3; pass >= 1; pass--)
                    {
                        using (var pen = new Pen(Color.FromArgb(40 + (4 - pass) * 26, 0xA8, 0x55, 0xF7), pass * 3.2f) { LineJoin = LineJoin.Round })
                            g.DrawPolygon(pen, pts);
                    }
                    using (var br = new SolidBrush(Purple)) g.FillPolygon(br, pts);
                    using (var pen = new Pen(Lavender, Math.Max(1.6f, size * 0.042f)) { LineJoin = LineJoin.Round })
                        g.DrawPolygon(pen, pts);
                }

                IntPtr hColor = colorBmp.GetHbitmap(Color.FromArgb(0));
                IntPtr hMask = maskBmp.GetHbitmap();
                try
                {
                    var ii = new ICONINFO
                    {
                        fIcon = false,
                        xHotspot = (int)Math.Round(hx * size),
                        yHotspot = (int)Math.Round(hy * size),
                        hbmColor = hColor,
                        hbmMask = hMask
                    };
                    return CreateIconIndirect(ref ii);
                }
                finally
                {
                    DeleteObject(hColor);
                    DeleteObject(hMask);
                }
            }
        }

        static void ApplyPurpleCursors()
        {
            try
            {
                int sz = 48;
                IntPtr arrow = BuildPurpleCursor(ArrowPoly, .19f, .15f, sz);
                if (arrow != IntPtr.Zero && !SetSystemCursor(arrow, OCR_NORMAL)) DestroyIcon(arrow);
                IntPtr ibeam = BuildPurpleCursor(IbeamPoly, .50f, .50f, sz);
                if (ibeam != IntPtr.Zero && !SetSystemCursor(ibeam, OCR_IBEAM)) DestroyIcon(ibeam);
                IntPtr hand = BuildPurpleCursor(HandPoly, .37f, .16f, sz);
                if (hand != IntPtr.Zero && !SetSystemCursor(hand, OCR_HAND)) DestroyIcon(hand);
            }
            catch (Exception e) { Log.Write("orb cursor apply: " + e.Message); }
        }

        static void RestoreSystemCursors()
        {
            try { SystemParametersInfo(SPI_SETCURSORS, 0, IntPtr.Zero, 0); }
            catch (Exception e) { Log.Write("orb cursor restore: " + e.Message); }
        }
    }
}

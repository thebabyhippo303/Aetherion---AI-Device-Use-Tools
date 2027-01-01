// Copyright (c) 2026-2027 The Nimbus Project.
// SPDX-License-Identifier: AGPL-3.0-only
// The one-shot MCP tools: windows, screenshots, OCR, pointer and keyboard. Same names, arguments and result fields as the
// Linux driver (linux/server.py) wherever Windows allows.
using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.Drawing;
using System.Drawing.Imaging;
using System.IO;
using System.Linq;
using System.Text;
using System.Threading;
using System.Windows.Automation;

namespace AetherionWinCU
{
    public class Shot { public Bitmap Bmp; public Dictionary<string, object> Info; public string Path; public long Time; }

    public class Geo
    {
        public IntPtr H; public int[] Region; public List<int[]> Boxes = new List<int[]>(); public List<IntPtr> Ids = new List<IntPtr>();
        public Dictionary<string, object> Capture;
    }

    public static partial class Tools
    {
        public static readonly Dictionary<string, Dictionary<string, object>> Specs = new Dictionary<string, Dictionary<string, object>>();
        public static List<object> SpecList;
        public static readonly HashSet<string> Inline = new HashSet<string> { "app_screenshot", "get_screenshot", "act_and_observe", "read_popup",
            "read_visible_text", "turn_state", "app_click", "click", "press_keys", "hold_key", "repeat_key",
            "latest_frame", "burst_sheet", "await_event", "wait_for", "update_live_job", "live_job_status", "input_sequence", "track_probe","inspect_ui","zoom_ui","click_ui" };
        [ThreadStatic] public static Func<string> ExtraGuard;

        public static void Load()
        {
            string path = Path.Combine(AppDomain.CurrentDomain.BaseDirectory, "tools.json");
            var arr = J.Parse(File.ReadAllText(path)) as object[];
            Specs.Clear();
            SpecList = new List<object>();
            foreach (var o in arr) { var d = (Dictionary<string, object>)o; Specs[(string)d["name"]] = d; SpecList.Add(d); }
        }

        // ---- geometry and captures ----------------------------------------------------------------------------------------

        public static IntPtr Attached(Scope sc)
        {
            if (sc.Win == IntPtr.Zero) throw new UserError("Attach to a window first with list_windows and attach_window");
            return sc.Win;
        }

        // The process of each window ever attached, so a vanished window can point at its successor (a launcher handing off to an SDL
        // app, opens a new top-level window for each page: Terms -> birth year -> Library, seen 2026-11-21).
        static readonly System.Collections.Concurrent.ConcurrentDictionary<IntPtr, uint> attachedPid = new System.Collections.Concurrent.ConcurrentDictionary<IntPtr, uint>();
        public static void RememberPid(IntPtr h) { uint pid; N.GetWindowThreadProcessId(h, out pid); attachedPid[h] = pid; }

        public static Geo Geometry(IntPtr h)
        {
            if (!N.IsWindow(h))
            {
                uint pid; string next = "";
                if (attachedPid.TryGetValue(h, out pid) && pid != 0)
                {
                    var same = Desk.Windows().Where(w => w.Pid == pid).Select(w => w.Id + " \"" + w.Title + "\"").ToList();
                    if (same.Count > 0) next = " Its process now shows " + string.Join(", ", same) + ": attach_window to it to go on.";
                }
                throw new UserError("The attached window no longer exists; call list_windows and attach again." + next);
            }
            if (N.IsIconic(h)) throw new UserError("target_minimized");
            if (!N.IsWindowVisible(h) || Desk.Cloaked(h)) throw new UserError("The attached window is hidden (not visible, or on another virtual desktop)");
            Desk.Refresh();
            var g = new Geo { H = h };
            var main = Desk.Bounds(h);
            if (!Desk.Inside(main))
                throw new UserError("App coordinates require the window fully on the desktop: its frame [" + string.Join(", ", main) + "] exceeds the " + Desk.VW + "x" + Desk.VH +
                    " desktop; restore, maximize or move it fully on screen, then retry");
            g.Ids.Add(h); g.Boxes.Add(main);
            foreach (var p in Desk.Popups(h))
            {
                if (Desk.ClassOf(p) == "tooltips_class32") continue;
                var b = Desk.Bounds(p);
                int l = Math.Max(0, b[0]), t = Math.Max(0, b[1]), r = Math.Min(Desk.VW, b[2]), bt = Math.Min(Desk.VH, b[3]);
                if (r - l < 2 || bt - t < 2) continue;
                g.Ids.Add(p); g.Boxes.Add(new[] { l, t, r, bt });
            }
            g.Region = new[] { g.Boxes.Min(b => b[0]), g.Boxes.Min(b => b[1]), g.Boxes.Max(b => b[2]), g.Boxes.Max(b => b[3]) };
            g.Capture = J.D("window_id", Desk.IdOf(h), "region", g.Region);
            if (g.Ids.Count > 1)
                g.Capture["surfaces"] = g.Ids.Select((id, i) => (object)J.D("id", Desk.IdOf(id), "region", g.Boxes[i])).ToList();
            return g;
        }

        // The window's own content for a geometry, even where something covers it (PrintWindow of the main window and each popup).
        public static Bitmap RegionPrint(Geo g)
        {
            var outp = new Bitmap(g.Region[2] - g.Region[0], g.Region[3] - g.Region[1], PixelFormat.Format32bppRgb);
            using (var gr = Graphics.FromImage(outp))
            {
                gr.Clear(Color.Black);
                for (int i = 0; i < g.Ids.Count; i++)
                {
                    try { using (var part = Desk.PrintCapture(g.Ids[i], g.Boxes[i])) gr.DrawImageUnscaled(part, g.Boxes[i][0] - g.Region[0], g.Boxes[i][1] - g.Region[1]); }
                    catch (UserError) { if (i == 0) throw; }
                }
            }
            return outp;
        }

        static Bitmap Mask(Bitmap raw, Geo g)
        {
            if (g.Boxes.Count < 2) return raw;
            var masked = new Bitmap(raw.Width, raw.Height, PixelFormat.Format32bppRgb);
            using (var gr = Graphics.FromImage(masked))
            {
                gr.Clear(Color.Black);
                foreach (var b in g.Boxes)
                {
                    var rect = new Rectangle(b[0] - g.Region[0], b[1] - g.Region[1], b[2] - b[0], b[3] - b[1]);
                    gr.DrawImage(raw, rect, rect, GraphicsUnit.Pixel);
                }
            }
            raw.Dispose();
            return masked;
        }

        public static Shot DesktopShot(int[] region, bool lossless, string kind)
        {
            Desk.Refresh();
            if (region != null && !Desk.Inside(region)) throw new UserError("region must be inside the desktop (" + Desk.VW + "x" + Desk.VH + "): left top right bottom");
            string source;
            var bmp = Desk.Capture(region, out source);
            long time = J.NowMs();
            string path = Ring.Store(bmp, kind, lossless);
            var info = J.D("filepath", path, "format", lossless ? "png" : "jpeg", "width", bmp.Width, "height", bmp.Height, "scale", Desk.PrimaryScale(), "source", source);
            if (region != null) { info["origin_x"] = region[0]; info["origin_y"] = region[1]; info["desktop_width"] = Desk.VW; info["desktop_height"] = Desk.VH; }
            else info["screens"] = Desk.Screens();
            DisplayNote(info, source, bmp);
            return new Shot { Bmp = bmp, Info = info, Path = path, Time = time };
        }

        // Capture only. No read path may raise the target.
        public static Shot AppShot(Scope sc, bool lossless)
        {
            IntPtr h = Attached(sc);
            for (int attempt = 0; ; attempt++)
            {
                var g = Geometry(h);
                double cov = Desk.Coverage(h, g.Boxes);
                bool obstructed = Presence.Covered(h).Count != 0 || cov < 0.999;
                Bitmap bmp; string source;
                if (!obstructed) bmp = Desk.Capture(g.Region, out source);
                else { bmp = RegionPrint(g); source = "printwindow"; }
                if (source != "printwindow" && AllBlack(bmp))
                {
                    // The screen is not being composed (display off or asleep); the window's own rendering still is.
                    Bitmap own = null;
                    try { own = RegionPrint(g); } catch (UserError) { }
                    if (own != null && !AllBlack(own)) { bmp.Dispose(); bmp = own; source = "printwindow"; }
                    else if (own != null) own.Dispose();
                }
                bmp = Mask(bmp, g);
                long time = J.NowMs();
                var again = Geometry(h);
                if (!again.Region.SequenceEqual(g.Region) || again.Ids.Count != g.Ids.Count)
                {
                    bmp.Dispose();
                    if (attempt < 2) continue;
                    throw new UserError("Attached window or popups changed during capture; retry when it is still");
                }
                string path = Ring.Store(bmp, "window", lossless);
                var info = J.D("filepath", path, "format", lossless ? "png" : "jpeg", "width", bmp.Width, "height", bmp.Height, "scale", Desk.PrimaryScale(),
                    "source", source, "coverage", Math.Round(cov, 3), "focused", Desk.OwnsForeground(h), "raised", false,
                    "origin_x", g.Region[0], "origin_y", g.Region[1], "capture", g.Capture);
                DisplayNote(info, source, bmp);
                if (source == "printwindow" && cov < 0.999) info["note"] = "Another window covers part of this one, so this is the window's own rendering (PrintWindow), not what the screen shows. Uncover it before clicking.";
                return new Shot { Bmp = bmp, Info = info, Path = path, Time = time };
            }
        }

        // DXGI gets no frames while the display sleeps; GDI then returns the last composed picture, which can be hours old.
        // An all-black screen picture: the display is off or asleep and nothing is composed.
        public static bool AllBlack(Bitmap bmp)
        {
            var data = bmp.LockBits(new Rectangle(0, 0, bmp.Width, bmp.Height), ImageLockMode.ReadOnly, PixelFormat.Format32bppRgb);
            try
            {
                int stepX = Math.Max(1, bmp.Width / 64), stepY = Math.Max(1, bmp.Height / 64);
                for (int y = 0; y < bmp.Height; y += stepY)
                    for (int x = 0; x < bmp.Width; x += stepX)
                    {
                        int px = System.Runtime.InteropServices.Marshal.ReadInt32(data.Scan0, y * data.Stride + x * 4);
                        if ((px & 0xFF) > 12 || ((px >> 8) & 0xFF) > 12 || ((px >> 16) & 0xFF) > 12) return false;
                    }
                return true;
            }
            finally { bmp.UnlockBits(data); }
        }

        static void DisplayNote(Dictionary<string, object> info, string source, Bitmap bmp)
        {
            if (source != "printwindow" && AllBlack(bmp))
            {
                info["display_note"] = "The picture is all black: the display is off or asleep, so Windows composes nothing to capture. Any input wakes it " +
                    "(nudge_pointer dx 0 dy 0 is the gentlest; it is headed input, so blocked inside configured quiet hours); take the picture again after about two seconds. " +
                    "app_screenshot of a window falls back to the window's own rendering (PrintWindow) meanwhile.";
                return;
            }
            string e = Dxgi.LastError;
            if (source == "gdi" && e != null && e.Contains("no frames"))
                info["display_note"] = "The display seems to be asleep: Windows is not composing new frames, so this picture may be stale (check the taskbar clock). Any input wakes it (nudge_pointer dx 0 dy 0 is the gentlest); take the picture again after about a second.";
        }

        internal static bool SameProofFrame(Geo a,Geo b)
        {
            return a.H==b.H && a.Region.SequenceEqual(b.Region) && a.Ids.SequenceEqual(b.Ids) &&
                a.Boxes.Count==b.Boxes.Count && a.Boxes.Zip(b.Boxes,(x,y)=>x.SequenceEqual(y)).All(eq=>eq);
        }

        // Input has already been checked for coverage. Use physical screen pixels,
        // not PrintWindow's app-dependent logical DPI or a cached duplication frame.
        static Shot ObserveShot(Scope sc, ref Geo fixedFrame)
        {
            if(sc.Win==IntPtr.Zero && fixedFrame==null) return DesktopShot(null,true,"observe");
            Desk.RequireUnlocked();
            IntPtr prior=N.SetThreadDpiAwarenessContext(new IntPtr(-4));
            if(prior==IntPtr.Zero) throw new UserError("Cannot select physical pixel coordinates for proof");
            try {
                var g=Geometry(Attached(sc));
                if(fixedFrame==null) fixedFrame=g;
                if(!SameProofFrame(fixedFrame,g)) throw new UserError("Window crop changed between proof captures");
                if(Presence.Covered(g.H).Count!=0) throw new UserError("target_covered");
                var bmp=Mask(Desk.CaptureGdi(fixedFrame.Region),g);
                long time=J.NowMs();
                try {
                    if(!SameProofFrame(fixedFrame,Geometry(g.H))) throw new UserError("Window crop changed during proof capture");
                    if(Presence.Covered(g.H).Count!=0) throw new UserError("target_covered");
                    string path=Ring.Store(bmp,"window",true);
                    var info=J.D("filepath",path,"format","png","width",bmp.Width,"height",bmp.Height,"scale",Desk.PrimaryScale(),
                        "source","gdi","coverage",1.0,"focused",Desk.OwnsForeground(g.H),"raised",false,
                        "origin_x",g.Region[0],"origin_y",g.Region[1],"capture",g.Capture);
                    return new Shot { Bmp=bmp,Info=info,Path=path,Time=time };
                } catch { bmp.Dispose(); throw; }
            } finally { N.SetThreadDpiAwarenessContext(prior); }
        }

        // ---- input helpers --------------------------------------------------------------------------------------------------

        internal static List<Dictionary<string,object>> BroadcastEach(IEnumerable<string> ids,Action<string,Dictionary<string,object>> send,out string stop)
        {
            var rows=new List<Dictionary<string,object>>(); stop=null;
            foreach(var id in ids) {
                var row=J.D("window_id",id,"sent",0); rows.Add(row);
                try { send(id,row); }
                catch(UserError e) {
                    row["error"]=e.Message;
                    if(e.Message=="user_active") { stop=e.Message; break; }
                }
            }
            return rows;
        }

        public static Win Target(Scope sc,bool raiseForBroadcast=false)
        {
            IntPtr h = Attached(sc);
            Geometry(h);
            if (!Desk.Focus(h,raiseForBroadcast) && !Desk.OwnsForeground(h))
                throw new UserError("Attached window could not be brought to the foreground (Windows refused); no input sent. Click it once with the desktop click tool after detaching, or check for a modal dialog.");
            return Desk.Describe(h);
        }

        public static Func<string> FocusGuard(Scope sc)
        {
            IntPtr h = sc.Win;
            Func<string> extra = ExtraGuard;
            return () =>
            {
                string blocked=Presence.Stop(h); if(blocked!=null) return blocked;
                if (h != IntPtr.Zero && !Desk.OwnsForeground(h)) return "focus_lost";
                return extra == null ? null : extra();
            };
        }

        static void ElevationWarning(Dictionary<string, object> result, IntPtr h)
        {
            if (h == IntPtr.Zero) return;
            uint pid; N.GetWindowThreadProcessId(h, out pid);
            if (Equals(Desk.Elevated(pid), true))
                result["warning"] = "The target runs elevated (as administrator). Windows silently drops input from this non-elevated agent into it (UIPI).";
        }

        public static Dictionary<string, object> ClickAt(double x, double y, string button, int count, long? deadline, IntPtr owner)
        {
            if (J.Left(deadline) <= 0) return J.D("clicks_sent", 0, "stop_reason", "deadline", "delivery", "not_dispatched");
            if (button != "left" && button != "right" && button != "middle") throw new UserError("mouse_button must be left, middle or right");
            Desk.RequireUnlocked();
            Presence.Require(Presence.Stop(owner));
            Input.MoveTo(x, y);
            Thread.Sleep(40);
            int sent = 0; string reason = "completed", err = null;
            var guard = ExtraGuard;
            for (int i = 0; i < Math.Max(1, count); i++)
            {
                string blocked=Presence.Stop(owner); if(blocked!=null) { reason=blocked; break; }
                if (owner != IntPtr.Zero && !Desk.OwnsForeground(owner)) { reason = "focus_lost"; break; }
                if (guard != null) { string g = guard(); if (g != null) { reason = g; break; } }
                if (J.Left(deadline) <= 0) { reason = "deadline"; break; }
                try { Input.Button(button, true); Thread.Sleep(35); Input.Button(button, false); }
                catch (UserError e) { reason = e.Message=="user_active" ? e.Message : "input_error"; err = e.Message; break; }
                sent++;
                if (i + 1 < count) Thread.Sleep(70);
            }
            var result = J.D("x", x, "y", y, "button", button, "count", count, "scale", Desk.PrimaryScale(), "input", "sendinput",
                "clicks_sent", sent, "stop_reason", reason, "delivery", sent > 0 ? "dispatched" : (reason == "input_error" ? "unknown" : "not_dispatched"),
                "application_received", null);
            if (err != null) result["input_error"] = err;
            ElevationWarning(result, Desk.Root(N.WindowFromPoint(new POINT { X = Desk.VX + (int)x, Y = Desk.VY + (int)y })));
            return result;
        }

        static Dictionary<string, object> AppClick(Scope sc, double x, double y, Dictionary<string, object> capture, string button, int count, long? deadline)
        {
            if (J.Left(deadline) <= 0) return J.D("clicks_sent", 0, "stop_reason", "deadline", "delivery", "not_dispatched");
            if (capture == null) throw new UserError("capture is required: pass the capture object of the last app_screenshot unchanged");
            Target(sc);
            var g = Geometry(sc.Win);
            if (J.Str(capture, "window_id", "") != Desk.IdOf(sc.Win) || !J.SameRegion(g.Region, capture.ContainsKey("region") ? capture["region"] : null))
                throw new UserError("Window or bounds changed since capture; take another app screenshot");
            int px = g.Region[0] + (int)Math.Floor(x), py = g.Region[1] + (int)Math.Floor(y);
            if (!g.Boxes.Any(b => b[0] <= px && px < b[2] && b[1] <= py && py < b[3])) throw new UserError("Click is outside the app screenshot");
            if (!Desk.PointBelongs(sc.Win, px, py)) throw new UserError("Another window covers that point of the attached window; no input sent. Take another app screenshot.");
            var r = ClickAt(px, py, button, count, deadline, sc.Win);
            r["window_id"] = Desk.IdOf(sc.Win); r["image_x"] = x; r["image_y"] = y;
            r["frame_box"]=g.Region;
            ElevationWarning(r, sc.Win);
            return r;
        }

        public static Dictionary<string, object> AppClickPublic(Scope sc, double x, double y, Dictionary<string, object> capture, string button, int count, long? deadline)
        {
            return AppClick(sc, x, y, capture, button, count, deadline);
        }

        static bool OcrHas(Bitmap bmp, int[] region, string text, int scale)
        {
            Bitmap work = region == null ? bmp : Desk.Crop(bmp, region);
            try { return Ocr.Match(Ocr.Read(work, scale), text, "substring", 0.72).Count > 0; }
            finally { if (work != bmp) work.Dispose(); }
        }

        public static Dictionary<string, object> PressKeys(Scope sc, List<string> keys, double holdMs, double gapMs, long? deadline, int[] region, string expect, string stopOn, int ocrScale, bool mayFocus=true)
        {
            if (keys == null || keys.Count < 1 || keys.Count > 32) throw new UserError("provide 1 to 32 key chords");
            if (holdMs < 0 || gapMs < 0) throw new UserError("hold_ms and gap_ms must be non-negative numbers");
            if (holdMs > 500) throw new UserError("hold_ms is at most 500 in a batch; use hold_key for a longer hold (up to 5000 ms)");
            if (gapMs > 2000) throw new UserError("gap_ms is at most 2000; for a longer pause between keys send two batches");
            var chords = keys.Select(Input.Chord).ToList();
            foreach (var t in new[] { expect, stopOn }) if (t != null && t.Trim().Length == 0) throw new UserError("text checks require nonempty text");
            if (ocrScale < 1 || ocrScale > 3) throw new UserError("ocr_scale must be an integer between 1 and 3");
            if (expect != null || stopOn != null)
            {
                if (sc.Win == IntPtr.Zero && region == null) throw new UserError("text checks require a valid screenshot region");
                if (stopOn != null && keys.Count > 8) throw new UserError("stop-on-text batches are limited to 8 chords");
            }
            var result = J.D("keys_sent", 0, "stop_reason", "completed", "input", "sendinput-scancode");
            if (expect != null) result["expected_text_observed"] = null;
            Func<double, bool> expired = reserve => deadline != null && J.NowMs() + reserve >= deadline.Value;
            Func<string, bool> check = text =>
            {
                var shot = sc.Win != IntPtr.Zero ? AppShot(sc, ocrScale > 1) : DesktopShot(region, ocrScale > 1, "check");
                result["screenshot"] = shot.Info;
                try { return OcrHas(shot.Bmp, sc.Win != IntPtr.Zero ? region : null, text, ocrScale); }
                finally { shot.Bmp.Dispose(); }
            };
            if (expired(0)) { result["stop_reason"] = "deadline"; return result; }
            if (sc.Win != IntPtr.Zero)
            {
                if (mayFocus) Target(sc);
                else {
                    Presence.Require(Presence.Stop(sc.Win));
                    if(!Desk.OwnsForeground(sc.Win)) { result["stop_reason"]="focus_lost"; return result; }
                }
                if (region != null && (expect != null || stopOn != null))
                {
                    var g = Geometry(sc.Win);
                    if (region[2] > g.Region[2] - g.Region[0] || region[3] > g.Region[3] - g.Region[1]) throw new UserError("Region must be inside the capture");
                }
            }
            try { if (stopOn != null && check(stopOn)) { result["stop_reason"] = "stop_text"; return result; } }
            catch (Exception e) { result["stop_reason"] = "observation_error"; result["error"] = e.Message; return result; }
            var guard = FocusGuard(sc);
            for (int i = 0; i < chords.Count; i++)
            {
                if (expired(holdMs + (i > 0 ? gapMs : 0))) { result["stop_reason"] = "deadline"; break; }
                if (i > 0) Thread.Sleep((int)gapMs);
                string stop;
                try { stop = Input.PressChord(chords[i], (int)holdMs, guard); }
                catch (UserError e) { result["stop_reason"] = e.Message=="user_active" ? e.Message : "input_error"; result["error"] = e.Message; break; }
                if (stop != null) { result["stop_reason"] = stop; if (stop == "focus_lost") result["error"] = "The attached window lost the foreground; the batch stopped (focus is not stolen back between keys)."; break; }
                result["keys_sent"] = (int)result["keys_sent"] + 1;
                if (stopOn != null && !expired(0))
                {
                    try { if (check(stopOn)) { result["stop_reason"] = "stop_text"; break; } }
                    catch (Exception e) { result["stop_reason"] = "observation_error"; result["error"] = e.Message; break; }
                }
            }
            if (expect != null && !expired(0) && ((string)result["stop_reason"] == "completed" || (string)result["stop_reason"] == "stop_text"))
            {
                try { result["expected_text_observed"] = check(expect); }
                catch (Exception e) { result["observation_error"] = e.Message; }
            }
            if (sc.Win != IntPtr.Zero) ElevationWarning(result, sc.Win);
            return result;
        }

        static Dictionary<string, object> PressKey(Scope sc, string key, int holdMs, long? deadline)
        {
            var chord = Input.Chord(key);
            if (sc.Win != IntPtr.Zero) Target(sc);
            if (J.Left(deadline) * 1000 <= holdMs) return J.D("key", key, "sent", false, "stop_reason", "deadline");
            Desk.RequireUnlocked();
            string stop = Input.PressChord(chord, holdMs, FocusGuard(sc));
            if (stop != null && holdMs == 0) return J.D("key", key, "sent", false, "stop_reason", stop);
            var r = J.D("key", key, "sent", true, "stop_reason", stop ?? "completed", "input", "sendinput-scancode");
            if (sc.Win != IntPtr.Zero) ElevationWarning(r, sc.Win);
            return r;
        }

        static Dictionary<string, object> TypeText(Scope sc, string text, int gap, int hold, long? deadline, bool verify)
        {
            foreach (char c in text)
                if ((c < 32 && c != '\n' && c != '\t') || c == 127) throw new UserError("Unsupported control character or invalid Unicode");
            for (int i = 0; i < text.Length; i++)
            {
                if (char.IsHighSurrogate(text[i])) { if (i + 1 >= text.Length || !char.IsLowSurrogate(text[i + 1])) throw new UserError("Unsupported control character or invalid Unicode"); i++; }
                else if (char.IsLowSurrogate(text[i])) throw new UserError("Unsupported control character or invalid Unicode");
            }
            var result = J.D("typed", 0, "dispatched_text", "", "field_value", null, "verified", null, "stop_reason", "completed", "input", "sendinput-unicode");
            if (J.Left(deadline) <= 0) { result["stop_reason"] = "deadline"; return result; }
            if (sc.Win != IntPtr.Zero) Target(sc);
            if (verify && sc.Win == IntPtr.Zero) throw new UserError("Attach a window to verify a field value");
            Desk.RequireUnlocked();
            var guard = FocusGuard(sc);
            int typed = 0, units = 0;
            for (int i = 0; i < text.Length; i++)
            {
                string g = guard();
                if (g != null) { result["stop_reason"] = g; break; }
                if (J.Left(deadline) <= hold / 1000.0) { result["stop_reason"] = "deadline"; break; }
                char c = text[i];
                bool pair = char.IsHighSurrogate(c);
                try
                {
                    if (c == '\n' || c == '\t') Input.PressChord(new List<ushort> { (ushort)(c == '\n' ? 0x0D : 0x09) }, hold, null);
                    else
                    {
                        Input.Unicode(c,true);
                        try {
                            if(pair) Input.Unicode(text[i+1],true);
                            try { Thread.Sleep(hold); } finally { if(pair) Input.Unicode(text[i+1],false); }
                        } finally { Input.Unicode(c,false); }
                    }
                }
                catch (UserError e) { result["stop_reason"] = e.Message=="user_active" ? e.Message : "input_error"; result["input_error"] = e.Message; break; }
                if (pair) i++;
                units = i + 1;
                typed++;
                if (gap > 0) Thread.Sleep((int)Math.Max(0, Math.Min(gap, J.Left(deadline) * 1000)));
            }
            result["typed"] = typed;
            result["dispatched_text"] = text.Substring(0, units);
            if (verify && J.Left(deadline) > 0)
            {
                string why;
                string value = FocusedFieldValue(out why);
                if (value != null)
                {
                    string norm = value.Replace("\r\n", "\n").Replace('\r', '\n');
                    result["field_value"] = norm;
                    result["verified"] = units == text.Length && norm == text;
                    result["field_contains_text"] = norm.Contains(text);
                }
                else result["verification_error"] = why;
            }
            if (sc.Win != IntPtr.Zero) ElevationWarning(result, sc.Win);
            return result;
        }

        // The focused element's value through UI Automation (never a password field). Three-second limit: a hung app must not hang us.
        public static string FocusedFieldValue(out string why)
        {
            string value = null, reason = "UI Automation did not answer within 3 s";
            var t = new Thread(() =>
            {
                try
                {
                    var el = AutomationElement.FocusedElement;
                    if (el == null) { reason = "no focused element"; return; }
                    if (el.Current.IsPassword) { reason = "the focused field is a password field; it is never read"; return; }
                    object pat;
                    if (el.TryGetCurrentPattern(ValuePattern.Pattern, out pat)) { value = ((ValuePattern)pat).Current.Value; return; }
                    if (el.TryGetCurrentPattern(TextPattern.Pattern, out pat)) { value = ((TextPattern)pat).DocumentRange.GetText(1 << 20); return; }
                    reason = "the focused element (" + el.Current.ControlType.ProgrammaticName + ") exposes no value or text";
                }
                catch (Exception e) { reason = "UI Automation: " + e.Message; }
            });
            t.IsBackground = true; t.Start();
            if (!t.Join(3000)) { why = reason; return null; }
            why = value == null ? reason : null;
            return value;
        }

        // ---- observation (act_and_observe and the observe options) -----------------------------------------------------

        static readonly string[] ObservationKeys = { "observe", "observe_region", "return_image", "settle_ms", "wait_for_change_ms" };

        static Reply Observed(Scope sc, Func<Dictionary<string, object>> action, Dictionary<string, object> args, bool force)
        {
            bool wanted = force || J.Bool(args, "observe", false) || args.ContainsKey("observe_region") || args.ContainsKey("settle_ms") || args.ContainsKey("wait_for_change_ms");
            if (!wanted) return new Reply(action());
            int settle = J.Int(args, "settle_ms", 0, 0, 2000), waitc = J.Int(args, "wait_for_change_ms", 0, 0, 5000);
            long? deadline = J.Deadline(args);
            int[] region = null, expected = null;
            if (args.ContainsKey("observe_region")) region = args["observe_region"] == null ? null : J.Region(args, "observe_region");
            else if (sc.Win != IntPtr.Zero && sc.ObsRegion != null) { region = sc.ObsRegion; expected = sc.ObsSize; }
            var expired=J.D("input",null,"stop_reason","deadline","frame_changed",null);
            if(J.Has(args,"steps")) { expired["steps_done"]=0; expired["timeline"]=new object[0]; }
            if (J.Left(deadline) <= 0) return new Reply(expired);
            var masks = Proof.Masks(args);
            Geo fixedFrame=null;
            var before = ObserveShot(sc, ref fixedFrame);
            using (before.Bmp) {
            if(masks.Any(m=>m[2]>before.Bmp.Width || m[3]>before.Bmp.Height)) throw new UserError("ignore_regions must be inside the capture");
            Thumb baseline;
            {
                if (expected != null && (expected[0] != before.Bmp.Width || expected[1] != before.Bmp.Height)) throw new UserError("Window resized; reattach with an updated observation region");
                if (region != null && (region[2] > before.Bmp.Width || region[3] > before.Bmp.Height)) throw new UserError("observe_region must be inside the capture");
                baseline = Diff.Frame(before.Bmp, region);
            }
            if (J.Left(deadline) <= 0) return new Reply(expired);
            var sw = Stopwatch.StartNew();
            var dispatched = action();
            var result = J.D("input", dispatched, "frame_changed", null, "before", before.Info, "observe_region", region, "input_elapsed_ms", sw.ElapsedMilliseconds);
            Shot last = null;
            string ds = dispatched.ContainsKey("stop_reason") ? dispatched["stop_reason"] as string : null;
            if (ds == "deadline" || ds == "stale") result["stop_reason"] = ds;
            else
            {
                long end = J.Mono() + settle + waitc;
                Thread.Sleep((int)Math.Max(0, Math.Min(settle, J.Left(deadline) * 1000)));
                while (J.Left(deadline) > 0)
                {
                    double remaining = Math.Min(J.Left(deadline) * 1000, waitc > 0 ? end - J.Mono() : 8000);
                    if (remaining <= 0) break;
                    Shot shot;
                    try
                    {
                        shot = ObserveShot(sc, ref fixedFrame);
                        if (region != null && (region[2] > shot.Bmp.Width || region[3] > shot.Bmp.Height)) { shot.Bmp.Dispose(); throw new UserError("Capture size changed during scoped observation"); }
                    }
                    catch (Exception e) { result["observation_error"] = e.Message; result["stop_reason"] = "observation_error"; break; }
                    bool changed = Diff.Differ(baseline, Diff.Frame(shot.Bmp, region));
                    result["screenshot"] = shot.Info; result["frame_changed"] = changed;
                    if (last != null) last.Bmp.Dispose();
                    last = shot;
                    if (changed) { result["stop_reason"] = "frame_changed"; break; }
                    if (waitc == 0) { result["stop_reason"] = "observed"; break; }
                    Thread.Sleep((int)Math.Max(0, Math.Min(80, Math.Min(end - J.Mono(), J.Left(deadline) * 1000))));
                }
                if (!result.ContainsKey("stop_reason")) result["stop_reason"] = J.Left(deadline) <= 0 ? "deadline" : "wait_timeout";
            }
            // Keep the dispatch fields at their usual paths, as the Linux driver does.
            var merged = new Dictionary<string, object>(dispatched);
            foreach (var kv in result) merged[kv.Key] = kv.Value;
            merged["observation_stop_reason"] = result["stop_reason"];
            if (dispatched.ContainsKey("stop_reason")) merged["stop_reason"] = dispatched["stop_reason"];
            if(last==null && !merged.ContainsKey("observation_error")) {
                try { last=ObserveShot(sc,ref fixedFrame); merged["screenshot"]=last.Info; }
                catch(Exception e) { merged["observation_error"]=e.Message; }
            }
            if (last==null) return new Reply(merged);
            using (last.Bmp) {
                try { return Proof.Pack(before,last,masks,merged); }
                catch(UserError e) { merged["observation_error"]=e.Message; return new Reply(merged); }
            }
            }
        }

        // ---- OCR helpers ------------------------------------------------------------------------------------------------

        static Dictionary<string, object> Locate(Scope sc,string query, int[] region, int scale, out Shot shot)
        {
            shot = sc.Win==IntPtr.Zero ? DesktopShot(region, scale > 1, "find") : AppShot(sc,scale>1);
            List<OcrLine> lines;
            if(sc.Win!=IntPtr.Zero && region!=null) { using(var crop=Desk.Crop(shot.Bmp,region)) lines=Ocr.Read(crop,scale); }
            else lines=Ocr.Read(shot.Bmp,scale);
            int ox = region == null ? 0 : region[0], oy = region == null ? 0 : region[1];
            var hits = new List<object>();
            foreach (var m in Ocr.Match(lines, query, "substring", 0.72).Take(8))
            {
                var box = Ocr.Box(m.Item1.Words.Skip(m.Item2).Take(m.Item3 - m.Item2 + 1));
                hits.Add(J.D("name", string.Join(" ", m.Item1.Words.Skip(m.Item2).Take(m.Item3 - m.Item2 + 1).Select(w => w.Text)), "line", m.Item1.Text,
                    "x", ox + (box[0] + box[2]) / 2, "y", oy + (box[1] + box[3]) / 2, "width", box[2] - box[0], "height", box[3] - box[1],
                    "bounds", new[] { ox + box[0], oy + box[1], ox + box[2], oy + box[3] }));
            }
            return J.D("source", "ocr", "query", query, "screenshot", shot.Info, "hits", hits, "ocr_language", Ocr.Language);
        }

        static List<object> Labels(List<OcrLine> lines)
        {
            var list = new List<object>();
            foreach (var l in lines)
            {
                var b = Ocr.Box(l.Words);
                if (b == null) continue;
                list.Add(J.D("text", l.Text, "x", (b[0] + b[2]) / 2, "y", (b[1] + b[3]) / 2, "width", b[2] - b[0], "height", b[3] - b[1], "bounds", b));
            }
            return list;
        }

        static string QuoteArg(string a)
        {
            if (a.Length > 0 && a.IndexOfAny(new[] { ' ', '\t', '"' }) < 0) return a;
            var sb = new StringBuilder("\"");
            int slashes = 0;
            foreach (char c in a)
            {
                if (c == '\\') { slashes++; continue; }
                if (c == '"') { sb.Append('\\', slashes * 2 + 1); sb.Append('"'); slashes = 0; continue; }
                sb.Append('\\', slashes); slashes = 0; sb.Append(c);
            }
            sb.Append('\\', slashes * 2); sb.Append('"');
            return sb.ToString();
        }

        // ---- the dispatcher ---------------------------------------------------------------------------------------------

        public static Reply Call(Session s, Scope sc, string name, Dictionary<string, object> a, Dictionary<string, object> meta)
        {
            if (a.ContainsKey("live_guard") && name != "act_and_observe")
            {
                if (name != "app_click" && name != "press_keys" && name != "hold_key" && name != "repeat_key") throw new UserError("Live guards are supported only on attached input actions");
                if (sc.Win == IntPtr.Zero) return new Reply(J.D("input", null, "stop_reason", "stale", "reason", "No live window is attached"));
                var lg = J.Obj(a, "live_guard");
                string stale = global::AetherionWinCU.Live.GuardCheck(sc, lg);
                if (stale != null) return new Reply(J.D("input", null, "stop_reason", "stale", "reason", stale));
                var clean = new Dictionary<string, object>(a); clean.Remove("live_guard");
                var previous = ExtraGuard;
                ExtraGuard = () => global::AetherionWinCU.Live.GuardCheck(sc, lg) == null ? null : "stale";
                try { return Call(s, sc, name, clean, meta); }
                finally { ExtraGuard = previous; }
            }
            bool localPoint=sc.Win!=IntPtr.Zero && J.Str(a,"space","pixel")=="window_fraction";
            if (sc.Win != IntPtr.Zero && (name == "click" || name == "move" || name == "click_query") && !localPoint)
                throw new UserError("Use app_click while attached, or detach explicitly for desktop pointer input");
            switch (name)
            {
                case "list_keys": return new Reply((Dictionary<string,object>)J.Parse(SharedKeys.Json));
                case "inspect_ui": case "zoom_ui": case "click_ui": return UiTool(sc,name,a);
                case "file_chooser": case "save_image": case "image_at_point": return DialogTool(sc,name,a);
                case "broadcast_keys": {
                    var ids=J.Strings(a,"window_ids"); var keys=J.Strings(a,"keys");
                    if(ids==null || ids.Count<1 || ids.Count>8 || keys==null || keys.Count<1 || keys.Count>16) throw new UserError("Provide 1-8 windows and 1-16 chords");
                    var chords=keys.Select(Input.Chord).ToList();
                    int hold=J.Int(a,"hold_ms",150,20,1000),gap=J.Int(a,"gap_ms",250,0,2000);
                    string stop;
                    var rows=BroadcastEach(ids,(id,row)=>{
                            Presence.Require(Presence.UserStop());
                            var dest=new Scope {Win=Desk.Parse(id)}; Target(dest,true);
                            var guard=FocusGuard(dest);
                            for(int i=0;i<chords.Count;i++) {
                                Presence.Require(Input.PressChord(chords[i],hold,guard));
                                row["sent"]=i+1;
                                if(i+1<chords.Count) {
                                    long until=J.Mono()+gap;
                                    while(J.Mono()<until) { Presence.Require(guard()); Thread.Sleep((int)Math.Max(1,Math.Min(20,until-J.Mono()))); }
                                }
                            }
                    },out stop);
                    if(stop==null) stop=Presence.UserStop();
                    if(stop==null && sc.Win!=IntPtr.Zero) try { Target(sc,ids.Contains(Desk.IdOf(sc.Win),StringComparer.OrdinalIgnoreCase)); }
                        catch(UserError e) { if(e.Message=="user_active") stop=e.Message; }
                    var data=J.D("windows",rows,"keys",keys); if(stop!=null) data["stop_reason"]=stop;
                    return new Reply(data);
                }
                case "list_windows":
                    {
                        var wins = Desk.Windows();
                        return new Reply(J.D("windows", wins.Select(w => (object)w.ToJson()).ToList(), "screens", Desk.Screens(),
                            "desktop", J.D("width", Desk.VW, "height", Desk.VH, "virtual_origin", new[] { Desk.VX, Desk.VY }),
                            "input_desktop", Desk.InputDesktop(), "machine", Config.Machine, "attached", sc.Win == IntPtr.Zero ? null : Desk.IdOf(sc.Win)));
                    }
                case "restore_window":
                    {
                        IntPtr h = Desk.Parse(J.Str(a,"window_id",null));
                        Desk.RequireUnlocked();
                        if (N.IsIconic(h)) {
                            if ((bool)Presence.User()["active"]) throw new UserError("user_active");
                            N.ShowWindow(h,4); // SW_SHOWNOACTIVATE: restore normal bounds without stealing focus.
                        }
                        return new Reply(Desk.Describe(h).ToJson());
                    }
                case "attach_window":
                    {
                        IntPtr h = Desk.Parse(J.Str(a, "window_id", null));
                        if (Desk.Root(h) != h) throw new UserError("Not a top-level window; use an id from list_windows");
                        int[] region = J.Region(a, "observe_region");
                        var g = N.IsIconic(h) && region==null ? null : Geometry(h);
                        if (region != null && (region[2] > g.Region[2] - g.Region[0] || region[3] > g.Region[3] - g.Region[1])) throw new UserError("Region must be inside the capture");
                        if (sc.Win != h && sc.Feed != null) { sc.Feed.Close("attachment_changed"); sc.Feed = null; }
                        sc.Win = h; RememberPid(h);
                        if(sc.Follower!=null) sc.Follower.Dispose();
                        sc.Follower=J.Bool(a,"follow_app",false) ? new Follow(h) : null;
                        sc.ObsRegion = region; sc.ObsSize = region == null ? null : new[] { g.Region[2] - g.Region[0], g.Region[3] - g.Region[1] };
                        var d = Desk.Describe(h).ToJson();
                        d["observe_region"] = region;
                        d["capture"] = g==null ? null : g.Capture;
                        d["coverage"] = g==null ? 0.0 : Math.Round(Desk.Coverage(h, g.Boxes), 3);
                        d["visible"] = (double)d["coverage"] >= 0.999;
                        d["note"] = "Attached without raising the window.";
                        return new Reply(d);
                    }
                case "detach_window":
                    if(sc.Follower!=null) { sc.Follower.Dispose(); sc.Follower=null; }
                    if (sc.Feed != null) { sc.Feed.Close("detached"); sc.Feed = null; }
                    sc.Win = IntPtr.Zero; sc.ObsRegion = null; sc.ObsSize = null;
                    return new Reply(J.D("mode", "desktop"));
                case "app_screenshot":
                    {
                        var shot = AppShot(sc, false);
                        return new Reply(shot.Info, shot.Bmp, shot.Path);
                    }
                case "get_screenshot":
                    {
                        if(localPoint) {
                            var full=AppShot(sc,true); var region=J.Region(a,"region");
                            if(region==null) return new Reply(full.Info,full.Bmp,full.Path);
                            using(full.Bmp) {
                                var part=Desk.Crop(full.Bmp,region); string path=Ring.Store(part,"crop",true);
                                full.Info.Remove("capture"); full.Info["width"]=part.Width; full.Info["height"]=part.Height;
                                full.Info["origin_x"]=(int)full.Info["origin_x"]+region[0]; full.Info["origin_y"]=(int)full.Info["origin_y"]+region[1];
                                full.Info["filepath"]=path; return new Reply(full.Info,part,path);
                            }
                        }
                        var shot = DesktopShot(J.Region(a, "region"), false, "desktop");
                        return new Reply(shot.Info, shot.Bmp, shot.Path);
                    }
                case "app_click":
                    {
                        double x = J.Num(a, "x", double.NaN), y = J.Num(a, "y", double.NaN);
                        var cap = J.Obj(a, "capture"); string button = J.Str(a, "mouse_button", "left"); int count = J.Int(a, "click_count", 1, 1, 3); var dl = J.Deadline(a);
                        return Observed(sc, () => AppClick(sc, x, y, cap, button, count, dl), a, false);
                    }
                case "click":
                    {
                        double x = J.Num(a, "x", double.NaN), y = J.Num(a, "y", double.NaN);
                        string button = J.Str(a, "mouse_button", "left"); int count = J.Int(a, "click_count", 1, 1, 10); var dl = J.Deadline(a);
                        if(localPoint) {
                            var geom=Geometry(sc.Win);
                            return Observed(sc,()=>AppClick(sc,x,y,geom.Capture,button,count,dl),a,false);
                        }
                        return Observed(sc, () => ClickAt(x, y, button, count, dl, IntPtr.Zero), a, false);
                    }
                case "move":
                    {
                        double x = J.Num(a, "x", double.NaN), y = J.Num(a, "y", double.NaN);
                        Desk.RequireUnlocked();
                        if(localPoint) {
                            Target(sc); var g=Geometry(sc.Win); x+=g.Region[0]; y+=g.Region[1];
                            if(!Desk.PointBelongs(sc.Win,(int)x,(int)y)) throw new UserError("target_covered");
                        }
                        Input.MoveTo(x, y);
                        return new Reply(J.D("x", x, "y", y, "scale", Desk.PrimaryScale(), "input", "sendinput"));
                    }
                case "scroll":
                    {
                        double dx = J.Num(a, "dx", 0), dy = J.Num(a, "dy", 0);
                        if(sc.Win!=IntPtr.Zero) {
                            Target(sc); var p=Input.Pointer();
                            if(!Desk.PointBelongs(sc.Win,p[0],p[1])) {
                                var b=Desk.Bounds(sc.Win); int x=(b[0]+b[2])/2,y=(b[1]+b[3])/2;
                                if(!Desk.PointBelongs(sc.Win,x,y)) throw new UserError("target_covered");
                                Input.MoveTo(x,y);
                            }
                            Presence.Require(FocusGuard(sc)());
                            p=Input.Pointer();
                            if(!Desk.PointBelongs(sc.Win,p[0],p[1])) throw new UserError("target_covered");
                        }
                        Desk.RequireUnlocked();
                        if (dy != 0) Input.MouseRaw(0, 0, N.MOUSEEVENTF_WHEEL, unchecked((uint)(int)Math.Round(-dy * 120)));
                        if (dx != 0) Input.MouseRaw(0, 0, N.MOUSEEVENTF_HWHEEL, unchecked((uint)(int)Math.Round(dx * 120)));
                        return new Reply(J.D("dx", dx, "dy", dy, "units", "wheel_notches", "input", "sendinput"));
                    }
                case "nudge_pointer":
                    {
                        double dx = J.Num(a, "dx", double.NaN), dy = J.Num(a, "dy", double.NaN);
                        if (Math.Abs(dx) > 4000 || Math.Abs(dy) > 4000 || double.IsNaN(dx) || double.IsNaN(dy)) throw new UserError("dx and dy must be numbers between -4000 and 4000");
                        int steps = J.Int(a, "steps", 1, 1, 60), count = J.Int(a, "count", 1, 1, 3);
                        string button = J.Str(a, "button", null);
                        if (button != null && button != "left" && button != "right" && button != "middle") throw new UserError("button must be left, right or middle");
                        var dl = J.Deadline(a);
                        if (J.Left(dl) <= 0) return new Reply(J.D("moved", false, "clicks_sent", 0, "stop_reason", "deadline", "delivery", "not_dispatched"));
                        if (sc.Win != IntPtr.Zero) Target(sc);
                        Desk.RequireUnlocked();
                        double ax = 0, ay = 0;
                        var check=FocusGuard(sc);
                        for (int i = 1; i <= steps; i++)
                        {
                            Presence.Require(check());
                            int tx = (int)Math.Round(dx * i / steps), ty = (int)Math.Round(dy * i / steps);
                            Input.MouseRaw(tx - (int)ax, ty - (int)ay, N.MOUSEEVENTF_MOVE, 0);
                            ax = tx; ay = ty;
                            if (steps > 1) Thread.Sleep(12);
                        }
                        int sent = 0;
                        if (button != null)
                        {
                            Thread.Sleep(80);
                            for (int i = 0; i < count; i++) { Presence.Require(check()); Input.Button(button, true); Thread.Sleep(35); Input.Button(button, false); sent++; if (count > 1) Thread.Sleep(50); }
                        }
                        return new Reply(J.D("dx", dx, "dy", dy, "steps", steps, "moved", true, "input", "sendinput-relative", "clicks_sent", sent,
                            "stop_reason", "completed", "delivery", "dispatched", "application_received", null, "pointer", Input.Pointer(),
                            "note", "Relative units are mouse counts, not screenshot pixels; Windows pointer acceleration and the application may scale them. Look at where its own cursor went before clicking."));
                    }
                case "input_sequence":
                    {
                        var plan = Sequence.Plan(a); var dl = J.Deadline(a);
                        return Observed(sc, () => {
                            if (J.Left(dl) > 0 && sc.Win != IntPtr.Zero && N.IsWindow(sc.Win)) Target(sc);
                            Desk.RequireUnlocked();
                            var check = FocusGuard(sc);
                            return Sequence.Run(plan, Input.Key, () => {
                                if(J.Left(dl)<=0) return "deadline";
                                string stop=check();
                                return stop=="target_minimized" || stop=="target_covered" ? "focus_lost" : stop;
                            }, J.Mono, Thread.Sleep);
                        }, a, false);
                    }
                case "press_key":
                    return new Reply(PressKey(sc, J.Str(a, "key", null), 30, null));
                case "press_keys":
                    {
                        var keys = J.Strings(a, "keys"); double hold = J.Num(a, "hold_ms", 45), gap = J.Num(a, "gap_ms", 90); var dl = J.Deadline(a);
                        int[] region = J.Region(a, "region"); string expect = J.Str(a, "expect_text", null), stopOn = J.Str(a, "stop_on_text", null); int scale = J.Int(a, "ocr_scale", 1, 1, 3);
                        return Observed(sc, () => PressKeys(sc, keys, hold, gap, dl, region, expect, stopOn, scale), a, false);
                    }
                case "hold_key":
                    {
                        string key = J.Str(a, "key", null); int dur = J.Int(a, "duration_ms", 0, 1, 5000); var dl = J.Deadline(a);
                        return Observed(sc, () =>
                        {
                            if (J.Left(dl) * 1000 <= dur) return J.D("key", key, "sent", false, "stop_reason", "deadline");
                            return PressKey(sc, key, dur, dl);
                        }, a, false);
                    }
                case "repeat_key":
                    {
                        string key = J.Str(a, "key", null); int count = J.Int(a, "count", 1, 1, 32);
                        double hold = J.Num(a, "hold_ms", 45), gap = J.Num(a, "gap_ms", 90); var dl = J.Deadline(a);
                        int[] region = J.Region(a, "region"); string stopOn = J.Str(a, "stop_on_text", null); int scale = J.Int(a, "ocr_scale", 1, 1, 3);
                        return Observed(sc, () => PressKeys(sc, Enumerable.Repeat(key, count).ToList(), hold, gap, dl, region, null, stopOn, scale), a, false);
                    }
                case "type_text":
                    return new Reply(TypeText(sc, J.Str(a, "text", null) ?? "", J.Int(a, "gap_ms", 15, 0, 250), J.Int(a, "hold_ms", 12, 0, 250), J.Deadline(a), J.Bool(a, "verify", false)));
                case "act_and_observe":
                    {
                        string action = J.Str(a, "action", null);
                        if (action != "app_click" && action != "click" && action != "press_keys" && action != "hold_key" && action != "repeat_key") throw new UserError("Unsupported input action");
                        var inner = J.Obj(a, "arguments") ?? new Dictionary<string, object>();
                        if (inner.Keys.Any(k => ObservationKeys.Contains(k) || k == "deadline_ms" || k == "live_guard")) throw new UserError("Pass observation and deadline options at the outer level");
                        var merged = new Dictionary<string, object>(inner);
                        foreach (var kv in a) if (kv.Key != "action" && kv.Key != "arguments") merged[kv.Key] = kv.Value;
                        merged["observe"] = true;
                        return Call(s, sc, action, merged, meta);
                    }
                case "find":
                    {
                        Shot shot;
                        var found = Locate(sc,J.Str(a, "query", null), J.Region(a, "region"), J.Int(a, "ocr_scale", 1, 1, 3), out shot);
                        shot.Bmp.Dispose();
                        return new Reply(found);
                    }
                case "click_query":
                    {
                        Shot shot;
                        var found = Locate(sc,J.Str(a, "query", null), J.Region(a, "region"), J.Int(a, "ocr_scale", 1, 1, 3), out shot);
                        shot.Bmp.Dispose();
                        var hits = (List<object>)found["hits"];
                        if (hits.Count == 1) { var hit = (Dictionary<string, object>)hits[0]; found["clicked"] = localPoint ?
                            AppClick(sc,(int)hit["x"],(int)hit["y"],J.Obj(shot.Info,"capture"),"left",1,null) :
                            ClickAt((int)hit["x"], (int)hit["y"], "left", 1, null, IntPtr.Zero); }
                        return new Reply(found);
                    }
                case "read_visible_text":
                    {
                        int[] region = J.Region(a, "region");
                        if (sc.Win == IntPtr.Zero && region == null) throw new UserError("Attach a window or provide a desktop region");
                        int scale = J.Int(a, "ocr_scale", region != null ? 2 : 1, 1, 3);
                        var shot = sc.Win != IntPtr.Zero ? AppShot(sc, scale > 1) : DesktopShot(region, scale > 1, "text");
                        Bitmap work = sc.Win != IntPtr.Zero && region != null ? Desk.Crop(shot.Bmp, region) : shot.Bmp;
                        List<OcrLine> lines;
                        try { lines = Ocr.Read(work, scale); } finally { if (work != shot.Bmp) work.Dispose(); }
                        int words = lines.Sum(l => l.Words.Count);
                        return new Reply(J.D("text", Ocr.Joined(lines), "screenshot", shot.Info, "ocr_scale", scale, "word_count", words, "mean_confidence", null,
                            "lines", Labels(lines), "ocr_language", Ocr.Language), shot.Bmp, shot.Path);
                    }
                case "read_popup":
                    {
                        var shot = AppShot(sc, true);
                        var lines = Ocr.Read(shot.Bmp, 1);
                        var g = Geometry(sc.Win);
                        var popups = g.Ids.Skip(1).Select((p, i) => (object)J.D("id", Desk.IdOf(p), "title", Desk.Describe(p).Title, "class", Desk.ClassOf(p), "region", g.Boxes[i + 1])).ToList();
                        return new Reply(J.D("capture", shot.Info["capture"], "screenshot", shot.Info, "labels", Labels(lines), "popups", popups), shot.Bmp, shot.Path);
                    }
                case "turn_state":
                    {
                        var dl = J.Deadline(a);
                        string ready = J.Str(a, "ready_text", null);
                        if (ready != null && ready.Trim().Length == 0) throw new UserError("ready_text must not be empty");
                        int[] region = J.Region(a, "region");
                        Dictionary<string, object> state = null; double cov = 0;
                        if (sc.Win != IntPtr.Zero)
                        {
                            state = Desk.Describe(sc.Win).ToJson();
                            try { var g = Geometry(sc.Win); cov = Desk.Coverage(sc.Win, g.Boxes); } catch (UserError) { cov = 0; }
                            state["coverage"] = Math.Round(cov, 3); state["focused"] = Desk.OwnsForeground(sc.Win);
                        }
                        double left = J.Left(dl);
                        var result = J.D("window", state, "mode", state != null ? "attached" : "desktop",
                            "input_state", left <= 0 ? "deadline" : state == null ? "desktop" : ((bool)state["focused"] && cov >= 0.999 ? "focused" : "focus_required"),
                            "observation_state", state == null ? "desktop" : (cov < 0.999 || (bool)state["minimized"] ? "obstructed" : "visible"),
                            "remaining_ms", dl == null ? null : (object)(long)Math.Max(0, left * 1000), "application_ready", null, "pointer_lock", null,
                            "input_desktop", Desk.InputDesktop(), "observe_region", sc.Win != IntPtr.Zero ? sc.ObsRegion : null);
                        Bitmap img = null; string path = null;
                        if (ready != null && left > 0)
                        {
                            if (state == null && region == null) throw new UserError("Attach a window or specify a region for readiness OCR");
                            try
                            {
                                var shot = state != null ? AppShot(sc, false) : DesktopShot(region, false, "turn");
                                bool seen = OcrHas(shot.Bmp, state != null ? region : null, ready, 1);
                                result["screenshot"] = shot.Info; result["ready_text_observed"] = seen; result["application_ready"] = seen ? (object)true : null;
                                img = shot.Bmp; path = shot.Path;
                            }
                            catch (Exception e) { result["observation_error"] = e.Message; }
                        }
                        return new Reply(result, img, path);
                    }
                case "release_pointer_capture":
                    {
                        IntPtr source = Attached(sc);
                        IntPtr dest = Desk.Parse(J.Str(a, "focus_window_id", null));
                        if (dest == source) throw new UserError("Choose a different window for the focus handoff");
                        if (!Desk.Focus(dest)) throw new UserError("The other window could not be brought to the foreground; still attached");
                        if (Desk.OwnsForeground(source)) throw new UserError("Source window still has focus");
                        N.ClipCursor(IntPtr.Zero);
                        if(sc.Follower!=null) { sc.Follower.Dispose(); sc.Follower=null; }
                        if (sc.Feed != null) { sc.Feed.Close("detached"); sc.Feed = null; }
                        sc.Win = IntPtr.Zero; sc.ObsRegion = null;
                        return new Reply(J.D("source_window_id", Desk.IdOf(source), "focused_window_id", Desk.IdOf(dest), "focus_handoff_verified", true,
                            "escape_sent", false, "pointer_lock", null, "cursor_clip_released", true, "mode", "desktop"));
                    }
                case "launch_app":
                    {
                        string cmd = J.Str(a, "command", null);
                        var argv = J.Strings(a, "args") ?? new List<string>();
                        string cwd = J.Str(a, "cwd", null);
                        int wait = J.Int(a, "wait_window_ms", 5000, 0, 30000);
                        Desk.RequireUnlocked();
                        var before = new HashSet<IntPtr>(Desk.TopLevel());
                        var env = J.Obj(a, "env");
                        var psi = new ProcessStartInfo(cmd, string.Join(" ", argv.Select(QuoteArg))) { UseShellExecute = env == null };
                        if (cwd != null) psi.WorkingDirectory = cwd;
                        if (env != null)
                            foreach (var kv in env)
                            {
                                var v = kv.Value as string;
                                if (v == null) throw new UserError("env values must be strings");
                                psi.EnvironmentVariables[kv.Key] = Environment.ExpandEnvironmentVariables(v);
                            }
                        Process p;
                        Presence.Require(Presence.Stop(sc.Win));
                        try { p = Process.Start(psi); }
                        catch (System.ComponentModel.Win32Exception e) { throw new UserError("Could not start " + cmd + ": " + e.Message); }
                        int pid = p == null ? 0 : p.Id;
                        var sw = Stopwatch.StartNew();
                        List<Win> fresh = new List<Win>();
                        while (sw.ElapsedMilliseconds < wait)
                        {
                            Thread.Sleep(150);
                            fresh = Desk.Windows().Where(w => !before.Contains(w.Hwnd)).ToList();
                            if (fresh.Count > 0) { Thread.Sleep(400); fresh = Desk.Windows().Where(w => !before.Contains(w.Hwnd)).ToList(); break; }
                        }
                        return new Reply(J.D("command", cmd, "args", argv, "env", env, "pid", pid, "new_windows", fresh.Select(w => (object)w.ToJson()).ToList(), "elapsed_ms", sw.ElapsedMilliseconds,
                            "note", "A packaged or single-instance app may hand off to another process; match windows by title, then attach_window."));
                    }
                case "close_window":
                    {
                        IntPtr h = Desk.Parse(J.Str(a, "window_id", null));
                        int wait = J.Int(a, "wait_ms", 3000, 0, 10000);
                        uint pid; N.GetWindowThreadProcessId(h, out pid);
                        var before = new HashSet<IntPtr>(Desk.TopLevel());
                        Presence.Require(Presence.Stop(h));
                        N.PostMessage(h, N.WM_CLOSE, IntPtr.Zero, IntPtr.Zero);
                        var sw = Stopwatch.StartNew();
                        bool closed = false;
                        while (sw.ElapsedMilliseconds < wait) { if (!N.IsWindow(h) || !N.IsWindowVisible(h)) { closed = true; break; } Thread.Sleep(60); }
                        Thread.Sleep(250);
                        var dialogs = Desk.Windows().Where(w => !before.Contains(w.Hwnd) && (w.Pid == pid || N.GetAncestor(w.Hwnd, N.GA_ROOTOWNER) == h)).Select(w => (object)w.ToJson()).ToList();
                        if (closed && sc.Win == h) {
                            if(sc.Follower!=null) { sc.Follower.Dispose(); sc.Follower=null; }
                            if (sc.Feed != null) { sc.Feed.Close("window_closed"); sc.Feed = null; } sc.Win = IntPtr.Zero;
                        }
                        return new Reply(J.D("window_id", Desk.IdOf(h), "closed", closed, "new_windows", dialogs, "elapsed_ms", sw.ElapsedMilliseconds,
                            "note", closed ? "The window closed." : (dialogs.Count > 0 ? "The window asked something before closing (see new_windows); answer it with the input tools." : "The window did not close within wait_ms.")));
                    }
                case "guard_status":
                    return new Reply(Guard.Status(meta));
                case "pads":
                    return Pads.Call(a);
            }
            throw new UserError("unknown tool: " + name);
        }
    }
}

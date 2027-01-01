// Copyright (c) 2026-2027 The Nimbus Project.
// SPDX-License-Identifier: AGPL-3.0-only
// Live feed of the attached window, event rules, waits and input jobs: the Linux driver's live tools (live_feed.py and the job
// code in server.py) on Windows. Frames come from DXGI duplication (only when the picture changed; an unchanged picture is
// re-confirmed, so age_ms stays low), or PrintWindow at 4 fps while another window covers the attached one.
using System;
using System.Collections.Generic;
using System.Drawing;
using System.Drawing.Drawing2D;
using System.Drawing.Imaging;
using System.Linq;
using System.Security.Cryptography;
using System.Threading;

namespace AetherionWinCU
{
    public class LFrame { public long Seq; public int Gen; public long Arrival; public Bitmap Img; public string Source; }
    public class HistEntry { public long Seq; public int Gen; public long Arrival; public Bitmap Thumb; public int FullW, FullH; }

    public class RuleMemo
    {
        public int Gen = -1; public long Seq = -1;
        public Thumb Last, Base, OcrThumb;
        public bool Active, Armed, Fired;
        public long Quiet = -1, LastStamp = -1, OcrAt = -100000;
        public string Text, TextFirst;
        public double Peak;
        public Dictionary<string, string> Dialogs;
    }

    public class Watch
    {
        public string Id;
        public List<Dictionary<string, object>> Rules;
        public Dictionary<string, RuleMemo> State = new Dictionary<string, RuleMemo>();
        public List<Dictionary<string, object>> Events = new List<Dictionary<string, object>>();
        public int Dropped, OcrAttempts, OcrErrors;
        public bool Waiting, Closed, BaselineReady = true, AutoRemove;
        public long Started = J.Mono();
        public string JobId;
        public long RetireAt;

        public Dictionary<string, object> FirstEvent;   // kept even after an await_event drained Events (a job reads it)

        public void Push(Dictionary<string, object> ev)
        {
            if (FirstEvent == null && (string)ev["kind"] != "job") FirstEvent = ev;
            Events.Add(ev);
            if (Events.Count > 8) { Events.RemoveAt(0); Dropped++; }
        }

        RuleMemo Memo(Dictionary<string, object> rule, LFrame f)
        {
            string name = (string)rule["name"];
            RuleMemo m;
            if (!State.TryGetValue(name, out m)) { m = new RuleMemo(); State[name] = m; }
            if (f != null && m.Gen != f.Gen) { var keep = m.TextFirst; m = new RuleMemo { Gen = f.Gen, TextFirst = keep }; State[name] = m; }
            return m;
        }

        public static bool TextHas(Dictionary<string, object> rule, string text)
        {
            string needle = J.Str(rule, "contains", "");
            if (text == null) return false;
            if (needle.Length == 0) return text.Trim().Length > 0;
            int len;
            return Ocr.Find(text.Replace("\n", " "), needle, J.Str(rule, "match_mode", "substring"), J.Num(rule, "min_ratio", 0.72), out len) >= 0;
        }

        // Fast rules (everything but text), on the capture thread under the feed lock.
        public void Evaluate(LFrame f, Dictionary<string, string> dialogs, bool confirmOnly)
        {
            foreach (var rule in Rules)
            {
                string kind = (string)rule["kind"], name = (string)rule["name"];
                if (kind == "text") continue;
                var m = Memo(rule, f);
                if (kind == "dialog")
                {
                    var previous = m.Dialogs;
                    m.Dialogs = new Dictionary<string, string>(dialogs);
                    if (previous != null && (previous.Count != dialogs.Count || previous.Keys.Any(k => !dialogs.ContainsKey(k))))
                    {
                        string needle = J.Str(rule, "contains", "").ToLowerInvariant(), dir = J.Str(rule, "transition", "either");
                        var opened = dialogs.Where(kv => !previous.ContainsKey(kv.Key) && kv.Value.ToLowerInvariant().Contains(needle) && dir != "disappears").Select(kv => (object)J.D("id", kv.Key, "title", kv.Value)).ToList();
                        var closed = previous.Where(kv => !dialogs.ContainsKey(kv.Key) && kv.Value.ToLowerInvariant().Contains(needle) && dir != "appears").Select(kv => (object)J.D("id", kv.Key, "title", kv.Value)).ToList();
                        if (opened.Count + closed.Count > 0) Push(Event(rule, f, J.D("opened", opened, "closed", closed)));
                    }
                    continue;
                }
                if (kind == "timeout")
                {
                    long elapsed = J.Mono() - Started;
                    if (!m.Fired && elapsed >= J.Long(rule, "after_ms", 1000)) { m.Fired = true; Push(Event(rule, f, J.D("elapsed_ms", elapsed))); }
                    continue;
                }
                if (J.Has(rule, "when_dialog") && !dialogs.Values.Any(t => t.ToLowerInvariant().Contains(J.Str(rule, "when_dialog", "").ToLowerInvariant()))) { State[name] = new RuleMemo { Gen = f.Gen }; continue; }
                if (f == null || f.Img == null) continue;
                if (m.Seq == f.Seq && !(confirmOnly && kind == "still")) continue;
                m.Seq = f.Seq;
                int[] region = J.Region(rule, "region");
                if (region != null && (region[2] > f.Img.Width || region[3] > f.Img.Height)) continue;   // a resize may invalidate the region, never broaden it
                var thumb = Diff.Sample(f.Img, region, 64, 36);
                var previousThumb = m.Last;
                m.Last = thumb;
                double delta = previousThumb != null ? Diff.Delta(previousThumb, thumb) : 0;
                double threshold = J.Num(rule, "threshold", 0.045);
                m.Peak = Math.Max(m.Peak, delta);
                if (kind == "visual_change")
                {
                    var reference = previousThumb;
                    if (J.Str(rule, "compare", "previous") == "baseline")
                    {
                        if (m.Base == null) m.Base = previousThumb ?? thumb;
                        reference = m.Base;
                        delta = Diff.Delta(reference, thumb);
                        m.Peak = Math.Max(m.Peak, delta);
                    }
                    bool active = delta >= threshold;
                    if (active && !m.Active)
                    {
                        var area = region ?? new[] { 0, 0, f.Img.Width, f.Img.Height };
                        Push(Event(rule, f, J.D("delta", Math.Round(delta, 4), "compare", J.Str(rule, "compare", "previous"), "changed_bounds", Diff.Bounds(reference, thumb, area))));
                    }
                    m.Active = active;
                }
                else if (kind == "still")
                {
                    long stamp = f.Arrival;
                    if (m.LastStamp >= 0 && stamp - m.LastStamp > 250) { m.Quiet = -1; m.Armed = false; }
                    m.LastStamp = stamp;
                    if (delta >= threshold) { m.Armed = true; m.Quiet = -1; }
                    else if (delta <= threshold / 2 && m.Armed)
                    {
                        if (m.Quiet < 0) m.Quiet = stamp;
                        if (stamp - m.Quiet >= J.Long(rule, "still_ms", 350)) { m.Armed = false; Push(Event(rule, f, J.D("still_ms", stamp - m.Quiet))); m.Quiet = -1; }
                    }
                    else m.Quiet = -1;
                }
            }
        }

        public static Dictionary<string, object> Event(Dictionary<string, object> rule, LFrame f, Dictionary<string, object> detail)
        {
            var ev = J.D("rule", rule["name"], "kind", rule["kind"], "at_ms", J.Mono());
            if (f != null) { ev["frame_seq"] = f.Seq; ev["generation"] = f.Gen; }
            foreach (var kv in detail) ev[kv.Key] = kv.Value;
            return ev;
        }

        // A text rule after OCR (text thread, under the feed lock).
        public void TextResult(Dictionary<string, object> rule, LFrame f, Thumb thumb, string text)
        {
            var m = Memo(rule, f);
            string old = m.Text;
            bool hadOld = m.OcrThumb != null;
            m.Text = text; m.OcrThumb = thumb;
            if (m.TextFirst == null) m.TextFirst = text;
            string needle = J.Str(rule, "contains", ""), dir = J.Str(rule, "transition", "appears");
            if (hadOld && old != null && text != old)
            {
                bool fire = needle.Length == 0
                    ? ((text.Trim().Length > 0 && dir != "disappears") || (old.Trim().Length > 0 && text.Trim().Length == 0 && dir != "appears"))
                    : ((TextHas(rule, text) && !TextHas(rule, old) && dir != "disappears") || (TextHas(rule, old) && !TextHas(rule, text) && dir != "appears"));
                if (fire) Push(Event(rule, f, J.D("before", old, "after", text, "source", "ocr")));
            }
            if (Rules.Where(r => (string)r["kind"] == "text").All(r => State.ContainsKey((string)r["name"]) && State[(string)r["name"]].OcrThumb != null)) BaselineReady = true;
        }

        public List<object> RuleState()
        {
            var outp = new List<object>();
            foreach (var rule in Rules)
            {
                string kind = (string)rule["kind"], name = (string)rule["name"];
                RuleMemo m; State.TryGetValue(name, out m);
                var row = J.D("rule", name, "kind", kind);
                if (kind == "visual_change" || kind == "still")
                {
                    row["threshold"] = J.Num(rule, "threshold", 0.045); row["peak_delta"] = Math.Round(m == null ? 0 : m.Peak, 4);
                    if (kind == "visual_change") row["compare"] = J.Str(rule, "compare", "previous");
                }
                else if (kind == "text")
                {
                    string needle = J.Str(rule, "contains", "");
                    string first = m == null ? null : m.TextFirst, last = m == null ? null : m.Text;
                    row["contains"] = needle; row["transition"] = J.Str(rule, "transition", "appears");
                    row["text_at_registration"] = first == null ? null : first.Substring(0, Math.Min(160, first.Length));
                    row["text_latest"] = last == null ? null : last.Substring(0, Math.Min(160, last.Length));
                    row["contains_at_registration"] = first == null || needle.Length == 0 ? null : (object)TextHas(rule, first);
                    row["contains_latest"] = last == null || needle.Length == 0 ? null : (object)TextHas(rule, last);
                    if (J.Str(rule, "match_mode", "") == "fuzzy" && needle.Length > 0)
                    { row["match_mode"] = "fuzzy"; row["min_ratio"] = J.Num(rule, "min_ratio", 0.72); row["ratio_latest"] = last == null ? null : (object)Math.Round(Ocr.FuzzyRatio(last, needle), 2); }
                }
                outp.Add(row);
            }
            return outp;
        }
    }

    public class Job
    {
        public Dictionary<string,object> Track,Reading;
        public int Revision;
        public Watch Condition;
        public long LostFrames,LeftMs,RightMs,EasedMs,BlindCycles,Recoveries;
        public bool Override;
        public string Id, Kind;
        public Feed Feed;
        public volatile bool Done, Cancel;
        public string StopReason, Error;
        public List<Dictionary<string, object>> Actions;
        public List<string> Held = new List<string>();
        public List<ushort> HeldDown = new List<ushort>();
        public int IntervalMs = 120;
        public long MaxRepeats = long.MaxValue, Iterations, ActionsSent, StartMono = J.Mono(), MaxDurationMs;
        public long? Deadline;
        public Watch StopWatch;
        public Dictionary<string, object> PauseRule, StopEvent;
        public Thumb PauseBase;
        public bool Paused;
        public List<object> Steps = new List<object>();
        public Dictionary<string, object> Exception;
        public Scope Scope;
        public Thread T;
    }

    public class Feed
    {
        public readonly string Id = Live.Token();
        public IntPtr Win;
        public Scope Scope;
        public int IdleMs;
        public long Used = J.Mono();
        public readonly object Cv = new object();
        public LFrame Latest;
        public readonly List<HistEntry> History = new List<HistEntry>();
        long lastHist, lastPrint = -100000;
        public long Seq;
        public int Gen;
        int[] geom;
        public string Status = "starting", Error, Source;
        public double Coverage;
        public readonly Dictionary<string, Watch> Watches = new Dictionary<string, Watch>();
        public Job Job;
        public Dictionary<string, string> Dialogs = new Dictionary<string, string>();
        public volatile bool Stopped;
        public long Captures, CaptureMsTotal;

        public void Start()
        {
            var t = new Thread(CaptureLoop) { IsBackground = true, Name = "feed-capture" }; t.Start();
            var o = new Thread(TextLoop) { IsBackground = true, Name = "feed-ocr" }; o.Start();
        }

        public void Close(string reason)
        {
            Job job;
            lock (Cv)
            {
                if (Stopped) return;
                Stopped = true; Status = reason;
                job = Job;
                if (Latest != null) { Latest.Img.Dispose(); Latest = null; }
                foreach (var h in History) h.Thumb.Dispose();
                History.Clear();
                Monitor.PulseAll(Cv);
            }
            if (job != null && !job.Done) { job.Cancel = true; job.StopReason = job.StopReason ?? "feed_" + reason; }
        }

        void CaptureLoop()
        {
            long lastDialogs = 0;
            while (!Stopped)
            {
                long t0 = J.Mono();
                lock(Cv) foreach(var w in Watches.Values.Where(w=>w.RetireAt!=0 && w.RetireAt<t0 && !w.Waiting).ToList()) {
                    w.Closed=true; Watches.Remove(w.Id);
                }
                if (t0 - Used > IdleMs && (Job == null || Job.Done)) { Close("idle"); break; }
                try
                {
                    var g = Tools.Geometry(Win);
                    lock (Cv)
                    {
                        if (geom == null || !geom.SequenceEqual(g.Region))
                        {
                            geom = g.Region; Gen++;
                            if (Latest != null) { Latest.Img.Dispose(); Latest = null; }
                            foreach (var h in History) h.Thumb.Dispose();
                            History.Clear();
                        }
                    }
                    if (t0 - lastDialogs >= 250)
                    {
                        lastDialogs = t0;
                        var d = new Dictionary<string, string>();
                        foreach (var p in Desk.Popups(Win)) if (Desk.ClassOf(p) != "tooltips_class32") d[Desk.IdOf(p)] = Desk.Describe(p).Title;
                        lock (Cv) { if (d.Count != Dialogs.Count || d.Keys.Any(k => !Dialogs.ContainsKey(k))) { Dialogs = d; Monitor.PulseAll(Cv); } }
                    }
                    double cov = Desk.Coverage(Win, g.Boxes);
                    Bitmap bmp; bool fresh; string source;
                    if (cov >= 0.999 && Presence.Covered(Win).Count==0) bmp = Desk.Capture(g.Region, out source, out fresh);
                    else if (t0 - lastPrint >= 250) { lastPrint = t0; bmp = Tools.RegionPrint(g); fresh = true; source = "printwindow"; }
                    else { Sleep(t0, 66); continue; }
                    Captures++; CaptureMsTotal += J.Mono() - t0;
                    Publish(bmp, fresh, cov, source);
                }
                catch (Exception e)
                {
                    lock (Cv) { Status = "unavailable"; Error = e.Message; Monitor.PulseAll(Cv); }
                    Thread.Sleep(250);
                    continue;
                }
                Sleep(t0, 66);
            }
        }

        static void Sleep(long t0, int period) { int left = (int)(t0 + period - J.Mono()); if (left > 0) Thread.Sleep(left); }

        void Publish(Bitmap bmp, bool fresh, double cov, string source)
        {
            lock (Cv)
            {
                if (Stopped) { bmp.Dispose(); return; }
                long now = J.Mono();
                Coverage = cov; Source = source; Error = null;
                if (!fresh && Latest != null && Latest.Img.Width == bmp.Width && Latest.Img.Height == bmp.Height)
                {
                    bmp.Dispose();
                    Latest.Arrival = now;
                    Status = "live";
                    foreach (var w in Watches.Values) if (!w.Closed) w.Evaluate(Latest, Dialogs, true);
                    Monitor.PulseAll(Cv);
                    return;
                }
                if (Latest != null && (Latest.Img.Width != bmp.Width || Latest.Img.Height != bmp.Height))
                {
                    Gen++;
                    foreach (var h in History) h.Thumb.Dispose();
                    History.Clear();
                }
                if (Latest != null) Latest.Img.Dispose();
                Seq++;
                Latest = new LFrame { Seq = Seq, Gen = Gen, Arrival = now, Img = bmp, Source = source };
                if (now - lastHist >= 125)
                {
                    lastHist = now;
                    var th = Ring.Fit(bmp, 480);
                    if (th == bmp) th = Desk.Crop(bmp, new[] { 0, 0, bmp.Width, bmp.Height });
                    History.Add(new HistEntry { Seq = Seq, Gen = Gen, Arrival = now, Thumb = th, FullW = bmp.Width, FullH = bmp.Height });
                    if (History.Count > 40) { History[0].Thumb.Dispose(); History.RemoveAt(0); }
                }
                Status = "live";
                foreach (var w in Watches.Values) if (!w.Closed) w.Evaluate(Latest, Dialogs, false);
                Monitor.PulseAll(Cv);
            }
        }

        // OCR for text rules: off the capture thread, each rule at most every 250 ms, only when its region changed.
        void TextLoop()
        {
            while (!Stopped)
            {
                Thread.Sleep(80);
                var work = new List<Tuple<Watch, Dictionary<string, object>, Bitmap, Thumb, LFrame>>();
                lock (Cv)
                {
                    if (Latest == null) continue;
                    foreach (var w in Watches.Values)
                    {
                        if (w.Closed) continue;
                        foreach (var rule in w.Rules)
                        {
                            if ((string)rule["kind"] != "text") continue;
                            RuleMemo m; w.State.TryGetValue((string)rule["name"], out m);
                            if (m != null && m.Gen == Latest.Gen && J.Mono() - m.OcrAt < 250) continue;
                            int[] region = J.Region(rule, "region");
                            if (region[2] > Latest.Img.Width || region[3] > Latest.Img.Height) continue;
                            var thumb = Diff.Sample(Latest.Img, region, 64, 36);
                            if (m != null && m.Gen == Latest.Gen && m.OcrThumb != null && Diff.Delta(m.OcrThumb, thumb) < 0.001) continue;
                            if (m != null) m.OcrAt = J.Mono();
                            work.Add(Tuple.Create(w, rule, Desk.Crop(Latest.Img, region), thumb, new LFrame { Seq = Latest.Seq, Gen = Latest.Gen, Arrival = Latest.Arrival }));
                        }
                    }
                }
                foreach (var item in work)
                {
                    string text = null, err = null;
                    try { text = Ocr.Joined(Ocr.Read(item.Item3, 2)); }
                    catch (Exception e) { err = e.Message; }
                    finally { item.Item3.Dispose(); }
                    lock (Cv)
                    {
                        if (Stopped) return;
                        item.Item1.OcrAttempts++;
                        if (err != null) { item.Item1.OcrErrors++; item.Item1.Push(Watch.Event(item.Item2, item.Item5, J.D("error", "OCR unavailable: " + err))); }
                        else { item.Item1.TextResult(item.Item2, item.Item5, item.Item4, text); var m = item.Item1.State[(string)item.Item2["name"]]; m.OcrAt = J.Mono(); }
                        Monitor.PulseAll(Cv);
                    }
                }
            }
        }

        public Dictionary<string, object> Meta(LFrame f)
        {
            lock (Cv)
            {
                var r = J.D("feed", Id, "window_id", Desk.IdOf(Win), "status", Status, "history_frames", History.Count, "history_interval_ms", 125,
                    "history_span_ms", History.Count > 1 ? History[History.Count - 1].Arrival - History[0].Arrival : 0, "source", Source, "capture_source", Source, "coverage", Math.Round(Coverage, 3));
                if (f == null && Status == "live" && Latest == null) r["status"] = "awaiting_frame";
                if (Error != null) r["error"] = Error;
                if (f != null)
                {
                    r["seq"] = f.Seq; r["generation"] = f.Gen; r["arrival_ms"] = f.Arrival; r["age_ms"] = Math.Max(0, J.Mono() - f.Arrival);
                    r["timestamp_source"] = "agent_monotonic_arrival"; r["width"] = f.Img == null ? 0 : f.Img.Width; r["height"] = f.Img == null ? 0 : f.Img.Height;
                    r["window_region_hint"] = new[] { 0, 0, r["width"], r["height"] };
                }
                return r;
            }
        }
    }

    public static partial class Live
    {
        public static readonly HashSet<string> Names = new HashSet<string> { "open_feed", "close_feed", "latest_frame", "burst_sheet", "watch", "unwatch",
            "start_reflex", "start_checked_chain", "cancel_live_job", "frame_archive_stats", "update_live_job", "live_job_status", "timer","live_clip","track_probe","start_tracker" };
        static readonly RandomNumberGenerator rng = RandomNumberGenerator.Create();
        static readonly List<Feed> all = new List<Feed>();

        public static string Token()
        {
            var b = new byte[18]; rng.GetBytes(b);
            return Convert.ToBase64String(b).Replace('+', '-').Replace('/', '_').TrimEnd('=');
        }

        public static void Housekeep() { lock (all) all.RemoveAll(f => f.Stopped); }

        static Feed Get(Scope sc, Dictionary<string, object> a)
        {
            string id = J.Str(a, "feed", null);
            var f = sc.Feed;
            if (f == null || f.Id != id) throw new UserError("Unknown live feed (open_feed returns the feed id; a feed belongs to the session that opened it)");
            if (f.Stopped) throw new UserError("Live feed is closed (" + f.Status + "); open_feed again");
            f.Used = J.Mono();
            return f;
        }

        // Live guard on an input action: the decision frame must still be current (same geometry, fresh enough).
        public static string GuardCheck(Scope sc, Dictionary<string, object> g)
        {
            var f = sc.Feed;
            if (f == null || f.Id != J.Str(g, "feed", null) || f.Stopped) return "The live feed of the guard is not open";
            lock (f.Cv)
            {
                if (f.Latest == null) return "The live feed has no current frame";
                if (f.Latest.Gen != J.Long(g, "generation", -1)) return "Window geometry changed since the decision frame (generation " + f.Latest.Gen + ")";
                if (J.Long(g, "seq", 0) > f.Latest.Seq) return "The decision frame is newer than the feed (bad seq)";
                long age = J.Mono() - f.Latest.Arrival;
                if (age > J.Int(g, "max_age_ms", 500, 20, 5000)) return "The live frame is " + age + " ms old";
                if (!Desk.OwnsForeground(f.Win)) return "Attached window lost the foreground";
            }
            return null;
        }

        static Dictionary<string, object> ConvertRule(Dictionary<string, object> rule)
        {
            var space = J.Obj(rule, "region_space");
            if (space == null) return rule;
            var r0 = J.Region(rule, "region");
            if (r0 == null) throw new UserError("region_space needs a region to convert");
            int[] s = J.Region(space, "region");
            var size = J.Arr(space, "image_size");
            int w = Convert.ToInt32(size[0]), h = Convert.ToInt32(size[1]);
            if (!(r0[2] <= w && r0[3] <= h)) throw new UserError("region [" + string.Join(", ", r0) + "] is outside the " + w + "x" + h + " image named in region_space");
            double sx = (double)(s[2] - s[0]) / w, sy = (double)(s[3] - s[1]) / h;
            var outp = new Dictionary<string, object>(rule);
            outp.Remove("region_space");
            outp["region"] = new object[] { s[0] + (int)Math.Floor(r0[0] * sx), s[1] + (int)Math.Floor(r0[1] * sy), s[0] + (int)Math.Ceiling(r0[2] * sx), s[1] + (int)Math.Ceiling(r0[3] * sy) };
            return outp;
        }

        public static List<Dictionary<string, object>> Rules(object[] raw, Feed f, bool allowEmpty)
        {
            if (raw == null) raw = new object[0];
            if (!allowEmpty && (raw.Length < 1 || raw.Length > 8)) throw new UserError("Use 1-8 uniquely named rules");
            var rules = new List<Dictionary<string, object>>();
            var names = new HashSet<string>();
            foreach (var o in raw)
            {
                var r = o as Dictionary<string, object>;
                if (r == null) throw new UserError("Each rule is an object");
                r = ConvertRule(r);
                string name = J.Str(r, "name", null), kind = J.Str(r, "kind", null);
                if (name == null || name.Length < 1 || name.Length > 80) throw new UserError("Rule names must be between 1 and 80 characters");
                if (!names.Add(name)) throw new UserError("Use 1-8 uniquely named rules");
                if (!new[] { "dialog", "text", "still", "visual_change", "timeout" }.Contains(kind)) throw new UserError("Unknown live rule kind");
                foreach (var k in new[] { "contains", "when_dialog" }) if (J.Str(r, k, "").Length > 128) throw new UserError(k + " must be a short string");
                string mode = J.Str(r, "match_mode", "substring");
                if (mode != "substring" && mode != "whole_word" && mode != "fuzzy") throw new UserError("Unknown text match mode");
                if (J.Has(r, "min_ratio") && (J.Num(r, "min_ratio", 0) < 0.5 || J.Num(r, "min_ratio", 0) > 1)) throw new UserError("min_ratio must be between 0.5 and 1");
                if (mode == "fuzzy" && string.Join("", J.Str(r, "contains", "").Split((char[])null, StringSplitOptions.RemoveEmptyEntries)).Length < 3) throw new UserError("fuzzy matching needs at least 3 characters in contains");
                string compare = J.Str(r, "compare", "previous");
                if (compare != "previous" && compare != "baseline") throw new UserError("compare must be 'previous' or 'baseline'");
                if (J.Has(r, "compare") && kind != "visual_change") throw new UserError("compare applies to visual_change rules only");
                int[] region = J.Region(r, "region");
                if (kind == "text" && region == null) throw new UserError("Text rules require a small region");
                double th = J.Num(r, "threshold", 0.045);
                if (!(th > 0 && th <= 1)) throw new UserError("threshold must be in (0, 1]");
                J.Int(r, "still_ms", 350, 50, 5000); J.Int(r, "after_ms", 1000, 50, 25000);
                if (region != null && f != null)
                    lock (f.Cv) if (f.Latest != null && (region[2] > f.Latest.Img.Width || region[3] > f.Latest.Img.Height)) throw new UserError("Region is outside the live frame (" + f.Latest.Img.Width + "x" + f.Latest.Img.Height + ")");
                rules.Add(r);
            }
            return rules;
        }

        static Watch Register(Feed f, List<Dictionary<string, object>> rules, string jobId)
        {
            lock (f.Cv)
            {
                if (f.Stopped || f.Latest == null) throw new UserError("Live feed is not ready; check latest_frame");
                if (f.Watches.Values.Count(x => x.JobId == null) >= 6 && jobId == null) throw new UserError("Watch limit reached; unwatch completed subscriptions");
                var w = new Watch { Id = Token(), Rules = rules, JobId = jobId };
                w.Evaluate(f.Latest, f.Dialogs, false);
                if (rules.Any(r => (string)r["kind"] == "text")) w.BaselineReady = false;
                f.Watches[w.Id] = w;
                Monitor.PulseAll(f.Cv);
                return w;
            }
        }

        static Dictionary<string, object> Report(Feed f, Watch w, int waitMs)
        {
            long until = J.Mono() + waitMs;
            lock (f.Cv)
            {
                while (!w.BaselineReady && J.Mono() < until && !f.Stopped) Monitor.Wait(f.Cv, 30);
                var rules = w.RuleState();
                var warnings = new List<string>();
                foreach (Dictionary<string, object> row in rules)
                {
                    if ((string)row["kind"] != "text" || ((string)row["contains"]).Length == 0) continue;
                    if (row["text_at_registration"] == null) warnings.Add(row["rule"] + ": the first OCR pass has not finished; text_at_registration is unknown");
                    else if ((string)row["transition"] == "disappears" && Equals(row["contains_at_registration"], false))
                        warnings.Add(row["rule"] + ": OCR does not read '" + row["contains"] + "' in this region now (it reads '" + row["text_at_registration"] + "'), so its disappearance cannot be seen. Check the region, or use a visual_change rule with compare:'baseline'.");
                    else if ((string)row["transition"] == "appears" && Equals(row["contains_at_registration"], true))
                        warnings.Add(row["rule"] + ": '" + row["contains"] + "' is already present; the rule fires only when it appears again after leaving");
                }
                var r = J.D("rules", rules);
                if (warnings.Count > 0) r["warnings"] = warnings;
                return r;
            }
        }

        // A JPEG of the newest frame (region in feed pixels), at most maxWidth wide.
        static Reply WithFrame(Dictionary<string, object> data, Feed f, int[] region, int maxWidth)
        {
            Bitmap img = null;
            lock (f.Cv)
            {
                if (f.Latest != null)
                {
                    var r = region ?? new[] { 0, 0, f.Latest.Img.Width, f.Latest.Img.Height };
                    if (r[2] > f.Latest.Img.Width || r[3] > f.Latest.Img.Height) throw new UserError("Region is outside the live frame (" + f.Latest.Img.Width + "x" + f.Latest.Img.Height + ")");
                    img = Desk.Crop(f.Latest.Img, r);
                    data["region"] = r;
                }
            }
            var reply = new Reply(data, img, null) { MaxSide = Math.Max(96, maxWidth), JpegQuality = 82 };
            if (img != null)
            {
                // max_width bounds the width (the Linux live feed's thumbnail rule)
                double f2 = Math.Min(1.0, (double)maxWidth / img.Width);
                reply.MaxSide = Math.Max(1, (int)Math.Round(Math.Max(img.Width, img.Height) * f2));
                data["image_size"] = new[] { (int)Math.Round(img.Width * f2), (int)Math.Round(img.Height * f2) };
            }
            return reply;
        }

        static Reply Look(Dictionary<string, object> data, Feed f, Dictionary<string, object> look)
        {
            if (look == null) return new Reply(data);
            return WithFrame(data, f, J.Region(look, "region"), J.Int(look, "max_width", 480, 96, 960));
        }

        public static Reply Call(Session s, Scope sc, string name, Dictionary<string, object> a, Dictionary<string, object> meta)
        {
            var reply=Dispatch(s,sc,name,a,meta);
            if(J.Has(a,"clip")) reply.Data["clip"]=Video.Summary(Get(sc,a),J.Obj(a,"clip"),Video.Inline(meta));
            return reply;
        }

        static Reply Dispatch(Session s, Scope sc, string name, Dictionary<string, object> a, Dictionary<string, object> meta)
        {
            switch (name)
            {
                case "timer": return Timer(sc, a);
                case "frame_archive_stats":
                    {
                        var u = Ring.Usage();
                        u["feeds_open"] = sc.Feed != null && !sc.Feed.Stopped ? 1 : 0;
                        u["dxgi_outputs"] = Dxgi.Describe(); u["dxgi_error"] = Dxgi.LastError; u["dxgi_frames_seen"] = Dxgi.FramesSeen;
                        if (sc.Feed != null) { u["feed_captures"] = sc.Feed.Captures; u["feed_capture_ms_mean"] = sc.Feed.Captures == 0 ? 0 : sc.Feed.CaptureMsTotal / sc.Feed.Captures; }
                        u["note"] = "Windows keeps stills in the shared picture ring; there is no separate frame archive queue (nothing is dropped).";
                        return new Reply(u);
                    }
                case "open_feed":
                    {
                        int idle = J.Int(a, "idle_ms", 120000, 3000, 300000);
                        IntPtr h = Tools.Attached(sc);
                        Tools.Geometry(h);
                        if (sc.Feed != null) sc.Feed.Close("reopened");
                        var f = new Feed { Win = h, Scope = sc, IdleMs = idle };
                        sc.Feed = f;
                        lock (all) all.Add(f);
                        f.Start();
                        long until = J.Mono() + 2000;
                        lock (f.Cv) while (f.Latest == null && !f.Stopped && J.Mono() < until) Monitor.Wait(f.Cv, 50);
                        LFrame fr; lock (f.Cv) fr = f.Latest;
                        return new Reply(f.Meta(fr));
                    }
            }
            var feed = Get(sc, a);
            switch (name)
            {
                case "live_clip": return new Reply(Video.Clip(feed,a,Video.Inline(meta)));
                case "track_probe": return Probe(feed,a);
                case "start_tracker": return StartTracker(sc,feed,a,meta);
                case "close_feed":
                    {
                        feed.Close("closed"); sc.Feed = null;
                        return new Reply(feed.Meta(null));
                    }
                case "latest_frame":
                    {
                        int maxAge = J.Int(a, "max_age_ms", 250, 20, 5000);
                        LFrame fr; lock (feed.Cv) fr = feed.Latest;
                        var meta2 = feed.Meta(fr);
                        if (fr == null || (long)meta2["age_ms"] > maxAge) { if (fr != null) meta2["status"] = "stale"; return new Reply(meta2); }
                        var view = J.Obj(a, "view");
                        int[] region = J.Region(a, "region");
                        if (view != null && J.Bool(a, "return_image", true))
                        {
                            var v = new Dictionary<string, object>(view);
                            if (!v.ContainsKey("region") && region != null) v["region"] = new object[] { region[0], region[1], region[2], region[3] };
                            return Burst(feed, v, meta2);
                        }
                        if (!J.Bool(a, "return_image", true)) { meta2["region"] = region ?? new[] { 0, 0, fr.Img.Width, fr.Img.Height }; return new Reply(meta2); }
                        return WithFrame(meta2, feed, region, J.Int(a, "max_width", 960, 96, 960));
                    }
                case "burst_sheet":
                    {
                        LFrame fr; lock (feed.Cv) fr = feed.Latest;
                        return Burst(feed, a, feed.Meta(fr));
                    }
                case "watch":
                    {
                        var rules = Rules(J.Arr(a, "rules"), feed, false);
                        var w = Register(feed, rules, null);
                        var r = J.D("feed", feed.Id, "watch", w.Id, "status", "registered");
                        foreach (var kv in Report(feed, w, rules.Any(x => (string)x["kind"] == "text") ? 900 : 0)) r[kv.Key] = kv.Value;
                        return new Reply(r);
                    }
                case "unwatch":
                    {
                        lock (feed.Cv)
                        {
                            Watch w;
                            if (!feed.Watches.TryGetValue(J.Str(a, "watch", ""), out w)) throw new UserError("Unknown live watch");
                            feed.Watches.Remove(w.Id); w.Closed = true; Monitor.PulseAll(feed.Cv);
                        }
                        return new Reply(J.D("status", "closed"));
                    }
                case "start_reflex": return StartReflex(sc, feed, a, meta);
                case "start_checked_chain": return StartChain(sc, feed, a, meta);
                case "update_live_job":
                    {
                        var job = JobOf(feed, J.Str(a, "job", null));
                        lock (feed.Cv)
                        {
                            if(job.Track!=null) {
                                var spec=new Dictionary<string,object>(job.Track);
                                foreach(var kv in J.Obj(a,"track") ?? J.D()) spec[kv.Key]=kv.Value;
                                job.Track=TrackSpec(spec,feed.Latest.Img,false);
                                if(J.Has(a,"held")) job.Held=ValidHeld(J.Strings(a,"held"));
                                return new Reply(J.D("status","updated","job",job.Id,"revision",++job.Revision,"track",job.Track,"held",job.Held,"reading",job.Reading));
                            }
                            if (J.Has(a, "actions")) job.Actions = ValidActions(J.Arr(a, "actions"));
                            if (J.Has(a, "held")) job.Held = ValidHeld(J.Strings(a, "held"));
                            if (J.Has(a, "interval_ms")) job.IntervalMs = J.Int(a, "interval_ms", 120, 30, 2000);
                        }
                        return Look(Status(job), feed, J.Obj(a, "look"));
                    }
                case "live_job_status":
                    {
                        var job = feed.Job;
                        if (job == null) return Look(J.D("feed", feed.Id, "job", null, "status", "none"), feed, J.Obj(a, "look"));
                        return Look(Status(job), feed, J.Obj(a, "look"));
                    }
                case "cancel_live_job":
                    {
                        var job = JobOf(feed, J.Str(a, "job", null));
                        job.Cancel = true; job.StopReason = job.StopReason ?? "cancelled";
                        if (job.T != null) job.T.Join(2500);
                        return new Reply(Status(job));
                    }
            }
            throw new UserError("unknown live tool: " + name);
        }

        static Reply Timer(Scope sc, Dictionary<string, object> a)
        {
            string action = J.Str(a, "action", null), name = J.Str(a, "name", "benchmark");
            long now = J.Mono();
            lock (sc.Timers)
            {
                long[] t;
                if (action == "start")
                {
                    long dur = J.Has(a, "duration_ms") ? J.Int(a, "duration_ms", 1, 1, 86400000) : -1;
                    t = new[] { now, dur, -1, J.NowMs() };
                    sc.Timers[name] = t;
                    return new Reply(J.D("name", name, "status", "running", "started_unix_ms", t[3], "duration_ms", dur < 0 ? null : (object)dur, "deadline_ms", dur < 0 ? null : (object)(t[3] + dur), "elapsed_ms", 0));
                }
                if (!sc.Timers.TryGetValue(name, out t)) return new Reply(J.D("name", name, "status", "not_found"));
                if (action == "stop" && t[2] < 0) t[2] = now;
                if (action != "stop" && action != "status") throw new UserError("action must be start, status or stop");
                long end = t[2] >= 0 ? t[2] : now, elapsed = end - t[0];
                string status = t[2] >= 0 ? "stopped" : (t[1] >= 0 && elapsed >= t[1] ? "expired" : "running");
                return new Reply(J.D("name", name, "status", status, "started_unix_ms", t[3], "elapsed_ms", elapsed, "duration_ms", t[1] < 0 ? null : (object)t[1],
                    "remaining_ms", t[1] < 0 ? null : (object)Math.Max(0, t[1] - elapsed), "deadline_ms", t[1] < 0 ? null : (object)(t[3] + t[1])));
            }
        }

        static Reply Burst(Feed f, Dictionary<string, object> o, Dictionary<string, object> meta)
        {
            string layout = J.Str(o, "layout", "2x2");
            if (layout != "2x2" && layout != "3x2") throw new UserError("layout must be 2x2 or 3x2");
            int windowMs = J.Int(o, "window_ms", 2500, 200, 3500), cols = layout == "3x2" ? 3 : 2, n = cols * 2;
            int[] region = J.Region(o, "region");
            var picks = new List<Tuple<Bitmap, long, long>>();
            lock (f.Cv)
            {
                if (f.Latest == null) return new Reply(meta);
                long now = J.Mono();
                var hist = f.History.Where(h => now - h.Arrival <= windowMs && h.Gen == f.Latest.Gen).ToList();
                var chosen = new List<HistEntry>();
                if (hist.Count <= n) chosen = hist;
                else for (int i = 0; i < n; i++) chosen.Add(hist[(int)Math.Round(i * (hist.Count - 1) / (double)(n - 1))]);
                foreach (var h in chosen)
                {
                    double sx = (double)h.Thumb.Width / h.FullW, sy = (double)h.Thumb.Height / h.FullH;
                    var r = region == null ? new[] { 0, 0, h.Thumb.Width, h.Thumb.Height } : new[] { (int)(region[0] * sx), (int)(region[1] * sy), Math.Max((int)(region[0] * sx) + 1, (int)Math.Ceiling(region[2] * sx)), Math.Max((int)(region[1] * sy) + 1, (int)Math.Ceiling(region[3] * sy)) };
                    picks.Add(Tuple.Create(Desk.Crop(h.Thumb, r), h.Seq, now - h.Arrival));
                }
                if (picks.Count == 0) picks.Add(Tuple.Create(Ring.Fit(Desk.Crop(f.Latest.Img, region ?? new[] { 0, 0, f.Latest.Img.Width, f.Latest.Img.Height }), 480), f.Latest.Seq, now - f.Latest.Arrival));
            }
            int tw = picks.Max(p => p.Item1.Width), th = picks.Max(p => p.Item1.Height), rows = (picks.Count + cols - 1) / cols;
            var sheet = new Bitmap(tw * Math.Min(cols, picks.Count), (th + 18) * rows, PixelFormat.Format32bppRgb);
            using (var g = Graphics.FromImage(sheet))
            using (var font = new Font("Segoe UI", 9f))
            {
                g.Clear(Color.Black);
                for (int i = 0; i < picks.Count; i++)
                {
                    int x = (i % cols) * tw, y = (i / cols) * (th + 18);
                    g.DrawImageUnscaled(picks[i].Item1, x, y + 18);
                    g.DrawString("seq " + picks[i].Item2 + "  -" + picks[i].Item3 + " ms", font, Brushes.White, x + 4, y + 2);
                    picks[i].Item1.Dispose();
                }
            }
            meta["tiles"] = picks.Select(p => (object)J.D("seq", p.Item2, "age_ms", p.Item3)).ToList();
            meta["layout"] = layout; meta["region"] = region;
            return new Reply(meta, sheet, null) { MaxSide = 1440, JpegQuality = 82 };
        }

        // ---- waits ------------------------------------------------------------------------------------------------------

        public static Reply Wait(Session s, Scope sc, string name, Dictionary<string, object> a, ManualResetEvent cancel, bool inline)
        {
            var feed = Get(sc, a);
            Watch w; Dictionary<string, object> extra = null; int maxWidth = 960; int[] lookRegion = null;
            if (name == "wait_for")
            {
                var rules = Rules(J.Arr(a, "rules"), feed, false);
                var keys = J.Strings(a, "keys");
                if (keys != null) foreach (var k in keys) Input.Chord(k);
                w = Register(feed, rules, null);
                w.AutoRemove = true;
                if (rules.Any(x => (string)x["kind"] == "text")) { long until = J.Mono() + 900; lock (feed.Cv) while (!w.BaselineReady && J.Mono() < until && !feed.Stopped) Monitor.Wait(feed.Cv, 30); }
                if (keys != null && keys.Count > 0)
                {
                    try
                    {
                        lock (Agent.DeskLock)
                        {
                            if(sc.Win!=feed.Win) throw new UserError("window_gone");
                            var sent = Tools.PressKeys(sc, keys, J.Num(a, "hold_ms", 60), J.Num(a, "gap_ms", 90), null, null, null, null, 1, false);
                            extra = J.D("keys_sent", sent["keys_sent"], "keys_stop_reason", sent["stop_reason"]);
                            if((string)sent["stop_reason"]!="completed") {
                                lock(feed.Cv) { w.Closed=true; feed.Watches.Remove(w.Id); }
                                extra["stop_reason"]=sent["stop_reason"]; return new Reply(extra);
                            }
                        }
                    }
                    catch { lock (feed.Cv) { w.Closed = true; feed.Watches.Remove(w.Id); } throw; }
                }
                var look = J.Obj(a, "look");
                if (look != null) { lookRegion = J.Region(look, "region"); maxWidth = J.Int(look, "max_width", 480, 96, 960); } else maxWidth = 480;
            }
            else
            {
                lock (feed.Cv)
                {
                    if (!feed.Watches.TryGetValue(J.Str(a, "watch", ""), out w)) throw new UserError("Unknown watch or it already has an active wait");
                    if (w.Waiting) throw new UserError("Unknown watch or it already has an active wait");
                }
                var view = J.Obj(a, "view");
                if (view != null) { lookRegion = J.Region(view, "region"); }
            }
            int timeout = J.Int(a, "timeout_ms", 20000, 1, 25000);
            long end = J.Mono() + timeout;
            var events = new List<Dictionary<string, object>>();
            string status;
            lock (feed.Cv)
            {
                w.Waiting = true;
                while (w.Events.Count == 0 && !feed.Stopped && !w.Closed && J.Mono() < end && !cancel.WaitOne(0)) { feed.Used = J.Mono(); Monitor.Wait(feed.Cv, 50); }
                events.AddRange(w.Events); w.Events.Clear();
                status = events.Count > 0 ? "event" : feed.Stopped ? "feed_closed" : w.Closed ? "unwatched" : cancel.WaitOne(0) ? "cancelled" : "timeout";
                w.Waiting = false;
                if (w.AutoRemove) { w.Closed = true; feed.Watches.Remove(w.Id); }
            }
            LFrame fr; lock (feed.Cv) fr = feed.Latest;
            var r = feed.Meta(fr);
            r["watch"] = w.Id; r["status"] = status; r["events"] = events; r["dropped_events"] = w.Dropped;
            lock (feed.Cv) r["rules"] = w.RuleState();
            if (w.JobId != null && feed.Job != null && feed.Job.Id == w.JobId) r["job"] = Status(feed.Job);
            if (extra != null) foreach (var kv in extra) r[kv.Key] = kv.Value;
            if(J.Has(a,"clip") && fr!=null && !feed.Stopped) r["clip"]=Video.Summary(feed,J.Obj(a,"clip"),inline);
            if (!J.Bool(a, "return_image", true) || fr == null || feed.Stopped) return new Reply(r);
            return WithFrame(r, feed, lookRegion, maxWidth);
        }

        // ---- jobs -------------------------------------------------------------------------------------------------------

        static Job JobOf(Feed f, string id)
        {
            var job = f.Job;
            if (job == null || job.Id != id) throw new UserError("Unknown live job");
            return job;
        }

        static List<Dictionary<string, object>> ValidActions(object[] raw)
        {
            if (raw == null || raw.Length < 1 || raw.Length > 4) throw new UserError("Use 1-4 actions");
            var list = new List<Dictionary<string, object>>();
            foreach (var o in raw)
            {
                var d = o as Dictionary<string, object>;
                if (d == null) throw new UserError("Each action is an object");
                if (J.Has(d, "key")) Input.Chord(J.Str(d, "key", null));
                else if (J.Obj(d, "click") == null) throw new UserError("An action needs key or click");
                J.Int(d, "hold_ms", 45, 0, 2000);
                list.Add(d);
            }
            return list;
        }

        static List<string> ValidHeld(List<string> held)
        {
            if (held == null) return new List<string>();
            if (held.Count > 4) throw new UserError("At most 4 held keys");
            foreach (var k in held) Input.Chord(k);
            return held;
        }

        static Dictionary<string, object> Status(Job j)
        {
            long elapsed = J.Mono() - j.StartMono;
            var r = J.D("feed", j.Feed.Id, "job", j.Id, "kind", j.Kind, "status", j.Done ? "done" : (j.Paused ? "paused" : "running"), "stop_reason", j.StopReason,
                "iterations", j.Iterations, "actions_sent", j.ActionsSent, "elapsed_ms", elapsed, "remaining_ms", Math.Max(0, j.MaxDurationMs - elapsed),
                "actions", j.Actions, "held", j.Held, "interval_ms", j.IntervalMs, "watch", j.StopWatch == null ? null : j.StopWatch.Id);
            if (j.Error != null) r["error"] = j.Error;
            if (j.StopEvent != null) r["stop_event"] = j.StopEvent;
            if (j.Kind == "checked_chain") r["steps"] = j.Steps;
            if(j.Track!=null) { r["track"]=j.Track; r["reading"]=j.Reading; r["actions_dispatched"]=j.ActionsSent; r["paused_ms"]=0; }
            return r;
        }

        static bool StillAllowed(Job j)
        {
            if (Guard.InBlock(DateTime.Now) == null) return true;
            string why;
            return j.Exception != null && Guard.Exception(J.D(Guard.MetaKey, j.Exception), J.NowMs(), out why) != null;
        }

        static string Act(Job j, Dictionary<string, object> action)
        {
            lock (Agent.DeskLock)
            {
                var sc = j.Scope;
                if(j.Cancel || j.Feed.Stopped || sc.Win!=j.Feed.Win) return "window_gone";
                string blocked=Presence.Stop(j.Feed.Win); if(blocked!=null) return blocked;
                if (!Desk.OwnsForeground(j.Feed.Win)) return "focus_lost";
                if (J.Has(action, "key"))
                {
                    var stop = Input.PressChord(Input.Chord(J.Str(action, "key", null)), J.Int(action, "hold_ms", 45, 0, 2000), Tools.FocusGuard(sc));
                    if (stop != null) return stop;
                }
                else
                {
                    var click = J.Obj(action, "click");
                    var r = Tools.AppClickPublic(sc, J.Num(click, "x", 0), J.Num(click, "y", 0), J.Obj(click, "capture"), "left", 1, null);
                    if ((int)r["clicks_sent"] == 0) return (string)r["stop_reason"];
                }
                j.ActionsSent++;
                return null;
            }
        }

        static void SyncHeld(Job j, bool release, IEnumerable<string> overrideKeys=null)
        {
            lock (Agent.DeskLock)
            {
                var want = release ? new List<ushort>() : (overrideKeys ?? j.Held).SelectMany(Input.Chord).Distinct().ToList();
                Exception error=null;
                foreach (var vk in j.HeldDown.AsEnumerable().Reverse().Except(want).ToList()) {
                    try { Input.Key(vk,false); j.HeldDown.Remove(vk); } catch(Exception e) { error=e; }
                }
                if(error!=null) throw error;
                if (!release) Presence.Require(Presence.Stop(j.Feed.Win));
                if (!release && Desk.OwnsForeground(j.Feed.Win))
                    foreach (var vk in want.Except(j.HeldDown).ToList()) { Input.Key(vk,true); j.HeldDown.Add(vk); }
            }
        }

        static void Finish(Job j, string reason)
        {
            try { SyncHeld(j, true); } catch (Exception e) { j.Error = e.Message; }
            var f = j.Feed;
            lock (f.Cv)
            {
                j.StopReason = j.StopReason ?? reason;
                j.Done = true;
                if(j.Track!=null && j.StopWatch!=null) {
                    var change=J.D("job",j.Id,"reason",j.StopReason,"reading",j.Reading,"iterations",j.Iterations,"actions_dispatched",j.ActionsSent,
                        "lost_frames",j.LostFrames,"left_ms",j.LeftMs,"right_ms",j.RightMs,"eased_ms",j.EasedMs,"blind_cycles",j.BlindCycles,"recoveries",j.Recoveries);
                    if(j.Error!=null) change["error"]=j.Error;
                    if(j.Condition!=null && j.Condition.FirstEvent!=null) change["matched"]=j.Condition.FirstEvent;
                    j.StopWatch.Push(J.D("rule","completion","kind","reflex","change",change,"detected_ms",J.Mono(),"frame_seq",f.Latest==null?null:(object)f.Latest.Seq));
                    j.StopWatch.RetireAt=J.Mono()+30000;
                    if(f.Job==j) f.Job=null;
                } else if (j.StopWatch != null && !j.StopWatch.Closed && j.StopEvent == null)
                    j.StopWatch.Push(J.D("rule", "job_end", "kind", "job", "stop_reason", j.StopReason, "iterations", j.Iterations, "actions_sent", j.ActionsSent, "at_ms", J.Mono()));
                Monitor.PulseAll(f.Cv);
            }
        }

        static Job NewJob(Scope sc, Feed f, string kind, Dictionary<string, object> a, Dictionary<string, object> meta)
        {
            if (f.Job != null && !f.Job.Done) throw new UserError("A live job is already running on this feed; cancel_live_job first");
            Tools.Target(sc);
            if (sc.Win != f.Win) throw new UserError("The feed belongs to another window; open_feed again");
            var job = new Job { Id = Token(), Kind = kind, Feed = f, Scope = sc, MaxDurationMs = J.Int(a, "max_duration_ms", 1000, 100, 600000), Deadline = J.Deadline(a) };
            job.Override=Presence.Override;
            job.Exception = meta == null ? null : J.Obj(meta, Guard.MetaKey);
            return job;
        }

        static Reply StartReflex(Scope sc, Feed f, Dictionary<string, object> a, Dictionary<string, object> meta)
        {
            var job = NewJob(sc, f, "reflex", a, meta);
            job.Actions = ValidActions(J.Arr(a, "actions"));
            job.Held = ValidHeld(J.Strings(a, "held"));
            job.IntervalMs = J.Int(a, "interval_ms", 120, 30, 2000);
            job.MaxRepeats = J.Long(a, "max_repeats", 1);
            if (job.MaxRepeats < 1 || job.MaxRepeats > 100000) throw new UserError("max_repeats must be an integer between 1 and 100000");
            var stopRules = new List<object>();
            if (J.Obj(a, "stop") != null) stopRules.Add(a["stop"]);
            var any = J.Arr(a, "stop_any");
            if (any != null) { if (any.Length > 3) throw new UserError("stop_any takes 1-3 rules"); stopRules.AddRange(any); }
            var rules = Rules(stopRules.ToArray(), f, false);
            var pause = J.Obj(a, "pause_while");
            if (pause != null)
            {
                pause = Rules(new object[] { pause }, f, false)[0];
                if ((string)pause["kind"] != "visual_change") throw new UserError("pause_while must be a visual_change rule (compare:'baseline')");
                job.PauseRule = pause;
                lock (f.Cv) job.PauseBase = Diff.Sample(f.Latest.Img, J.Region(pause, "region"), 64, 36);
            }
            job.StopWatch = Register(f, rules, job.Id);
            lock (f.Cv) f.Job = job;
            job.T = new Thread(() =>
            {
                Presence.Override=job.Override;
                string reason = null;
                try
                {
                    SyncHeld(job, false);
                    while (reason == null)
                    {
                        long elapsed = J.Mono() - job.StartMono;
                        if (job.Cancel) { reason = job.StopReason ?? "cancelled"; break; }
                        if (elapsed >= job.MaxDurationMs) { reason = "max_duration"; break; }
                        if (job.Iterations >= job.MaxRepeats) { reason = "max_repeats"; break; }
                        if (J.Left(job.Deadline) <= 0) { reason = "deadline"; break; }
                        if ((reason=Presence.Stop(job.Feed.Win))!=null) break;
                        if (!StillAllowed(job)) { reason = "headed_hours"; break; }
                        lock (f.Cv)
                        {
                            if (f.Stopped) { reason = "feed_closed"; break; }
                            var ev = job.StopWatch.FirstEvent;
                            if (ev != null) { job.StopEvent = ev; reason = "stop_rule"; break; }
                            if (job.PauseRule != null && f.Latest != null)
                            {
                                var now = Diff.Sample(f.Latest.Img, J.Region(job.PauseRule, "region"), 64, 36);
                                job.Paused = Diff.Delta(job.PauseBase, now) >= J.Num(job.PauseRule, "threshold", 0.045);
                            }
                        }
                        if (job.Paused) { SyncHeld(job, true); Thread.Sleep(job.IntervalMs); continue; }
                        SyncHeld(job, false);
                        List<Dictionary<string, object>> actions; lock (f.Cv) actions = job.Actions;
                        foreach (var act in actions) { string stop = Act(job, act); if (stop != null) { reason = stop; break; } }
                        if (reason != null) break;
                        job.Iterations++;
                        long until = J.Mono() + job.IntervalMs;
                        while (J.Mono() < until && !job.Cancel && (reason=Presence.UserStop())==null) Thread.Sleep(10);
                    }
                }
                catch (Exception e) { job.Error = e.Message; reason = e.Message=="user_active" ? e.Message : "input_error"; }
                Finish(job, reason ?? "completed");
            }) { IsBackground = true, Name = "reflex" };
            job.T.Start();
            return new Reply(Status(job));
        }

        static Reply StartChain(Scope sc, Feed f, Dictionary<string, object> a, Dictionary<string, object> meta)
        {
            var job = NewJob(sc, f, "checked_chain", a, meta);
            var steps = J.Arr(a, "steps");
            if (steps == null || steps.Length < 1 || steps.Length > 12) throw new UserError("Use 1-12 steps");
            var parsed = new List<Tuple<Dictionary<string, object>, Dictionary<string, object>, int>>();
            foreach (var o in steps)
            {
                var st = o as Dictionary<string, object>;
                if (st == null) throw new UserError("Each step is an object");
                var act = ValidActions(new object[] { J.Obj(st, "action") })[0];
                var expect = Rules(new object[] { J.Obj(st, "expect") }, f, false)[0];
                parsed.Add(Tuple.Create(act, expect, J.Int(st, "timeout_ms", 2000, 100, 8000)));
            }
            job.Actions = parsed.Select(p => p.Item1).ToList();
            job.StopWatch = Register(f, new List<Dictionary<string, object>>(), job.Id);
            lock (f.Cv) f.Job = job;
            job.T = new Thread(() =>
            {
                Presence.Override=job.Override;
                string reason = "completed";
                try
                {
                    for (int i = 0; i < parsed.Count; i++)
                    {
                        if (job.Cancel) { reason = job.StopReason ?? "cancelled"; break; }
                        if (J.Mono() - job.StartMono >= job.MaxDurationMs) { reason = "max_duration"; break; }
                        if (J.Left(job.Deadline) <= 0) { reason = "deadline"; break; }
                        if ((reason=Presence.Stop(job.Feed.Win))!=null) break;
                        if (!StillAllowed(job)) { reason = "headed_hours"; break; }
                        var w = Register(f, new List<Dictionary<string, object>> { parsed[i].Item2 }, job.Id);
                        string stop = Act(job, parsed[i].Item1);
                        if (stop != null) { lock (f.Cv) { f.Watches.Remove(w.Id); } job.Steps.Add(J.D("step", i, "dispatched", false, "stop_reason", stop)); reason = stop; break; }
                        long end = J.Mono() + parsed[i].Item3;
                        Dictionary<string, object> ev = null;
                        lock (f.Cv)
                        {
                            while (w.Events.Count == 0 && J.Mono() < end && !job.Cancel && !f.Stopped && Presence.UserStop()==null) Monitor.Wait(f.Cv, 30);
                            if (w.Events.Count > 0) ev = w.Events[0];
                            w.Closed = true; f.Watches.Remove(w.Id);
                        }
                        job.Iterations++;
                        job.Steps.Add(J.D("step", i, "dispatched", true, "observed", ev != null, "event", ev));
                        if (ev == null) { reason = Presence.UserStop() ?? (job.Cancel ? (job.StopReason ?? "cancelled") : "step_timeout"); break; }
                    }
                }
                catch (Exception e) { job.Error = e.Message; reason = e.Message=="user_active" ? e.Message : "input_error"; }
                Finish(job, reason ?? "completed");
            }) { IsBackground = true, Name = "chain" };
            job.T.Start();
            return new Reply(Status(job));
        }
    }
}

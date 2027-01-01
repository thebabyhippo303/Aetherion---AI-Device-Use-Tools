// Copyright (c) 2026-2027 The Nimbus Project.
// SPDX-License-Identifier: AGPL-3.0-only
// AetherionWinCU.exe selftest: checks that need no desktop session (they run over plain ssh in session 0).
using System;
using System.Collections.Generic;
using System.Drawing;
using System.Drawing.Imaging;
using System.Drawing.Text;
using System.IO;
using System.Linq;

namespace AetherionWinCU
{
    public static class SelfTest
    {
        static int pass, fail;

        static void Check(string name, bool ok, string detail)
        {
            if (ok) pass++; else fail++;
            Console.WriteLine((ok ? "PASS " : "FAIL ") + name + (detail == null ? "" : "  (" + detail + ")"));
        }

        static bool Throws(Action a) { try { a(); return false; } catch (UserError) { return true; } }

        public static int Run(string[] argv)
        {
            Presence.Enabled = true;   // the self test checks the person feature itself (it is off in the running agent by default)
            Tools.Load();
            Check("tools.json loads 54 tools", Tools.Specs.Count == 54, Tools.Specs.Count + " tools");

            // pads: the whole batch is validated before dispatch (Linux pads.py commands, ViGEm pads)
            string padCmd;
            Check("pads copy press", Pads.Parse("press start 0.2", 3, out padCmd).SequenceEqual(new[] { 1, 2, 3 }) && padCmd == "press START 0.2", padCmd);
            Check("pads named down with alias", Pads.Parse("P2 down rb", 3, out padCmd).SequenceEqual(new[] { 2 }) && padCmd == "down R", padCmd);
            Check("pads stick", Pads.Parse("P1 stick 255 0", 2, out padCmd)[0] == 1 && padCmd == "stick 255 0", padCmd);
            foreach (var bad in new[] { "press START 9", "press START 0", "press START x", "press START NaN", "press START -1", "press TURBO", "P5 press A",
                "P0 press A", "jump A", "press", "down A 0.2", "stick 300 1", "P2", "" })
                Check("pads rejects '" + bad + "'", Throws(() => Pads.Parse(bad, 4, out padCmd)), null);
            var bar = new System.Threading.Barrier(2);
            var ci = new Pads.CmdItem("press START 0.1", bar, bar);
            Check("pads CmdItem holds sync barriers", ci.Line == "press START 0.1" && ci.DownBarrier == bar && ci.UpBarrier == bar, null);
            Check("pads XInput probe returns array", Pads.ProbeXInputSlots() != null, null);
            Check("pads XInput ignores pre-existing controller", !Pads.IsXInputReady(new[] { -1 }, new[] { 0 }, new[] { 0 }, 1), null);
            Check("pads XInput ready when new slot appears", Pads.IsXInputReady(new[] { -1 }, new[] { 0 }, new[] { 0, 1 }, 1), null);
            Check("pads XInput ready when all pads indexed", Pads.IsXInputReady(new[] { 1, 2 }, new[] { 0 }, new[] { 0 }, 2), null);
            foreach (var n in new[] { "list_windows", "attach_window", "app_screenshot", "app_click", "get_screenshot", "find", "read_visible_text", "press_keys",
                "type_text", "hold_key", "nudge_pointer", "act_and_observe", "open_feed", "latest_frame", "wait_for", "start_reflex", "launch_app", "close_window", "guard_status" })
                Check("tool " + n, Tools.Specs.ContainsKey(n), null);
            Check("every tool is implemented", Tools.Specs.Keys.All(k => Live.Names.Contains(k) || k == "await_event" || k == "wait_for" || ToolCases.Contains(k)), null);

            // keys
            Check("chord ctrl+shift+Escape", Input.Chord("ctrl+shift+Escape").SequenceEqual(new ushort[] { 0xA2, 0xA0, 0x1B }), null);
            Check("chord ArrowUp", Input.Chord("ArrowUp").SequenceEqual(new ushort[] { 0x26 }), null);
            Check("chord super+r", Input.Chord("super+r").SequenceEqual(new ushort[] { 0x5B, (ushort)'R' }), null);
            Check("chord 'ctrl l' (space separated, Linux style)", Input.Chord("ctrl l").SequenceEqual(new ushort[] { 0xA2, (ushort)'L' }), null);
            Check("chord F12 / KP_5", Input.Chord("F12")[0] == 0x7B && Input.Chord("KP_5")[0] == 0x65, null);
            Check("chord A is shift+a", Input.Chord("A").SequenceEqual(new ushort[] { 0xA0, (ushort)'A' }), string.Join(",", Input.Chord("A")));
            Check("unknown key refused", Throws(() => Input.Chord("hyper")), null);
            var aliases=J.Obj((Dictionary<string,object>)J.Parse(SharedKeys.Json),"aliases");
            Check("all published aliases parse like canonical names",aliases.All(kv=>((object[])kv.Value).All(x=>Input.Chord((string)x).SequenceEqual(Input.Chord(kv.Key)))),null);
            Check("multiword alias inside chord",Input.Chord("option+Page Down").SequenceEqual(Input.Chord("alt+PgDn")),null);
            string broadcastStop;
            var broadcast=Tools.BroadcastEach(new[]{"covered","minimized","outside","second","takeover","never"},(id,row)=>{
                if(id=="covered") Presence.Require(Desk.BeforeRaise("target_covered",true));
                if(id=="minimized") Presence.Require(Desk.BeforeRaise("target_minimized",true));
                if(id=="outside") throw new UserError("outside desktop");
                row["sent"]=1;
                if(id=="takeover") Presence.Require(Desk.BeforeRaise("user_active",true));
                row["sent"]=2;
            },out broadcastStop);
            Check("broadcast raises covered; ordinary focus still refuses",(int)broadcast[0]["sent"]==2 && Desk.BeforeRaise("target_covered",false)=="target_covered",null);
            Check("broadcast skips minimized and outside, then sends to next",(string)broadcast[1]["error"]=="target_minimized" &&
                (int)broadcast[1]["sent"]==0 && (string)broadcast[2]["error"]=="outside desktop" && (int)broadcast[3]["sent"]==2,null);
            Check("broadcast takeover preserves partial count and stops all",broadcast.Count==5 && (int)broadcast[4]["sent"]==1 && broadcastStop=="user_active",null);
            var fractional=J.D("x",1,"y",0.5,"ignore_regions",new object[]{new object[]{.001,.1,.999,1}});
            Fractions.ConvertArgs(fractional,100,80);
            Check("fraction point clamps and rectangle rounds outward",(int)fractional["x"]==99 && (int)fractional["y"]==40 &&
                Proof.Masks(fractional)[0].SequenceEqual(new[]{0,8,100,80}),null);
            Check("invalid fractions rejected",Throws(()=>Fractions.Box(new object[]{0,-.1,1,1},100,80)),null);
            Check("text defaults text-only, screenshot defaults image", Session.DefaultImage("press_keys")==(Environment.GetEnvironmentVariable("AETHERION_CU_LEGACY_IMAGES")=="1") && Session.DefaultImage("app_screenshot"),null);
            var plan=Sequence.Plan(J.D("steps",new object[] {
                J.D("hold",new object[]{"Down"},"duration_ms",20,"after_ms",5,"tap",J.D("keys",new object[]{"x"},"every_ms",10,"hold_ms",3)),
                J.D("hold",new object[]{"Down","Left"},"duration_ms",4)
            }));
            long clock=0;
            var edges=new List<string>();
            Action<ushort,bool> emit=(k,d)=>edges.Add(clock+":"+k+(d?"+":"-"));
            var sequence=Sequence.Run(plan,emit,()=>null,()=>clock,ms=>clock+=ms);
            Check("boundary holds survive the pause and taps",string.Join(",",edges)=="0:40+,0:88+,3:88-,10:88+,13:88-,25:37+,29:37-,29:40-",string.Join(",",edges));
            Check("sequence timeline and steps", (int)sequence["steps_done"]==2 && ((List<object>)sequence["timeline"]).Count==2,null);
            clock=0; edges.Clear();
            var stopped=Sequence.Run(plan,emit,()=>clock>=3 ? "user_active" : null,()=>clock,ms=>clock+=ms);
            Check("takeover releases keys",(string)stopped["stop_reason"]=="user_active" && edges.Last()=="3:40-" && edges.Contains("3:88-"),null);
            clock=0; edges.Clear();
            Check("exception releases held movement", Throws(()=>Sequence.Run(plan,(k,d)=>{
                if(k==88 && d) throw new UserError("synthetic failure");
                emit(k,d);
            },()=>null,()=>clock,ms=>clock+=ms)) && edges.SequenceEqual(new[]{"0:40+","0:40-"}),null);
            Check("reject oversized sequence",Throws(()=>Sequence.Plan(J.D("steps",Enumerable.Repeat((object)J.D("hold",new object[0],"duration_ms",5000),7).ToArray()))),null);
            var book=new IdleBook();
            Check("human input under five seconds",(bool)book.Sample(200,100)["active"],null);
            book.Sent(300);
            var ours=book.Sample(350,300);
            Check("cleanup tick does not claim ownership during a person's activity",(bool)ours["active"] && !(bool)ours["last_input_was_ours"],null);
            Check("ownership returns after takeover expires",(bool)book.Sample(5100,300)["last_input_was_ours"],null);
            Check("five second threshold is exclusive",!(bool)book.Sample(5100,300)["active"],null);
            Check("idle_ms is OS idle, including our input",(uint)ours["idle_ms"]==50,null);

            var oldWin=new Win { Hwnd=new IntPtr(1),Pid=100,App="powershell" };
            var known=new Win { Hwnd=new IntPtr(2),Pid=100,App="powershell" };
            var nextWin=new Win { Hwnd=new IntPtr(3),Pid=102,App="PowerShell" };
            var child=new Win { Hwnd=new IntPtr(4),Pid=103,App="aetherion" };
            Func<uint,uint> parent=p=>p==103 ? 100U : 0U;
            var table=new List<Win>{oldWin,known};
            Func<IEnumerable<Win>> visible=()=>table;
            var hiddenForm=new FollowSearch(oldWin,table);
            Check("no replacement while old HWND visible",hiddenForm.Poll(0,true,visible,parent)==null,null);
            // IsWindow is still true but IsWindowVisible is false, just as on form close.
            table.Remove(oldWin);
            Check("hidden form ignores preexisting host",hiddenForm.Poll(100,false,visible,parent)==null,null);
            table.Add(nextWin);
            Check("hidden form follows same app in new process",hiddenForm.Poll(2100,false,visible,parent)==nextWin,null);
            var killed=new FollowSearch(oldWin,new[]{oldWin,known});
            table.Clear();
            Check("destroyed launcher waits for successor",killed.Poll(500,false,visible,parent)==null,null);
            table.Add(child);
            Check("destroyed launcher follows differently named child",killed.Poll(10499,false,visible,parent)==child,null);
            table.Add(nextWin);
            Check("ambiguous app and child not followed",killed.Poll(10500,false,visible,parent)==null,null);
            table.Remove(child);
            Check("late successor not followed",killed.Poll(10501,false,visible,parent)==null && killed.Expired,null);

            var g1=new Geo {H=oldWin.Hwnd,Region=new[]{20,30,778,469}};
            var g2=new Geo {H=oldWin.Hwnd,Region=new[]{21,30,779,469}};
            Check("same size but offset proof crop refused",!Tools.SameProofFrame(g1,g2),null);

            // matching
            var line = new OcrLine { Text = "Open the Library now" };
            int pos = 0;
            foreach (var w in line.Text.Split(' ')) { line.Starts.Add(pos); line.Words.Add(new OcrWord { Text = w, Left = pos * 10, Top = 0, Width = w.Length * 10, Height = 12 }); pos += w.Length + 1; }
            var lines = new List<OcrLine> { line };
            var m = Ocr.Match(lines, "the library", "substring", 0.72);
            Check("substring match words 1-2", m.Count == 1 && m[0].Item2 == 1 && m[0].Item3 == 2, m.Count == 0 ? "none" : m[0].Item2 + "-" + m[0].Item3);
            Check("whole_word rejects 'Lib'", Ocr.Match(lines, "Lib", "whole_word", 0.72).Count == 0, null);
            Check("fuzzy accepts 'L1brary'", Ocr.Match(lines, "L1brary", "fuzzy", 0.72).Count == 1, null);
            Check("fuzzy rejects 'Settings'", Ocr.Match(lines, "Settings", "fuzzy", 0.72).Count == 0, null);

            var pieces = new List<OcrLine>();
            foreach (var t in new[] { Tuple.Create("Aetherion Windows computer", 27, 80, 274), Tuple.Create("-use", 305, 85, 44), Tuple.Create("proof", 363, 81, 58), Tuple.Create("File", 25, 18, 29) })
            {
                var l = new OcrLine { Text = t.Item1 }; int p2 = 0, x = t.Item2;
                foreach (var w in t.Item1.Split(' ')) { l.Starts.Add(p2); l.Words.Add(new OcrWord { Text = w, Left = x, Top = t.Item3, Width = w.Length * 11, Height = 18 }); p2 += w.Length + 1; x += w.Length * 11 + 8; }
                pieces.Add(l);
            }
            var merged = Ocr.MergeRows(pieces);
            Check("OCR row pieces merge into one line", merged.Count == 2 && merged[0].Text == "File" && merged[1].Text == "Aetherion Windows computer -use proof", string.Join(" | ", merged.Select(x => x.Text)));

            // guard
            Config.Blocks.Clear(); Config.BlockText.Clear();
            foreach (var b in new[] { "02:00-04:00", "18:00-22:00" }) { Config.Blocks.Add(Config.ParseBlock(b)); Config.BlockText.Add(b); }
            Config.Machine = "workstation";
            var day = new DateTime(2026, 11, 21);
            Check("12:15 is outside the blocks", Guard.InBlock(day.AddHours(12.25)) == null, null);
            Check("03:00 is inside 02:00-04:00", Guard.InBlock(day.AddHours(3)) == "02:00-04:00", null);
            Check("04:00 is outside (end exclusive)", Guard.InBlock(day.AddHours(4)) == null, null);
            Check("18:00 is inside 18:00-22:00", Guard.InBlock(day.AddHours(18)) == "18:00-22:00", null);
            Check("21:59 inside, 22:00 outside", Guard.InBlock(day.AddHours(21).AddMinutes(59)) != null && Guard.InBlock(day.AddHours(22)) == null, null);
            long now = J.NowMs();
            var args = new Dictionary<string, object>();
            Guard.LogFile = Path.Combine(Path.GetTempPath(), "aetherion-wincu-selftest-guard.log");
            Check("inside: press_keys refused", Guard.Check("press_keys", args, null, day.AddHours(19), now) != null, null);
            Check("inside: get_screenshot allowed", Guard.Check("get_screenshot", args, null, day.AddHours(19), now) == null, null);
            Check("inside: attach_window runs observe-only", Guard.Check("attach_window", args, null, day.AddHours(19), now) == null && !Guard.CallHeadedOk, null);
            Check("inside: wait_for with keys refused", Guard.Check("wait_for", J.D("keys", new object[] { "Return" }), null, day.AddHours(19), now) != null, null);
            Check("inside: wait_for without keys allowed", Guard.Check("wait_for", args, null, day.AddHours(19), now) == null, null);
            Check("outside: press_keys allowed", Guard.Check("press_keys", args, null, day.AddHours(12), now) == null && Guard.CallHeadedOk, null);
            var exc = J.D(Guard.MetaKey, J.D("reason", "scheduled test window", "expires_ms", (double)(now + 3600000), "set_by", "admin"));
            Check("inside + valid exception: allowed", Guard.Check("press_keys", args, exc, day.AddHours(19), now) == null && Guard.CallHeadedOk, null);
            var expired = J.D(Guard.MetaKey, J.D("reason", "old", "expires_ms", (double)(now - 1000)));
            Check("inside + expired exception: refused", Guard.Check("press_keys", args, expired, day.AddHours(19), now) != null, null);
            var noReason = J.D(Guard.MetaKey, J.D("reason", " ", "expires_ms", (double)(now + 1000)));
            Check("inside + exception without reason: refused", Guard.Check("click", args, noReason, day.AddHours(19), now) != null, null);
            var tooLong = J.D(Guard.MetaKey, J.D("reason", "x", "expires_ms", (double)(now + 3L * 24 * 3600000)));
            Check("inside + 3-day exception: refused", Guard.Check("click", args, tooLong, day.AddHours(19), now) != null, null);
            Check("refusals were logged", File.Exists(Guard.LogFile) && File.ReadAllText(Guard.LogFile).Contains("REFUSED tool=press_keys"), null);
            try { File.Delete(Guard.LogFile); } catch (Exception) { }
            Config.Blocks.Clear(); Config.BlockText.Clear();
            Check("no blocks: everything allowed", Guard.Check("click", args, null, day.AddHours(19), now) == null, null);

            // JSON helpers
            var parsed = J.Parse("{\"region\":[1,2,30,40],\"x\":1.5,\"n\":7,\"keys\":[\"a\",\"b\"]}") as Dictionary<string, object>;
            Check("region parse", J.Region(parsed, "region").SequenceEqual(new[] { 1, 2, 30, 40 }), null);
            Check("number parse", J.Num(parsed, "x", 0) == 1.5 && J.Int(parsed, "n", 0, 0, 10) == 7, null);
            Check("bad region refused", Throws(() => J.Region(J.Parse("{\"r\":[5,5,1,1]}") as Dictionary<string, object>, "r")), null);
            Check("int range refused", Throws(() => J.Int(parsed, "n", 0, 0, 5)), null);

            // diff
            using (var a = new Bitmap(200, 100, PixelFormat.Format32bppRgb))
            using (var b = new Bitmap(200, 100, PixelFormat.Format32bppRgb))
            {
                using (var g = Graphics.FromImage(a)) g.Clear(Color.White);
                using (var g = Graphics.FromImage(b)) { g.Clear(Color.White); g.FillRectangle(Brushes.Black, 150, 10, 40, 40); }
                Check("frames differ", Diff.Differ(Diff.Frame(a, null), Diff.Frame(b, null)), null);
                var spec=J.D("region",new object[]{0,10,200,50},"sample",new object[]{155,15,165,25});
                bool[,] hit;
                var colour=Live.Measure(b,spec,out hit);
                Check("colour tracker locates right-hand band",J.Num(colour,"position",0)>.8 && Math.Abs(J.Num(colour,"coverage",0)-.2)<.04,null);
                var probeFeed=new Feed { Latest=new LFrame {Img=b,Seq=9,Arrival=J.Mono()} };
                var probe=Live.Call(null,new Scope{Feed=probeFeed},"track_probe",J.D("track",spec,"feed",probeFeed.Id,"return_image",true),null);
                using(probe.Image) Check("probe predicts right steering and returns the requested band",J.Str(probe.Data,"would_press","")=="Right" &&
                    J.Num(probe.Data,"duty",0)>.5 && probe.Image.Width==200 && probe.Image.Height==40,null);
                spec["measure"]="edges"; var edge=Live.Measure(b,spec,out hit);
                Check("edge tracker locates right-hand band",J.Num(edge,"position",0)>.8 && edge.ContainsKey("edges"),null);
                Check("uniform edge band is blind",Live.Measure(a,spec,out hit)["position"]==null,null);
                var masked=Proof.Compare(a,b,new[]{new[]{150,10,170,50}});
                Check("proof half-open bbox",((int[])masked["changed_bbox"]).SequenceEqual(new[]{170,10,190,50}),null);
                Check("proof denominator excludes mask",Math.Abs((double)masked["changed_fraction"]-800.0/19200)<0.000001,null);
                var hidden=Proof.Compare(a,b,new[]{new[]{0,0,200,100}});
                Check("fully masked proof",!(bool)hidden["changed"] && hidden["changed_bbox"]==null && (double)hidden["changed_fraction"]==0,null);
                Check("same frames do not differ", !Diff.Differ(Diff.Frame(a, null), Diff.Frame(a, null)), null);
                Check("region excludes the change", !Diff.Differ(Diff.Frame(a, new[] { 0, 0, 100, 100 }), Diff.Frame(b, new[] { 0, 0, 100, 100 })), null);
                double d = Diff.Delta(Diff.Sample(a, null, 64, 36), Diff.Sample(b, null, 64, 36));
                Check("visual delta in range", d > 0.03 && d < 0.2, d.ToString("0.000"));
            }

            // OCR on a drawn picture (Windows.Media.Ocr)
            using (var bmp = new Bitmap(520, 90, PixelFormat.Format32bppRgb))
            {
                using (var g = Graphics.FromImage(bmp))
                {
                    g.Clear(Color.White); g.TextRenderingHint = TextRenderingHint.AntiAliasGridFit;
                    using (var font = new Font("Segoe UI", 26f)) g.DrawString("Aetherion Library 42", font, Brushes.Black, 10, 15);
                }
                try
                {
                    var ocr = Ocr.Read(bmp, 1);
                    string text = Ocr.Joined(ocr);
                    Check("OCR reads 'Aetherion Library 42'", text.Contains("Aetherion") && text.Contains("Library") && text.Contains("42"), text.Replace("\n", " | "));
                    var hit = Ocr.Match(ocr, "Library", "substring", 0.72);
                    var box = hit.Count == 1 ? Ocr.Box(hit[0].Item1.Words.Skip(hit[0].Item2).Take(1)) : null;
                    Check("OCR box of 'Library' is in the right place", box != null && box[0] > 120 && box[0] < 260 && box[1] >= 10 && box[3] <= 80, box == null ? "none" : string.Join(",", box));
                }
                catch (Exception e) { Check("OCR", false, e.Message); }
            }

            // ring
            string tmp = Path.Combine(Path.GetTempPath(), "aetherion-wincu-ring-" + Guid.NewGuid().ToString("N"));
            string oldRoot = Ring.Root; long oldLimit = Ring.Limit;
            try
            {
                Ring.Reset(tmp,10000000);
                using(var mock=new Bitmap(128,96)) {
                    var fake=new Scope{Win=new IntPtr(9)};
                    var stored=Ring.Store(mock,"unit-ui",true);
                    fake.Ui=new UiFrame{Win=fake.Win,Token="fixture",Path=stored};
                    var zoom=Tools.Call(null,fake,"zoom_ui",J.D("frame","fixture","region",new object[]{0,0,24,18},"factor",2),null);
                    using(zoom.Image) Check("numbered UI frame crop respects native size",zoom.Image.Width==48 && zoom.Image.Height==36,null);
                    Check("old UI token refused",Throws(()=>Tools.Call(null,fake,"zoom_ui",J.D("frame","stale"),null)),null);
                }
                if(Video.Encoder()==null) Console.WriteLine("SKIP H.264 clip: ffmpeg.exe unavailable");
                else using(var tile=new Bitmap(128,96)) {
                    using(var g=Graphics.FromImage(tile)) g.Clear(Color.DarkOrange);
                    var feed=new Feed { Latest=new LFrame{Img=tile,Seq=1,Arrival=J.Mono()} };
                    var video=Video.Clip(feed,J.D("fps",10));
                    var bytes=File.ReadAllBytes((string)video["clip_path"]);
                    Check("synthetic clip is an MP4 with H264 video",System.Text.Encoding.ASCII.GetString(bytes,4,4)=="ftyp" &&
                        System.Text.Encoding.ASCII.GetString(bytes).Contains("avc1") && (int)video["encoded_frames"]==2,null);
                    Check("direct Windows clip does not include inline bytes by default",!video.ContainsKey("_clip_b64"),null);
                    var summary=Video.Summary(feed,J.D("fps",10),Video.Inline(J.D("aetherion/stage_clips",true)));
                    Check("remote nested clip summary includes the exact stored MP4",
                        File.ReadAllBytes((string)summary["clip_path"]).SequenceEqual(Convert.FromBase64String((string)summary["_clip_b64"])),null);
                }
                Ring.Reset(tmp, 1);
                using (var bmp = new Bitmap(64, 64)) { Check("oversized picture refused", Throws(() => Ring.Store(bmp, "t", true)), null); }
                Ring.Reset(tmp, 3000);
                var paths = new List<string>();
                using (var bmp = new Bitmap(64, 64, PixelFormat.Format32bppRgb))
                {
                    using (var g = Graphics.FromImage(bmp)) g.Clear(Color.SteelBlue);
                    for (int i = 0; i < 20; i++) { paths.Add(Ring.Store(bmp, "t", true)); System.Threading.Thread.Sleep(5); }
                }
                long total = Directory.GetFiles(Path.Combine(tmp, "computer-use")).Sum(f => new FileInfo(f).Length);
                Check("ring keeps under its limit", total <= 3000, total + " bytes");
                Check("ring evicts oldest first", !File.Exists(paths[0]) && File.Exists(paths[19]), null);
                long oldFree = Ring.MinFree;
                Ring.MinFree = long.MaxValue / 4;
                try { using (var bmp = new Bitmap(8, 8)) Check("ring refuses when the disk is nearly full", Throws(() => Ring.Store(bmp, "t", true)), null); }
                finally { Ring.MinFree = oldFree; }
                using (var black = new Bitmap(320, 200, System.Drawing.Imaging.PixelFormat.Format32bppRgb))
                {
                    using (var g = Graphics.FromImage(black)) g.Clear(Color.Black);
                    Check("all-black picture detected (display off)", Tools.AllBlack(black), null);
                    using (var g = Graphics.FromImage(black)) g.FillRectangle(Brushes.White, 100, 60, 40, 40);
                    Check("a picture with content is not all black", !Tools.AllBlack(black), null);
                }
            }
            finally { Ring.Reset(oldRoot, oldLimit); try { Directory.Delete(tmp, true); } catch (Exception) { } }

            Console.WriteLine((fail == 0 ? "OK " : "FAILED ") + pass + " passed, " + fail + " failed");
            return fail == 0 ? 0 : 1;
        }

        static readonly HashSet<string> ToolCases = new HashSet<string> { "list_windows", "attach_window", "detach_window", "app_screenshot", "get_screenshot",
            "app_click", "click", "move", "scroll", "nudge_pointer", "press_key", "press_keys", "hold_key", "repeat_key", "type_text", "act_and_observe", "find",
            "click_query", "read_visible_text", "read_popup", "turn_state", "release_pointer_capture", "launch_app", "close_window", "guard_status", "restore_window","input_sequence","broadcast_keys","list_keys","file_chooser","save_image","image_at_point","inspect_ui","zoom_ui","click_ui","pads" };
    }
}

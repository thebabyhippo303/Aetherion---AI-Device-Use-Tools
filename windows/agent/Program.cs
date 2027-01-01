// Copyright (c) 2026-2027 The Nimbus Project.
// SPDX-License-Identifier: AGPL-3.0-only
// Entry point and MCP plumbing of the Aetherion Windows computer-use agent.
//   AetherionWinCU-agent.exe agent   the MCP server proper, in the user's interactive desktop session (started at logon by the
//                                 scheduled task AetherionWinCU-Agent, /IT). Serves MCP sessions over a per-user named pipe.
//   relay.ps1                     what ssh runs (sshd's session 0 cannot see the desktop; see relay.ps1 for why it is PowerShell):
//                                 starts the agent's task if needed and copies lines <-> the pipe, answering clearly if no agent.
//   AetherionWinCU.exe relay         the same in C#, for a machine whose ssh default shell is cmd.exe (a native program started from
//                                 PowerShell gets only the first chunk of stdin, when ssh lands in PowerShell).
//   AetherionWinCU.exe selftest      unit checks that need no desktop (keys, matching, guard, JSON, OCR on a drawn picture, ring).
using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.Drawing;
using System.IO;
using System.IO.Pipes;
using System.Linq;
using System.Security.AccessControl;
using System.Security.Principal;
using System.Text;
using System.Threading;

namespace AetherionWinCU
{
    public static class Program
    {
        public const string Version = "1.0.0";
        static readonly string Local = Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData);
        static readonly string DevHome = Path.Combine(Local,"AetherionWinCU-dev");
        public static readonly bool IsDev = String.Equals(AppDomain.CurrentDomain.BaseDirectory.TrimEnd('\\'),DevHome,StringComparison.OrdinalIgnoreCase);
        public static readonly string BaseDir = AppDomain.CurrentDomain.BaseDirectory.TrimEnd('\\');
        public static readonly bool HasLocalConfig = File.Exists(Path.Combine(BaseDir, "config.json")) &&
            !String.Equals(BaseDir, Path.Combine(Local,"AetherionWinCU"), StringComparison.OrdinalIgnoreCase) &&
            !IsDev;
        public static readonly string Home = IsDev ? DevHome : (HasLocalConfig ? BaseDir : Path.Combine(Local,"AetherionWinCU"));
        public static string PipeName = "aetherion-wincu-" + Environment.UserName.ToLowerInvariant();
        public static string CustomTaskName = null;
        public static string TaskName { get { return CustomTaskName ?? (IsDev ? "AetherionWinCU-Dev" : "AetherionWinCU-Agent"); } }

        static int Main(string[] argv)
        {
            string mode = argv.Length > 0 ? argv[0] : "relay";
            if(mode=="agent" || mode=="relay") {
                if(argv.Length>1) {
                    if(argv.Length!=3 || argv[1]!="--pipe" || !IsDev ||
                        !System.Text.RegularExpressions.Regex.IsMatch(argv[2],@"\A[a-zA-Z0-9_-]{1,100}\z") ||
                        String.Equals(argv[2],PipeName,StringComparison.OrdinalIgnoreCase)) {
                        Console.Error.WriteLine("Custom pipes require the AetherionWinCU-dev folder and a distinct alphanumeric, dash or underscore name."); return 2;
                    }
                    PipeName=argv[2];
                } else if(IsDev) { Console.Error.WriteLine("Scratch agent/relay requires --pipe NAME."); return 2; }
            }
            try
            {
                switch (mode)
                {
                    case "agent": return Agent.Run();
                    case "relay": return Relay.Run();
                    case "selftest": return SelfTest.Run(argv);
                    case "version": Console.WriteLine(Version); return 0;
                    default: Console.Error.WriteLine("usage: AetherionWinCU.exe relay | selftest | version;  AetherionWinCU-agent.exe agent"); return 2;
                }
            }
            catch (Exception e) { Log.Write("fatal (" + mode + "): " + e); Console.Error.WriteLine(e.Message); return 1; }
        }
    }

    public static class Log
    {
        static readonly object gate = new object();
        public static string File = Path.Combine(Program.Home, "agent.log");
        public static void Write(string line) { Append(File, line); }
        public static void Append(string path, string line)
        {
            lock (gate)
            {
                try
                {
                    Directory.CreateDirectory(Path.GetDirectoryName(path));
                    var fi = new FileInfo(path);
                    if (fi.Exists && fi.Length > 2000000) { System.IO.File.Delete(path + ".1"); System.IO.File.Move(path, path + ".1"); }
                    System.IO.File.AppendAllText(path, DateTime.Now.ToString("yyyy-MM-ddTHH:mm:ss.fffzzz") + " " + line + "\r\n");
                }
                catch (Exception) { }
            }
        }
    }

    // %LOCALAPPDATA%\AetherionWinCU\config.json, written by the installer: {"machine": "workstation", "headed_block": ["09:00-17:00"]}
    public static class Config
    {
        public static string Machine = Environment.MachineName.ToLowerInvariant();
        public static List<string> BlockText = new List<string>();
        public static List<int[]> Blocks = new List<int[]>();   // [start minute, end minute) local time; end < start wraps midnight
        public static List<string> PipeAllowUsers = new List<string>();

        public static void Load()
        {
            string path = Path.Combine(Program.Home, "config.json");
            if (!File.Exists(path)) return;
            var d = J.Parse(File.ReadAllText(path)) as Dictionary<string, object>;
            if (d == null) return;
            Machine = J.Str(d, "machine", Machine);
            Presence.Enabled = J.Bool(d, "presence", false);
            string customPipe = J.Str(d, "pipe_name", "");
            if (customPipe.Length > 0) Program.PipeName = customPipe;
            string customTask = J.Str(d, "task_name", "");
            if (customTask.Length > 0) Program.CustomTaskName = customTask;
            PipeAllowUsers.Clear();
            var allowUsers = J.Strings(d, "pipe_allow_users");
            if (allowUsers != null) foreach (var u in allowUsers) if (u.Trim().Length > 0) PipeAllowUsers.Add(u.Trim());
            Blocks.Clear(); BlockText.Clear();
            var blocks = J.Strings(d, "headed_block");
            if (blocks != null) foreach (var b in blocks) { Blocks.Add(ParseBlock(b)); BlockText.Add(b); }
        }

        public static int[] ParseBlock(string text)
        {
            var parts = text.Split('-');
            if (parts.Length != 2) throw new Exception("headed_block entries look like 09:00-17:00, not " + text);
            return new[] { Minute(parts[0]), Minute(parts[1]) };
        }

        static int Minute(string hhmm)
        {
            var p = hhmm.Trim().Split(':');
            int h = int.Parse(p[0]), m = p.Length > 1 ? int.Parse(p[1]) : 0;
            if (h < 0 || h > 24 || m < 0 || m > 59) throw new Exception("bad time " + hhmm);
            return h * 60 + m;
        }
    }

    // Optional quiet-hours guard: read-only tools run any time; desktop input, window actions, and visible launches
    // run only outside configured headed_block windows unless a temporary user exception is attached by remote.py
    // as params._meta["aetherion/quiet_hours_exception"]. Checked against this machine's local clock and logged to guard.log.
    public static class Guard
    {
        public const string MetaKey = "aetherion/quiet_hours_exception";
        public static string LogFile = Path.Combine(Program.Home, "guard.log");
        public static readonly HashSet<string> Headed = new HashSet<string> {
            "app_click", "click", "click_query", "move", "nudge_pointer", "press_key", "press_keys", "type_text", "hold_key", "repeat_key",
            "scroll", "act_and_observe", "release_pointer_capture", "launch_app", "close_window", "start_reflex", "update_live_job",
            "start_checked_chain", "input_sequence", "restore_window", "broadcast_keys", "start_tracker","click_ui","save_image","image_at_point","file_chooser" };
        [ThreadStatic] public static bool CallHeadedOk;

        public static string InBlock(DateTime local)
        {
            int m = local.Hour * 60 + local.Minute;
            for (int i = 0; i < Config.Blocks.Count; i++)
            {
                int s = Config.Blocks[i][0], e = Config.Blocks[i][1];
                bool inside = s <= e ? (m >= s && m < e) : (m >= s || m < e);
                if (inside) return Config.BlockText[i];
            }
            return null;
        }

        public static bool IsHeaded(string tool, Dictionary<string, object> args)
        {
            return Headed.Contains(tool) || (tool == "wait_for" && J.Has(args, "keys"));
        }

        // A valid temporary exception from the call's meta, or null (why says what was wrong with it).
        public static Dictionary<string, object> Exception(Dictionary<string, object> meta, long nowMs, out string why)
        {
            why = null;
            var ex = meta == null ? null : J.Obj(meta, MetaKey);
            if (ex == null) { why = "no exception is in force"; return null; }
            string reason = J.Str(ex, "reason", "");
            double expires = J.Num(ex, "expires_ms", 0);
            if (reason.Trim().Length == 0) { why = "the exception has no reason"; return null; }
            if (expires <= nowMs) { why = "the exception expired"; return null; }
            if (expires - nowMs > 24 * 3600 * 1000 + 60000) { why = "the exception runs longer than 24 hours"; return null; }
            return ex;
        }

        // null when the call may run; otherwise the refusal text.
        public static string Check(string tool, Dictionary<string, object> args, Dictionary<string, object> meta, DateTime local, long nowMs)
        {
            CallHeadedOk = true;
            string block = InBlock(local);
            if (block == null) return null;
            string why;
            var ex = Exception(meta, nowMs, out why);
            if (ex != null)
            {
                if (IsHeaded(tool, args) || tool == "attach_window" || tool == "app_screenshot")
                    Log.Append(LogFile, "ALLOWED-BY-EXCEPTION tool=" + tool + " block=" + block + " reason=\"" + J.Str(ex, "reason", "") + "\" expires_ms=" + J.Num(ex, "expires_ms", 0) + " set_by=" + J.Str(ex, "set_by", "?"));
                return null;
            }
            CallHeadedOk = false;
            // read-only tools run; attach_window / app_screenshot run without focusing. Gamepad input (pads start / press) is headed
            // input too, but stays out of IsHeaded: it does not touch the pointer or keyboard, so it never yields to the user.
            bool padInput = tool == "pads" && J.Str(args, "action", "") != "status" && J.Str(args, "action", "") != "stop";
            if (!IsHeaded(tool, args) && !padInput) return null;
            Log.Append(LogFile, "REFUSED tool=" + tool + " block=" + block + " (" + why + ")");
            return "Refused by the " + Config.Machine + " headed-hours guard: input, window and launch tools are not allowed " + string.Join(" and ", Config.BlockText) +
                " " + Config.Machine + " local time (it is " + local.ToString("HH:mm") + " there now, inside " + block + "). Read-only tools still work: list_windows, " +
                "get_screenshot, find, read_visible_text, app_screenshot (without raising the window), open_feed / latest_frame, guard_status. Grant a temporary exception on the client host with windows/wincu_exception.py on --machine " + Config.Machine + " --reason ... --minutes N (" + why + ").";
        }

        public static Dictionary<string, object> Status(Dictionary<string, object> meta)
        {
            DateTime local = DateTime.Now;
            string block = InBlock(local), why;
            var ex = Exception(meta, J.NowMs(), out why);
            return J.D("machine", Config.Machine, "local_time", local.ToString("yyyy-MM-ddTHH:mm:sszzz"), "headed_blocks", Config.BlockText.ToArray(),
                "inside_block", block, "headed_allowed_now", block == null || ex != null,
                "exception", ex, "exception_note", ex == null ? why : "temporary exception in force",
                "user_idle_seconds", Desk.UserIdleSeconds(), "input_desktop", Desk.InputDesktop());
        }
    }

    public class Reply
    {
        public Dictionary<string, object> Data;
        public Bitmap Image;        // disposed after the reply is written
        public string ImagePath;
        public int MaxSide = 1920, JpegQuality = 0;
        public Reply(Dictionary<string, object> data) { Data = data; }
        public Reply(Dictionary<string, object> data, Bitmap image, string path) { Data = data; Image = image; ImagePath = path; }
    }

    public class Scope
    {
        public string Key;
        public IntPtr Win;
        public Follow Follower;
        public UiFrame Ui;
        public Dictionary<string,object> Replacement;
        public int[] ObsRegion, ObsSize;
        public Feed Feed;
        public readonly Dictionary<string, long[]> Timers = new Dictionary<string, long[]>();   // name -> [start mono, duration or -1, stopped mono or -1, start unix]
    }

    public static class Agent
    {
        public static readonly object DeskLock = new object();
        public static long Started = J.Mono();

        public static int Run()
        {
            Directory.CreateDirectory(Program.Home);
            Config.Load();
            bool created;
            var mutex = new Mutex(true, "Local\\"+Program.TaskName, out created);
            if (!created) { Log.Write("agent: another agent already runs in this session"); return 0; }
            Desk.Init();
            Tools.Load();
            OrbOverlay.Init();
            uint session; Native_Session(out session);
            Log.Write("agent " + Program.Version + " start pid=" + Process.GetCurrentProcess().Id + " session=" + session + " machine=" + Config.Machine +
                " dpi=" + Desk.DpiMode + " desktop=" + Desk.VW + "x" + Desk.VH + " blocks=" + string.Join(",", Config.BlockText));
            var housekeeping = new Thread(() => { while (true) { Thread.Sleep(10000); try { Dxgi.ReleaseIfIdle(60000); Live.Housekeep(); } catch (Exception e) { Log.Write("housekeeping: " + e.Message); } } });
            housekeeping.IsBackground = true; housekeeping.Start();
            while (true)
            {
                var ps = new PipeSecurity();
                ps.AddAccessRule(new PipeAccessRule(WindowsIdentity.GetCurrent().User, PipeAccessRights.FullControl, AccessControlType.Allow));
                ps.AddAccessRule(new PipeAccessRule(new SecurityIdentifier(WellKnownSidType.LocalSystemSid, null), PipeAccessRights.FullControl, AccessControlType.Allow));
                foreach (var uname in Config.PipeAllowUsers)
                {
                    try { ps.AddAccessRule(new PipeAccessRule(new NTAccount(uname), PipeAccessRights.ReadWrite, AccessControlType.Allow)); }
                    catch (Exception e) { Log.Write("pipe acl " + uname + ": " + e.Message); }
                }
                var server = new NamedPipeServerStream(Program.PipeName, PipeDirection.InOut, NamedPipeServerStream.MaxAllowedServerInstances,
                    PipeTransmissionMode.Byte, PipeOptions.Asynchronous, 1 << 16, 1 << 16, ps);
                server.WaitForConnection();
                var s = server;
                var t = new Thread(() =>
                {
                    var session2 = new Session(s);
                    try { session2.Run(); }
                    catch (Exception e) { Log.Write("session " + session2.Id + " ended: " + e.Message); }
                    finally { session2.Close(); try { s.Dispose(); } catch (Exception) { } }
                });
                t.IsBackground = true; t.Start();
            }
        }

        static void Native_Session(out uint session) { N.ProcessIdToSessionId((uint)Process.GetCurrentProcess().Id, out session); }
    }

    public class Session
    {
        static int counter;
        public readonly int Id = Interlocked.Increment(ref counter);
        readonly Stream io;
        readonly object outLock = new object();
        public readonly Dictionary<string, Scope> Scopes = new Dictionary<string, Scope>();
        public readonly Dictionary<string, ManualResetEvent> Waiters = new Dictionary<string, ManualResetEvent>();
        public static int Live;

        public Session(Stream io) { this.io = io; }

        public void Run()
        {
            Interlocked.Increment(ref Live);
            Log.Write("session " + Id + " open (" + Live + " live)");
            var reader = new StreamReader(io, new UTF8Encoding(false));
            string line;
            while ((line = reader.ReadLine()) != null)
            {
                line = line.Trim();
                if (line.Length == 0) continue;
                Dictionary<string, object> msg;
                try { msg = J.Parse(line) as Dictionary<string, object>; }
                catch (Exception e) { Error(null, "parse error: " + e.Message); continue; }
                if (msg == null) continue;
                try { Handle(msg); }
                catch (Exception e) { Log.Write("session " + Id + " handler: " + e); if (msg.ContainsKey("id")) Error(msg["id"], e.Message); }
            }
        }

        public void Close()
        {
            if (Interlocked.Decrement(ref Live) <= 0) OrbOverlay.ClearNow();
            lock (Scopes) { foreach (var sc in Scopes.Values) { if (sc.Follower!=null) sc.Follower.Dispose(); if (sc.Feed != null) sc.Feed.Close("disconnected"); } Scopes.Clear(); }
            Log.Write("session " + Id + " closed");
        }

        public void Send(object msg)
        {
            byte[] data = new UTF8Encoding(false).GetBytes(J.Write(msg) + "\n");
            lock (outLock) { io.Write(data, 0, data.Length); io.Flush(); }
        }

        void Result(object id, object result) { Send(J.D("jsonrpc", "2.0", "id", id, "result", result)); }
        void Error(object id, string message) { Send(J.D("jsonrpc", "2.0", "id", id, "error", J.D("code", -32000, "message", message))); }
        void ToolError(object id, Scope sc, string text, string name)
        {
            var data=J.D("error",text,"state",Presence.State(sc));
            AddReplacement(sc,data);
            if (text=="user_active" || text=="target_minimized" || text=="target_covered" || text=="window_gone") {
                data["code"]=text; data["stop_reason"]=text;
                if(name=="input_sequence") { data["steps_done"]=0; data["timeline"]=new object[0]; }
            }
            Result(id,J.D("content",new object[]{J.D("type","text","text",J.Write(data))},"isError",true));
        }
        static void AddReplacement(Scope sc, Dictionary<string,object> data)
        {
            lock(sc) if(sc.Replacement!=null) { data["window_replaced"]=sc.Replacement; sc.Replacement=null; }
        }

        static void Preflight(Scope sc,string name,Dictionary<string,object> args)
        {
            lock (Agent.DeskLock) Follow.Apply(sc);
            Fractions.Prepare(sc,name,args);
            if(!J.Has(args,"return_image")) args["return_image"]=DefaultImage(name);
            Presence.Override=!J.Bool(args,"yield_to_user",true) && name!="broadcast_keys";
            if(name=="restore_window" || name=="broadcast_keys") Presence.Require(Presence.UserStop());
            else if(Guard.IsHeaded(name,args)) {
                Presence.Require(Presence.Stop(sc.Win));
                if(name=="close_window") Presence.Require(Presence.Stop(Desk.Parse(J.Str(args,"window_id",null))));
            }
        }

        Scope GetScope(string key)
        {
            lock (Scopes)
            {
                Scope sc;
                if (!Scopes.TryGetValue(key, out sc)) { sc = new Scope { Key = key }; Scopes[key] = sc; }
                return sc;
            }
        }

        public static bool DefaultImage(string name) {
            return Environment.GetEnvironmentVariable("AETHERION_CU_LEGACY_IMAGES")=="1" ||
                name=="get_screenshot" || name=="app_screenshot" || name=="latest_frame" || name=="burst_sheet";
        }

        public void ToolResult(object id, Scope sc, string name, Dictionary<string, object> args, Reply r)
        {
            r.Data["state"]=Presence.State(sc);
            AddReplacement(sc,r.Data);
            string stop=J.Str(r.Data,"stop_reason",null);
            bool blocked=stop=="user_active" || stop=="target_minimized" || stop=="target_covered";
            if(blocked) r.Data["code"]=stop;
            var content = new List<object>();
            object inline = null;
            try
            {
                if (r.Image != null && Tools.Inline.Contains(name) && J.Bool(args, "return_image", true))
                {
                    int w, h;
                    inline = Ring.Inline(r.Image, r.MaxSide, r.JpegQuality, out w, out h);
                    r.Data["inline_image"] = J.D("width", w, "height", h, "source_width", r.Image.Width, "source_height", r.Image.Height, "path", r.ImagePath);
                }
            }
            finally { if (r.Image != null) r.Image.Dispose(); }
            content.Add(J.D("type", "text", "text", J.Write(r.Data)));
            if (inline != null) content.Add(inline);
            var answer=J.D("content",content); if(blocked) answer["isError"]=true; Result(id,answer);
        }

        static readonly HashSet<string> CaptureFeedbackTools = new HashSet<string> {
            "get_screenshot", "app_screenshot", "find", "read_visible_text",
            "latest_frame", "burst_sheet", "open_feed", "read_popup", "inspect_ui", "zoom_ui"
        };

        void Handle(Dictionary<string, object> msg)
        {
            string method = msg.ContainsKey("method") ? msg["method"] as string : null;
            object id = msg.ContainsKey("id") ? msg["id"] : null;
            var p = J.Obj(msg, "params") ?? new Dictionary<string, object>();
            switch (method)
            {
                case "initialize":
                    Result(id, J.D("protocolVersion", "2024-11-05", "capabilities", J.D("tools", new Dictionary<string, object>()),
                        "serverInfo", J.D("name", "windows-computer-use", "version", Program.Version)));
                    return;
                case "notifications/initialized": case "initialized": return;
                case "ping": Result(id, new Dictionary<string, object>()); return;
                case "notifications/cancelled":
                    {
                        string rid = Convert.ToString(p.ContainsKey("requestId") ? p["requestId"] : null);
                        lock (Waiters) { ManualResetEvent ev; if (rid != null && Waiters.TryGetValue(rid, out ev)) ev.Set(); }
                        OrbOverlay.ClearNow();
                        return;
                    }
                case "tools/list":
                    Result(id, J.D("tools", Tools.SpecList));
                    return;
                case "tools/call":
                    {
                        var meta = J.Obj(p, "_meta");
                        string scopeKey = meta != null && meta.ContainsKey("aetherion/sessionID") ? Convert.ToString(meta["aetherion/sessionID"]) : (meta != null && meta.ContainsKey("sessionID") ? Convert.ToString(meta["sessionID"]) : "");
                        string name = J.Str(p, "name", "");
                        var args = J.Obj(p, "arguments") ?? new Dictionary<string, object>();
                        var sc = GetScope(scopeKey);
                        if (!Tools.Specs.ContainsKey(name)) { ToolError(id,sc, "unknown tool: " + name,name); return; }
                        string refusal = Guard.Check(name, args, meta, DateTime.Now, J.NowMs());
                        if (refusal != null) { ToolError(id,sc, refusal,name); return; }
                        bool headedOk = Guard.CallHeadedOk;
                        if (name == "await_event" || name == "wait_for")
                        {
                            var ev = new ManualResetEvent(false);
                            string key = Convert.ToString(id);
                            lock (Waiters) Waiters[key] = ev;
                            var t = new Thread(() =>
                            {
                                Guard.CallHeadedOk = headedOk;
                                bool isInput = Guard.IsHeaded(name, args);
                                if (isInput) OrbOverlay.BeginInput();
                                try { Preflight(sc,name,args); ToolResult(id,sc, name, args, global::AetherionWinCU.Live.Wait(this, sc, name, args, ev, Video.Inline(meta))); }
                                catch (UserError e) { ToolError(id,sc, e.Message,name); }
                                catch (Exception e) { ToolError(id,sc, e.ToString(),name); }
                                finally { if (isInput) OrbOverlay.EndInput(); lock (Waiters) Waiters.Remove(key); }
                            });
                            t.IsBackground = true; t.Start();
                            return;
                        }
                        Reply r;
                        bool headedCall = Guard.IsHeaded(name, args);
                        if (name == "detach_window") OrbOverlay.ClearNow();
                        else if (headedCall) OrbOverlay.BeginInput();
                        else if (CaptureFeedbackTools.Contains(name)) OrbOverlay.PulseCapture();
                        try
                        {
                            if (global::AetherionWinCU.Live.Names.Contains(name)) { Preflight(sc,name,args); r = global::AetherionWinCU.Live.Call(this, sc, name, args, meta); }
                            else lock (Agent.DeskLock) { Preflight(sc,name,args); r = Tools.Call(this, sc, name, args, meta); }
                        }
                        catch (UserError e) { ToolError(id,sc, e.Message,name); return; }
                        catch (Exception e) { Log.Write("tool " + name + ": " + e); ToolError(id,sc, e.Message + "\n" + e.StackTrace,name); return; }
                        finally { if (headedCall) OrbOverlay.EndInput(); }
                        ToolResult(id,sc, name, args, r);
                        return;
                    }
                default:
                    if (id != null) Error(id, "unknown method: " + method);
                    return;
            }
        }
    }

    public static class Relay
    {
        public static int Run()
        {
            var stdin = Console.OpenStandardInput();
            var stdout = Console.OpenStandardOutput();
            var pipe = Connect(1500);
            string why = null;
            if (pipe == null)
            {
                why = StartTask();
                if (why == null) pipe = Connect(15000);
            }
            if (pipe == null) return Fallback(stdin, stdout, why ?? "the agent did not answer within 15 s after its task started");
            var down = new Thread(() => { try { Pump(pipe, stdout); } catch (Exception) { } Environment.Exit(0); });
            down.IsBackground = true; down.Start();
            try { Pump(stdin, pipe); } catch (Exception) { }
            try { pipe.Dispose(); } catch (Exception) { }
            Environment.Exit(0);
            return 0;
        }

        static NamedPipeClientStream Connect(int ms)
        {
            var sw = Stopwatch.StartNew();
            while (true)
            {
                int left = ms - (int)sw.ElapsedMilliseconds;
                if (left <= 0) return null;
                var p = new NamedPipeClientStream(".", Program.PipeName, PipeDirection.InOut, PipeOptions.Asynchronous);
                try { p.Connect(Math.Min(500, left)); return p; }
                catch (TimeoutException) { p.Dispose(); }
                catch (IOException) { p.Dispose(); Thread.Sleep(200); }
                catch (UnauthorizedAccessException) { p.Dispose(); return null; }
            }
        }

        static string StartTask()
        {
            try
            {
                var psi = new ProcessStartInfo("schtasks.exe", "/Run /TN " + Program.TaskName) { UseShellExecute = false, RedirectStandardOutput = true, RedirectStandardError = true, CreateNoWindow = true };
                using (var p = Process.Start(psi))
                {
                    string err = p.StandardError.ReadToEnd(); p.StandardOutput.ReadToEnd(); p.WaitForExit(10000);
                    if (p.ExitCode != 0) return "the scheduled task " + Program.TaskName + " could not start (" + err.Trim() + "); is the agent installed?";
                }
            }
            catch (Exception e) { return "schtasks failed: " + e.Message; }
            return null;
        }

        static void Pump(Stream from, Stream to)
        {
            var buf = new byte[1 << 16];
            int n;
            while ((n = from.Read(buf, 0, buf.Length)) > 0) { to.Write(buf, 0, n); to.Flush(); }
        }

        // No desktop agent: still a well-formed MCP server, so the client lists the tools and every call explains why it cannot run.
        static int Fallback(Stream stdin, Stream stdout, string why)
        {
            uint console = N.WTSGetActiveConsoleSessionId();
            string text = "The Windows computer-use agent is not running in " + Environment.UserName + "'s desktop session on " + Environment.MachineName +
                ": " + why + ". It runs only while that user is logged in on the machine's own screen (console session " + console + "). Log in there, or rerun " +
                "windows/install.sh from the client host. Nothing was captured and no input was sent.";
            Log.Write("relay fallback: " + text);
            try { Tools.Load(); } catch (Exception) { }
            var reader = new StreamReader(stdin, new UTF8Encoding(false));
            string line;
            while ((line = reader.ReadLine()) != null)
            {
                Dictionary<string, object> msg;
                try { msg = J.Parse(line) as Dictionary<string, object>; } catch (Exception) { continue; }
                if (msg == null || !msg.ContainsKey("id")) continue;
                string method = msg["method"] as string;
                object result;
                if (method == "initialize") result = J.D("protocolVersion", "2024-11-05", "capabilities", J.D("tools", new Dictionary<string, object>()), "serverInfo", J.D("name", "windows-computer-use", "version", Program.Version + "-relay-only"));
                else if (method == "tools/list") result = J.D("tools", Tools.SpecList ?? new List<object>());
                else if (method == "tools/call") result = J.D("content", new object[] { J.D("type", "text", "text", text) }, "isError", true);
                else result = new Dictionary<string, object>();
                byte[] data = new UTF8Encoding(false).GetBytes(J.Write(J.D("jsonrpc", "2.0", "id", msg["id"], "result", result)) + "\n");
                stdout.Write(data, 0, data.Length); stdout.Flush();
            }
            return 0;
        }
    }
}

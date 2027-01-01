// Copyright (c) 2026-2027 The Nimbus Project.
// SPDX-License-Identifier: AGPL-3.0-only
// The "pads" tool on Windows: 1-4 virtual Xbox 360 pads on the ViGEmBus driver (Nefarius, already a signed system driver on the
// machine), the Windows twin of linux/pads.py + mpad_backend.py (uinput pads on Linux). Same actions,
// same commands, same two proof logs the release gate reads (gate rule 8: via=skill_pad_tool, skill_calls[]):
//   DIR\skill_calls.log   "<ns epoch> P<k> <command>"   every command the TOOL sent to pad k (after validation)
//   DIR\padK.log          "<ns epoch> P<k> <event>"     every event pad k APPLIED (down X / up X / stick X Y), stamped after the bus took it
//   action start  count 1..4 [dir]   plug in the pads (one bus handle each: the bus unplugs them if the agent ever dies)
//   action press  commands ["press START 0.2", "down RIGHT", "up RIGHT", "stick 200 128"]   ONE input COPIED to every started pad
//                 commands ["P2 press START 0.2", ...]                                       or one named pad
//   action status / stop
// Live inputs only (no pre-recorded timed scripts): a held direction is a live "down" released by a live "up". The whole batch is
// validated BEFORE anything is dispatched (unknown button, bad hold, unknown pad = nothing sent), and a pad's worker survives any
// line it cannot apply (the error is counted in status and written to agent.log, never to padK.log).
// Button names are the Linux kernel pad's (mpad_backend.BTN), mapped by what SDL makes of those evdev codes:
//   A B X Y, UP DOWN LEFT RIGHT, START, SELECT=Back, L1=BTN_TL=LB, Z=BTN_TR=RB, L=BTN_TL2=left trigger, R=BTN_TR2=right trigger.
using System;
using System.Collections.Concurrent;
using System.Collections.Generic;
using System.ComponentModel;
using System.Globalization;
using System.IO;
using System.Linq;
using System.Runtime.InteropServices;
using System.Text;
using System.Threading;
using Microsoft.Win32.SafeHandles;

namespace AetherionWinCU
{
    public static class Pads
    {
        // ViGEmBus user/kernel contract (ViGEmClient include/ViGEm/km/BusShared.h, VIGEM_COMMON_VERSION 1).
        static readonly Guid BusInterface = new Guid("96E42B22-F5E9-42F8-B043-ED0F932F014F");
        const uint IOCTL_PLUGIN = 0x2AA004, IOCTL_UNPLUG = 0x2AA008, IOCTL_CHECK_VERSION = 0x2AA00C, IOCTL_WAIT_READY = 0x2AA010;
        const uint IOCTL_XUSB_SUBMIT = 0x2AA808, IOCTL_XUSB_USER_INDEX = 0x2AE81C;

        public static readonly string[] Buttons = { "A", "B", "X", "Y", "L1", "Z", "L", "R", "SELECT", "START", "UP", "DOWN", "LEFT", "RIGHT" };
        static readonly Dictionary<string, ushort> Mask = new Dictionary<string, ushort> {
            { "UP", 0x0001 }, { "DOWN", 0x0002 }, { "LEFT", 0x0004 }, { "RIGHT", 0x0008 }, { "START", 0x0010 }, { "SELECT", 0x0020 },
            { "L1", 0x0100 }, { "Z", 0x0200 }, { "A", 0x1000 }, { "B", 0x2000 }, { "X", 0x4000 }, { "Y", 0x8000 } };
        static readonly Dictionary<string, string> Alias = new Dictionary<string, string> { { "LB", "L" }, { "RB", "R" }, { "BACK", "SELECT" } };
        public const double HoldMin = 0.01, HoldMax = 5.0, HoldDefault = 0.15;

        static readonly object gate = new object();
        static Pad[] pads = new Pad[0];
        static string dir;
        static StreamWriter calls;
        static long sent;

        public static Reply Call(Dictionary<string, object> a)
        {
            string action = J.Str(a, "action", "");
            lock (gate)
            {
                switch (action)
                {
                    case "start": return new Reply(Start(J.Int(a, "count", 2, 1, 4), J.Str(a, "dir", null)));
                    case "press": return new Reply(Press(J.Strings(a, "commands")));
                    case "status": return new Reply(Status());
                    case "stop": return new Reply(Stop());
                }
            }
            throw new UserError("unknown pads action '" + action + "' (start, press, status, stop)");
        }

        // ---- validation (shared with the selftest) ---------------------------------------------------------------------------

        public static string Button(string name)
        {
            string n = name.ToUpperInvariant(), m;
            if (Alias.TryGetValue(n, out m)) n = m;
            if (Array.IndexOf(Buttons, n) < 0)
                throw new UserError("button '" + name + "' is not implemented by the pads (have " + string.Join(" ", Buttons) + "; aliases LB->L RB->R BACK->SELECT)");
            return n;
        }

        // "press|down|up BTN [sec]" / "stick X Y", optionally "P<n> " in front. Returns the target pads (1-based) and the normalized command.
        public static int[] Parse(string c, int count, out string cmd)
        {
            var f = (c ?? "").Split((char[])null, StringSplitOptions.RemoveEmptyEntries).ToList();
            int[] targets = Enumerable.Range(1, count).ToArray();
            int k;
            if (f.Count > 0 && f[0].Length > 1 && (f[0][0] == 'P' || f[0][0] == 'p') && int.TryParse(f[0].Substring(1), NumberStyles.None, CultureInfo.InvariantCulture, out k))
            {
                if (k < 1 || k > count) throw new UserError("command '" + c + "': pad P" + k + " is not started (pads P1..P" + count + ")");
                targets = new[] { k }; f.RemoveAt(0);
            }
            string want = "want 'press BTN [sec]', 'down BTN', 'up BTN' or 'stick X Y' (every pad), or the same with 'P<n> ' in front (one pad)";
            if (f.Count == 0) throw new UserError("command '" + c + "': " + want);
            string verb = f[0].ToLowerInvariant();
            if (verb == "stick")
            {
                int x, y;
                if (f.Count != 3 || !int.TryParse(f[1], NumberStyles.None, CultureInfo.InvariantCulture, out x) || !int.TryParse(f[2], NumberStyles.None, CultureInfo.InvariantCulture, out y) || x > 255 || y > 255)
                    throw new UserError("command '" + c + "': stick wants X Y in 0..255 (128 centre)");
                cmd = "stick " + x + " " + y;
            }
            else if (verb == "press")
            {
                if (f.Count < 2 || f.Count > 3) throw new UserError("command '" + c + "': " + want);
                string b = Button(f[1]);
                double hold = HoldDefault;
                if (f.Count == 3 && (!double.TryParse(f[2], NumberStyles.AllowDecimalPoint, CultureInfo.InvariantCulture, out hold) || double.IsNaN(hold) || hold < HoldMin || hold > HoldMax))
                    throw new UserError("command '" + c + "': hold '" + f[2] + "' must be a number of seconds from " + HoldMin + " to " + HoldMax);
                cmd = "press " + b + (f.Count == 3 ? " " + hold.ToString("0.###", CultureInfo.InvariantCulture) : "");
            }
            else if (verb == "down" || verb == "up")
            {
                if (f.Count != 2) throw new UserError("command '" + c + "': " + want);
                cmd = verb + " " + Button(f[1]);
            }
            else throw new UserError("command '" + c + "': unknown verb '" + f[0] + "'; " + want);
            return targets;
        }

        // ---- actions -----------------------------------------------------------------------------------------------------------

        static Dictionary<string, object> Start(int count, string folder)
        {
            if (pads.Any(p => p.Alive)) throw new UserError("pads already running (" + pads.Length + "); stop first");
            string path = BusPath();
            dir = string.IsNullOrEmpty(folder) ? Path.Combine(Program.Home, "pads", DateTime.Now.ToString("yyyyMMdd-HHmmss-fff")) : Environment.ExpandEnvironmentVariables(folder);
            Directory.CreateDirectory(dir);
            int[] beforeSlots = ProbeXInputSlots();
            var made = new List<Pad>();
            try
            {
                for (int k = 1; k <= count; k++)
                {
                    int[] prePadSlots = ProbeXInputSlots();
                    var p = Pad.Plug(k, path, dir);
                    made.Add(p);
                    // Wait per pad so we observe the exact XInput slot Windows assigns to pad k (even when xusb22.sys
                    // has not yet emitted an LED report to populate IOCTL_XUSB_USER_INDEX).
                    AssignSlotAfterPlug(p, prePadSlots, 2000);
                }
            }
            catch (Exception e)
            {
                foreach (var p in made) p.Unplug();
                throw new UserError("only " + made.Count + " of " + count + " pads came up on ViGEmBus: " + e.Message);
            }
            // Wake Windows XInput (xusb22.sys) so ViGEmBus assigns XInput user indices and SDL3 sees all newly plugged pads before the first press.
            bool xinputReady;
            int[] xinputSlots = WaitForXInputReady(made, beforeSlots, 3000, out xinputReady);
            pads = made.ToArray();
            sent = 0;
            calls = new StreamWriter(Path.Combine(dir, "skill_calls.log"), true, new UTF8Encoding(false));
            return J.D("dir", dir, "pads", pads.Select(p => (object)p.Describe()).ToArray(),
                "xinput_connected_slots", xinputSlots.Select(x => (object)x).ToArray(),
                "xinput_ready", xinputReady,
                "skill_calls_log", Path.Combine(dir, "skill_calls.log"),
                "note", "Xbox 360 pads on ViGEmBus; Windows lists each as 'Controller (XBOX 360 For Windows)'. xinput_user_index is the XInput slot (player light) Windows gave the pad.");
        }

        static Dictionary<string, object> Press(List<string> commands)
        {
            if (!pads.Any(p => p.Alive)) throw new UserError("no pads: call pads action=start first");
            if (commands == null || commands.Count == 0 || commands.Count > 64) throw new UserError("press wants 1..64 commands");
            var plan = new List<KeyValuePair<int[], string>>();
            foreach (var c in commands) { string cmd; var t = Parse(c, pads.Length, out cmd); plan.Add(new KeyValuePair<int[], string>(t, cmd)); }
            foreach (var step in plan)
            {
                Barrier downBar = step.Key.Length > 1 ? new Barrier(step.Key.Length) : null;
                Barrier upBar = (step.Key.Length > 1 && step.Value.StartsWith("press ", StringComparison.Ordinal)) ? new Barrier(step.Key.Length) : null;
                foreach (int k in step.Key) { pads[k - 1].Queue.Add(new CmdItem(step.Value, downBar, upBar)); Stamp(k, step.Value); }
            }
            return J.D("sent", plan.Count, "pads", pads.Length);
        }

        static void Stamp(int k, string cmd)
        {
            calls.Write(Pad.NsEpoch() + " P" + k + " " + cmd + "\n"); calls.Flush(); sent++;
        }

        static Dictionary<string, object> Status()
        {
            bool up = pads.Any(p => p.Alive);
            var r = J.D("running", up, "pads", up ? pads.Length : 0, "dir", dir, "commands_sent", sent, "bus", BusState(),
                "xinput_connected_slots", ProbeXInputSlots().Select(x => (object)x).ToArray());
            if (pads.Length > 0) r["devices"] = pads.Select(p => (object)p.Describe()).ToArray();
            if (dir != null && Directory.Exists(dir))
            {
                var counts = new Dictionary<string, object>();
                foreach (var f in Directory.GetFiles(dir, "*.log").OrderBy(x => x))
                    using (var s = new FileStream(f, FileMode.Open, FileAccess.Read, FileShare.ReadWrite | FileShare.Delete))
                    using (var rd = new StreamReader(s)) { int n = 0; while (rd.ReadLine() != null) n++; counts[Path.GetFileName(f)] = n; }
                r["applied_events"] = counts;
            }
            return r;
        }

        static Dictionary<string, object> Stop()
        {
            foreach (var p in pads) if (p.Alive) { p.Queue.Add(new CmdItem("quit", null, null)); if (calls != null) Stamp(p.K, "quit"); }
            foreach (var p in pads) p.Unplug();
            var r = Status();
            if (calls != null) { calls.Dispose(); calls = null; }
            return r;
        }

        public static int[] ProbeXInputSlots()
        {
            var connected = new List<int>();
            for (uint i = 0; i < 4; i++)
            {
                XINPUT_STATE st;
                uint rc;
                try { rc = XInputGetState14(i, out st); }
                catch (DllNotFoundException)
                {
                    try { rc = XInputGetState910(i, out st); }
                    catch (DllNotFoundException) { break; }
                }
                if (rc == 0) connected.Add((int)i);
            }
            return connected.ToArray();
        }

        static void AssignSlotAfterPlug(Pad p, int[] prePadSlots, int timeoutMs)
        {
            var prior = new HashSet<int>(prePadSlots ?? new int[0]);
            var sw = System.Diagnostics.Stopwatch.StartNew();
            while (sw.ElapsedMilliseconds < timeoutMs)
            {
                int[] now = ProbeXInputSlots();
                if (p.UserIndex < 0) p.ReadUserIndex();
                if (p.UserIndex >= 0) return;
                var added = now.Where(s => !prior.Contains(s)).ToArray();
                if (added.Length == 1)
                {
                    p.UserIndex = added[0];
                    return;
                }
                Thread.Sleep(40);
            }
        }

        public static bool IsXInputReady(int[] indexedUserIds, int[] beforeSlots, int[] currentSlots, int expectedNew)
        {
            if (indexedUserIds != null && indexedUserIds.Length == expectedNew && indexedUserIds.All(u => u >= 0))
                return true;
            int added = 0;
            if (currentSlots != null)
            {
                var prior = new HashSet<int>(beforeSlots ?? new int[0]);
                foreach (int s in currentSlots) if (!prior.Contains(s)) added++;
            }
            return added >= expectedNew;
        }

        static int[] WaitForXInputReady(List<Pad> made, int[] beforeSlots, int timeoutMs, out bool ready)
        {
            var sw = System.Diagnostics.Stopwatch.StartNew();
            int[] slots = beforeSlots ?? new int[0];
            ready = false;
            while (sw.ElapsedMilliseconds < timeoutMs)
            {
                slots = ProbeXInputSlots();
                foreach (var p in made) if (p.UserIndex < 0) p.ReadUserIndex();
                if (IsXInputReady(made.Select(p => p.UserIndex).ToArray(), beforeSlots, slots, made.Count))
                {
                    ready = true;
                    Thread.Sleep(250); // let SDL3 / game input watchers process GAMEPAD_ADDED before first press
                    foreach (var p in made) if (p.UserIndex < 0) p.ReadUserIndex();
                    return ProbeXInputSlots();
                }
                Thread.Sleep(60);
            }
            return slots;
        }

        public sealed class CmdItem
        {
            public readonly string Line;
            public readonly Barrier DownBarrier;
            public readonly Barrier UpBarrier;
            public CmdItem(string line, Barrier downBarrier, Barrier upBarrier)
            {
                Line = line; DownBarrier = downBarrier; UpBarrier = upBarrier;
            }
        }

        // ---- the bus -----------------------------------------------------------------------------------------------------------

        static string BusState()
        {
            try { BusPath(); return "ViGEmBus present"; } catch (UserError e) { return e.Message; }
        }

        static string BusPath()
        {
            Guid g = BusInterface;
            uint len;
            if (CM_Get_Device_Interface_List_Size(out len, ref g, null, 0) != 0 || len <= 1)
                throw new UserError("ViGEmBus is not installed or not running on this machine (no device interface {96E42B22-F5E9-42F8-B043-ED0F932F014F})");
            var buf = new char[len];
            if (CM_Get_Device_Interface_List(ref g, null, buf, len, 0) != 0) throw new UserError("ViGEmBus interface list could not be read");
            string first = new string(buf).Split('\0')[0];
            if (first.Length == 0) throw new UserError("ViGEmBus is not installed or not running on this machine");
            return first;
        }

        public class Pad
        {
            public int K; public uint Serial; public int UserIndex = -1;
            public BlockingCollection<CmdItem> Queue = new BlockingCollection<CmdItem>();
            public int Errors; public string LastError;
            SafeFileHandle h; Thread worker; StreamWriter log;
            ushort buttons; byte lt, rt; short lx, ly;
            public bool Alive { get { return worker != null && worker.IsAlive; } }

            public static Pad Plug(int k, string busPath, string dir)
            {
                var p = new Pad { K = k };
                p.h = CreateFile(busPath, 0xC0000000, 3, IntPtr.Zero, 3, 0x80, IntPtr.Zero);
                if (p.h.IsInvalid) throw new UserError("cannot open ViGEmBus (" + new Win32Exception(Marshal.GetLastWin32Error()).Message + ")");
                try
                {
                    if (!p.Ioctl(IOCTL_CHECK_VERSION, new uint[] { 8, 1 })) throw new UserError("ViGEmBus refused protocol version 1 (" + p.LastError + ")");
                    for (uint s = 1; s <= 16 && p.Serial == 0; s++)
                    {
                        // VIGEM_PLUGIN_TARGET {Size 16, SerialNo, TargetType Xbox360Wired=0, VendorId 0x045E | ProductId 0x028E << 16}
                        if (p.Ioctl(IOCTL_PLUGIN, new uint[] { 16, s, 0, 0x028E045E })) p.Serial = s;
                    }
                    if (p.Serial == 0) throw new UserError("no free ViGEmBus slot (" + p.LastError + ")");
                    if (!p.Ioctl(IOCTL_WAIT_READY, new uint[] { 8, p.Serial })) { p.Ioctl(IOCTL_UNPLUG, new uint[] { 8, p.Serial }); throw new UserError("pad P" + k + " did not become ready (" + p.LastError + ")"); }
                    if (!p.Submit()) throw new UserError("pad P" + k + " refused its first report (" + p.LastError + ")");   // neutral: centred stick, nothing held
                    p.ReadUserIndex();
                    p.LastError = null;
                }
                catch { p.h.Dispose(); throw; }
                p.log = new StreamWriter(Path.Combine(dir, "pad" + k + ".log"), true, new UTF8Encoding(false));
                p.worker = new Thread(p.Serve) { IsBackground = true, Name = "pad" + k };
                p.worker.Start();
                return p;
            }

            // The XInput slot Windows gave the pad (its player light); the bus knows it only once XInput has claimed the pad.
            public void ReadUserIndex()
            {
                var io = new uint[] { 12, Serial, 0 };
                if (h != null && !h.IsClosed && Ioctl(IOCTL_XUSB_USER_INDEX, io) && lastReturned >= 12) UserIndex = (int)io[2];
            }

            public Dictionary<string, object> Describe()
            {
                if (UserIndex < 0 && Alive) { string keep = LastError; ReadUserIndex(); LastError = keep; }
                return J.D("pad", "P" + K, "name", "Aetherion Virtual Pad P" + K, "device", "Xbox 360 (ViGEmBus serial " + Serial + ")",
                    "xinput_user_index", UserIndex < 0 ? null : (object)UserIndex, "alive", Alive, "errors", Errors, "last_error", LastError);
            }

            static void WaitBarrier(Barrier bar)
            {
                if (bar == null) return;
                try { bar.SignalAndWait(TimeSpan.FromSeconds(HoldMax + 1)); }
                catch (ObjectDisposedException) { }
                catch (InvalidOperationException) { }
            }

            static void LeaveBarrier(Barrier bar)
            {
                if (bar == null) return;
                try { bar.RemoveParticipant(); }
                catch (ObjectDisposedException) { }
                catch (InvalidOperationException) { }
            }

            void Serve()
            {
                foreach (var item in Queue.GetConsumingEnumerable())
                {
                    string line = item != null ? item.Line : "";
                    bool passedDown = false, passedUp = false;
                    try
                    {
                        var f = line.Split(' ');
                        if (f[0] == "quit") { Release(); return; }
                        if (f[0] == "stick")
                        {
                            lx = Axis(int.Parse(f[1], CultureInfo.InvariantCulture) - 128); ly = Axis(128 - int.Parse(f[2], CultureInfo.InvariantCulture));
                            WaitBarrier(item.DownBarrier); passedDown = true;
                            Apply(line);
                        }
                        else if (f[0] == "press")
                        {
                            double hold = f.Length > 2 ? double.Parse(f[2], CultureInfo.InvariantCulture) : HoldDefault;
                            WaitBarrier(item.DownBarrier); passedDown = true;
                            Set(f[1], true); Apply("down " + f[1]);
                            Thread.Sleep(TimeSpan.FromSeconds(Math.Max(HoldMin, Math.Min(HoldMax, hold))));
                            WaitBarrier(item.UpBarrier); passedUp = true;
                            Set(f[1], false); Apply("up " + f[1]);
                        }
                        else
                        {
                            WaitBarrier(item.DownBarrier); passedDown = true;
                            Set(f[1], f[0] == "down"); Apply(f[0] + " " + f[1]);
                        }
                    }
                    catch (Exception e)
                    {
                        Errors++; LastError = "'" + line + "': " + e.Message;
                        Log.Write("pads P" + K + ": " + LastError);
                    }
                    finally
                    {
                        if (item != null && !passedDown) LeaveBarrier(item.DownBarrier);
                        if (item != null && !passedUp) LeaveBarrier(item.UpBarrier);
                    }
                }
            }

            void Release()
            {
                foreach (var b in Buttons) if (Held(b)) { try { Set(b, false); Apply("up " + b); } catch (Exception e) { Errors++; LastError = e.Message; } }
            }

            bool Held(string b) { return b == "L" ? lt != 0 : b == "R" ? rt != 0 : (buttons & Mask[b]) != 0; }

            void Set(string b, bool on)
            {
                if (b == "L") lt = (byte)(on ? 255 : 0);
                else if (b == "R") rt = (byte)(on ? 255 : 0);
                else if (on) buttons |= Mask[b]; else buttons &= (ushort)~Mask[b];
            }

            static short Axis(int v) { return (short)Math.Max(-32768, Math.Min(32767, v * 32767 / 127)); }

            // Stamped only after the bus accepted the report: padK.log lists what the pad APPLIED. The bus drops a report equal to the
            // last one (XusbPdo.cpp SubmitReportImpl), so every report sent is a change. joy.cpl's Test page shows the first change
            // only some seconds after it opens (it is still taking the device); after that it follows at once (observed on Windows hosts during XInput enumeration).
            void Apply(string ev)
            {
                if (!Submit()) throw new Exception("ViGEmBus refused the report (" + LastError + ")");
                log.Write(NsEpoch() + " P" + K + " " + ev + "\n"); log.Flush();
            }

            readonly object ioLock = new object();   // Submit (worker) and Unplug (stop) never overlap

            bool Submit()
            {
              lock (ioLock)
              {
                // XUSB_SUBMIT_REPORT {Size 20, SerialNo, XUSB_REPORT {wButtons, bLeftTrigger, bRightTrigger, sThumbLX, sThumbLY, sThumbRX, sThumbRY}}
                if (h == null || h.IsClosed) { LastError = "pad unplugged"; return false; }
                return Ioctl(IOCTL_XUSB_SUBMIT, new uint[] { 20, Serial, (uint)(buttons | lt << 16 | rt << 24), (uint)(ushort)lx | (uint)(ushort)ly << 16, 0 });
              }
            }

            public void Unplug()
            {
                if (worker != null && !worker.Join(TimeSpan.FromSeconds(HoldMax + 2))) Log.Write("pads P" + K + ": worker did not finish; unplugging anyway");
                Queue.CompleteAdding();
                lock (ioLock)
                    if (h != null && !h.IsClosed)
                    {
                        if (Serial != 0) Ioctl(IOCTL_UNPLUG, new uint[] { 8, Serial });
                        h.Dispose();
                    }
                if (log != null) { log.Dispose(); log = null; }
            }

            int lastReturned;

            bool Ioctl(uint code, uint[] io)
            {
                int n = io.Length * 4, got;
                IntPtr mem = Marshal.AllocHGlobal(n);
                try
                {
                    Marshal.Copy((int[])(object)io, 0, mem, io.Length);
                    bool rw = code == IOCTL_XUSB_USER_INDEX;
                    if (!DeviceIoControl(h, code, mem, n, rw ? mem : IntPtr.Zero, rw ? n : 0, out got, IntPtr.Zero))
                    {
                        LastError = new Win32Exception(Marshal.GetLastWin32Error()).Message; return false;
                    }
                    lastReturned = got;
                    if (rw) Marshal.Copy(mem, (int[])(object)io, 0, io.Length);
                    return true;
                }
                finally { Marshal.FreeHGlobal(mem); }
            }

            public static long NsEpoch()
            {
                long ft; GetSystemTimePreciseAsFileTime(out ft);
                return (ft - 116444736000000000L) * 100;
            }
        }

        [StructLayout(LayoutKind.Sequential)]
        struct XINPUT_GAMEPAD { public ushort wButtons; public byte bLeftTrigger, bRightTrigger; public short sThumbLX, sThumbLY, sThumbRX, sThumbRY; }
        [StructLayout(LayoutKind.Sequential)]
        struct XINPUT_STATE { public uint dwPacketNumber; public XINPUT_GAMEPAD Gamepad; }
        [DllImport("xinput1_4.dll", EntryPoint = "XInputGetState")]
        static extern uint XInputGetState14(uint dwUserIndex, out XINPUT_STATE pState);
        [DllImport("xinput9_1_0.dll", EntryPoint = "XInputGetState")]
        static extern uint XInputGetState910(uint dwUserIndex, out XINPUT_STATE pState);

        [DllImport("kernel32.dll", SetLastError = true, CharSet = CharSet.Unicode)]
        static extern SafeFileHandle CreateFile(string name, uint access, uint share, IntPtr sa, uint disposition, uint flags, IntPtr template);
        [DllImport("kernel32.dll", SetLastError = true)]
        static extern bool DeviceIoControl(SafeFileHandle h, uint code, IntPtr inBuf, int inLen, IntPtr outBuf, int outLen, out int returned, IntPtr overlapped);
        [DllImport("kernel32.dll")] static extern void GetSystemTimePreciseAsFileTime(out long ft);
        [DllImport("cfgmgr32.dll", CharSet = CharSet.Unicode)]
        static extern int CM_Get_Device_Interface_List_Size(out uint len, ref Guid cls, string device, uint flags);
        [DllImport("cfgmgr32.dll", CharSet = CharSet.Unicode)]
        static extern int CM_Get_Device_Interface_List(ref Guid cls, string device, char[] buffer, uint len, uint flags);
    }
}

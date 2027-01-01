// Copyright (c) 2026-2027 The Nimbus Project.
// SPDX-License-Identifier: AGPL-3.0-only
using System;
using System.Collections.Generic;
using System.Linq;
using System.Runtime.InteropServices;

namespace AetherionWinCU
{
    // GetLastInputInfo is a session-wide tick, not an event stream. Preserve the last
    // non-agent tick even when a cleanup key-up becomes the most recent event.
    public class IdleBook
    {
        readonly Queue<uint> sent = new Queue<uint>();
        uint? human;
        public void Sent(uint tick) { sent.Enqueue(tick); while(sent.Count>128) sent.Dequeue(); }
        public Dictionary<string,object> Sample(uint now,uint last)
        {
            while(sent.Count>0 && unchecked(now-sent.Peek())>60000 && sent.Peek()!=last) sent.Dequeue();
            bool ours=sent.Contains(last);
            if(!ours) human=last;
            uint idle=unchecked(now-(human ?? last));
            bool active=human.HasValue && idle<5000;
            return J.D("idle_ms",unchecked(now-last),"active",active,"last_input_was_ours",ours && !active);
        }
    }

    public static class Presence
    {
        public static readonly IdleBook Book = new IdleBook();
        [ThreadStatic] public static bool Override;
        // Per-call seat presence check: off by default unless config.json sets "presence": true
        // (matching linux/server.py AETHERION_CU_PRESENCE=1). When enabled, active human input yields immediately.
        public static bool Enabled = false;
        public static Dictionary<string,object> User()
        {
            if(!Enabled) return J.D("idle_ms",null,"active",false,"last_input_was_ours",false);
            lock(Book) {
                var info=new LASTINPUTINFO { cbSize=(uint)Marshal.SizeOf(typeof(LASTINPUTINFO)) };
                if (!N.GetLastInputInfo(ref info)) return J.D("idle_ms",0,"active",true,"last_input_was_ours",false);
                return Book.Sample(N.GetTickCount(),info.dwTime);
            }
        }
        public static string UserStop() { return !Override && (bool)User()["active"] ? "user_active" : null; }
        public static Dictionary<string,object> Target(IntPtr h)
        {
            if(h==IntPtr.Zero || !N.IsWindow(h)) return null;
            bool mini=N.IsIconic(h);
            return J.D("window_id",Desk.IdOf(h),"minimized",mini,"focused",Desk.OwnsForeground(h),
                "covered_by",mini ? new List<string>() : Covered(h));
        }
        // EnumWindows is in stacking order. Compare each surface only to windows above it.
        public static List<string> Covered(IntPtr h)
        {
            var above=new List<IntPtr>(); var titles=new HashSet<string>();
            var own=new HashSet<IntPtr>(Desk.Popups(h)); own.Add(h);
            foreach (var w in Desk.TopLevel()) {
                if(own.Contains(w)) {
                    int[] b=Desk.Bounds(w);
                    foreach(var other in above) {
                        int[] o=Desk.Bounds(other);
                        if(o[0]<b[2] && b[0]<o[2] && o[1]<b[3] && b[1]<o[3]) {
                            string title=Desk.Text(other);
                            titles.Add(title.Length==0 ? Desk.ClassOf(other) : title);
                        }
                    }
                    if(w==h) break;
                } else if(N.IsWindowVisible(w) && !N.IsIconic(w) && !Desk.Cloaked(w) && !Desk.Belongs(w,h) && !Desk.ClickThrough(w)) above.Add(w);
            }
            return titles.ToList();
        }
        public static string Stop(IntPtr h)
        {
            string u=UserStop(); if(u!=null || h==IntPtr.Zero) return u;
            if(!N.IsWindow(h)) return "window_gone";
            if(N.IsIconic(h)) return "target_minimized";
            return Covered(h).Count>0 ? "target_covered" : null;
        }
        public static void Require(string reason) { if(reason!=null) throw new UserError(reason); }
        public static Dictionary<string,object> State(Scope sc) { return Enabled ? J.D("user",User(),"target",Target(sc.Win)) : J.D("target",Target(sc.Win)); }
    }
}

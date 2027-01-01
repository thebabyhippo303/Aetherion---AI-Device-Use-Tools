// Copyright (c) 2026-2027 The Nimbus Project.
// SPDX-License-Identifier: AGPL-3.0-only
using System;
using System.Linq;
using System.Collections.Generic;
using System.Threading;

namespace AetherionWinCU
{
    public class Step
    {
        public ushort[] Hold, Tap;
        public int Duration, After, Every, Width;
    }

    public static class Sequence
    {
        static ushort[] Keys(Dictionary<string,object> d, string name, int min)
        {
            var names = J.Strings(d, name);
            if (names == null || names.Count < min || names.Count > 4) throw new UserError("invalid " + name + " key list");
            var keys = names.SelectMany(Input.Chord).Distinct().ToArray();
            if (keys.Length > 4) throw new UserError("at most four simultaneous keys per chord");
            return keys;
        }

        public static List<Step> Plan(Dictionary<string,object> a)
        {
            var raw = J.Arr(a, "steps");
            if (raw == null || raw.Length < 1 || raw.Length > 32) throw new UserError("provide 1 to 32 steps");
            var plan = new List<Step>();
            foreach (var item in raw)
            {
                var d = item as Dictionary<string,object>;
                if (d == null) throw new UserError("step must be an object");
                var s = new Step { Hold = Keys(d, "hold", 0), Tap = new ushort[0], Duration = J.Int(d,"duration_ms",0,1,5000), After = J.Int(d,"after_ms",0,0,2000) };
                var tap = J.Obj(d,"tap");
                if (tap != null)
                {
                    s.Tap = Keys(tap,"keys",1);
                    s.Every = J.Int(tap,"every_ms",0,1,30000);
                    s.Width = J.Int(tap,"hold_ms",0,1,s.Every);
                    if (s.Hold.Intersect(s.Tap).Any()) throw new UserError("a key cannot be both held and tapped");
                }
                plan.Add(s);
            }
            if (plan.Sum(s => s.Duration + s.After) > 30000) throw new UserError("sequence exceeds 30 seconds");
            return plan;
        }

        public static Dictionary<string,object> Run(List<Step> plan, Action<ushort,bool> send, Func<string> guard, Func<long> clock, Action<int> sleep)
        {
            var held = new List<ushort>();
            var timeline = new List<object>();
            string reason = null;
            long start = clock();
            int done = 0;
            Func<long,bool> wait = until => {
                while ((reason = guard()) == null) {
                    long left = until - clock(); if (left <= 0) return true;
                    sleep((int)Math.Min(20,left));
                }
                return false;
            };
            Action<IEnumerable<ushort>> sync = desired => {
                var want = desired.ToList();
                foreach (var k in held.AsEnumerable().Reverse().Except(want).ToList()) { send(k,false); held.Remove(k); }
                foreach (var k in want.Except(held).ToList()) { if ((reason = guard()) != null) break; send(k,true); held.Add(k); }
            };
            try {
                for (int i=0; i<plan.Count && (reason = guard()) == null; i++) {
                    var s = plan[i]; long at = clock(), end = at + s.Duration;
                    timeline.Add(J.D("step",i,"t_ms",at-start));
                    sync(s.Hold); if (reason != null) break;
                    for (long t=at; s.Tap.Length>0 && t<end; t+=s.Every) {
                        if (!wait(t) || clock() >= end) break;
                        sync(s.Hold.Concat(s.Tap));
                        if (reason != null || !wait(Math.Min(t+s.Width,end))) break;
                        sync(s.Hold);
                    }
                    if (reason != null || !wait(end)) break;
                    sync(i+1 < plan.Count ? s.Hold.Intersect(plan[i+1].Hold) : new ushort[0]);
                    if (!wait(end+s.After)) break;
                    done++;
                }
            } catch (UserError e) {
                if(e.Message!="user_active") throw;
                reason=e.Message;
            } finally {
                Exception error = null;
                for (int i=held.Count-1; i>=0; i--) try { send(held[i],false); } catch (Exception e) { error=e; }
                if (error != null) throw error;
            }
            return J.D("steps_done",done,"stop_reason",reason ?? "completed","timeline",timeline);
        }
    }
}

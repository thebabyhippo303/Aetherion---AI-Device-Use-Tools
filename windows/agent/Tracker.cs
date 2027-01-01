// Copyright (c) 2026-2027 The Nimbus Project.
// SPDX-License-Identifier: AGPL-3.0-only
using System;
using System.Collections.Generic;
using System.Drawing;
using System.Drawing.Drawing2D;
using System.Linq;
using System.Threading;

namespace AetherionWinCU
{
    public static partial class Live
    {
        static double Range(Dictionary<string,object> s,string key,double def,double low,double high) {
            double v=J.Num(s,key,def); if(v<low || v>high) throw new UserError("Invalid track."+key); return v;
        }
        static Dictionary<string,object> TrackSpec(Dictionary<string,object> raw,Bitmap image,bool probe) {
            if(raw==null || image==null) throw new UserError("A track rule and live frame are required");
            var s=new Dictionary<string,object>(raw);
            foreach(var k in new[]{"region","sample"}) {
                if(J.Has(raw,"region_space")) s[k]=ConvertRule(J.D("region",raw[k],"region_space",raw["region_space"]))["region"];
                var r=J.Region(s,k); if(r==null || r[2]>image.Width || r[3]>image.Height) throw new UserError("track."+k+" outside frame");
            }
            s.Remove("region_space");
            foreach(var k in new[]{"left_key","right_key"}) {
                if(!J.Has(s,k) && probe) s[k]=k=="left_key"?"Left":"Right";
                if(Input.Chord(J.Str(s,k,null)).Count!=1) throw new UserError("track."+k+" must be one key");
            }
            if(!new[]{"colour","edges"}.Contains(J.Str(s,"measure","colour"))) throw new UserError("Invalid track.measure");
            Range(s,"edge_threshold",.06,.01,.9); Range(s,"tolerance",.12,.01,.6); Range(s,"target",.5,0,1);
            Range(s,"deadband",.05,0,.5); Range(s,"gain",3,.1,20); Range(s,"ease_above",1,0,1);
            Range(s,"min_coverage",.04,0,.9); Range(s,"max_coverage",.92,.1,1); J.Int(s,"period_ms",60,20,500);
            ValidHeld(J.Strings(s,"ease_keys")); var stuck=J.Obj(s,"stuck");
            if(stuck!=null) { if(ValidHeld(J.Strings(stuck,"keys")).Count==0) throw new UserError("stuck.keys required");
                J.Int(stuck,"still_ms",1500,300,10000); J.Int(stuck,"hold_ms",1200,100,5000); }
            return s;
        }
        internal static Dictionary<string,object> Measure(Bitmap img, Dictionary<string,object> s,out bool[,] mask) {
            var r=J.Region(s,"region"); var p=J.Region(s,"sample");
            if(r[2]>img.Width || r[3]>img.Height || p[2]>img.Width || p[3]>img.Height) throw new UserError("region_invalid");
            mask=new bool[96,12]; int count=0; double sum=0;
            var d=J.D();
            {
                var b=Diff.Sample(img,r,96,12); var sample=Diff.Sample(img,p,8,8);
                Func<int,int> average=channel=> (int)Math.Round(Enumerable.Range(0,64).Average(n=>(double)sample.Px[3*n+channel]));
                Color c=Color.FromArgb(average(2),average(1),average(0));
                Func<int,int,Color> pixel=(x,y)=>{ int n=3*(x+96*y);return Color.FromArgb(b.Px[n+2],b.Px[n+1],b.Px[n]); }; int limit=(int)(255*J.Num(s,"tolerance",.12));
                bool edges=J.Str(s,"measure","colour")=="edges"; int lo=0,hi=95;
                if(edges) {
                    var cols=new double[96]; var smooth=new double[96];
                    for(int x=0;x<96;x++) for(int y=0;y<12;y++) { var rgb=pixel(x,y); cols[x]+=(rgb.R*.299+rgb.G*.587+rgb.B*.114)/12; }
                    for(int x=0;x<96;x++) smooth[x]=(cols[Math.Max(x-1,0)]+cols[x]+cols[Math.Min(x+1,95)])/3;
                    int mid=Math.Max(1,Math.Min(94,(int)(((p[0]+p[2])*.5-r[0])*96/(r[2]-r[0]))));
                    lo=hi=mid; double step=J.Num(s,"edge_threshold",.06)*255;
                    while(lo>0 && Math.Abs(smooth[lo-1]-smooth[mid])<=step) lo--;
                    while(hi<95 && Math.Abs(smooth[hi+1]-smooth[mid])<=step) hi++;
                    d["edges"]=new[]{lo,hi};
                } else d["colour"]=new[]{(int)c.R,(int)c.G,(int)c.B};
                for(int y=0;y<12;y++) for(int x=0;x<96;x++) { Color v=pixel(x,y);
                    if(mask[x,y]=edges ? lo<=x && x<=hi : Math.Max(Math.Abs(c.R-v.R),Math.Max(Math.Abs(c.G-v.G),Math.Abs(c.B-v.B)))<=limit) { count++; sum+=x+.5; } }
            }
            double cov=count/(96.0*12),pos=count==0?0:sum/count/96;
            bool blind=count==0 || cov<J.Num(s,"min_coverage",.04) || cov>J.Num(s,"max_coverage",.92);
            d["coverage"]=Math.Round(cov,3); d["position"]=blind?null:(object)Math.Round(pos,3);
            d["error"]=blind?null:(object)Math.Round(pos-J.Num(s,"target",.5),3); return d;
        }
        static string Decide(Dictionary<string,object> d,Dictionary<string,object> s,out double duty,out bool ease) {
            duty=0; ease=true; if(d["error"]==null) return null;
            double e=(double)d["error"],delta=Math.Abs(e)-J.Num(s,"deadband",.05);
            ease=Math.Abs(e)>J.Num(s,"ease_above",1); if(delta<=0) return null;
            duty=Math.Min(1,J.Num(s,"gain",3)*delta); return (string)s[e<0?"left_key":"right_key"];
        }
        static Reply Probe(Feed f,Dictionary<string,object> a) {
            lock(f.Cv) {
                if(f.Latest==null) throw new UserError("Live feed not ready");
                var s=TrackSpec(J.Obj(a,"track"),f.Latest.Img,true); bool[,] mask;
                var d=Measure(f.Latest.Img,s,out mask); double duty; bool ease;
                d["would_press"]=Decide(d,s,out duty,out ease); d["duty"]=Math.Round(duty,2); d["would_ease"]=ease;
                d["region"]=s["region"]; d["sample"]=s["sample"]; d["frame_seq"]=f.Latest.Seq;
                if(!J.Bool(a,"return_image",false)) return new Reply(d);
                var b=Desk.Crop(f.Latest.Img,J.Region(s,"region"));
                using(var g=Graphics.FromImage(b)) using(var brush=new SolidBrush(Color.FromArgb(105,0,255,0))) {
                    for(int y=0;y<12;y++) for(int x=0;x<96;x++) if(mask[x,y]) g.FillRectangle(brush,x*b.Width/96,y*b.Height/12,(x+1)*b.Width/96-x*b.Width/96,(y+1)*b.Height/12-y*b.Height/12);
                    if(d["position"]!=null) g.FillRectangle(Brushes.Red,(int)((double)d["position"]*(b.Width-1)),0,2,b.Height);
                    g.FillRectangle(Brushes.White,(int)(J.Num(s,"target",.5)*(b.Width-1)),0,2,b.Height);
                }
                return new Reply(d,b,null);
            }
        }
        static string TrackStop(Job j) {
            if(j.Cancel) return "cancelled";
            if(j.Feed.Stopped || j.Scope.Win!=j.Feed.Win) return "feed_closed";
            if(J.Left(j.Deadline)<=0) return "deadline";
            if(J.Mono()-j.StartMono>=j.MaxDurationMs) return "max_duration";
            if(!StillAllowed(j)) return "headed_hours";
            lock(j.Feed.Cv) if(j.Condition!=null && j.Condition.FirstEvent!=null) return "condition_matched";
            return Presence.Stop(j.Feed.Win) ?? (Desk.OwnsForeground(j.Feed.Win)?null:"focus_lost");
        }
        static void WaitTrack(Job j,long until) {
            while(J.Mono()<until) { Presence.Require(TrackStop(j)); Thread.Sleep((int)Math.Min(20,Math.Max(1,until-J.Mono()))); }
        }
        static Reply StartTracker(Scope sc,Feed f,Dictionary<string,object> a,Dictionary<string,object> meta) {
            if(J.Left(J.Deadline(a))<=0) return new Reply(J.D("status","deadline","reason","absolute deadline already expired","actions_dispatched",0));
            var j=NewJob(sc,f,"tracker",a,meta); j.Held=ValidHeld(J.Strings(a,"held"));
            var rules=new List<object>();
            if(J.Has(a,"stop")) rules.Add(a["stop"]); if(J.Has(a,"stop_any")) {
                if(rules.Count==0) throw new UserError("stop_any needs stop"); rules.AddRange(J.Arr(a,"stop_any")); }
            var parsed=Rules(rules.ToArray(),f,true);
            lock(f.Cv) {
                if(f.Latest==null) throw new UserError("Live feed not ready");
                j.Track=TrackSpec(J.Obj(a,"track"),f.Latest.Img,false);
                j.IntervalMs=J.Int(j.Track,"period_ms",60,20,500);
                j.StopWatch=Register(f,new List<Dictionary<string,object>>(),j.Id);
                try { if(parsed.Count>0) j.Condition=Register(f,parsed,null); } catch { f.Watches.Remove(j.StopWatch.Id); throw; }
                f.Job=j;
            }
            j.T=new Thread(()=>RunTracker(j)){IsBackground=true,Name="tracker"}; j.T.Start();
            return new Reply(J.D("status","running","job",j.Id,"watch",j.StopWatch.Id,"feed",f.Id,"kind","tracker","completion_retention_ms",30000));
        }
        static void RunTracker(Job j) {
            Presence.Override=j.Override; var f=j.Feed; string reason="cancelled"; Thumb prev=null; long still=0;
            try { for(;;) {
                Presence.Require(TrackStop(j)); var begin=J.Mono(); Dictionary<string,object> s,reading=null; List<string> held; long age;
                lock(f.Cv) {
                    var fr=f.Latest; s=j.Track; held=j.Held; age=fr==null?long.MaxValue:begin-fr.Arrival;
                    if(age<=400 && fr!=null) {
                        bool[,] mask; reading=Measure(fr.Img,s,out mask);
                        var sign=Diff.Sample(fr.Img,J.Region(s,"region"),48,8);
                        if(prev==null || Diff.Delta(prev,sign)>=.006) still=begin;
                        prev=sign;
                    }
                }
                if(reading==null) { if(age>400) { j.LostFrames++; SyncHeld(j,true); } WaitTrack(j,begin+20); continue; }
                var stuck=J.Obj(s,"stuck"); if(stuck!=null && begin-still>=J.Int(stuck,"still_ms",1500,300,10000)) {
                    SyncHeld(j,false,J.Strings(stuck,"keys")); WaitTrack(j,J.Mono()+J.Int(stuck,"hold_ms",1200,100,5000)); SyncHeld(j,true); prev=null; j.Recoveries++; continue;
                }
                double duty; bool ease; string side=Decide(reading,s,out duty,out ease);
                var forced=ease?held.Except(J.Strings(s,"ease_keys") ?? new List<string>()).ToList():held;
                int period=J.Int(s,"period_ms",60,20,500),press=(int)(duty*period);
                bool tap=side!=null && press>=8;
                if(reading["position"]==null) j.BlindCycles++;
                if(forced.Count!=held.Count) j.EasedMs+=period;
                if(tap) { if(side==(string)s["left_key"]) j.LeftMs+=press; else j.RightMs+=press; }
                SyncHeld(j,false,tap?forced.Concat(new[]{side}):forced);
                if(tap) { j.ActionsSent++; if(duty<1) { WaitTrack(j,J.Mono()+press); SyncHeld(j,false,forced); } }
                j.Iterations++; reading["key"]=side; reading["duty"]=Math.Round(duty,2); reading["eased"]=ease && held.Count!=forced.Count; reading["frame_age_ms"]=age;
                lock(f.Cv) { j.Reading=reading; j.IntervalMs=period; }
                WaitTrack(j,begin+period);
            }} catch(UserError e) { reason=e.Message; } catch(Exception e) { reason="input_or_observation_error"; j.Error=e.Message; }
            finally { lock(f.Cv) if(j.Condition!=null) { j.Condition.Closed=true; f.Watches.Remove(j.Condition.Id); } Finish(j,reason); }
        }
    }
}

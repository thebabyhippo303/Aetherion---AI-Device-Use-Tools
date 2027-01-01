// Copyright (c) 2026-2027 The Nimbus Project.
// SPDX-License-Identifier: AGPL-3.0-only
using System;
using System.Linq;
using System.Collections.Generic;

namespace AetherionWinCU
{
    public static class Fractions
    {
        static double Unit(object x) {
            if(!J.IsNumber(x)) throw new UserError("Expected a number in 0..1");
            double v=Convert.ToDouble(x);
            if(!(0<=v && v<=1)) throw new UserError("Window fraction outside 0..1"); return v;
        }
        public static object[] Box(object raw,int w,int h) {
            var a=raw as object[];
            if(a==null || a.Length!=4) throw new UserError("Expected four window fractions");
            var f=a.Select(Unit).ToArray();
            if(f[0]>=f[2] || f[1]>=f[3]) throw new UserError("Empty fractional rectangle");
            return new object[]{(int)Math.Floor(f[0]*w),(int)Math.Floor(f[1]*h),(int)Math.Ceiling(f[2]*w),(int)Math.Ceiling(f[3]*h)};
        }
        public static void ConvertArgs(Dictionary<string,object> a,int w,int h) {
            int pw=w,ph=h;
            if(J.Has(a,"capture") && (J.Has(a,"x") || J.Has(a,"y"))) {
                var r=J.Region(J.Obj(a,"capture"),"region"); if(r==null) throw new UserError("Invalid capture");
                pw=r[2]-r[0]; ph=r[3]-r[1];
            }
            foreach(var k in a.Keys.ToList()) {
                object v=a[k]; if(v==null) continue;
                if(k=="capture" || k=="image_size") continue; // opaque metadata from the read call
                if(k=="region_space") throw new UserError("Choose region_space or window_fraction");
                if(k=="x" || k=="y") {
                    int n=k=="x"?pw:ph; a[k]=Math.Min(n-1,(int)Math.Floor(Unit(v)*n));
                } else if(k=="region" || k=="observe_region" || k=="sample") a[k]=Box(v,w,h);
                else if(k=="ignore_regions") a[k]=J.Arr(a,k).Select(r=>(object)Box(r,w,h)).ToArray();
                else if(v is Dictionary<string,object>) ConvertArgs((Dictionary<string,object>)v,w,h);
                else if(v is object[]) foreach(var child in (object[])v) if(child is Dictionary<string,object>) ConvertArgs((Dictionary<string,object>)child,w,h);
            }
        }
        public static void Prepare(Scope sc,string name,Dictionary<string,object> a) {
            if(J.Str(a,"space","pixel")!="window_fraction") return;
            var g=Tools.Geometry(name=="attach_window" ? Desk.Parse(J.Str(a,"window_id",null)) : Tools.Attached(sc));
            int w=g.Region[2]-g.Region[0],h=g.Region[3]-g.Region[1]; ConvertArgs(a,w,h);
            if(name=="nudge_pointer") {
                foreach(var k in new[]{"dx","dy"}) {
                    double v=J.Num(a,k,0); if(Math.Abs(v)>1) throw new UserError("Fractional delta outside -1..1");
                    a[k]=Math.Round(v*(k=="dx"?w:h));
                }
            }
        }
    }
}

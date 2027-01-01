// Copyright (c) 2026-2027 The Nimbus Project.
// SPDX-License-Identifier: AGPL-3.0-only
using System;
using System.Collections.Generic;
using System.Drawing;
using System.Drawing.Imaging;
using System.Linq;
using System.Runtime.InteropServices;

namespace AetherionWinCU
{
    public static class Proof
    {
        public static int[][] Masks(Dictionary<string,object> a)
        {
            return (J.Arr(a,"ignore_regions") ?? new object[0]).Select(r => {
                int[] box = J.Region(J.D("mask",r),"mask");
                if (box == null) throw new UserError("invalid ignore region");
                return box;
            }).ToArray();
        }

        // Compare RGB in the after picture's coordinate space, using half-open rectangles.
        public static Dictionary<string,object> Compare(Bitmap a, Bitmap b, int[][] masks)
        {
            int w=b.Width,h=b.Height,l=w,t=h,r=0,bot=0;
            if(a.Size!=b.Size) throw new UserError("Window resized between proof captures");
            long count=0, total=0;
            var first=a.LockBits(new Rectangle(0,0,a.Width,a.Height),ImageLockMode.ReadOnly,PixelFormat.Format32bppRgb);
            try {
                var second=b.LockBits(new Rectangle(0,0,w,h),ImageLockMode.ReadOnly,PixelFormat.Format32bppRgb);
                try {
                    var left=new int[a.Width]; var right=new int[w]; var skip=new bool[w];
                    for (int y=0;y<h;y++) {
                        Array.Clear(skip,0,w);
                        foreach (var m in masks) if (m[1]<=y && y<m[3]) for(int x=m[0];x<Math.Min(w,m[2]);x++) skip[x]=true;
                        if(y<a.Height) Marshal.Copy(IntPtr.Add(first.Scan0,y*first.Stride),left,0,left.Length);
                        Marshal.Copy(IntPtr.Add(second.Scan0,y*second.Stride),right,0,w);
                        for(int x=0;x<w;x++) {
                            if(skip[x]) continue; total++;
                            if(x<a.Width && y<a.Height && ((left[x]^right[x])&0xffffff)==0) continue;
                            count++; l=Math.Min(l,x); t=Math.Min(t,y); r=Math.Max(r,x+1); bot=y+1;
                        }
                    }
                } finally { b.UnlockBits(second); }
            } finally { a.UnlockBits(first); }
            return J.D("changed",count>0,"changed_fraction",total==0 ? 0 : (double)count/total,
                "changed_bbox",count==0 ? null : new[]{l,t,r,bot},"ignored",masks);
        }

        public static Reply Pack(Shot before, Shot after, int[][] masks, Dictionary<string,object> data)
        {
            var d=Compare(before.Bmp,after.Bmp,masks);
            var strip=new Bitmap(before.Bmp.Width+after.Bmp.Width,Math.Max(before.Bmp.Height,after.Bmp.Height));
            try {
                using(var g=Graphics.FromImage(strip)) {
                    g.DrawImageUnscaled(before.Bmp,0,0); g.DrawImageUnscaled(after.Bmp,before.Bmp.Width,0);
                }
                string path=Ring.Store(strip,"proof",true);
                d["before"]=before.Path; d["after"]=after.Path; d["strip"]=path;
                d["t_before_ms"]=before.Time; d["t_after_ms"]=after.Time; data["proof"]=d;
                return new Reply(data,strip,path);
            } catch { strip.Dispose(); throw; }
        }
    }
}

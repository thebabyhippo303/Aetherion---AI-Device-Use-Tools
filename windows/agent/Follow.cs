// Copyright (c) 2026-2027 The Nimbus Project.
// SPDX-License-Identifier: AGPL-3.0-only
using System;
using System.Linq;
using System.Collections.Generic;
using System.Threading;
using System.Runtime.InteropServices;

namespace AetherionWinCU
{
    public class FollowSearch
    {
        readonly Win old;
        readonly HashSet<IntPtr> existing;
        long gone=-1;
        public bool Expired;
        public FollowSearch(Win previous,IEnumerable<Win> visible) {
            old=previous;
            existing=new HashSet<IntPtr>(visible.Where(w=>w.Hwnd!=old.Hwnd).Select(w=>w.Hwnd));
        }
        public Win Poll(long now,bool visible,Func<IEnumerable<Win>> windows,Func<uint,uint> parent) {
            if(Expired) return null;
            if(visible) { gone=-1; return null; }
            if(gone<0) gone=now;
            if(now-gone>10000) { Expired=true; return null; }
            return Match(windows(),parent);
        }
        public Win Match(IEnumerable<Win> windows,Func<uint,uint> parent) {
            var matches=windows.Where(w=>!existing.Contains(w.Hwnd) && !w.Dialog && !w.Minimized &&
                !(w.Hwnd==old.Hwnd && w.Pid==old.Pid) &&
                (w.Pid==old.Pid || (old.AppKey!="" && w.AppKey==old.AppKey) || parent(w.Pid)==old.Pid)).Take(2).ToList();
            return matches.Count==1 ? matches[0] : null;
        }
    }

    // Observe replacements off the request path, but never redirect a running action.
    public class Follow : IDisposable
    {
        readonly uint pid;
        readonly FollowSearch search;
        readonly Timer timer;
        IntPtr old;
        Win candidate;
        bool closed;
        public Follow(IntPtr h) {
            old=h; var win=Desk.Describe(h); pid=win.Pid;
            search=new FollowSearch(win,Desk.Windows());
            timer=new Timer(o=> { try { Poll(); } catch(Exception e) { Log.Write("follow: "+e.Message); } },null,100,100);
        }
        void Poll() {
            lock(this) {
                if(closed || candidate!=null) return;
                uint current;
                bool visible=N.IsWindowVisible(old) && !Desk.Cloaked(old) &&
                    N.GetWindowThreadProcessId(old,out current)!=0 && current==pid;
                candidate=search.Poll(J.Mono(),visible,()=>Desk.Windows(),ParentPid);
                if(search.Expired) Dispose();
            }
        }
        // PROCESS_BASIC_INFORMATION contains the creator PID as its last ULONG_PTR.
        [StructLayout(LayoutKind.Sequential)]
        struct Basic { public IntPtr Status,Peb,Affinity,Priority,Pid,Parent; }
        [DllImport("ntdll.dll")]
        static extern int NtQueryInformationProcess(IntPtr process,int infoClass,out Basic info,int size,out int returned);
        static uint ParentPid(uint pid) {
            IntPtr h=N.OpenProcess(N.PROCESS_QUERY_LIMITED_INFORMATION,false,pid);
            if(h==IntPtr.Zero) return 0;
            try {
                Basic b; int size;
                return NtQueryInformationProcess(h,0,out b,Marshal.SizeOf(typeof(Basic)),out size)==0 ?
                    unchecked((uint)b.Parent.ToInt64()) : 0;
            } finally { N.CloseHandle(h); }
        }
        public static void Apply(Scope sc) {
            var f=sc.Follower;
            if(f==null) return;
            f.Poll();
            lock(f) {
                var w=f.candidate;
                if(w==null || sc.Win!=f.old) return;
                var visible=Desk.Windows();
                var match=f.search.Match(visible,ParentPid);
                if(visible.Any(v=>v.Hwnd==f.old && v.Pid==f.pid) || match==null || match.Hwnd!=w.Hwnd || match.Pid!=w.Pid) { f.candidate=null; return; }
                if(sc.Feed!=null) { sc.Feed.Close("attachment_changed"); sc.Feed=null; }
                sc.Replacement=J.D("old",Desk.IdOf(sc.Win),"new",w.Id,"title",w.Title);
                sc.Win=w.Hwnd; sc.ObsRegion=null; sc.ObsSize=null; Tools.RememberPid(sc.Win);
                f.Dispose(); sc.Follower=new Follow(sc.Win);
            }
        }
        public void Dispose() { lock(this) { closed=true; timer.Dispose(); } }
    }
}

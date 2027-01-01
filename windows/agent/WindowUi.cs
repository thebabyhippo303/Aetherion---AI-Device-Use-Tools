// Copyright (c) 2026-2027 The Nimbus Project.
// SPDX-License-Identifier: AGPL-3.0-only
using System;
using System.Collections.Generic;
using System.Drawing;
using System.IO;
using System.Linq;
using System.Runtime.InteropServices;
using System.Threading;
using System.Windows.Automation;

namespace AetherionWinCU
{
    public class UiFrame {
        public IntPtr Win;
        public string Token,Path;
        public Dictionary<string,object> Capture;
        public List<Dictionary<string,object>> Items=new List<Dictionary<string,object>>();
    }
    public static partial class Tools
    {
        static IEnumerable<AutomationElement> Nodes(IntPtr surface) {
            var root=AutomationElement.FromHandle(surface);
            if(root==null) yield break;
            var todo=new Queue<AutomationElement>(); todo.Enqueue(root);
            for(int visited=0;todo.Count>0 && visited<650;visited++) {
                var el=todo.Dequeue(); yield return el;
                var walker=TreeWalker.ControlViewWalker;
                for(var child=walker.GetFirstChild(el);child!=null && todo.Count<650;child=walker.GetNextSibling(child)) todo.Enqueue(child);
            }
        }
        static int[] ElementBox(AutomationElement el,int[] frame) {
            var r=el.Current.BoundingRectangle;
            if(r.IsEmpty || el.Current.IsOffscreen) return null;
            int l=Math.Max(frame[0],(int)Math.Floor(r.Left)-Desk.VX),t=Math.Max(frame[1],(int)Math.Floor(r.Top)-Desk.VY);
            int rr=Math.Min(frame[2],(int)Math.Ceiling(r.Right)-Desk.VX),bb=Math.Min(frame[3],(int)Math.Ceiling(r.Bottom)-Desk.VY);
            return l>=rr || t>=bb?null:new[]{l-frame[0],t-frame[1],rr-frame[0],bb-frame[1]};
        }
        static Reply Inspect(Scope sc,Dictionary<string,object> a) {
            int limit=J.Int(a,"limit",160,1,160); var prev=sc.Ui;
            bool incremental=J.Has(a,"previous_frame");
            if(incremental && (prev==null || prev.Win!=sc.Win || prev.Token!=J.Str(a,"previous_frame",null))) throw new UserError("previous_frame is stale");
            var shot=AppShot(sc,true); using(shot.Bmp) {
                var frame=new UiFrame {Win=sc.Win,Path=shot.Path,Token=Live.Token(),Capture=J.Obj(shot.Info,"capture")};
                var geo=Geometry(sc.Win); var errors=J.D(); int[] bounds={0,0,shot.Bmp.Width,shot.Bmp.Height};
                int[] changed=bounds; incremental=incremental && File.Exists(prev.Path) && J.Write(prev.Capture)==J.Write(frame.Capture);
                if(incremental) using(var old=new Bitmap(prev.Path)) changed=(int[])Proof.Compare(old,shot.Bmp,new int[0][])["changed_bbox"];
                int next=incremental && prev.Items.Count>0 ? 1+prev.Items.Max(d=>(int)d["id"]) : 1;
                Action<int[],string,string,bool,string> add=(box,role,label,click,source)=>{
                    if(box==null || frame.Items.Count>=limit || frame.Items.Any(d=>((int[])d["box"]).SequenceEqual(box) && (string)d["label"]==label)) return;
                    var same=incremental ? prev.Items.FirstOrDefault(d=>(string)d["role"]==role && (string)d["label"]==label && ((int[])d["box"]).SequenceEqual(box)):null;
                    frame.Items.Add(J.D("id",same==null ? next++ : same["id"],"box",box,"role",role,"label",label,"clickable",click,"sources",new[]{source},"confidence",source=="uia"?.95:.75));
                };
                try {
                    foreach(var h in geo.Ids) foreach(var el in Nodes(h)) {
                        var c=el.Current; if(c.IsPassword || c.IsOffscreen) continue;
                        var type=c.ControlType; if(type==ControlType.Window || type==ControlType.Pane || type==ControlType.Group) continue;
                        string role=type.ProgrammaticName.Replace("ControlType.","").ToLowerInvariant();
                        add(ElementBox(el,geo.Region),role,String.IsNullOrWhiteSpace(c.Name)?"Unlabeled "+role:c.Name,
                            c.IsEnabled && type!=ControlType.Text,"uia"); if(frame.Items.Count>=limit) break;
                    }
                } catch(Exception e) { errors["uia"]=e.Message; }
                if(frame.Items.Count<limit) try {
                    foreach(var line in Ocr.Read(shot.Bmp,1)) add(Ocr.Box(line.Words),"text",line.Text,true,"ocr");
                } catch(Exception e) { errors["ocr"]=e.Message; }
                var marked=(Bitmap)shot.Bmp.Clone(); using(var g=Graphics.FromImage(marked)) foreach(var item in frame.Items) {
                    var b=(int[])item["box"]; g.DrawRectangle(Pens.Lime,b[0],b[1],b[2]-b[0]-1,b[3]-b[1]-1);
                    string id=item["id"].ToString(); g.FillRectangle(Brushes.Black,b[0],b[1],id.Length*9+2,17); g.DrawString(id,SystemFonts.DefaultFont,Brushes.White,b[0],b[1]);
                }
                string path=Ring.Store(marked,"ui",true); sc.Ui=frame;
                return new Reply(J.D("frame",frame.Token,"screenshot",shot.Info,"marks_path",path,"incremental",incremental,
                    "change_regions",changed==null?new int[0][]:new[]{changed},"scanned_regions",new[]{bounds},"reused_pixel_candidates",0,"dom",null,"errors",errors,"elements",frame.Items),marked,path);
            }
        }
        static Reply UiTool(Scope sc,string name,Dictionary<string,object> a) {
            if(name=="inspect_ui") return Inspect(sc,a);
            var f=sc.Ui; if(f==null || sc.Win!=f.Win || J.Str(a,"frame",null)!=f.Token || !File.Exists(f.Path)) throw new UserError("Inspect the attached window again; UI frame stale");
            var item=f.Items.FirstOrDefault(e=>(int)e["id"]==J.Long(a,"element",-1));
            var r=J.Region(a,"region");
            using(var image=new Bitmap(f.Path)) {
                if(name=="zoom_ui") {
                    if((r==null)==!J.Has(a,"element")) throw new UserError("Specify region or element");
                    if(r==null) {
                        if(item==null) throw new UserError("Unknown element"); var b=(int[])item["box"];
                        r=new[]{Math.Max(0,b[0]-16),Math.Max(0,b[1]-16),Math.Min(image.Width,b[2]+16),Math.Min(image.Height,b[3]+16)};
                    }
                    int n=J.Int(a,"factor",1,1,3),w=r[2]-r[0],h=r[3]-r[1];
                    if(r[2]>image.Width || r[3]>image.Height || (long)w*h*n*n>18000000) throw new UserError("Invalid zoom region");
                    using(var crop=Desk.Crop(image,r)) {
                        var outp=new Bitmap(w*n,h*n); using(var g=Graphics.FromImage(outp)) g.DrawImage(crop,new Rectangle(0,0,outp.Width,outp.Height),new Rectangle(0,0,w,h),GraphicsUnit.Pixel);
                        string path=Ring.Store(outp,"zoom",true);
                        return new Reply(J.D("filepath",path,"region",r,"native_size",new[]{w,h},"size",new[]{outp.Width,outp.Height},"frame",f.Token,"factor",n),outp,path);
                    }
                }
                if(item==null || !(bool)item["clickable"]) throw new UserError("Not a clickable element");
                var shot=AppShot(sc,true); using(shot.Bmp) {
                    if(J.Write(f.Capture)!=J.Write(shot.Info["capture"])) throw new UserError("UI geometry changed");
                    var b=(int[])item["box"];
                    using(var old=Desk.Crop(image,b)) using(var now=Desk.Crop(shot.Bmp,b))
                        if((bool)Proof.Compare(old,now,new int[0][])["changed"]) throw new UserError("Element changed; inspect again");
                    return Observed(sc,()=>AppClick(sc,(b[0]+b[2])/2,(b[1]+b[3])/2,f.Capture,"left",1,J.Deadline(a)),a,false);
                }
            }
        }

        [DllImport("user32.dll")] static extern uint GetClipboardSequenceNumber();
        [DllImport("user32.dll")] static extern bool OpenClipboard(IntPtr owner);
        [DllImport("user32.dll")] static extern bool CloseClipboard();
        [DllImport("user32.dll")] static extern IntPtr GetClipboardData(uint format);
        [DllImport("kernel32.dll")] static extern IntPtr GlobalLock(IntPtr h);
        [DllImport("kernel32.dll")] static extern bool GlobalUnlock(IntPtr h);
        static void CheckHere(Scope sc,long end) {
            if(J.NowMs()>=end) throw new UserError("deadline");
            Presence.Require(FocusGuard(sc)());
        }
        static void LocalFile(string path,bool save) {
            if(String.IsNullOrEmpty(path) || path.Length<4 || path[1]!=':' || path[2]!='\\' || !Char.IsLetter(path[0]) ||
                path.IndexOf(':',2)>=0 || path.Any(Char.IsControl) || String.IsNullOrEmpty(Path.GetFileName(path)) ||
                !Directory.Exists(Path.GetDirectoryName(path))) throw new UserError("Provide an absolute local file path");
            if(save?(File.Exists(path)||Directory.Exists(path)):(!File.Exists(path)||new FileInfo(path).Length==0))
                throw new UserError(save?"Save needs a new destination":"Open needs an existing nonempty file");
        }
        static Reply Choose(Scope sc,string path,bool save,long end) {
            LocalFile(path,save); IntPtr dlg=Desk.Foreground();
            if(!Desk.Belongs(dlg,Attached(sc)) || Desk.ClassOf(dlg)!="#32770") throw new UserError("Focus the attached app's Windows file dialog");
            var controls=Nodes(dlg).Where(e=>!e.Current.IsOffscreen && e.Current.IsEnabled).ToList();
            var field=controls.FirstOrDefault(e=>e.Current.ControlType==ControlType.Edit && !e.Current.IsPassword &&
                (e.Current.AutomationId=="1148" || e.Current.Name.TrimEnd(':').Equals("File name",StringComparison.OrdinalIgnoreCase)));
            var button=controls.FirstOrDefault(e=>e.Current.ControlType==ControlType.Button && e.Current.AutomationId=="1" &&
                e.Current.Name.Replace("&","").Equals(save?"Save":"Open",StringComparison.OrdinalIgnoreCase));
            if(field==null || button==null) throw new UserError("Could not identify the filename and confirmation in the requested dialog");
            var edit=(ValuePattern)field.GetCurrentPattern(ValuePattern.Pattern);
            CheckHere(sc,end); if(Desk.Foreground()!=dlg) throw new UserError("focus_lost"); edit.SetValue(path);
            if(edit.Current.Value!=path) throw new UserError("Filename readback mismatch");
            CheckHere(sc,end); if(Desk.Foreground()!=dlg) throw new UserError("focus_lost"); LocalFile(path,save);
            ((InvokePattern)button.GetCurrentPattern(InvokePattern.Pattern)).Invoke();
            while(N.IsWindowVisible(dlg) || (save && (!File.Exists(path)||new FileInfo(path).Length==0))) {
                if(J.NowMs()>=end) throw new UserError("File dialog completion not verified"); Thread.Sleep(50);
            }
            return new Reply(J.D("path",path,"mode",save?"save":"open","dialog_closed",true,"bytes",new FileInfo(path).Length));
        }
        static Reply DialogTool(Scope sc,string name,Dictionary<string,object> a) {
            long end=Math.Min(J.Deadline(a)??long.MaxValue,J.NowMs()+25000);
            if(name=="file_chooser") { string mode=J.Str(a,"mode",null); if(mode!="open" && mode!="save") throw new UserError("Expected open or save");
                return Choose(sc,J.Str(a,"path",null),mode=="save",end); }
            bool save=name=="save_image"; string path=J.Str(a,"path",null); if(save) LocalFile(path,true);
            uint seq=GetClipboardSequenceNumber();
            var click=AppClick(sc,J.Num(a,"x",0),J.Num(a,"y",0),J.Obj(a,"capture"),"right",1,end);
            if((int)click["clicks_sent"]==0) throw new UserError((string)click["stop_reason"]);
            string[] labels=save ? new[]{"Save image as","Save picture as"} : new[]{"Copy image link","Copy image address"};
            while(true) {
                CheckHere(sc,end);
                var hits=Desk.Popups(sc.Win).Concat(new[]{sc.Win}).SelectMany(Nodes).Where(e=>e.Current.ControlType==ControlType.MenuItem &&
                    !e.Current.IsOffscreen && e.Current.IsEnabled && labels.Contains(e.Current.Name.Replace("&","").TrimEnd('.','…'),StringComparer.OrdinalIgnoreCase)).ToList();
                if(hits.Count>0) {
                    var cmd=hits[0]; CheckHere(sc,end); ((InvokePattern)cmd.GetCurrentPattern(InvokePattern.Pattern)).Invoke(); break;
                }
                Thread.Sleep(50);
            }
            if(save) {
                while(Desk.ClassOf(Desk.Foreground())!="#32770") { CheckHere(sc,end); Thread.Sleep(50); }
                return Choose(sc,path,true,end);
            }
            while(J.NowMs()<end) {
                if(GetClipboardSequenceNumber()!=seq && OpenClipboard(IntPtr.Zero)) try {
                    var handle=GetClipboardData(13); var ptr=handle==IntPtr.Zero?IntPtr.Zero:GlobalLock(handle);
                    if(ptr!=IntPtr.Zero) try {
                        string url=Marshal.PtrToStringUni(ptr); Uri uri;
                        if(Uri.TryCreate(url,UriKind.Absolute,out uri) && new[]{"http","https","file","data","blob"}.Contains(uri.Scheme))
                            return new Reply(J.D("url",url,"content_type",null,"bytes",null,"metadata_status",J.Bool(a,"metadata",true)?"unavailable":"not_requested"));
                    } finally { GlobalUnlock(handle); }
                } finally { CloseClipboard(); }
                Thread.Sleep(50);
            }
            throw new UserError("No new image URL appeared on clipboard");
        }
    }
}

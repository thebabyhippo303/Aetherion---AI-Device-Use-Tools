// Copyright (c) 2026-2027 The Nimbus Project.
// SPDX-License-Identifier: AGPL-3.0-only
using System;
using System.Linq;
using System.Drawing;
using System.Drawing.Imaging;
using System.IO;
using System.Collections.Generic;
using System.Diagnostics;
using System.Threading.Tasks;

namespace AetherionWinCU
{
    public static class Video
    {
        internal static string Encoder() {
            string local=Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData);
            var dirs=new[]{Path.Combine(local,@"Microsoft\WinGet\Links")}.Concat((Environment.GetEnvironmentVariable("PATH")??"").Split(';'));
            return dirs.Select(d=>d.Trim().Trim('"')).Where(d=>Path.IsPathRooted(d)).Select(d=>Path.Combine(d,"ffmpeg.exe")).FirstOrDefault(File.Exists);
        }
        public static Dictionary<string,object> Summary(Feed feed,Dictionary<string,object> a,bool inline) {
            var data=Clip(feed,a,inline); if(!data.ContainsKey("clip_path")) return J.D("status",data["status"]);
            return new[]{"clip_path","region","source_frames","encoded_frames","span_ms","fps","seq_start","seq_end","video_size","video_bytes","build_ms","_clip_b64"}.Where(data.ContainsKey).ToDictionary(k=>k,k=>data[k]);
        }
        public static bool Inline(Dictionary<string,object> meta) {
            return meta!=null && J.Bool(meta,"aetherion/stage_clips",false);
        }
        public static Dictionary<string,object> Clip(Feed feed, Dictionary<string,object> a, bool inline=false) {
            long started=J.Mono(); int fps=J.Int(a,"fps",10,4,20), ms=J.Int(a,"window_ms",3500,400,5000),max=J.Int(a,"max_width",480,128,960);
            var region=J.Region(a,"region"); var frames=new List<HistEntry>(); Dictionary<string,object> data;
            int generation; string tmp=null;
            try {
                lock(feed.Cv) {
                    var last=feed.Latest; data=feed.Meta(last); if(last==null || feed.Stopped) return data;
                    generation=feed.Gen;
                    foreach(var h in feed.History.Where(h=>h.Arrival>=last.Arrival-ms && h.Gen==generation && h.Seq!=last.Seq))
                        frames.Add(new HistEntry{Seq=h.Seq,Arrival=h.Arrival,FullW=h.FullW,FullH=h.FullH,Thumb=(Bitmap)h.Thumb.Clone()});
                    frames.Add(new HistEntry{Seq=last.Seq,Arrival=last.Arrival,FullW=last.Img.Width,FullH=last.Img.Height,Thumb=(Bitmap)last.Img.Clone()});
                }
                var end=frames.Last(); var r=region ?? new[]{0,0,end.FullW,end.FullH};
                if(r[2]>end.FullW || r[3]>end.FullH) throw new UserError("clip region outside window");
                double scale=Math.Min(1,(double)max/(r[2]-r[0]));
                int w=Math.Max(2,(int)Math.Round((r[2]-r[0])*scale)&~1),hgt=Math.Max(2,(int)Math.Round((r[3]-r[1])*scale)&~1);
                long span=end.Arrival-frames[0].Arrival;
                int count=Math.Min(100,Math.Max(2,1+(int)Math.Round(span*fps/1000.0)));
                var chunks=new List<byte[]>();
                tmp=Path.Combine(Ring.Root,"clip-"+Guid.NewGuid().ToString("N")); Directory.CreateDirectory(tmp);
                bool legible=J.Str(a,"enhance","none")=="legible";
                for(int i=0,pos=0;i<count;) {
                    while(pos+1<frames.Count && frames[pos+1].Arrival<=frames[0].Arrival+i*1000.0/fps) pos++;
                    var f=span<150?end:frames[pos]; int next=i+1;
                    while(next<count && (span<150 || pos+1==frames.Count || frames[pos+1].Arrival>frames[0].Arrival+next*1000.0/fps)) next++;
                    using(var bmp=new Bitmap(w,hgt)) {
                        using(var g=Graphics.FromImage(bmp)) using(var attr=new ImageAttributes()) {
                            if(legible) attr.SetColorMatrix(new ColorMatrix(new[]{new[]{1.15f,0,0,0,0},new[]{0,1.15f,0,0,0},new[]{0,0,1.15f,0,0},new[]{0f,0,0,1,0},new[]{-.075f,-.075f,-.075f,0,1}}));
                            g.DrawImage(f.Thumb,new Rectangle(0,0,w,hgt),r[0]*(float)f.Thumb.Width/f.FullW,r[1]*(float)f.Thumb.Height/f.FullH,
                                (r[2]-r[0])*(float)f.Thumb.Width/f.FullW,(r[3]-r[1])*(float)f.Thumb.Height/f.FullH,GraphicsUnit.Pixel,attr);
                        }
                        var png=Ring.Png(bmp); for(int n=i;n<next;n++) chunks.Add(png);
                    }
                    i=next;
                }
                string output=Path.Combine(tmp,"out.mp4");
                string exe=Encoder(); if(exe==null) throw new UserError("live_clip needs ffmpeg.exe with libx264 on this Windows host");
                var psi=new ProcessStartInfo(exe,"-hide_banner -loglevel error -f image2pipe -vcodec png -framerate "+fps+" -i pipe:0 -an -c:v libx264 -preset ultrafast -crf 28 -pix_fmt yuv420p -movflags +faststart -y \""+output+"\"") {
                    UseShellExecute=false,CreateNoWindow=true,RedirectStandardInput=true,RedirectStandardError=true
                };
                using(var enc=Process.Start(psi)) {
                    var err=enc.StandardError.ReadToEndAsync();
                    var writer=Task.Run(()=>{ try { var input=enc.StandardInput.BaseStream; foreach(var png in chunks) input.Write(png,0,png.Length); } finally { enc.StandardInput.Close(); } });
                    if(!enc.WaitForExit(15000)) { enc.Kill(); enc.WaitForExit(); throw new UserError("Windows ffmpeg clip encode timed out"); }
                    if(enc.ExitCode!=0) throw new UserError("Windows ffmpeg clip encode failed: "+err.Result.Trim());
                    writer.GetAwaiter().GetResult();
                }
                var bytes=File.ReadAllBytes(output);
                lock(feed.Cv) if(feed.Gen!=generation || feed.Stopped) { data["status"]="stale"; return data; }
                data["clip_path"]=Ring.StoreBytes(bytes,"clip",".mp4"); data["region"]=r; data["source_frames"]=frames.Count;
                data["encoded_frames"]=count; data["span_ms"]=span; data["fps"]=fps; data["seq_start"]=frames[0].Seq; data["seq_end"]=end.Seq;
                data["video_size"]=new[]{w,hgt}; data["video_bytes"]=bytes.Length;
                if(inline) data["_clip_b64"]=Convert.ToBase64String(bytes);
                data["build_ms"]=J.Mono()-started; return data;
            } finally { foreach(var f in frames) f.Thumb.Dispose(); if(tmp!=null && Directory.Exists(tmp)) Directory.Delete(tmp,true); }
        }
    }
}

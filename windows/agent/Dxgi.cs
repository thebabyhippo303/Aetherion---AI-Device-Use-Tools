// Copyright (c) 2026-2027 The Nimbus Project.
// SPDX-License-Identifier: AGPL-3.0-only
// Whole-output capture through DXGI Desktop Duplication: the composed picture the monitor shows, including Direct3D / Vulkan
// games in borderless or exclusive full screen (GDI BitBlt returns black or stale frames for some of those). One D3D11 device per
// adapter, one duplication and one CPU-readable staging texture per output. Called through vtable slots, so no SharpDX or other
// package is needed (only what Windows ships). Any failure returns null and the caller falls back to GDI.
using System;
using System.Collections.Generic;
using System.Drawing;
using System.Drawing.Imaging;
using System.Runtime.InteropServices;
using System.Threading;

namespace AetherionWinCU
{
    public static class Dxgi
    {
        [StructLayout(LayoutKind.Sequential)]
        struct TexDesc { public uint Width, Height, MipLevels, ArraySize, Format, SampleCount, SampleQuality, Usage, BindFlags, CPUAccessFlags, MiscFlags; }

        [StructLayout(LayoutKind.Sequential)]
        struct Mapped { public IntPtr Data; public uint RowPitch, DepthPitch; }

        [UnmanagedFunctionPointer(CallingConvention.StdCall)] delegate int EnumFn(IntPtr self, uint index, out IntPtr result);
        [UnmanagedFunctionPointer(CallingConvention.StdCall)] delegate int DescFn(IntPtr self, IntPtr desc);
        [UnmanagedFunctionPointer(CallingConvention.StdCall)] delegate void VoidDescFn(IntPtr self, IntPtr desc);
        [UnmanagedFunctionPointer(CallingConvention.StdCall)] delegate int DuplicateFn(IntPtr self, IntPtr device, out IntPtr dup);
        [UnmanagedFunctionPointer(CallingConvention.StdCall)] delegate int AcquireFn(IntPtr self, uint timeout, IntPtr info, out IntPtr resource);
        [UnmanagedFunctionPointer(CallingConvention.StdCall)] delegate int ReleaseFrameFn(IntPtr self);
        [UnmanagedFunctionPointer(CallingConvention.StdCall)] delegate int CreateTexFn(IntPtr self, ref TexDesc desc, IntPtr init, out IntPtr tex);
        [UnmanagedFunctionPointer(CallingConvention.StdCall)] delegate int MapFn(IntPtr self, IntPtr resource, uint sub, int type, uint flags, out Mapped m);
        [UnmanagedFunctionPointer(CallingConvention.StdCall)] delegate void UnmapFn(IntPtr self, IntPtr resource, uint sub);
        [UnmanagedFunctionPointer(CallingConvention.StdCall)] delegate void CopyFn(IntPtr self, IntPtr dst, IntPtr src);

        [DllImport("dxgi.dll")] static extern int CreateDXGIFactory1(ref Guid riid, out IntPtr factory);
        [DllImport("d3d11.dll")] static extern int D3D11CreateDevice(IntPtr adapter, int driverType, IntPtr software, uint flags, IntPtr levels, uint count, uint sdk, out IntPtr device, out int level, out IntPtr context);

        static Guid IID_Factory1 = new Guid("770aae78-f26f-4dba-a829-253c83d1b387");
        static Guid IID_Output1 = new Guid("00cddea8-939b-4b83-a340-a685226666cc");
        static Guid IID_Texture2D = new Guid("6f15aaf2-d208-4e89-9ab4-489535d34f9c");
        const int WAIT_TIMEOUT = unchecked((int)0x887A0027), ACCESS_LOST = unchecked((int)0x887A0026), NOT_FOUND = unchecked((int)0x887A0002);

        class Output
        {
            public IntPtr Output1, Device, Context, Dup, Staging;
            public int Left, Top, Right, Bottom, Width, Height, Rotation;
            public bool Has; public long Frames; public string Name;
        }

        static readonly object gate = new object();
        static List<Output> outputs;
        static List<IntPtr> devices = new List<IntPtr>();
        static string lastError;
        static long lastUse, framesSeen;
        static int backoffUntil = Environment.TickCount;
        public static bool Disabled = Environment.GetEnvironmentVariable("AETHERION_WINCU_NO_DXGI") == "1";
        public static string LastError { get { return lastError; } }
        public static long FramesSeen { get { return Interlocked.Read(ref framesSeen); } }
        public static bool Active { get { lock (gate) return outputs != null; } }

        static T Slot<T>(IntPtr obj, int index) where T : class
        {
            IntPtr vtable = Marshal.ReadIntPtr(obj);
            return (T)(object)Marshal.GetDelegateForFunctionPointer(Marshal.ReadIntPtr(vtable, index * IntPtr.Size), typeof(T));
        }

        static void Check(int hr, string what) { if (hr < 0) throw new Exception(what + " failed (0x" + hr.ToString("x8") + ")"); }
        static void Rel(ref IntPtr p) { if (p != IntPtr.Zero) { Marshal.Release(p); p = IntPtr.Zero; } }

        static void Ensure()
        {
            if (outputs != null) return;
            var found = new List<Output>();
            IntPtr factory;
            Check(CreateDXGIFactory1(ref IID_Factory1, out factory), "CreateDXGIFactory1");
            try
            {
                for (uint a = 0; ; a++)
                {
                    IntPtr adapter;
                    int hr = Slot<EnumFn>(factory, 12)(factory, a, out adapter);   // IDXGIFactory1::EnumAdapters1
                    if (hr == NOT_FOUND) break;
                    Check(hr, "EnumAdapters1");
                    IntPtr device = IntPtr.Zero, context = IntPtr.Zero;
                    try
                    {
                        for (uint o = 0; ; o++)
                        {
                            IntPtr output;
                            hr = Slot<EnumFn>(adapter, 7)(adapter, o, out output);   // IDXGIAdapter::EnumOutputs
                            if (hr == NOT_FOUND) break;
                            Check(hr, "EnumOutputs");
                            try
                            {
                                IntPtr desc = Marshal.AllocHGlobal(128);
                                try
                                {
                                    Check(Slot<DescFn>(output, 7)(output, desc), "IDXGIOutput::GetDesc");
                                    if (Marshal.ReadInt32(desc, 80) == 0) continue;   // AttachedToDesktop
                                    var item = new Output { Name = Marshal.PtrToStringUni(desc, 32).TrimEnd('\0'), Left = Marshal.ReadInt32(desc, 64), Top = Marshal.ReadInt32(desc, 68),
                                        Right = Marshal.ReadInt32(desc, 72), Bottom = Marshal.ReadInt32(desc, 76), Rotation = Marshal.ReadInt32(desc, 84) };
                                    IntPtr o1;
                                    Check(Marshal.QueryInterface(output, ref IID_Output1, out o1), "QueryInterface IDXGIOutput1");
                                    item.Output1 = o1;
                                    if (device == IntPtr.Zero)
                                    {
                                        int level;
                                        Check(D3D11CreateDevice(adapter, 0, IntPtr.Zero, 0x20, IntPtr.Zero, 0, 7, out device, out level, out context), "D3D11CreateDevice");
                                        devices.Add(device); devices.Add(context);
                                    }
                                    item.Device = device; item.Context = context;
                                    found.Add(item);
                                }
                                finally { Marshal.FreeHGlobal(desc); }
                            }
                            finally { Marshal.Release(output); }
                        }
                    }
                    finally { Marshal.Release(adapter); }
                }
            }
            finally { Marshal.Release(factory); }
            outputs = found;
            if (found.Count == 0) throw new Exception("DXGI lists no output attached to the desktop");
        }

        static void Open(Output o)
        {
            Rel(ref o.Dup); Rel(ref o.Staging); o.Has = false;
            IntPtr dup;
            Check(Slot<DuplicateFn>(o.Output1, 22)(o.Output1, o.Device, out dup), "DuplicateOutput");   // IDXGIOutput1::DuplicateOutput
            o.Dup = dup;
            IntPtr desc = Marshal.AllocHGlobal(64);
            try
            {
                Slot<VoidDescFn>(dup, 7)(dup, desc);   // IDXGIOutputDuplication::GetDesc
                o.Width = Marshal.ReadInt32(desc, 0); o.Height = Marshal.ReadInt32(desc, 4);
                o.Rotation = Marshal.ReadInt32(desc, 28);
            }
            finally { Marshal.FreeHGlobal(desc); }
            var td = new TexDesc { Width = (uint)o.Width, Height = (uint)o.Height, MipLevels = 1, ArraySize = 1, Format = 87, SampleCount = 1, Usage = 3, CPUAccessFlags = 0x20000 };
            IntPtr staging;
            Check(Slot<CreateTexFn>(o.Device, 5)(o.Device, ref td, IntPtr.Zero, out staging), "CreateTexture2D");   // ID3D11Device::CreateTexture2D
            o.Staging = staging;
        }

        // Brings the staging copy of one output up to date. Returns true if a new desktop image arrived. The resource of any
        // acquired frame holds the whole current desktop image (LastPresentTime 0 only means nothing new was presented).
        static bool Update(Output o)
        {
            if (o.Dup == IntPtr.Zero) Open(o);
            IntPtr info = Marshal.AllocHGlobal(64);
            try
            {
                for (int attempt = 0; attempt < 4; attempt++)
                {
                    IntPtr resource;
                    int hr = Slot<AcquireFn>(o.Dup, 8)(o.Dup, o.Has ? 0u : 120u, info, out resource);   // AcquireNextFrame
                    if (hr == WAIT_TIMEOUT) { if (o.Has) return false; continue; }
                    if (hr == ACCESS_LOST) { Open(o); continue; }
                    Check(hr, "AcquireNextFrame");
                    bool image = Marshal.ReadInt64(info, 0) != 0;   // LastPresentTime
                    try
                    {
                        if (image || !o.Has)
                        {
                            IntPtr tex;
                            Check(Marshal.QueryInterface(resource, ref IID_Texture2D, out tex), "QueryInterface ID3D11Texture2D");
                            try { Slot<CopyFn>(o.Context, 47)(o.Context, o.Staging, tex); }   // ID3D11DeviceContext::CopyResource
                            finally { Marshal.Release(tex); }
                            bool first = !o.Has;
                            o.Has = true; o.Frames++; Interlocked.Increment(ref framesSeen);
                            return image || first;
                        }
                    }
                    finally { Marshal.Release(resource); Slot<ReleaseFrameFn>(o.Dup, 14)(o.Dup); }
                    return false;
                }
            }
            finally { Marshal.FreeHGlobal(info); }
            throw new Exception("DXGI delivers no frames on " + o.Name + " (the display is probably asleep or off); using GDI");
        }

        // region: desktop pixels relative to the virtual screen origin (vx, vy). Null when DXGI cannot serve it.
        public static Bitmap Capture(int[] r, int vx, int vy, out bool fresh)
        {
            fresh = false;
            if (Disabled) return null;
            lock (gate)
            {
                lastUse = Environment.TickCount;
                if (unchecked(Environment.TickCount - backoffUntil) < 0) return null;
                try
                {
                    Ensure();
                    int L = r[0] + vx, T = r[1] + vy, R = r[2] + vx, B = r[3] + vy;
                    var bmp = new Bitmap(R - L, B - T, PixelFormat.Format32bppRgb);
                    var data = bmp.LockBits(new Rectangle(0, 0, bmp.Width, bmp.Height), ImageLockMode.WriteOnly, PixelFormat.Format32bppRgb);
                    try
                    {
                        foreach (var o in outputs)
                        {
                            int il = Math.Max(L, o.Left), it = Math.Max(T, o.Top), ir = Math.Min(R, o.Right), ib = Math.Min(B, o.Bottom);
                            if (ir <= il || ib <= it) continue;
                            if (Update(o)) fresh = true;
                            if (o.Rotation > 1) throw new Exception("output " + o.Name + " is rotated");
                            if (o.Width != o.Right - o.Left || o.Height != o.Bottom - o.Top) throw new Exception("output " + o.Name + " size changed");
                            Mapped m;
                            Check(Slot<MapFn>(o.Context, 14)(o.Context, o.Staging, 0, 1, 0, out m), "Map");
                            try
                            {
                                int bytes = (ir - il) * 4;
                                for (int y = it; y < ib; y++)
                                {
                                    IntPtr src = m.Data + (int)((y - o.Top) * m.RowPitch) + (il - o.Left) * 4;
                                    IntPtr dst = data.Scan0 + (y - T) * data.Stride + (il - L) * 4;
                                    N.Copy(dst, src, (UIntPtr)bytes);
                                }
                            }
                            finally { Slot<UnmapFn>(o.Context, 15)(o.Context, o.Staging, 0); }
                        }
                    }
                    catch { bmp.UnlockBits(data); bmp.Dispose(); throw; }
                    bmp.UnlockBits(data);
                    lastError = null;
                    return bmp;
                }
                catch (Exception e)
                {
                    lastError = e.Message;
                    ReleaseLocked();
                    backoffUntil = unchecked(Environment.TickCount + 20000);   // GDI for 20 s, then try DXGI again
                    return null;
                }
            }
        }

        public static List<Dictionary<string, object>> Describe()
        {
            lock (gate)
            {
                var list = new List<Dictionary<string, object>>();
                if (outputs == null) return list;
                foreach (var o in outputs)
                    list.Add(new Dictionary<string, object> { { "name", o.Name }, { "desktop_rect", new[] { o.Left, o.Top, o.Right, o.Bottom } }, { "frames", o.Frames }, { "open", o.Dup != IntPtr.Zero } });
                return list;
            }
        }

        static void ReleaseLocked()
        {
            if (outputs != null)
                foreach (var o in outputs) { Rel(ref o.Staging); Rel(ref o.Dup); Rel(ref o.Output1); }
            outputs = null;
            for (int i = devices.Count - 1; i >= 0; i--) { IntPtr p = devices[i]; Rel(ref p); }
            devices.Clear();
        }

        // Duplications hold GPU memory and make DWM copy frames for us; let them go when nothing has captured for a while.
        public static void ReleaseIfIdle(int idleMs)
        {
            lock (gate) { if (outputs != null && unchecked(Environment.TickCount - (int)lastUse) > idleMs) ReleaseLocked(); }
        }
    }
}

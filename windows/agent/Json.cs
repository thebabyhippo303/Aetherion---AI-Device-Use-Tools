// Copyright (c) 2026-2027 The Nimbus Project.
// SPDX-License-Identifier: AGPL-3.0-only
// JSON and argument helpers (System.Web.Extensions' JavaScriptSerializer: part of .NET Framework 4, nothing to install).
using System;
using System.Collections.Generic;
using System.Linq;
using System.Web.Script.Serialization;

namespace AetherionWinCU
{
    public class UserError : Exception { public UserError(string m) : base(m) { } }

    public static class J
    {
        static readonly JavaScriptSerializer S = new JavaScriptSerializer { MaxJsonLength = int.MaxValue, RecursionLimit = 512 };
        public static object Parse(string s) { return S.DeserializeObject(s); }
        public static string Write(object o) { return S.Serialize(o); }

        public static Dictionary<string, object> D(params object[] kv)
        {
            var d = new Dictionary<string, object>();
            for (int i = 0; i + 1 < kv.Length; i += 2) d[(string)kv[i]] = kv[i + 1];
            return d;
        }

        public static bool Has(Dictionary<string, object> a, string k) { return a != null && a.ContainsKey(k) && a[k] != null; }

        public static string Str(Dictionary<string, object> a, string k, string def)
        {
            if (!Has(a, k)) return def;
            var s = a[k] as string;
            if (s == null) throw new UserError(k + " must be a string");
            return s;
        }

        public static bool IsNumber(object v) { return v is int || v is long || v is double || v is decimal || v is float; }

        public static double Num(Dictionary<string, object> a, string k, double def)
        {
            if (!Has(a, k)) return def;
            if (!IsNumber(a[k])) throw new UserError(k + " must be a number");
            double d = Convert.ToDouble(a[k]);
            if (double.IsNaN(d) || double.IsInfinity(d)) throw new UserError(k + " must be a finite number");
            return d;
        }

        public static long Long(Dictionary<string, object> a, string k, long def)
        {
            if (!Has(a, k)) return def;
            object v = a[k];
            if (v is int || v is long) return Convert.ToInt64(v);
            if (v is decimal && decimal.Truncate((decimal)v) == (decimal)v) return (long)(decimal)v;
            throw new UserError(k + " must be an integer");
        }

        public static int Int(Dictionary<string, object> a, string k, int def, int lo, int hi)
        {
            long v = Long(a, k, def);
            if (v < lo || v > hi) throw new UserError(k + " must be an integer between " + lo + " and " + hi);
            return (int)v;
        }

        public static bool Bool(Dictionary<string, object> a, string k, bool def)
        {
            if (!Has(a, k)) return def;
            if (!(a[k] is bool)) throw new UserError(k + " must be true or false");
            return (bool)a[k];
        }

        public static Dictionary<string, object> Obj(Dictionary<string, object> a, string k)
        {
            if (!Has(a, k)) return null;
            var d = a[k] as Dictionary<string, object>;
            if (d == null) throw new UserError(k + " must be an object");
            return d;
        }

        public static object[] Arr(Dictionary<string, object> a, string k)
        {
            if (!Has(a, k)) return null;
            var arr = a[k] as object[];
            if (arr == null)
            {
                var list = a[k] as System.Collections.ArrayList;
                if (list != null) return list.ToArray();
                throw new UserError(k + " must be an array");
            }
            return arr;
        }

        public static List<string> Strings(Dictionary<string, object> a, string k)
        {
            var arr = Arr(a, k);
            if (arr == null) return null;
            var list = new List<string>();
            foreach (var v in arr) { var s = v as string; if (s == null) throw new UserError(k + " must be an array of strings"); list.Add(s); }
            return list;
        }

        // [left, top, right, bottom] integers >= 0 with left < right and top < bottom.
        public static int[] Region(Dictionary<string, object> a, string k)
        {
            var arr = Arr(a, k);
            if (arr == null) return null;
            if (arr.Length != 4 || arr.Any(v => !(v is int || v is long))) throw new UserError(k + " must be four integers [left, top, right, bottom]");
            var r = arr.Select(v => Convert.ToInt32(v)).ToArray();
            if (r.Any(v => v < 0) || r[0] >= r[2] || r[1] >= r[3]) throw new UserError(k + " must be [left, top, right, bottom] with left < right and top < bottom, all >= 0");
            return r;
        }

        public static bool SameRegion(int[] a, object b)
        {
            if(b is int[]) return a!=null && a.SequenceEqual((int[])b);
            var arr = b as object[];
            if (a == null || arr == null || arr.Length != 4) return false;
            for (int i = 0; i < 4; i++) { if (!IsNumber(arr[i]) || Convert.ToDouble(arr[i]) != a[i]) return false; }
            return true;
        }

        public static long NowMs() { return (long)(DateTime.UtcNow - new DateTime(1970, 1, 1, 0, 0, 0, DateTimeKind.Utc)).TotalMilliseconds; }
        public static long Mono() { return System.Diagnostics.Stopwatch.GetTimestamp() * 1000 / System.Diagnostics.Stopwatch.Frequency; }

        // Seconds left before an absolute Unix-ms deadline (infinity without one).
        public static double Left(long? deadline) { return deadline == null ? double.PositiveInfinity : (deadline.Value - NowMs()) / 1000.0; }
        public static long? Deadline(Dictionary<string, object> a)
        {
            if (!Has(a, "deadline_ms")) return null;
            long v = Long(a, "deadline_ms", 0);
            if (v < 0) throw new UserError("deadline_ms must be a Unix timestamp in milliseconds");
            return v;
        }
    }
}

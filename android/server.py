#!/usr/bin/python3
# Copyright (c) 2026-2027 The Nimbus Project.
# SPDX-License-Identifier: AGPL-3.0-only
"""Aetherion Android driver: see and drive an Android device (a phone, a handheld, the Android emulator) through pictures of its screen.
A tool server on stdio (JSON-RPC, pictures inline) that speaks to the device with adb only: the driver installs nothing on the device.

Coordinates: every x / y a tool takes is a pixel of the LAST picture this driver returned for that device (pictures are scaled so the long
side is at most 1600); the driver maps it to the device's own pixels. Take a new picture after the screen changes.
Pad: press_key takes the pad names a, b, x, y, l1, r1, l2, r2, start, select, up, down, left, right, l3, r3, the system keys home, back,
recents, enter, menu, escape, tab, power, and any Android key name (KEYCODE_...). Pad names go in as game pad keys, which is what a game on
a handheld reads.
adb: $AETHERION_ADB, else platform-tools/adb under $ANDROID_SDK_ROOT, $ANDROID_HOME or ~/Android/Sdk, else adb on PATH."""
import base64, io, json, os, re, shlex, shutil, subprocess, sys, tempfile, threading, time
from pathlib import Path
from PIL import Image, ImageChops, ImageOps, ImageStat

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "common"))
import screen_cache   # the picture ring shared by the drivers
from pad_feed import BUTTONS, Feed, Pad, PadJob, read_meters
import hid_pads   # the "pads" tool: 1-4 separate game pads made with Android's own `hid` command

VERSION = "2.2.0"
SHOT_DIR = Path(os.environ.get("AETHERION_DU_DIR") or screen_cache.ROOT / "device-use"); LONG_SIDE = 1600
PAD = {"a": "BUTTON_A", "b": "BUTTON_B", "x": "BUTTON_X", "y": "BUTTON_Y", "l1": "BUTTON_L1", "r1": "BUTTON_R1", "l2": "BUTTON_L2", "r2": "BUTTON_R2",
       "start": "BUTTON_START", "select": "BUTTON_SELECT", "l3": "BUTTON_THUMBL", "r3": "BUTTON_THUMBR",
       "up": "DPAD_UP", "down": "DPAD_DOWN", "left": "DPAD_LEFT", "right": "DPAD_RIGHT"}
SYS = {"home": "HOME", "back": "BACK", "recents": "APP_SWITCH", "enter": "ENTER", "menu": "MENU", "power": "POWER", "escape": "ESCAPE", "tab": "TAB"}
STATE = {"serial": None, "scale": {}, "size": {}, "last": {}, "pad": {}, "feed": {}, "job": None, "meters": {}, "last_tap": {}, "pads": {}}
LOCK = threading.RLock()


def adb_path():
    roots = (os.environ.get("ANDROID_SDK_ROOT"), os.environ.get("ANDROID_HOME"), str(Path.home() / "Android/Sdk"))
    for c in (os.environ.get("AETHERION_ADB"), *(os.path.join(r, "platform-tools", "adb") for r in roots if r), shutil.which("adb")):
        if c and os.path.exists(c):
            return c
    raise ValueError("no adb found: set AETHERION_ADB")


def adb(*args, serial=None, timeout=30, binary=False, check=True):
    s = serial or STATE["serial"]
    cmd = [adb_path()] + (["-s", s] if s else []) + list(args)
    r = subprocess.run(cmd, capture_output=True, timeout=timeout)
    if check and r.returncode != 0:
        raise ValueError(f"adb {' '.join(args[:3])} failed: {r.stderr.decode(errors='replace').strip()[:300] or r.stdout.decode(errors='replace').strip()[:300]}")
    return r.stdout if binary else r.stdout.decode(errors="replace")


def sh(command, **kw):
    return adb("shell", command, **kw)


def devices():
    out = []
    for line in adb("devices", "-l", serial="").splitlines()[1:]:
        p = line.split()
        if len(p) >= 2:
            d = {"serial": p[0], "state": p[1], "attached": p[0] == STATE["serial"]}
            d.update({k: v for k, v in (x.split(":", 1) for x in p[2:] if ":" in x) if k in ("model", "product")})
            d["kind"] = "emulator" if p[0].startswith("emulator-") else "device"
            out.append(d)
    return out


def need_device():
    if not STATE["serial"]:
        live = [d for d in devices() if d["state"] == "device"]
        if len(live) != 1:
            raise ValueError("attach_device first: " + (", ".join(d["serial"] for d in live) or "no device is connected"))
        STATE["serial"] = live[0]["serial"]
    return STATE["serial"]


def shot(region=None, keep=True):
    s = need_device()
    png = adb("exec-out", "screencap", "-p", binary=True, timeout=20)
    if not png.startswith(b"\x89PNG"):
        raise ValueError("the device returned no picture (screen off, or a protected screen)")
    im = Image.open(io.BytesIO(png)).convert("RGB")
    STATE["size"][s] = im.size
    k = min(1.0, LONG_SIDE / max(im.size))
    if k < 1.0:
        im = im.resize((round(im.width * k), round(im.height * k)), Image.Resampling.LANCZOS)
    STATE["scale"][s] = k
    if keep:
        STATE["last"][s] = im
    if region:
        l, t, r, b = region
        im = im.crop((l, t, r, b))
    return im


def save(im):
    buf = io.BytesIO(); im.save(buf, format="WEBP", quality=90)
    name = f"device-aetheriondu{time.time_ns()}.webp"
    if SHOT_DIR.parent == screen_cache.ROOT:
        return str(screen_cache.store(SHOT_DIR.name, name, buf.getvalue()))   # newest evicts oldest across the drivers' folders
    SHOT_DIR.mkdir(parents=True, exist_ok=True)
    (SHOT_DIR / name).write_bytes(buf.getvalue())
    return str(SHOT_DIR / name)


def adb_cmd():
    return [adb_path(), "-s", need_device()]


def pad():
    s = need_device()
    if s not in STATE["pad"]:
        p = Pad(adb_cmd()); p.discover(); STATE["pad"][s] = p
    return STATE["pad"][s]


def has_pad():
    try:
        pad(); return True
    except (ValueError, subprocess.TimeoutExpired):
        return False


def feed(required=True):
    s = need_device(); f = STATE["feed"].get(s)
    if f is None and required:
        raise ValueError("open_feed first")
    return f


def frame_image(f, region=None, max_width=None, keep=True, zoom=1):
    """The feed's newest frame as a picture; with keep, it becomes 'the last picture' that tap / swipe coordinates refer to."""
    seq, at, im = f
    s = need_device(); fd = STATE["feed"][s]
    if region:
        im = im.crop(tuple(region))
        z = max(1, min(int(zoom or 1), 8))   # a small HUD crop enlarged so it can be read (nearest: no invented detail)
        if z > 1:
            im = im.resize((im.width * z, im.height * z), Image.Resampling.NEAREST)
    mw = int(max_width or 960)
    if im.width > mw:
        im = im.resize((mw, round(im.height * mw / im.width)), Image.Resampling.LANCZOS)
    if keep and not region:
        STATE["last"][s] = im; STATE["size"][s] = fd.device_size; STATE["scale"][s] = im.width / fd.device_size[0]
    im.info["aetherion_jpeg"] = True   # live frames go back as JPEG (a third of the bytes of PNG: faster to send and to read)
    return im, {"seq": seq, "age_ms": round((time.monotonic() - at) * 1000), "image_size": [im.width, im.height],
                "feed_size": [fd.w, fd.h], "region": list(region) if region else [0, 0, fd.w, fd.h]}


def meters_now():
    """The defined HUD meters read from the newest live frame (numbers, no picture)."""
    specs = STATE["meters"].get(STATE["serial"]); f = feed(required=False)
    if not specs or not f or not f.frame():
        return {}
    return {"meters": read_meters(f.frame()[2], specs)}


def look(a):
    lk = a.get("look")
    f = feed(required=False)
    if not lk or not f or not f.frame():
        return None, {}
    return frame_image(f.frame(), lk.get("region"), lk.get("max_width", 480))


def ocr_text(im):
    lines = {}
    for w in ocr(im):
        lines.setdefault(w["line"], []).append(w["text"])
    return " ".join(" ".join(v) for v in lines.values())


def device_key(src, key, hold_ms=None):
    """A pad name goes to the device's own game pad when it has one (what a game reads); everything else through `input`."""
    low = next((n for n, v in PAD.items() if v == key), None)
    if src == "gamepad" and low in BUTTONS and has_pad():
        pad().press([low], hold_ms or 90); return "pad"
    sh(f"input {src} keyevent {key}"); return src


TAP_GAP = 0.25   # a second `input tap` within a frame or two of the first can be dropped


def touch(X, Y, hold_ms=70):
    """One tap as a held touch (DOWN, a short hold, UP) in one device shell call, spaced from the previous tap. An instant
    `input tap` lands DOWN and UP in the same app frame; an immediate-mode UI can then lose every second tap."""
    s = need_device(); last = STATE["last_tap"].get(s, 0.0)
    wait = TAP_GAP - (time.monotonic() - last)
    if wait > 0:
        time.sleep(wait)
    sh(f"input motionevent DOWN {X} {Y}; sleep {max(0, int(hold_ms)) / 1000:.3f}; input motionevent UP {X} {Y}")
    STATE["last_tap"][s] = time.monotonic()


def dev_xy(x, y):
    s = need_device()
    k = STATE["scale"].get(s)
    if not k:
        shot()
        k = STATE["scale"][s]
    w, h = STATE["size"][s]
    X, Y = round(x / k), round(y / k)
    if not (0 <= X < w and 0 <= Y < h):
        raise ValueError(f"({x}, {y}) is outside the last picture, which is {round(w * k)} x {round(h * k)}; "
                         "give coordinates in that picture's pixels")
    return X, Y


def changed(before, after):
    if before is None or before.size != after.size:
        return None
    return ImageStat.Stat(ImageChops.difference(before, after).convert("L")).mean[0] > 0.6


def after_input(args, before, result):
    """Like the desktop driver: settle, optionally wait for a change, return the new picture."""
    time.sleep(min(int(args.get("settle_ms", 600)), 5000) / 1000)
    end = time.monotonic() + min(int(args.get("wait_for_change_ms", 0)), 15000) / 1000
    im = shot()
    while changed(before, im) is False and time.monotonic() < end:
        time.sleep(0.4)
        im = shot()
    result["frame_changed"] = changed(before, im)
    result["width"] = im.width
    result["height"] = im.height
    return result, (im if args.get("return_image", True) else None)


def ocr(im):
    with tempfile.NamedTemporaryFile(suffix=".png") as f:
        # game and menu screens are often light text on dark: grey, stretched, inverted when dark, three times the size (small tab labels were missed at two)
        g = ImageOps.autocontrast(im.convert("L"))
        if ImageStat.Stat(g).mean[0] < 110:
            g = ImageOps.invert(g)
        g.resize((im.width * 3, im.height * 3), Image.Resampling.LANCZOS).save(f.name)
        tsv = subprocess.run(["tesseract", f.name, "stdout", "--psm", "11", "tsv"], capture_output=True, text=True, timeout=60).stdout
    words = []
    for row in tsv.splitlines()[1:]:
        c = row.split("\t")
        if len(c) >= 12 and c[11].strip() and float(c[10]) > 30:
            x, y, w, h = (int(v) // 3 for v in c[6:10])
            words.append({"text": c[11], "x": x + w // 2, "y": y + h // 2, "box": [x, y, x + w, y + h], "line": (c[2], c[3], c[4])})
    return words


OCR_LANGS = None


def ocr_can_read(query):
    """The OCR runs tesseract's default language (English). With no other language installed, a wait for non-ASCII words can never match
    and would burn its whole timeout, so say so at once."""
    global OCR_LANGS
    if all(ord(c) < 128 for c in query):
        return
    if OCR_LANGS is None:
        try:
            out = subprocess.run(["tesseract", "--list-langs"], capture_output=True, text=True, timeout=20)
            OCR_LANGS = set((out.stdout + out.stderr).split()[1:]) if out.returncode == 0 else set()
        except (OSError, subprocess.TimeoutExpired):
            OCR_LANGS = set()
    if not (OCR_LANGS - {"eng", "osd"}):
        raise ValueError(f"the screen reader here knows English only, so it can never find {query!r}: wait without text (a screen change), "
                         "or take a picture and look")


def find_text(im, query):
    ocr_can_read(query)
    words = ocr(im); q = query.lower().split(); hits = []
    for i in range(len(words)):
        run = words[i:i + len(q)]
        if len(run) == len(q) and all(a in b["text"].lower() for a, b in zip(q, run)) and len({w["line"] for w in run}) == 1:
            l = min(w["box"][0] for w in run); t = min(w["box"][1] for w in run); r = max(w["box"][2] for w in run); b = max(w["box"][3] for w in run)
            hits.append({"text": " ".join(w["text"] for w in run), "x": (l + r) // 2, "y": (t + b) // 2, "box": [l, t, r, b]})
    return hits


def keyname(k):
    k0 = str(k).strip()
    low = k0.lower()
    if low in PAD:
        return "gamepad", PAD[low]
    if low in SYS:
        return "keyboard", SYS[low]
    if re.fullmatch(r"(KEYCODE_)?[A-Z0-9_]+|\d+", k0):
        return ("gamepad" if k0.replace("KEYCODE_", "").startswith(("BUTTON_", "DPAD_")) else "keyboard"), k0.replace("KEYCODE_", "")
    raise ValueError(f"unknown key {k0!r}: pad names {sorted(PAD)}, system names {sorted(SYS)}, or an Android key name")


def foreground():
    out = sh("dumpsys activity activities | grep -E 'mResumedActivity|topResumedActivity|ResumedActivity' | head -1", check=False)
    m = re.search(r"([A-Za-z0-9_.]+)/([A-Za-z0-9_.$]+)", out)
    return {"package": m.group(1), "activity": m.group(2)} if m else {"package": None, "activity": None}


def check_pkg(pkg):
    pkg = str(pkg).strip()
    if not re.fullmatch(r"[A-Za-z0-9_.]+", pkg):
        raise ValueError("bad package name")
    return pkg


def info(package=None):
    """Device facts; "app" is the named package, else the one in front."""
    s = need_device()
    g = lambda p: sh(f"getprop {p}", check=False).strip()
    fg = foreground()
    pkg = check_pkg(package) if package else fg["package"]
    pk = sh(f"dumpsys package {pkg} | grep -m2 -E 'versionCode|versionName'", check=False) if pkg else ""
    bat = sh("dumpsys battery | grep -E 'level|status|AC powered|USB powered'", check=False)
    size = sh("wm size", check=False).strip().split(":")[-1].strip()
    vk = sh("getprop ro.hardware.vulkan; getprop ro.board.platform", check=False).split()
    return {"serial": s, "model": g("ro.product.model"), "maker": g("ro.product.manufacturer"), "android": g("ro.build.version.release"), "sdk": g("ro.build.version.sdk"),
            "chip": g("ro.soc.model") or g("ro.board.platform"), "abi": g("ro.product.cpu.abi"), "screen": size, "graphics_hint": vk,
            "battery": {k.strip(): v.strip() for k, v in (l.split(":", 1) for l in bat.splitlines() if ":" in l)},
            "app": {"package": pkg, "versionCode": (re.search(r"versionCode=(\d+)", pk) or [None, None])[1], "versionName": (re.search(r"versionName=(.+)", pk) or [None, None])[1]},
            "foreground": fg, "game_running": bool(pkg and sh(f"ps -A | grep -E '{re.escape(pkg)}:game'", check=False).strip()),
            "free_data": sh("df -h /data | tail -1", check=False).split()[3:4]}


def call_tool(name, a):
    img = None
    if name == "list_devices":
        return devices(), None
    if name == "attach_device":
        live = {d["serial"]: d for d in devices()}
        s = a["serial"]
        if s not in live or live[s]["state"] != "device":
            raise ValueError(f"{s} is not connected and ready: {list(live)}")
        STATE["serial"] = s
        return info(), None
    if name == "detach_device":
        s = STATE["serial"]
        if STATE["job"]:
            STATE["job"].cancel.set()
        if s in STATE["feed"]:
            STATE["feed"].pop(s).close()
        if s in STATE["pad"]:
            STATE["pad"].pop(s).close()
        STATE["serial"] = None
        return {"attached": None}, None
    if name == "device_info":
        return info(), None
    if name == "device_screenshot":
        im = shot(a.get("region"))
        s = need_device()
        r = {"filepath": save(im), "width": im.width, "height": im.height, "scale": STATE["scale"][s], "device_size": STATE["size"][s], "foreground": foreground()}
        return r, (im if a.get("return_image", True) else None)
    if name in ("tap", "long_press", "double_tap"):
        X, Y = dev_xy(a["x"], a["y"]); before = STATE["last"].get(need_device())
        if name == "tap":
            touch(X, Y)
        elif name == "double_tap":
            touch(X, Y); touch(X, Y)
        else:
            sh(f"input swipe {X} {Y} {X} {Y} {int(a.get('ms', 800))}")
        return after_input(a, before, {"action": name, "device_x": X, "device_y": Y, "image_x": a["x"], "image_y": a["y"]})
    if name == "swipe":
        X1, Y1 = dev_xy(a["x1"], a["y1"]); X2, Y2 = dev_xy(a["x2"], a["y2"]); before = STATE["last"].get(need_device())
        sh(f"input swipe {X1} {Y1} {X2} {Y2} {int(a.get('ms', 300))}")
        return after_input(a, before, {"action": "swipe", "from": [X1, Y1], "to": [X2, Y2]})
    if name == "tap_text":
        im = shot(); hits = find_text(im, a["query"])
        if len(hits) != 1 and "index" not in a:
            return {"tapped": False, "matches": hits, "note": "no single match: nothing was tapped; pass index or tap by coordinates"}, im
        h = hits[int(a.get("index", 0))]; X, Y = dev_xy(h["x"], h["y"]); touch(X, Y)
        return after_input(a, im, {"tapped": True, "match": h})
    if name == "find":
        im = shot(a.get("region"), keep=not a.get("region"))
        return {"matches": find_text(im, a["query"])}, None
    if name == "read_visible_text":
        im = shot(a.get("region"), keep=not a.get("region")); lines = {}
        for w in ocr(im):
            lines.setdefault(w["line"], []).append(w["text"])
        return {"text": "\n".join(" ".join(v) for v in lines.values())}, (im if a.get("return_image", False) else None)
    if name == "press_key":
        src, key = keyname(a["key"]); before = STATE["last"].get(need_device())
        via = device_key(src, key)
        return after_input(a, before, {"key": key, "source": via})
    if name == "press_keys":
        sent = []
        for k in a["keys"]:
            src, key = keyname(k); device_key(src, key); sent.append(key); time.sleep(int(a.get("gap_ms", 120)) / 1000)
        return after_input(a, STATE["last"].get(need_device()), {"keys": sent})
    if name == "hold_key":
        keys = [keyname(k) for k in ([a["key"]] if "key" in a else a["keys"])]; ms = min(int(a.get("ms", 800)), 15000)
        names = [k for _, k in keys]; names = names * 2 if len(names) == 1 else names   # keycombination wants two or more codes
        before = STATE["last"].get(need_device())
        lows = [next((n for n, v in PAD.items() if v == k), None) for _, k in keys]
        if all(l in BUTTONS for l in lows) and has_pad():
            pad().press(lows, ms)
        else:
            sh(f"input {keys[0][0]} keycombination -t {ms} {' '.join(names)}", timeout=ms / 1000 + 20)
        return after_input(a, before, {"held": [k for _, k in keys], "ms": ms})
    if name == "type_text":
        t = a["text"]
        if not re.fullmatch(r"[ -~]*", t):
            raise ValueError("type_text takes plain ASCII")
        esc = t.replace("\\", "\\\\").replace("'", "'\\''").replace(" ", "%s")
        sh(f"input text '{esc}'")
        return after_input(a, STATE["last"].get(need_device()), {"typed": len(t)})
    if name == "open_app":
        if not a.get("package"):
            raise ValueError("open_app needs a package")
        pkg = check_pkg(a["package"])
        # Launch via `am start -n` instead of `monkey`: Android's monkey thaws accelerometer_rotation=0 back to 1 on exit.
        comp = sh(
            f"cmd package resolve-activity --brief -c android.intent.category.LAUNCHER {pkg} 2>/dev/null | tail -1",
            check=False,
        ).strip()
        if "/" in comp and re.fullmatch(r"[A-Za-z0-9_.$]+/[A-Za-z0-9_.$]+", comp):
            out = sh(f"am start -n {comp} 2>&1", check=False)
            if "Error" in out and "does not exist" in out:
                raise ValueError(f"{pkg} is not installed")
        else:
            rot = sh("settings get system accelerometer_rotation 2>/dev/null", check=False).strip()
            urot = sh("settings get system user_rotation 2>/dev/null", check=False).strip()
            out = sh(f"monkey -p {pkg} -c android.intent.category.LAUNCHER 1 2>&1 | tail -1", check=False)
            if rot in ("0", "1"):
                sh(f"settings put system accelerometer_rotation {rot}", check=False)
            if rot == "0" and urot in ("0", "1", "2", "3"):
                sh(f"settings put system user_rotation {urot}", check=False)
            if "No activities found" in out:
                raise ValueError(f"{pkg} is not installed")
        return after_input({**a, "settle_ms": a.get("settle_ms", 2500)}, None, {"opened": pkg})
    if name == "wait_for":
        if "text" in a:
            ocr_can_read(a["text"])   # before the first picture: fail at once, not after the timeout
        timeout_s = max(0, min(int(a.get("timeout_ms", 10000)), 120000)) / 1000.0
        end = time.monotonic() + timeout_s
        first = shot() if "text" not in a else None
        while True:
            im = shot()
            if "text" in a:
                hits = find_text(im, a["text"])
                if hits:
                    return {"found": True, "matches": hits}, im
            elif changed(first, im):
                return {"changed": True}, im
            rem = end - time.monotonic()
            if rem <= 0:
                return {"found": False, "changed": False, "timed_out": True}, im
            time.sleep(min(0.5, rem))
    if name == "app_log":
        need_device()
        n = min(int(a.get("lines", 60)), 400)
        pat, path = a.get("grep"), a.get("file")
        match = f"grep -n -i -E -e {shlex.quote(pat)}" if pat else None
        if path:
            if not path.startswith("/") or "\n" in path or "\0" in path:
                raise ValueError("file must be an absolute path on the device")
            quoted = shlex.quote(path)
            cmd = f"{match} {quoted} | tail -{n}" if pat else f"tail -{n} {quoted}"
        else:
            cmd = f"logcat -d | {match} | tail -{n}" if pat else f"logcat -d -t {n}"
        text = sh(cmd, check=False)
        # never hand back key material or network addresses
        text = "\n".join(l[:400] for l in text.splitlines() if not re.search(r"(?i)key=|token|secret|://|\b\d{1,3}(\.\d{1,3}){3}\b", l))
        if not path:
            return {"source": "logcat", "text": text}, None
        return {"source": "file", "file": path, "modified": sh(f"stat -c %y {quoted} 2>/dev/null", check=False).strip()[:19], "text": text}, None
    if name == "install_apk":
        p = Path(a["path"]).expanduser()
        if not p.is_file() or p.suffix != ".apk":
            raise ValueError("no such .apk")
        pkg = a.get("package") or foreground()["package"]   # one app for both readings: the update may close the app in front
        before = info(pkg)["app"]
        out = adb("install", "-r", str(p), timeout=900, check=False)   # -r only: an update in place; an uninstall would delete the app's files
        return {"result": out.strip().splitlines()[-1] if out.strip() else "no output", "before": before, "after": info(pkg)["app"]}, None
    if name == "push_file":
        p = Path(a["path"]).expanduser()
        if not p.is_file():
            raise ValueError("no such file")
        out = adb("push", str(p), "/sdcard/Download/" + p.name, timeout=3600)
        lines = out.strip().splitlines()   # adb prints its summary on stderr on some versions: an empty stdout is not a failure (check=True raised already)
        return {"pushed": "/sdcard/Download/" + p.name, "result": lines[-1][:200] if lines else "no output", "bytes": p.stat().st_size}, None
    if name == "open_feed":
        s = need_device(); old = STATE["feed"].get(s)
        if old and not old.stop.is_set():
            return old.status(), None
        shot(keep=False)
        f = Feed(adb_cmd(), STATE["size"][s], a.get("width", 960)); STATE["feed"][s] = f
        f.wait_frame(0, 6)
        return f.status(), None
    if name == "close_feed":
        f = STATE["feed"].pop(need_device(), None)
        if f:
            f.close()
        return {"closed": bool(f)}, None
    if name == "latest_frame":
        f = feed(); fr = f.frame()
        if fr is None:
            return f.status(), None
        im, meta = frame_image(fr, a.get("region"), a.get("max_width", 960), zoom=a.get("zoom", 1))
        return {**f.status(), **meta, **meters_now()}, (im if a.get("return_image", True) else None)
    if name == "set_meters":
        s = need_device(); specs = list(a.get("meters", []))
        for m in specs:
            if not m.get("name") or len(m.get("region", [])) != 4:
                raise ValueError("each meter needs a name and a region [left, top, right, bottom] in feed pixels")
        STATE["meters"][s] = specs
        return {"defined": [m["name"] for m in specs], **meters_now()}, None
    if name == "burst_sheet":
        f = feed(); frames = f.burst(int(a.get("lookback_ms", 2000)))
        cols, rows = (3, 2) if a.get("layout", "3x2") == "3x2" else (2, 2)
        pick = frames[-cols * rows:] if len(frames) <= cols * rows else [frames[round(i * (len(frames) - 1) / (cols * rows - 1))] for i in range(cols * rows)]
        if not pick:
            return {"frames": 0}, None
        box = tuple(a["region"]) if a.get("region") else None
        tiles = [(fr[0], fr[1], fr[2].crop(box) if box else fr[2]) for fr in pick]
        tw = min(480, tiles[0][2].width); th = round(tiles[0][2].height * tw / tiles[0][2].width)
        sheet = Image.new("RGB", (tw * cols, th * rows))
        for i, (_, _, im) in enumerate(tiles):
            sheet.paste(im.resize((tw, th)), ((i % cols) * tw, (i // cols) * th))
        now = time.monotonic()
        return {"frames": len(tiles), "tiles": [{"seq": q, "ago_ms": round((now - t) * 1000)} for q, t, _ in tiles]}, sheet
    if name == "pad_info":
        return {**pad().discover(), **pad().state()}, None
    if name == "pad":
        p = pad()
        if a.get("release_all"):
            p.release_all()
        if "held" in a or "sticks" in a:
            p.set_state(held=a.get("held"), sticks=a.get("sticks"))
        if a.get("press"):
            p.press(a["press"], a.get("hold_ms", 90), a.get("press_sticks"))
        t0 = time.monotonic()
        for st in a.get("sequence", []):   # a whole combo in one call, timed on this machine, not by the model's turn
            if time.monotonic() - t0 > 12:
                break
            if "held" in st or "sticks" in st:
                p.set_state(held=st.get("held"), sticks=st.get("sticks"))
            if st.get("press"):
                p.press(st["press"], st.get("hold_ms", 70), st.get("press_sticks"))
            if st.get("wait_ms"):
                time.sleep(min(int(st["wait_ms"]), 3000) / 1000)
        if a.get("wait_ms"):
            time.sleep(min(int(a["wait_ms"]), 5000) / 1000)
        im, meta = look(a)
        return {**p.state(), **meters_now(), **({"look": meta} if meta else {})}, im
    if name == "start_pad_job":
        if STATE["job"] and STATE["job"].state == "running":
            raise ValueError("a pad job is already running: update_pad_job or cancel_pad_job")
        f = feed(required=False)
        stops = [a["stop"]] + list(a.get("stop_any", [])) if a.get("stop") else list(a.get("stop_any", []))
        if any(r["kind"] in ("text", "visual_change") for r in stops) and not f:
            raise ValueError("text and visual stop rules read the live feed: open_feed first")
        for act in a["actions"]:
            for b in act.get("buttons", []):
                pad().code(b)
        if any(r["kind"] == "meter" for r in stops) or a.get("reactions"):
            if not STATE["meters"].get(need_device()):
                raise ValueError("meter stop rules and reactions read the meters: set_meters first")
        STATE["job"] = PadJob(pad(), f, ocr_text, a["actions"], a.get("held"), a.get("sticks"), a.get("interval_ms", 150),
                              a.get("max_duration_ms", 60000), stops, a.get("pause_while"), STATE["meters"].get(need_device()), a.get("reactions"))
        time.sleep(0.05)
        im, meta = look(a)
        return {"job": id(STATE["job"]), **STATE["job"].status(), **({"look": meta} if meta else {})}, im
    if name in ("update_pad_job", "pad_job_status", "cancel_pad_job"):
        j = STATE["job"]
        if not j:
            return {"status": "not_running"}, None
        if name == "update_pad_job":
            j.update(a.get("actions"), a.get("held"), a.get("sticks"), a.get("interval_ms"), a.get("reactions"))
        if name == "cancel_pad_job":
            j.cancel.set(); j.thread.join(3)
        im, meta = look(a)
        return {**j.status(), **({"look": meta} if meta else {})}, im
    if name == "pads":
        s = need_device()
        if s not in STATE["pads"]:
            STATE["pads"][s] = hid_pads.Bank(adb_cmd())
        try:
            return hid_pads.call(STATE["pads"][s], **a), None
        except (ValueError, RuntimeError, OSError) as exc:
            return {"error": str(exc)}, None
    if name == "cache_usage":
        return screen_cache.usage(), None
    raise ValueError(f"unknown tool {name}")


XY = {"x": {"type": "number"}, "y": {"type": "number"}}
AFTER = {"settle_ms": {"type": "integer", "minimum": 0, "maximum": 5000}, "wait_for_change_ms": {"type": "integer", "minimum": 0, "maximum": 15000},
         "return_image": {"type": "boolean", "description": "Include the picture after the input (default true)."}}
LOOK = {"type": "object", "description": "Also return the newest live frame: {max_width (default 480), region in feed pixels}.", "properties": {"max_width": {"type": "integer", "minimum": 96, "maximum": 1920}, "region": {"type": "array", "items": {"type": "integer"}, "minItems": 4, "maxItems": 4}}}
RULE = {"type": "object", "description": "kind visual_change (region in feed pixels, compare previous|baseline, threshold 0-1, default 0.045), text (region, contains, match_mode substring|whole_word; local OCR), meter (meter name from set_meters, below and/or above 0-1), or timeout (after_ms); name it.",
        "properties": {"name": {"type": "string"}, "kind": {"type": "string", "enum": ["visual_change", "text", "meter", "timeout"]}, "meter": {"type": "string"}, "below": {"type": "number"}, "above": {"type": "number"}, "region": {"type": "array", "items": {"type": "integer"}, "minItems": 4, "maxItems": 4},
                       "contains": {"type": "string"}, "match_mode": {"type": "string", "enum": ["substring", "whole_word"]}, "compare": {"type": "string", "enum": ["previous", "baseline"]},
                       "threshold": {"type": "number"}, "after_ms": {"type": "integer"}, "frames": {"type": "integer", "minimum": 1, "maximum": 30, "description": "rounds in a row the rule must hold (default 1)"}}, "required": ["kind"]}
ACTION = {"type": "object", "properties": {"buttons": {"type": "array", "items": {"type": "string"}}, "hold_ms": {"type": "integer", "minimum": 0, "maximum": 2000}, "sticks": {"type": "object"}}}
REACTION = {"type": "object", "description": "A reflex: when meter <= below, meter >= above (a full gauge), or the meter fell by at least drop since the last round, its do actions run instead of the round's actions (then cooldown_ms). The first rule that holds wins.",
            "properties": {"name": {"type": "string"}, "meter": {"type": "string"}, "below": {"type": "number"}, "above": {"type": "number"}, "drop": {"type": "number"},
                           "do": {"type": "array", "items": ACTION, "maxItems": 8}, "cooldown_ms": {"type": "integer", "minimum": 0, "maximum": 10000}}, "required": ["name", "meter", "do"]}
METER = {"type": "object", "properties": {"name": {"type": "string"}, "region": {"type": "array", "items": {"type": "integer", "minimum": 0}, "minItems": 4, "maxItems": 4},
                                          "color": {"type": "array", "items": {"type": "integer", "minimum": 0, "maximum": 255}, "minItems": 3, "maxItems": 3},
                                          "tolerance": {"type": "integer", "minimum": 0, "maximum": 765}, "min_brightness": {"type": "integer", "minimum": 0, "maximum": 255},
                                          "column_share": {"type": "number", "minimum": 0, "maximum": 1}}, "required": ["name", "region"]}
REGION = {"region": {"type": "array", "items": {"type": "integer", "minimum": 0}, "minItems": 4, "maxItems": 4, "description": "Crop [left, top, right, bottom] in picture pixels."}}


def spec(desc, props=None, req=()):
    return {"description": desc, "inputSchema": {"type": "object", "additionalProperties": False, "properties": props or {}, "required": list(req)}}


TOOLS = {
    "list_devices": spec("List connected Android devices and emulators (serial, model, state)."),
    "attach_device": spec("Choose the device every later call goes to; returns its facts. With one device connected this happens by itself.", {"serial": {"type": "string"}}, ["serial"]),
    "detach_device": spec("Forget the chosen device."),
    "device_info": spec("Model, Android version, chip, screen, battery, the app in front and its version (under app), whether that app has a <package>:game process, free space."),
    "device_screenshot": spec("Picture of the device's screen. Coordinates for every other tool are pixels of the last picture.", {**REGION, "return_image": AFTER["return_image"]}),
    "tap": spec("Tap at a pixel of the last picture; returns the screen after.", {**XY, **AFTER}, ["x", "y"]),
    "double_tap": spec("Two taps at a pixel of the last picture.", {**XY, **AFTER}, ["x", "y"]),
    "long_press": spec("Press and hold at a pixel of the last picture.", {**XY, "ms": {"type": "integer", "minimum": 100, "maximum": 10000}, **AFTER}, ["x", "y"]),
    "swipe": spec("Swipe between two pixels of the last picture (scroll a list, open the app drawer).", {"x1": {"type": "number"}, "y1": {"type": "number"}, "x2": {"type": "number"}, "y2": {"type": "number"}, "ms": {"type": "integer", "minimum": 50, "maximum": 5000}, **AFTER}, ["x1", "y1", "x2", "y2"]),
    "find": spec("Find words on the screen (local text recognition); returns centres to tap. Sends no input.", {"query": {"type": "string"}, **REGION}, ["query"]),
    "tap_text": spec("Tap the one place the words appear. If there is not exactly one match nothing is tapped and the matches are returned.", {"query": {"type": "string"}, "index": {"type": "integer", "minimum": 0}, **AFTER}, ["query"]),
    "read_visible_text": spec("Text on the screen (local text recognition).", {**REGION, "return_image": {"type": "boolean"}}),
    "press_key": spec("Press a pad button (a b x y l1 r1 l2 r2 start select up down left right l3 r3), a system key (home back recents enter menu escape tab power) or an Android key name.", {"key": {"type": "string"}, **AFTER}, ["key"]),
    "press_keys": spec("Press several keys one after another.", {"keys": {"type": "array", "items": {"type": "string"}, "minItems": 1, "maxItems": 64}, "gap_ms": {"type": "integer", "minimum": 0, "maximum": 2000}, **AFTER}, ["keys"]),
    "hold_key": spec("Hold one key, or several together, for a time.", {"key": {"type": "string"}, "keys": {"type": "array", "items": {"type": "string"}, "minItems": 2, "maxItems": 6}, "ms": {"type": "integer", "minimum": 50, "maximum": 15000}, **AFTER}),
    "type_text": spec("Type plain text into the focused field.", {"text": {"type": "string", "maxLength": 2000}, **AFTER}, ["text"]),
    "open_app": spec("Bring an app to the front by package. This only opens it; everything inside is done by taps and keys.", {"package": {"type": "string"}, **AFTER}, ["package"]),
    "wait_for": spec("Wait until words appear on the screen, or (without text) until the screen changes.", {"text": {"type": "string"}, "timeout_ms": {"type": "integer", "minimum": 100, "maximum": 120000}}),
    "app_log": spec("The end of logcat, or of a log file on the device that you name; with grep, the last matching lines. Lines that look like keys, tokens, secrets, URLs or IP addresses are left out.", {"file": {"type": "string", "description": "absolute path of a text file on the device (default: logcat)"}, "lines": {"type": "integer", "minimum": 1, "maximum": 400}, "grep": {"type": "string", "description": "extended regular expression, case ignored"}}),
    "install_apk": spec("Install an APK as an update in place (never an uninstall); returns the version of package (default: the app in front) before and after.", {"path": {"type": "string"}, "package": {"type": "string"}}, ["path"]),
    "open_feed": spec("Start the live picture of the device (its screen streamed and decoded on this machine; the newest frame is always ready, a few seconds of history for bursts). Needed for latest_frame, burst_sheet, look and pad-job stop rules.", {"width": {"type": "integer", "minimum": 320, "maximum": 1920, "description": "feed width in pixels (default 960); regions are in these feed pixels"}}),
    "latest_frame": spec("The newest live frame (no device round trip). Without a region it becomes the last picture that tap / swipe coordinates refer to; return_image false sets that without sending the picture (meters still come back).", {"region": {**REGION["region"], "description": "Crop [left, top, right, bottom] in feed pixels."}, "max_width": {"type": "integer", "minimum": 96, "maximum": 1920}, "return_image": {"type": "boolean"},
                                "zoom": {"type": "integer", "minimum": 1, "maximum": 8, "description": "enlarge a region crop this many times (a small HUD element)"}}),
    "burst_sheet": spec("A sheet of the last frames of the live feed (motion, a missed flash).", {"lookback_ms": {"type": "integer", "minimum": 200, "maximum": 6000}, "layout": {"type": "string", "enum": ["2x2", "3x2"]}, "region": {**REGION["region"], "description": "Crop in feed pixels."}}),
    "close_feed": spec("Stop the live picture."),
    "set_meters": spec("Define HUD meters (health, power, timer bars) once: each a name, a region in feed pixels, and the bar's colour (or min_brightness). From then on latest_frame, pad, and the pad-job tools return every meter's fill (0..1) read from the newest frame as numbers, with no picture; pad jobs can stop on them and react to them.",
        {"meters": {"type": "array", "items": METER, "maxItems": 12}}, ["meters"]),
    "pad_info": spec("The device's own game pad: its input node, the buttons and axes it has, what is held now."),
    "pad": spec("Drive the device's own game pad (what the game reads), fluidly: set what stays held (held = the full set of buttons kept down; sticks = positions kept until changed: lx ly rx ry from -1 to 1, y -1 is up; lt rt analog triggers 0 to 1), tap a chord (press, hold_ms, optional press_sticks for the tap only), release everything, and look at the newest frame in the same call. Buttons: a b x y l1 r1 l2 r2 l3 r3 start select up down left right.",
        {"held": {"type": "array", "items": {"type": "string"}, "maxItems": 8}, "sticks": {"type": "object", "additionalProperties": {"type": "number", "minimum": -1, "maximum": 1}},
         "press": {"type": "array", "items": {"type": "string"}, "minItems": 1, "maxItems": 6}, "hold_ms": {"type": "integer", "minimum": 0, "maximum": 5000},
         "press_sticks": {"type": "object", "additionalProperties": {"type": "number", "minimum": -1, "maximum": 1}}, "release_all": {"type": "boolean"},
         "wait_ms": {"type": "integer", "minimum": 0, "maximum": 5000}, "look": LOOK,
         "sequence": {"type": "array", "maxItems": 32, "description": "A combo in one call, timed on this machine: steps in order, each {press (chord), hold_ms (default 70), press_sticks, held, sticks, wait_ms after}; at most 12 s.",
                      "items": {"type": "object", "properties": {"press": {"type": "array", "items": {"type": "string"}}, "hold_ms": {"type": "integer", "minimum": 0, "maximum": 2000},
                                                                  "press_sticks": {"type": "object"}, "held": {"type": "array", "items": {"type": "string"}}, "sticks": {"type": "object"},
                                                                  "wait_ms": {"type": "integer", "minimum": 0, "maximum": 3000}}}}}),
    "start_pad_job": spec("One long steerable pad job (a whole fight or menu walk): actions repeat in order (each a chord of buttons, its hold_ms and optional sticks for that action) while held buttons and stick positions stay; stop rules are checked on the live feed between rounds; steer it with update_pad_job while it runs. Ends on a stop rule, cancel_pad_job or max_duration_ms; everything is released at the end.",
        {"actions": {"type": "array", "minItems": 1, "maxItems": 8, "items": {"type": "object", "properties": {"buttons": {"type": "array", "items": {"type": "string"}}, "hold_ms": {"type": "integer", "minimum": 0, "maximum": 2000}, "sticks": {"type": "object"}}}},
         "held": {"type": "array", "items": {"type": "string"}, "maxItems": 6}, "sticks": {"type": "object"}, "interval_ms": {"type": "integer", "minimum": 0, "maximum": 2000},
         "max_duration_ms": {"type": "integer", "minimum": 100, "maximum": 600000}, "stop": RULE, "stop_any": {"type": "array", "items": RULE, "maxItems": 3},
         "pause_while": {**RULE, "description": "a visual_change rule on something always on screen during play (a HUD): while it differs from how it looked at the start, nothing is pressed and everything is released"},
         "reactions": {"type": "array", "items": REACTION, "maxItems": 6}, "look": LOOK}, ["actions"]),
    "update_pad_job": spec("Steer the running pad job at its next round: new actions, held buttons, stick positions, pace or reactions; optionally look.", {"actions": {"type": "array", "maxItems": 8}, "held": {"type": "array", "items": {"type": "string"}}, "sticks": {"type": "object"}, "interval_ms": {"type": "integer", "minimum": 0, "maximum": 2000}, "reactions": {"type": "array", "items": REACTION, "maxItems": 6}, "look": LOOK}),
    "pad_job_status": spec("The pad job's state (running / done / cancelled / error, why, rounds, actions sent, time left); optionally the newest frame.", {"look": LOOK}),
    "cancel_pad_job": spec("Stop the pad job now and release everything.", {"look": LOOK}),
    "pads": spec("Extra game pads for LOCAL multi-player on this device: start 1-4 separate pads ('Aetherion Virtual Pad P1'..'P4', each its own Android controller; made with Android's own hid command, nothing installed, gone at stop), then LIVE presses/holds/releases, one call at a time while looking at the screen. A command without a pad name is COPIED to every started pad; 'P2 ...' goes to that pad only. Buttons A B X Y L1 Z L R SELECT START UP DOWN LEFT RIGHT (LB RB BACK aliases). No timed scripts: hold = 'down' then 'up'. Every command is stamped in DIR/skill_calls.log and every event a pad's node really emitted in DIR/padK.log: the per-console input proof. The device's own pad (tool pad) is separate.",
        {"action": {"type": "string", "enum": ["start", "press", "status", "stop"]}, "count": {"type": "integer", "minimum": 1, "maximum": 4, "description": "start: number of pads"},
         "dir": {"type": "string", "description": "start: folder on this machine for the stamped logs (default: a new temp folder)"},
         "commands": {"type": "array", "minItems": 1, "maxItems": 64, "items": {"type": "string"}, "description": "press: e.g. 'press START 0.2' (every pad), 'P2 press A', 'P3 down RIGHT', 'P3 up RIGHT', 'P1 stick 200 128'"}}, ["action"]),
    "cache_usage": spec("The picture cache shared by the drivers (a ring of 10 GB unless AETHERION_CACHE_BYTES says otherwise; newest evicts oldest): bytes per folder and in total."),
    "push_file": spec("Copy a file from this machine to the device's Download folder.", {"path": {"type": "string"}}, ["path"]),
}


def content(result, im):
    out = [{"type": "text", "text": json.dumps(result)}]
    if im is not None and im.info.get("aetherion_jpeg"):
        buf = io.BytesIO(); im.convert("RGB").save(buf, format="JPEG", quality=82); mime = "image/jpeg"
        out.append({"type": "image", "mimeType": mime, "data": base64.b64encode(buf.getvalue()).decode("ascii")})
        return out
    if im is not None:
        buf = io.BytesIO(); im.save(buf, format="PNG"); mime = "image/png"
        if buf.tell() > 900_000:
            buf = io.BytesIO(); im.save(buf, format="JPEG", quality=88); mime = "image/jpeg"
        out.append({"type": "image", "mimeType": mime, "data": base64.b64encode(buf.getvalue()).decode("ascii")})
    return out


OUT = threading.Lock()


def reply(i, result=None, error=None):
    m = {"jsonrpc": "2.0", "id": i}
    m.update({"error": error} if error else {"result": result})
    with OUT:
        sys.stdout.write(json.dumps(m) + "\n"); sys.stdout.flush()


def serve_call(i, p):
    try:
        if p.get("name") not in TOOLS:
            raise ValueError(f"unknown tool {p.get('name')}")
        result, im = call_tool(p["name"], p.get("arguments") or {})
        reply(i, {"content": content(result, im)})
    except subprocess.TimeoutExpired:
        reply(i, {"content": [{"type": "text", "text": "the device did not answer in time"}], "isError": True})
    except Exception as exc:
        reply(i, {"content": [{"type": "text", "text": f"{type(exc).__name__}: {exc}"}], "isError": True})


def main():
    for line in sys.stdin:
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        method, i = msg.get("method"), msg.get("id")
        if method == "initialize":
            reply(i, {"protocolVersion": "2024-11-05", "capabilities": {"tools": {}}, "serverInfo": {"name": "android-device-use", "version": VERSION}})
        elif method == "tools/list":
            reply(i, {"tools": [{"name": n, **s} for n, s in TOOLS.items()]})
        elif method == "tools/call":
            threading.Thread(target=serve_call, args=(i, msg.get("params") or {}), daemon=True).start()
        elif i is not None and method not in ("notifications/initialized", "initialized"):
            reply(i, error={"code": -32601, "message": "unknown method"})


if __name__ == "__main__":
    main()

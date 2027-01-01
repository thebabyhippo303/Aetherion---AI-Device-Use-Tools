#!/usr/bin/python3
# Copyright (c) 2026-2027 The Nimbus Project.
# SPDX-License-Identifier: AGPL-3.0-only
"""headless_display.py [CONNECTOR]   (as root, on a machine with NO monitor attached; run before the login manager starts)

A desktop with no monitor has no screen: nothing can be shown, captured or clicked . This gives one video output a
1920x1080 display description and marks it connected, so the desktop starts with a normal screen. Nothing is plugged in and nothing is
changed on disk: it lasts until the next boot, which is why install.sh --headless sets it up as a service that runs before the login manager.
CONNECTOR defaults to the first HDMI output that has nothing attached. A machine WITH a monitor does not need this and is left alone."""
import glob, os, sys
def edid():
    b = bytearray([0, 255, 255, 255, 255, 255, 255, 0])
    b += bytes([0x04, 0xB4, 1, 0, 1, 0, 0, 0, 1, 36, 1, 4, 0x80, 53, 30, 0x78, 0x0A])          # maker AET, 2026, version 1.4, digital, 53 x 30 cm
    b += bytes([0xEE, 0x91, 0xA3, 0x54, 0x4C, 0x99, 0x26, 0x0F, 0x50, 0x54, 0, 0, 0]) + bytes([1, 1] * 8)
    b += bytes.fromhex('023a801871382d40582c4500132b2100001e')                                   # 1920x1080 at 60 Hz, the standard timing
    b += bytes([0, 0, 0, 0xFC, 0]) + b'Aetherion HD\n'
    b += bytes([0, 0, 0, 0xFD, 0, 50, 75, 30, 81, 17, 0, 10, 32, 32, 32, 32, 32, 32])
    b += bytes([0, 0, 0, 0x10, 0]) + bytes(13) + bytes([0])
    b.append((256 - sum(b)) % 256); assert len(b) == 128
    return bytes(b)
def main():
    want = sys.argv[1] if len(sys.argv) > 1 else None
    conns = sorted(glob.glob('/sys/class/drm/card*-*'))
    if not want and any(open(c + '/status').read().strip() == 'connected' and not os.path.exists('/run/aetherion-headless-display') for c in conns):
        print('a monitor is attached: nothing to do'); return 0
    pick = [c for c in conns if (os.path.basename(c).split('-', 1)[1] == want if want else 'HDMI' in c)]
    if not pick: print('no such output'); return 1
    c = pick[0]; name = os.path.basename(c).split('-', 1)[1]
    over = glob.glob(f'/sys/kernel/debug/dri/*/{name}/edid_override')
    if not over: print('no edid_override for ' + name + ' (debugfs not mounted?)'); return 1
    open(over[0], 'wb').write(edid()); open(c + '/status', 'w').write('on'); open('/run/aetherion-headless-display', 'w').write(name + '\n')
    print(f'{name}: 1920x1080 display description set, output marked connected'); return 0
sys.exit(main())

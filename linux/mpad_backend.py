#!/usr/bin/env python3
# Copyright (c) 2026-2027 The Nimbus Project.
# SPDX-License-Identifier: AGPL-3.0-only
"""Create N virtual Linux gamepads via /dev/uinput in a single privileged process.

Usage:
  sudo python3 -I mpad_backend.py N DIR

Creates DIR/pad1.fifo .. DIR/padN.fifo and DIR/pad1.log .. DIR/padN.log, with
virtual devices named "Aetherion Virtual Pad P1" .. "PN".
Commands (one per line, per FIFO):
  press BTN [sec] | down BTN | up BTN | stick X Y (0..255, 128 center) | quit
  sync TAG COUNT <command>  (optional barrier to align simultaneous presses)
"""
import fcntl, os, struct, sys, threading, time

EV_SYN, EV_KEY, EV_ABS = 0, 1, 3
UI_SET_EVBIT, UI_SET_KEYBIT, UI_SET_ABSBIT, UI_DEV_CREATE, UI_DEV_DESTROY = 0x40045564, 0x40045565, 0x40045567, 0x5501, 0x5502
BTN = {'A': 0x130, 'B': 0x131, 'X': 0x133, 'Y': 0x134, 'L1': 0x136, 'Z': 0x137, 'L': 0x138, 'R': 0x139,
       'SELECT': 0x13A, 'START': 0x13B, 'UP': 0x220, 'DOWN': 0x221, 'LEFT': 0x222, 'RIGHT': 0x223}


def ev(fd, t, c, v):
    s = time.time()
    os.write(fd, struct.pack('llHHi', int(s), int((s % 1) * 1e6), t, c, v))


def make_pad(name):
    fd = os.open('/dev/uinput', os.O_WRONLY | os.O_NONBLOCK)
    fcntl.ioctl(fd, UI_SET_EVBIT, EV_KEY)
    for c in sorted(BTN.values()):
        fcntl.ioctl(fd, UI_SET_KEYBIT, c)
    fcntl.ioctl(fd, UI_SET_EVBIT, EV_ABS)
    for a in (0, 1):
        fcntl.ioctl(fd, UI_SET_ABSBIT, a)
    absmax = [0] * 64; absmin = [0] * 64
    absmax[0] = absmax[1] = 255
    dev = struct.pack('80sHHHHI', name.encode(), 0x03, 0x1209, 0x6e01, 1, 0) + struct.pack('64i', *absmax) + struct.pack('64i', *absmin) \
        + struct.pack('64i', *([0] * 64)) + struct.pack('64i', *([0] * 64))
    os.write(fd, dev)
    fcntl.ioctl(fd, UI_DEV_CREATE)
    time.sleep(0.3)
    for a in (0, 1):
        ev(fd, EV_ABS, a, 128)
    ev(fd, EV_SYN, 0, 0)
    return fd


def chmod_node(name):
    for d in sorted(os.listdir('/sys/class/input')):
        try:
            if d.startswith('event') and open('/sys/class/input/%s/device/name' % d, 'rb').read().strip() == name.encode():
                os.chmod('/dev/input/' + d, 0o666)
                return '/dev/input/' + d
        except OSError:
            pass
    return '?'


_BARRIER_LOCK = threading.Lock()
_BARRIERS = {}


def _sync_wait(tag, count, phase):
    if not tag or count <= 1:
        return
    key = (tag, phase)
    with _BARRIER_LOCK:
        entry = _BARRIERS.get(key)
        if entry is None:
            entry = [threading.Barrier(count, timeout=6.0), count]
            _BARRIERS[key] = entry
        bar = entry[0]
    try:
        bar.wait()
    except threading.BrokenBarrierError:
        pass
    finally:
        with _BARRIER_LOCK:
            cur = _BARRIERS.get(key)
            if cur is not None:
                cur[1] -= 1
                if cur[1] <= 0:
                    _BARRIERS.pop(key, None)


def serve(k, fd, fifo, log):
    f = os.open(fifo, os.O_RDWR)   # O_RDWR: never sees EOF when a writer closes
    buf = b''
    def stamp(msg):
        log.write('%d P%d %s\n' % (time.time_ns(), k, msg)); log.flush()
    while True:
        chunk = os.read(f, 4096)
        if not chunk:
            continue
        buf += chunk
        while b'\n' in buf:
            line, buf = buf.split(b'\n', 1)
            p = line.decode(errors='replace').split()
            if not p:
                continue
            sync_tag = None
            sync_n = 1
            if p[0] == 'sync' and len(p) >= 4:
                sync_tag = p[1]
                try:
                    sync_n = int(p[2])
                except ValueError:
                    sync_n = 1
                p = p[3:]
            if not p:
                continue
            if p[0] == 'quit':
                return
            # Invalid commands are logged and skipped so the pad thread stays alive.
            try:
                if p[0] == 'press' and len(p) >= 2 and p[1].upper() in BTN:
                    c = BTN[p[1].upper()]; hold = float(p[2]) if len(p) > 2 else 0.15
                    if not 0.01 <= hold <= 5.0: raise ValueError('hold %s s is outside 0.01-5' % p[2])
                    _sync_wait(sync_tag, sync_n, 'down')
                    ev(fd, EV_KEY, c, 1); ev(fd, EV_SYN, 0, 0); stamp('down %s' % p[1].upper()); time.sleep(hold)
                    _sync_wait(sync_tag, sync_n, 'up')
                    ev(fd, EV_KEY, c, 0); ev(fd, EV_SYN, 0, 0); stamp('up %s' % p[1].upper())
                elif p[0] == 'stick' and len(p) >= 3:
                    x, y = int(p[1]), int(p[2])
                    _sync_wait(sync_tag, sync_n, 'down')
                    ev(fd, EV_ABS, 0, x); ev(fd, EV_ABS, 1, y); ev(fd, EV_SYN, 0, 0); stamp('stick %s %s' % (p[1], p[2]))
                elif p[0] in ('down', 'up') and len(p) >= 2 and p[1].upper() in BTN:
                    _sync_wait(sync_tag, sync_n, 'down')
                    ev(fd, EV_KEY, BTN[p[1].upper()], 1 if p[0] == 'down' else 0); ev(fd, EV_SYN, 0, 0); stamp('%s %s' % (p[0], p[1].upper()))
                else:
                    raise ValueError('unknown command')
            except (ValueError, OSError) as e:
                stamp('error %s (%s)' % (line.decode(errors='replace').strip(), e))


def main():
    n = int(sys.argv[1]); d = sys.argv[2]
    os.makedirs(d, exist_ok=True)
    pads = []
    for k in range(1, n + 1):
        name = 'Aetherion Virtual Pad P%d' % k
        fd = make_pad(name)
        node = chmod_node(name)
        fifo = os.path.join(d, 'pad%d.fifo' % k)
        if not os.path.exists(fifo):
            os.mkfifo(fifo, 0o666)
        os.chmod(fifo, 0o666)
        log = open(os.path.join(d, 'pad%d.log' % k), 'a')
        print('pad %d ready: %s -> %s, fifo %s' % (k, name, node, fifo), flush=True)
        pads.append((k, fd, fifo, log))
    ts = [threading.Thread(target=serve, args=p, daemon=True) for p in pads]
    for t in ts:
        t.start()
    try:
        for t in ts:
            t.join()
    finally:
        for _, fd, _, _ in pads:
            fcntl.ioctl(fd, UI_DEV_DESTROY); os.close(fd)


if __name__ == '__main__':
    main()

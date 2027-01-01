# Copyright (c) 2026-2027 The Nimbus Project.
# SPDX-License-Identifier: AGPL-3.0-only
"""One picture cache shared by the drivers: a ring on disk; when it is full the newest picture evicts the oldest.

    <root>/computer-use/   the desktop drivers: stills, and their frame archive
    <root>/device-use/     the Android driver

<root> is $AETHERION_CACHE, else ~/.cache/aetherion (on disk, never /tmp, which is often memory-backed). The limit is
$AETHERION_CACHE_BYTES, else 10 GB, for the whole root. Only picture and short clip files (.webp .png .jpg .jpeg .mp4
.webm) are evicted; indexes, locks and databases are left alone."""
import fcntl
import os
import re
import stat
from pathlib import Path

ROOT = Path(os.environ.get("AETHERION_CACHE") or Path.home() / ".cache" / "aetherion")
LIMIT = int(os.environ.get("AETHERION_CACHE_BYTES") or 10_000_000_000)
FOLDERS = ("computer-use", "device-use")
PICTURE = re.compile(r".+\.(?:webp|png|jpe?g|mp4|webm)", re.IGNORECASE)
NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,120}\.(?:webp|png|jpe?g|mp4|webm)")


def folder(tool):
    """The tool's own folder in the shared cache (created on first use)."""
    if tool not in FOLDERS:
        raise ValueError(f"unknown cache folder {tool!r}: {FOLDERS}")
    path = ROOT / tool
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    return path


def _pictures(root):
    uid = os.getuid()
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if not d.startswith(".")]
        for name in filenames:
            if not PICTURE.fullmatch(name):
                continue
            path = os.path.join(dirpath, name)
            try:
                info = os.lstat(path)
            except FileNotFoundError:
                continue
            if stat.S_ISREG(info.st_mode) and info.st_uid == uid:
                yield info.st_mtime_ns, path, info.st_size


def make_room(incoming, root=None, limit=None):
    """Evict the oldest pictures under the root until `incoming` more bytes fit. Call with the cache lock held."""
    root = Path(root or ROOT); limit = LIMIT if limit is None else limit
    entries = sorted(_pictures(root))
    total = incoming + sum(size for _, _, size in entries)
    evicted = 0
    for _, path, size in entries:
        if total <= limit:
            break
        try:
            os.unlink(path)
            total -= size; evicted += 1
        except FileNotFoundError:
            total -= size
    return {"total_bytes": total, "evicted": evicted}


class Lock:
    """The cache-wide lock: both drivers and every process of them write through it."""
    def __init__(self, root=None):
        self.path = Path(root or ROOT) / ".cache.lock"

    def __enter__(self):
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.handle = self.path.open("a")
        fcntl.flock(self.handle, fcntl.LOCK_EX)
        return self

    def __exit__(self, *exc):
        self.handle.close()


def store(tool, name, data, root=None, limit=None):
    """Publish one picture in the tool's folder, oldest-first eviction across the whole shared cache first. Returns its path."""
    root = Path(root or ROOT); limit = LIMIT if limit is None else limit
    data = bytes(data)
    if len(data) > limit:
        raise ValueError("picture exceeds the cache size limit")
    if not NAME.fullmatch(name):
        raise ValueError("invalid picture name")
    if tool not in FOLDERS:
        raise ValueError(f"unknown cache folder {tool!r}: {FOLDERS}")
    out_dir = root / tool
    out_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    with Lock(root):
        out = out_dir / name
        if out.exists() or out.is_symlink():
            raise FileExistsError(out)
        make_room(len(data), root, limit)
        pending = out.with_name("." + out.name + ".part")
        fd = os.open(pending, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(data)
            pending.replace(out)
        finally:
            pending.unlink(missing_ok=True)
        return out


def usage(root=None, limit=None):
    """Bytes per folder and in total, against the shared limit."""
    root = Path(root or ROOT); limit = LIMIT if limit is None else limit
    per = {}
    for _, path, size in _pictures(root):
        rel = Path(path).relative_to(root).parts
        key = rel[0] if len(rel) > 1 else "."
        per[key] = per.get(key, 0) + size
    return {"root": str(root), "limit_bytes": limit, "total_bytes": sum(per.values()), "folders": per}


if __name__ == "__main__":
    import json, sys
    if sys.argv[1:] == ["usage"]:
        print(json.dumps(usage(), indent=1))
    else:
        sys.exit("usage: screen_cache.py usage")

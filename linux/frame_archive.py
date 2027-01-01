# Copyright (c) 2026-2027 The Nimbus Project.
# SPDX-License-Identifier: AGPL-3.0-only
"""Asynchronous, quota-bounded promotion of selected Aetherion observations."""
import fcntl
import io
import json
import os
import secrets
import sqlite3
import threading
import sys
import time
from pathlib import Path
from collections import Counter

from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "common"))
import screen_cache   # archive pictures count against the shared 10 GB ring too


class Archive:
    QUOTAS = {"wake": 3_980_000_000, "job": 1_980_000_000}
    # Legacy stills are kept in their existing directory, capped at 4 GB.
    # Leave 40 MB of headroom for SQLite journals / index / filesystem metadata.
    PRIORITY = {"still_index": 0, "wake": 1, "job": 2, "mismatch": 3}

    def __init__(self, root, quotas=None, queue_limit=12, queue_bytes=64_000_000):
        self.root = root
        self.quotas = dict(self.QUOTAS if quotas is None else quotas)
        self.limit = queue_limit
        self.byte_limit = queue_bytes
        self.pending_bytes = 0
        self.cv = threading.Condition()
        self.pending = []
        self.drops = Counter()
        self.written = Counter()
        self.active = False
        self.worker = None

    def enqueue(self, kind, image, metadata):
        ident = f"{time.time_ns()}-{secrets.token_hex(4)}"
        ticket = {"id": ident, "kind": kind, "status": "queued"}
        if kind != "still_index":
            ticket["path"] = str(self.root / ("job" if kind == "mismatch" else kind) / f"{ident}.webp")
        size = len(image) if isinstance(image, bytes) else image.width * image.height * 4 if image is not None else 0
        with self.cv:
            while self.pending and (len(self.pending) >= self.limit or self.pending_bytes + size > self.byte_limit):
                low = min(range(len(self.pending)), key=lambda i: self.PRIORITY[self.pending[i][0]])
                if self.PRIORITY[self.pending[low][0]] > self.PRIORITY[kind]:
                    self.drops[kind] += 1
                    return {"id": ident, "kind": kind, "status": "dropped"}
                evicted = self.pending.pop(low)
                self.drops[evicted[0]] += 1
                self.pending_bytes -= evicted[-1]
            if size > self.byte_limit:
                self.drops[kind] += 1
                return {"id": ident, "kind": kind, "status": "dropped"}
            self.pending.append((kind, ident, image, dict(metadata), size))
            self.pending_bytes += size
            if self.worker is None:
                self.worker = threading.Thread(target=self.run, daemon=True)
                self.worker.start()
            self.cv.notify_all()
        return ticket

    def stats(self):
        with self.cv:
            return {"queued": len(self.pending), "queued_bytes": self.pending_bytes,
                    "active": self.active, "dropped": dict(self.drops),
                    "written": dict(self.written), "archive_root": str(self.root),
                    "file_quota_bytes": {"stills": 4_000_000_000, **self.quotas}}

    def flush(self, seconds):
        end = time.monotonic() + seconds
        with self.cv:
            while (self.pending or self.active) and time.monotonic() < end:
                self.cv.wait(max(0, end - time.monotonic()))

    def run(self):
        while True:
            with self.cv:
                while not self.pending:
                    self.cv.wait()
                idx = max(range(len(self.pending)), key=lambda i: self.PRIORITY[self.pending[i][0]])
                kind, ident, image, metadata, size = self.pending.pop(idx)
                self.pending_bytes -= size
                self.active = True
            try:
                self.save(kind, ident, image, metadata)
                with self.cv:
                    self.written[kind] += 1
            except (OSError, ValueError, sqlite3.Error):
                with self.cv:
                    self.drops[kind] += 1
            finally:
                with self.cv:
                    self.active = False
                    self.cv.notify_all()

    def save(self, kind, ident, source, metadata):
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        category = "job" if kind == "mismatch" else kind
        data = None
        if kind != "still_index":
            if isinstance(source, bytes):
                with Image.open(io.BytesIO(source)) as decoded:
                    image = decoded.convert("RGB")
            else:
                image = source.convert("RGB")
            blob = io.BytesIO()
            image.save(blob, "WEBP", lossless=bool(metadata.get("region"))
                       and image.width * image.height <= 750_000, quality=90, method=2)
            data = blob.getvalue()
            if len(data) > self.quotas[category]:
                raise ValueError("Promotion exceeds its quota")
        with (self.root / ".lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            con = sqlite3.connect(self.root / "frames.sqlite3")
            try:
                con.execute("PRAGMA max_page_count=4096")
                con.execute("""CREATE TABLE IF NOT EXISTS frames (
                            id TEXT PRIMARY KEY, time_ns INTEGER NOT NULL, category TEXT NOT NULL,
                            kind TEXT NOT NULL, path TEXT NOT NULL UNIQUE, bytes INTEGER NOT NULL,
                            metadata TEXT NOT NULL)""")
                con.execute("CREATE INDEX IF NOT EXISTS frames_ring ON frames(category,time_ns)")
                if data is None:
                    path = metadata["path"]
                    if not os.path.isfile(path):
                        return
                    size = os.stat(path).st_size
                else:
                    folder = self.root / category
                    folder.mkdir(mode=0o700, exist_ok=True)
                    indexed = {p for (p,) in con.execute("SELECT path FROM frames WHERE category=?", (category,))}
                    # A killed process can leave an unindexed published file or a temp file.
                    # Clean only this archive's owned, generated names while under the lock.
                    for old in folder.iterdir():
                        if old.suffix in {".webp", ".part"} and str(old) not in indexed:
                            old.unlink(missing_ok=True)
                    size = len(data)
                    used = con.execute("SELECT COALESCE(SUM(bytes),0) FROM frames WHERE category=?",
                                       (category,)).fetchone()[0]
                    while used + size > self.quotas[category]:
                        victim, old_path, count = con.execute(
                            "SELECT id,path,bytes FROM frames WHERE category=? ORDER BY time_ns LIMIT 1",
                            (category,)).fetchone()
                        try:
                            os.unlink(old_path)
                        except FileNotFoundError:
                            pass
                        con.execute("DELETE FROM frames WHERE id=?", (victim,))
                        used -= count
                    path = str(folder / f"{ident}.webp")
                    # Commit reservations before writing; pruning and publication stay serialized.
                    con.commit()
                    pending = folder / f"{ident}.part"
                    if Path(self.root).resolve().is_relative_to(screen_cache.ROOT.resolve()):
                        with screen_cache.Lock():
                            screen_cache.make_room(len(data))
                    try:
                        fd = os.open(pending, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                        with os.fdopen(fd, "wb") as out:
                            out.write(data)
                        os.replace(pending, path)
                    finally:
                        pending.unlink(missing_ok=True)
                metadata_json = json.dumps(metadata, ensure_ascii=True)
                if len(metadata_json) > 16000:
                    metadata_json = json.dumps({**{k: v for k, v in metadata.items() if k != "events"},
                                                "event_count": len(metadata.get("events", [])),
                                                "metadata_truncated": True}, ensure_ascii=True)
                con.execute("INSERT OR REPLACE INTO frames VALUES (?,?,?,?,?,?,?)",
                            (ident, time.time_ns(), category, kind, path, size,
                             metadata_json))
                if kind == "still_index":
                    for key, old_path in con.execute("SELECT id,path FROM frames WHERE category='still_index'"):
                        if not os.path.isfile(old_path):
                            con.execute("DELETE FROM frames WHERE id=?", (key,))
                con.commit()
            finally:
                con.close()

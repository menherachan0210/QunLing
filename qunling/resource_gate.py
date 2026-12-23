"""Cross-process admission for heavy work; ordinary chat never takes this gate.

Only opaque tickets and resource estimates are persisted, never task contents.
All containers use the same private data volume. Expiring, heartbeating leases
recover capacity after process/container death without replaying any operation.
"""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager, contextmanager, closing
from contextvars import ContextVar
from dataclasses import dataclass
import os
import json
from pathlib import Path
import secrets
import sqlite3
import time

MIB = 1024 * 1024
WEIGHTS = {"file": 384, "image_inspect": 112, "image": 192, "image_large": 384, "image_transfer": 96, "vision_small": 128,
           "vision_medium": 256, "vision": 384, "model_media_small": 32,
           "model_media_medium": 64, "model_media": 128, "audio": 96}
TRANSFER_KINDS = ("model_media_small", "model_media_medium", "image_transfer")
_held = ContextVar("qunling_resource_lease", default=None)


class ResourceBusy(Exception):
    """Admission timed out before the operation started; safe to report as busy."""


async def finish_thread(function, *args):
    """Do not release a memory reservation while a cancelled CPU thread runs."""
    task = asyncio.create_task(asyncio.to_thread(function, *args))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        try:
            await task
        finally:
            raise


@dataclass(frozen=True)
class Pressure:
    total_mib: int = 2048
    available_mib: int | None = None
    some: float = 0
    full: float = 0
    local_available_mib: int | None = None


def pressure(proc=Path("/proc"), cgroup=Path("/sys/fs/cgroup")) -> Pressure:
    total, available, some, full = 2048, None, 0., 0.
    try:
        fields = {line.split(":", 1)[0]: int(line.split()[1]) // 1024
                  for line in (proc / "meminfo").read_text().splitlines()}
        total, available = fields["MemTotal"], fields["MemAvailable"]
    except (OSError, ValueError, KeyError, IndexError):
        # Native Windows still has a bounded global pool; Linux adds PSI and
        # actual available-memory admission. Old swap usage is NOT pressure.
        pass
    for path in (proc / "pressure/memory", cgroup / "memory.pressure"):
        try:
            for line in path.read_text().splitlines():
                parts = line.split()
                value = float(dict(part.split("=", 1) for part in parts[1:])["avg10"])
                if parts[0] == "some":
                    some = max(some, value)
                elif parts[0] == "full":
                    full = max(full, value)
        except (OSError, ValueError, KeyError, IndexError):
            pass
    local_available = None
    try:
        # Docker's MemAvailable describes the host, not this container's limit.
        maximum = int((cgroup / "memory.max").read_text())
        current = int((cgroup / "memory.current").read_text())
        try:
            stats = dict((key, int(value)) for key, value in
                         (line.split() for line in (cgroup / "memory.stat").read_text().splitlines()))
            # Clean inactive file cache is reclaimable. Counting it as live
            # decoder memory can leave an idle file worker blocked forever.
            reclaimable = max(0, stats.get("inactive_file", 0)
                              - stats.get("file_dirty", 0) - stats.get("file_writeback", 0))
            current -= min(current, reclaimable)
        except (OSError, ValueError):
            pass
        local_available = max(0, maximum - current) // MIB
    except (OSError, ValueError):
        pass
    return Pressure(total, available, some, full, local_available)


class ResourceGate:
    def __init__(self, root, *, sample=pressure, clock=time.time, ttl=30, max_waiters=32):
        self.path = Path(root) / "resource-admission.sqlite3"
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        if self.path.is_symlink():
            raise ValueError("Invalid resource ledger")
        self.sample, self.clock, self.ttl, self.max_waiters = sample, clock, ttl, max_waiters
        self.last_denial = {}
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("""CREATE TABLE IF NOT EXISTS permits (
                seq INTEGER PRIMARY KEY AUTOINCREMENT, token TEXT UNIQUE NOT NULL,
                weight INTEGER NOT NULL, active INTEGER NOT NULL, expires REAL NOT NULL,
                kind TEXT NOT NULL DEFAULT '')""")
            if 'kind' not in {row[1] for row in db.execute('PRAGMA table_info(permits)')}:
                db.execute("ALTER TABLE permits ADD COLUMN kind TEXT NOT NULL DEFAULT ''")
            db.execute("CREATE TABLE IF NOT EXISTS denials (at REAL NOT NULL, kind TEXT NOT NULL, evidence TEXT NOT NULL)")
        os.chmod(self.path, 0o600)

    @contextmanager
    def _db(self):
        with closing(sqlite3.connect(self.path, timeout=2)) as db:
            db.execute("PRAGMA busy_timeout=2000")
            with db:
                yield db

    def ticket(self, kind, token=None):
        weight = WEIGHTS[kind]
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("DELETE FROM permits WHERE expires<=?", (self.clock(),))
            if db.execute("SELECT count(*) FROM permits WHERE active=0").fetchone()[0] >= self.max_waiters:
                raise ResourceBusy("Heavy-work queue is full")
            token = token or secrets.token_hex(16)
            db.execute("INSERT INTO permits(token,weight,active,expires,kind) VALUES(?,?,0,?,?)",
                       (token, weight, self.clock() + self.ttl, kind))
        return token

    def try_acquire(self, token):
        sample, now = self.sample(), self.clock()
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("DELETE FROM permits WHERE expires<=?", (now,))
            row = db.execute("SELECT seq,weight,active,kind FROM permits WHERE token=?", (token,)).fetchone()
            if row is None or row[2]:
                raise ResourceBusy("Resource ticket expired")
            db.execute("UPDATE permits SET expires=? WHERE token=?", (now + self.ttl, token))
            transfer = row[3] in TRANSFER_KINDS
            # A waiting parser must not block a small upload of an already
            # resident image. FIFO remains intact within each work class.
            lane = "IN" if transfer else "NOT IN"
            placeholders = ','.join('?' for _ in TRANSFER_KINDS)
            first = db.execute(f"SELECT seq FROM permits WHERE active=0 AND kind {lane} ({placeholders}) ORDER BY seq LIMIT 1",
                               TRANSFER_KINDS).fetchone()[0]
            used = db.execute("SELECT coalesce(sum(weight),0) FROM permits WHERE active=1").fetchone()[0]
            budget = max(512, min(2048, sample.total_mib // 4))
            reasons = []
            if row[0] != first:
                reasons.append('queue_order')
            if used + row[1] > budget:
                reasons.append('pool_budget')
            # PSI throttles local heavy work. Small HTTP buffers do not decode
            # pixels or run inference locally; their memory guards still apply.
            if not transfer and (sample.some >= 25 or sample.full >= 5):
                reasons.append('memory_pressure')
            if sample.local_available_mib is not None and sample.local_available_mib < 32 + used + row[1]:
                reasons.append('container_memory')
            if sample.available_mib is not None and sample.available_mib < 256 + used + row[1]:
                reasons.append('host_memory')
            if reasons:
                self.last_denial = dict(reasons=reasons, weight_mib=row[1], reserved_mib=used,
                    host_available_mib=sample.available_mib, local_available_mib=sample.local_available_mib,
                    some=sample.some, full=sample.full)
                return None
            db.execute("UPDATE permits SET active=1 WHERE token=?", (token,))
        return Permit(self, token, row[1])

    def record_denial(self, kind):
        """Bounded numeric diagnostics; no image, URL, prompt or user identity."""
        try:
            with self._db() as db:
                db.execute('INSERT INTO denials VALUES(?,?,?)', (self.clock(), kind, json.dumps(self.last_denial)))
                db.execute('DELETE FROM denials WHERE at<?', (self.clock() - 86400,))
                db.execute('DELETE FROM denials WHERE rowid NOT IN (SELECT rowid FROM denials ORDER BY rowid DESC LIMIT 128)')
        except (sqlite3.Error, OSError):
            pass

    def renew(self, token):
        now = self.clock()
        with self._db() as db:
            changed = db.execute("UPDATE permits SET expires=? WHERE token=? AND active=1 AND expires>?",
                                 (now + self.ttl, token, now)).rowcount
        if not changed:
            raise ResourceBusy("Resource lease lost")

    def release(self, token):
        with self._db() as db:
            db.execute("DELETE FROM permits WHERE token=?", (token,))


class Permit:
    def __init__(self, gate, token, weight):
        self.gate, self.token, self.weight = gate, token, weight
        self.active = False

    async def __aenter__(self):
        owner = asyncio.current_task()

        async def heartbeat():
            try:
                while True:
                    await asyncio.sleep(self.gate.ttl / 5)
                    await asyncio.to_thread(self.gate.renew, self.token)
            except Exception:
                # Stop work if its reservation is no longer valid. Never allow
                # an expired worker and its replacement to keep allocating.
                owner.cancel()

        self.context = _held.set(self)
        self.active = True
        self.heartbeat = asyncio.create_task(heartbeat())
        return self

    async def __aexit__(self, *exc):
        self.active = False
        self.heartbeat.cancel()
        await asyncio.gather(self.heartbeat, return_exceptions=True)
        _held.reset(self.context)
        await asyncio.to_thread(self.gate.release, self.token)


class FileAdmission:
    """A worker has one FIFO ticket, acquired BEFORE claiming a durable task."""
    def __init__(self, gate, *, classify=None):
        self.gate, self.classify = gate, classify
        self.token = self.task_id = None
        self.last_report = None

    def __call__(self, task):
        try:
            if self.token is not None and self.task_id != task.id:
                self.close()
            if self.token is None:
                self.kind = self.classify(task) if self.classify else "file"
                self.token = self.gate.ticket(self.kind)
                self.task_id = task.id
            permit = self.gate.try_acquire(self.token)
        except ResourceBusy:
            self.token = None
            return None
        if permit is not None:
            self.token = None
        elif self.last_report is None or self.gate.clock() - self.last_report >= 60:
            self.gate.record_denial(self.kind)
            self.last_report = self.gate.clock()
        return permit

    def close(self):
        if self.token is not None:
            self.gate.release(self.token)
            self.token = None


@asynccontextmanager
async def resource_slot(kind, *, wait_seconds=45, root=None):
    root = root or os.environ.get("QUNLING_DATA_DIR")
    held = _held.get()
    if not root or (held is not None and held.active and held.weight >= WEIGHTS[kind]
                    and held.gate.path.parent == Path(root)):
        yield
        return
    gate = await asyncio.to_thread(ResourceGate, root)
    token = secrets.token_hex(16)
    try:
        await finish_thread(gate.ticket, kind, token)
        deadline = time.monotonic() + wait_seconds
        while True:
            permit = await finish_thread(gate.try_acquire, token)
            if permit is not None:
                async with permit:
                    yield
                return
            if time.monotonic() >= deadline:
                await finish_thread(gate.record_denial, kind)
                raise ResourceBusy("Heavy-work admission timed out")
            await asyncio.sleep(min(.5, max(0, deadline - time.monotonic())))
    finally:
        await asyncio.to_thread(gate.release, token)

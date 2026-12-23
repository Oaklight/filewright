"""Concurrent-client benchmark for the Filewright tools.

``load`` drives ``Filewright.read/write/edit/search`` from N client threads (one
shared process, like an MCP server's tool thread pool) or N worker processes
and reports p50/p95/p99 latency, throughput, peak RSS and peak FD count per
operation.  ``micro`` isolates mmap vs buffered scanning and chunk sizes.

    python bench/bench_concurrency.py load --dir /home/me/bench --clients 1 4 16 32
    python bench/bench_concurrency.py micro --dir /home/me/bench

Standard library only.  RSS and FD counts come from ``/proc`` (Linux).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import mmap
import multiprocessing as mp
import os
import random
import re
import shutil
import statistics
import tempfile
import threading
import time
from pathlib import Path

from filewright import Filewright

LINE = "x" * 99 + "\n"
READ_FILE_LINES = 10_000  # ~1 MiB, shared by all readers
EDIT_FILE_LINES = 2_500  # ~250 KiB, private per client
SEARCH_FILES = 200  # ~20 KiB each
MIXES = {
    "read": {"read": 1},
    "write": {"write": 1},
    "edit": {"edit": 1},
    "search": {"search": 1},
    "mixed": {"read": 50, "search": 15, "edit": 25, "write": 10},
}


def _proc_kb(field: str) -> int:
    with open("/proc/self/status") as fh:
        for line in fh:
            if line.startswith(field):
                return int(line.split()[1])
    return 0


def _fd_count() -> int:
    return len(os.listdir("/proc/self/fd"))


class Sampler(threading.Thread):
    """Samples RSS/FD every 10 ms; ``VmHWM`` backs up the RSS peak."""

    def __init__(self) -> None:
        super().__init__(daemon=True)
        self.stop = threading.Event()
        self.max_fd = 0
        self.max_rss_kb = 0

    def run(self) -> None:
        while not self.stop.is_set():
            self.max_fd = max(self.max_fd, _fd_count())
            self.max_rss_kb = max(self.max_rss_kb, _proc_kb("VmRSS"))
            time.sleep(0.01)

    def finish(self) -> tuple[int, int]:
        self.stop.set()
        self.join()
        return self.max_fd, max(self.max_rss_kb, _proc_kb("VmHWM"))


def _pct(xs: list[float], q: float) -> float:
    if not xs:
        return float("nan")
    s = sorted(xs)
    return s[min(len(s) - 1, int(q * len(s)))]


def _write_lines(path: Path, n: int, tag: str = "AAA") -> None:
    with open(path, "w") as fh:
        for i in range(n):
            fh.write(f"{i:06d} {tag} " + LINE[:90] + "\n" if i == n // 2 else LINE)


def setup(root: Path, clients: int) -> None:
    root.mkdir(parents=True, exist_ok=True)
    _write_lines(root / "read.txt", READ_FILE_LINES)
    (root / "tree").mkdir(exist_ok=True)
    for i in range(SEARCH_FILES):
        sub = root / "tree" / f"d{i % 10}"
        sub.mkdir(exist_ok=True)
        (sub / f"f{i}.py").write_text(LINE * 200)
    (root / "tree" / "d9" / "f199.py").write_text(LINE * 199 + "needle_42\n")
    for c in range(clients):
        _write_lines(root / f"edit{c}.txt", EDIT_FILE_LINES)
        (root / f"write{c}.txt").write_text(LINE * 100)


class Client:
    """One agent: private edit/write files, shared read file and tree."""

    def __init__(self, root: Path, cid: int, shared: bool) -> None:
        self.root, self.cid, self.rng = root, cid, random.Random(cid)
        tag = "shared" if shared else cid
        self.edit_path = str(root / f"edit{0 if shared else cid}.txt")
        self.write_path = str(root / f"write{0 if shared else cid}.txt")
        self.edit_digest = Filewright.read(self.edit_path, limit=1)["digest"]
        self.write_digest = Filewright.read(self.write_path, limit=1)["digest"]
        self.tag, self.flip, self.conflicts = tag, True, 0

    def read(self) -> None:
        off = self.rng.randrange(1, READ_FILE_LINES - 2000)
        Filewright.read(str(self.root / "read.txt"), offset=off, limit=2000)

    def search(self) -> None:
        Filewright.search("grep", pattern=r"needle_\d+", path=str(self.root / "tree"))

    def edit(self) -> None:
        old, new = ("AAA", "BBB") if self.flip else ("BBB", "AAA")
        try:
            self.edit_digest = Filewright.edit(
                self.edit_path, old, new, self.edit_digest
            )["digest"]
            self.flip = not self.flip
        except ValueError:  # digest conflict (shared file) or state drift
            self.conflicts += 1
            r = Filewright.read(self.edit_path, limit=1)
            self.edit_digest = r["digest"]
            self.flip = "AAA" in Path(self.edit_path).read_text()

    def write(self) -> None:
        body = LINE * 100 + f"{self.cid}-{self.rng.random()}\n"
        try:
            self.write_digest = Filewright.write(
                self.write_path, body, self.write_digest
            )["digest"]
        except ValueError:
            self.conflicts += 1
            self.write_digest = Filewright.read(self.write_path, limit=1)["digest"]


def _client_loop(root, cid, mix, deadline, shared, start_evt, out):
    cl = Client(root, cid, shared)
    ops = [k for k, w in mix.items() for _ in range(w)]
    rng = random.Random(1000 + cid)
    lat: dict[str, list[float]] = {k: [] for k in mix}
    errors = 0
    start_evt.wait()
    while time.perf_counter() < deadline:
        op = rng.choice(ops)
        t0 = time.perf_counter()
        try:
            getattr(cl, op)()
        except Exception:
            errors += 1
            continue
        lat[op].append((time.perf_counter() - t0) * 1000)
    out.append((lat, errors, cl.conflicts))


def run_threads(root, clients, mix, secs, shared):
    out: list = []
    start = threading.Event()
    deadline = time.perf_counter() + secs + 0.5  # grace for thread start
    ts = [
        threading.Thread(
            target=_client_loop, args=(root, c, mix, deadline, shared, start, out)
        )
        for c in range(clients)
    ]
    for t in ts:
        t.start()
    sampler = Sampler()
    sampler.start()
    t0 = time.perf_counter()
    start.set()
    for t in ts:
        t.join()
    elapsed = time.perf_counter() - t0
    fd, rss = sampler.finish()
    return out, elapsed, fd, rss


def _proc_main(root, cid, mix, secs, shared, ready, go, q):
    out: list = []
    ready.set()
    go.wait()
    deadline = time.perf_counter() + secs
    _client_loop(root, cid, mix, deadline, shared, start_evt_set(), out)
    q.put((out[0], _proc_kb("VmHWM"), _fd_count()))


def start_evt_set():
    e = threading.Event()
    e.set()
    return e


def run_procs(root, clients, mix, secs, shared):
    ctx = mp.get_context("spawn")
    go, q = ctx.Event(), ctx.Queue()
    readys = [ctx.Event() for _ in range(clients)]
    ps = [
        ctx.Process(
            target=_proc_main, args=(root, c, mix, secs, shared, readys[c], go, q)
        )
        for c in range(clients)
    ]
    for p in ps:
        p.start()
    for r in readys:
        r.wait()
    t0 = time.perf_counter()
    go.set()
    res = [q.get() for _ in ps]
    for p in ps:
        p.join()
    elapsed = time.perf_counter() - t0
    out = [r[0] for r in res]
    return out, elapsed, max(r[2] for r in res), max(r[1] for r in res)


def summarize(label, clients, mix_name, out, elapsed, fd, rss_kb):
    rows = []
    merged: dict[str, list[float]] = {}
    errors = conflicts = 0
    for lat, err, conf in out:
        errors += err
        conflicts += conf
        for k, v in lat.items():
            merged.setdefault(k, []).extend(v)
    everything = [x for lat in merged.values() for x in lat]
    for op, v in [*sorted(merged.items()), ("ALL", everything)]:
        rows.append(
            {
                "label": label,
                "mix": mix_name,
                "clients": clients,
                "op": op,
                "n": len(v),
                "p50_ms": round(_pct(v, 0.50), 3),
                "p95_ms": round(_pct(v, 0.95), 3),
                "p99_ms": round(_pct(v, 0.99), 3),
                "ops_s": round(len(v) / elapsed, 1),
                "rss_mib": round(rss_kb / 1024, 1),
                "max_fd": fd,
                "errors": errors,
                "conflicts": conflicts,
            }
        )
    return rows


def cmd_load(a) -> None:
    base = Path(a.dir) if a.dir else Path(tempfile.gettempdir())
    base.mkdir(parents=True, exist_ok=True)
    allrows = []
    hdr = "label,mix,clients,op,n,p50_ms,p95_ms,p99_ms,ops_s,rss_mib,max_fd,errors,conflicts"
    print(hdr)
    for mix_name in a.mix:
        for c in a.clients:
            root = Path(tempfile.mkdtemp(prefix="fwbench-", dir=base))
            try:
                setup(root, c)
                runner = run_procs if a.procs else run_threads
                res = runner(root, c, MIXES[mix_name], a.secs, a.shared)
                for row in summarize(a.label, c, mix_name, *res):
                    allrows.append(row)
                    print(",".join(str(row[k]) for k in hdr.split(",")), flush=True)
            finally:
                shutil.rmtree(root, ignore_errors=True)
    if a.json:
        Path(a.json).write_text(json.dumps(allrows, indent=1))


def _timeit(fn, reps=5):
    best = []
    for _ in range(reps):
        t0 = time.perf_counter()
        fn()
        best.append(time.perf_counter() - t0)
    return statistics.median(best) * 1000


def cmd_micro(a) -> None:
    base = Path(a.dir) if a.dir else Path(tempfile.gettempdir())
    root = Path(tempfile.mkdtemp(prefix="fwmicro-", dir=base))
    try:
        p = root / "big.txt"
        _write_lines(p, 160_000)  # ~16 MiB
        size = p.stat().st_size
        needle = re.compile(rb"needle_\d+")
        print("case,ms,mb_s")

        def row(name, fn):
            ms = _timeit(fn)
            print(f"{name},{ms:.2f},{size / 1e6 / (ms / 1000):.0f}")

        def digest_chunks(n):
            def run():
                h = hashlib.sha256()
                with open(p, "rb", buffering=0) as f:
                    while c := f.read(n):
                        h.update(c)

            return run

        def digest_mmap():
            h = hashlib.sha256()
            with (
                open(p, "rb") as f,
                mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ) as m,
            ):
                h.update(m)

        def scan_buffered(n):
            def run():
                with open(p, "rb", buffering=0) as f:
                    while c := f.read(n):
                        needle.search(c)

            return run

        def scan_mmap():
            with (
                open(p, "rb") as f,
                mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ) as m,
            ):
                needle.search(m)

        for n in (8192, 65536, 262144, 1 << 20):
            row(f"digest_read_{n // 1024}k", digest_chunks(n))
        row("digest_mmap", digest_mmap)
        for n in (8192, 65536, 262144, 1 << 20):
            row(f"scan_read_{n // 1024}k", scan_buffered(n))
        row("scan_mmap", scan_mmap)

        # Window read: first lines of a big file, offset deep inside.
        for off in (1, 150_000):
            row(
                f"filewright_read_window_off{off}",
                lambda off=off: Filewright.read(str(p), offset=off, limit=2000),
            )
        row("filewright_digest_only", lambda: Filewright.read(str(p), digest_only=True))

        # Commit cost: fsync vs not.
        small = root / "small.txt"
        small.write_text(LINE * 100)
        d = Filewright.read(str(small), digest_only=True)["digest"]

        def write_once():
            nonlocal d
            d = Filewright.write(str(small), LINE * 100 + str(time.time()), d)["digest"]

        for _ in range(3):
            write_once()
        ms = _timeit(write_once, 30)
        print(f"write_small_atomic_commit,{ms:.3f},-")
    finally:
        shutil.rmtree(root, ignore_errors=True)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    sub = ap.add_subparsers(dest="cmd", required=True)
    ld = sub.add_parser("load")
    ld.add_argument("--dir")
    ld.add_argument("--clients", type=int, nargs="+", default=[1, 4, 16, 32])
    ld.add_argument("--mix", nargs="+", default=list(MIXES), choices=list(MIXES))
    ld.add_argument("--secs", type=float, default=5.0)
    ld.add_argument("--procs", action="store_true", help="processes, not threads")
    ld.add_argument(
        "--shared", action="store_true", help="all clients hit one edit/write file"
    )
    ld.add_argument("--label", default="run")
    ld.add_argument("--json")
    ld.set_defaults(fn=cmd_load)
    mi = sub.add_parser("micro")
    mi.add_argument("--dir")
    mi.set_defaults(fn=cmd_micro)
    a = ap.parse_args()
    a.fn(a)


if __name__ == "__main__":
    main()

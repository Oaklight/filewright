"""Reproducible benchmark: memory scaling, latency, and throughput.

Proves the engine contract: peak traced memory for ``read``/``edit``/
``write`` stays bounded (flat) as file size grows to 16 MiB, and reports
latency/throughput for context.  Run: ``python bench/bench_engine.py``.
"""

import concurrent.futures
import gc
import os
import tempfile
import time
import tracemalloc

from filewright import Filewright
from filewright.file_ops import FileOps


def _peak(fn):
    gc.collect()
    tracemalloc.start()
    try:
        fn()
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    return peak


def _make(path, total_bytes):
    line = "x" * 99 + "\n"
    with open(path, "w", encoding="utf-8") as fh:
        for _ in range(total_bytes // len(line)):
            fh.write(line)
        fh.write("marker-needle\n")


def bench():
    sizes = [100_000, 1_000_000, 4_000_000, 16_000_000]
    print("op,size_bytes,elapsed_ms,peak_kib,throughput_mb_s")
    for n in sizes:
        with tempfile.TemporaryDirectory() as td:
            p = os.path.join(td, "bench.txt")
            _make(p, n)

            t0 = time.perf_counter()
            peak = _peak(lambda p=p: Filewright.read(p, offset=1, limit=10))
            dt = time.perf_counter() - t0
            print(
                f"read_window,{n},{dt * 1000:.1f},{peak / 1024:.0f},{n / dt / 1e6:.2f}"
            )

            digest = FileOps._digest_file(p)
            t0 = time.perf_counter()
            peak = _peak(
                lambda p=p, digest=digest: FileOps.edit(
                    p, "marker-needle", "marker-value", digest
                )
            )
            dt = time.perf_counter() - t0
            print(f"edit,{n},{dt * 1000:.1f},{peak / 1024:.0f},{n / dt / 1e6:.2f}")

            digest = FileOps._digest_file(p)
            t0 = time.perf_counter()
            peak = _peak(
                lambda p=p, digest=digest: FileOps.write(p, "end\n", digest=digest)
            )
            dt = time.perf_counter() - t0
            print(
                f"write_overwrite,{n},{dt * 1000:.1f},{peak / 1024:.0f},{n / dt / 1e6:.2f}"
            )

    print("op,concurrency,elapsed_ms")
    for c in (1, 4, 8):
        with tempfile.TemporaryDirectory() as td:
            paths = [os.path.join(td, f"f{i}.txt") for i in range(c)]
            for pp in paths:
                Filewright.write(pp, "hello\n")
            t0 = time.perf_counter()
            with concurrent.futures.ThreadPoolExecutor(max_workers=c) as ex:
                list(ex.map(lambda pp: Filewright.read(pp), paths))
            dt = time.perf_counter() - t0
            print(f"read_concurrent,{c},{dt * 1000:.1f}")


if __name__ == "__main__":
    bench()

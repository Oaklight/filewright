"""Reproducible benchmark: RSS/throughput/latency at varied sizes/concurrency."""

import concurrent.futures
import os
import tempfile
import time
import tracemalloc

from filewright import Filewright


def bench():
    sizes = [10_000, 100_000, 1_000_000]
    concurrencies = [1, 4, 8]
    for n in sizes:
        content = ("x" * 80 + "\n") * (n // 81 + 1)
        content = content[:n]
        with tempfile.TemporaryDirectory() as td:
            p = os.path.join(td, "bench.txt")
            Filewright.write(p, content)
            tracemalloc.start()
            t0 = time.perf_counter()
            Filewright.read(p)
            dt = time.perf_counter() - t0
            cur, peak = tracemalloc.get_traced_memory()
            tracemalloc.stop()
            print(
                f"size={n} read latency={dt * 1000:.1f}ms rss_peak={peak / 1024:.0f}KiB throughput={n / dt / 1e6:.2f}MB/s"
            )
    for c in concurrencies:
        with tempfile.TemporaryDirectory() as td:
            paths = [os.path.join(td, f"f{i}.txt") for i in range(c)]
            for pp in paths:
                Filewright.write(pp, "hello\n")
            t0 = time.perf_counter()
            with concurrent.futures.ThreadPoolExecutor(max_workers=c) as ex:
                list(ex.map(lambda pp: Filewright.read(pp), paths))
            dt = time.perf_counter() - t0
            print(f"concurrency={c} latency={dt * 1000:.1f}ms")


if __name__ == "__main__":
    bench()

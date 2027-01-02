"""Cross-process, bounded-memory and lock regressions for PR #2 follow-ups.

Covers: same-digest edits racing across processes, bounded memory scaling
for read/edit/write/grep, fail-fast lock acquisition, bounded thread-lock
registry, short-write safe atomic commits, and schema/architecture pins.
"""

import gc
import hashlib
import multiprocessing
import os
import pathlib
import threading
import tracemalloc

import pytest

from filewright import FileOps, FileReader, Filewright, _io, _locking


def _child_edit(path, old, new, digest, outq):
    try:
        FileOps.edit(path, old, new, digest)
        outq.put("ok")
    except Exception as exc:  # noqa: BLE001
        outq.put(f"err:{exc} cur={FileOps._digest_file(path)} want={digest}")


def test_cross_process_same_digest_only_one_wins(tmp_path):
    p = str(tmp_path / "race.txt")
    pathlib.Path(p).write_text("original\n")
    digest = FileOps._digest_file(p)
    ctx = multiprocessing.get_context("spawn" if os.name == "nt" else "fork")
    outq = ctx.Queue()
    procs = [
        ctx.Process(target=_child_edit, args=(p, "original", val, digest, outq))
        for val in ("v1", "v2")
    ]
    for proc in procs:
        proc.start()
    for proc in procs:
        proc.join(30)
        assert proc.exitcode == 0
    results = [outq.get() for _ in procs]
    assert results.count("ok") == 1
    loser = next(r for r in results if r != "ok")
    assert loser.startswith("err:")
    assert "changed since digest" in loser
    assert pathlib.Path(p).read_text() in ("v1\n", "v2\n")


def _peak_for(fn):
    gc.collect()
    tracemalloc.start()
    try:
        fn()
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    return peak


def _make_text_file(path, total_bytes):
    line = "x" * 99 + "\n"
    repeats = total_bytes // len(line)
    with open(path, "w", encoding="utf-8") as fh:
        for _ in range(repeats):
            fh.write(line)
    return path


def test_read_memory_does_not_scale_with_file_size(tmp_path):
    small = _make_text_file(str(tmp_path / "small.txt"), 200_000)
    large = _make_text_file(str(tmp_path / "large.txt"), 4_000_000)
    limit = 1024 * 1024  # 1 MiB traced peak budget for both sizes
    peak_small = _peak_for(lambda: Filewright.read(small, offset=1, limit=10))
    peak_large = _peak_for(lambda: Filewright.read(large, offset=1, limit=10))
    assert peak_small <= limit
    assert peak_large <= limit
    assert peak_large <= peak_small * 4 + 256 * 1024


def test_edit_and_write_memory_bounded(tmp_path):
    p = _make_text_file(str(tmp_path / "big.txt"), 2_000_000)
    with open(p, "a", encoding="utf-8") as fh:
        fh.write("marker-needle\n")
    digest = FileOps._digest_file(p)
    limit = 1024 * 1024
    peak_edit = _peak_for(
        lambda: FileOps.edit(p, "marker-needle", "marker-value", digest)
    )
    assert peak_edit <= limit
    digest2 = FileOps._digest_file(p)
    peak_write = _peak_for(lambda: FileOps.write(p, "z\n", digest=digest2))
    assert peak_write <= limit * 2  # content argument itself is small
    assert pathlib.Path(p).read_text() == "z\n"


def test_grep_memory_and_huge_line_bounded(tmp_path):
    p = _make_text_file(str(tmp_path / "grep.txt"), 1_000_000)
    with open(p, "a", encoding="utf-8") as fh:
        fh.write("needle " + "x" * 400_000 + "\n")
    limit = 1024 * 1024
    hits: list = []
    peak = _peak_for(
        lambda: hits.extend(
            FileReader.__class__
            and __import__(
                "filewright.file_search", fromlist=["FileSearch"]
            ).FileSearch.grep("needle", str(tmp_path))
        )
    )
    assert peak <= limit * 2
    assert len(hits) == 1
    assert len(hits[0]["content"].encode()) <= FileOps.MAX_LINE_BYTES + 1024


def test_fileops_read_whole_file_capped_but_digest_full(tmp_path):
    p = str(tmp_path / "huge.txt")
    data = ("a" * 99 + "\n") * 30000  # ~3 MB
    pathlib.Path(p).write_text(data)
    result = FileOps.read(p)
    assert len(result["content"].encode()) <= FileOps.MAX_RESULT_BYTES + 4096
    assert result["digest"] == hashlib.sha256(data.encode()).hexdigest()


def test_write_all_handles_short_writes(tmp_path, monkeypatch):
    real_write = os.write
    calls = {"n": 0}

    def short_write(fd, data):
        calls["n"] += 1
        if calls["n"] <= 2:
            return real_write(fd, bytes(data[:1]))
        return real_write(fd, data)

    monkeypatch.setattr(os, "write", short_write)
    p = str(tmp_path / "short.txt")
    FileOps.write(p, "hello world\n")
    assert pathlib.Path(p).read_text() == "hello world\n"
    assert calls["n"] >= 3


def test_atomic_failure_leaves_original_and_no_temp(tmp_path, monkeypatch):
    p = str(tmp_path / "victim.txt")
    pathlib.Path(p).write_text("original\n")
    digest = FileOps._digest_file(p)

    def boom(*a, **k):
        raise OSError("simulated replace failure")

    monkeypatch.setattr(os, "replace", boom)
    with pytest.raises(OSError):
        FileOps.write(p, "replacement\n", digest=digest)
    assert pathlib.Path(p).read_text() == "original\n"
    leftovers = [f.name for f in tmp_path.iterdir() if ".tmp." in f.name]
    assert leftovers == []


def test_thread_lock_registry_is_bounded(tmp_path):
    for i in range(300):
        p = str(tmp_path / f"f{i}.txt")
        pathlib.Path(p).write_text("x\n")
        d = FileOps._digest_file(p)
        FileOps.edit(p, "x", "y", d)
    assert len(_locking._path_locks) == 0


def test_lock_failure_refuses_mutation(tmp_path, monkeypatch):
    p = str(tmp_path / "locked.txt")
    pathlib.Path(p).write_text("original\n")
    digest = FileOps._digest_file(p)

    def deny(path):
        raise _locking.LockError("lock unavailable")

    monkeypatch.setattr(_locking, "_open_lock_file", deny)
    with pytest.raises(_locking.LockError):
        FileOps.edit(p, "original", "changed", digest)
    assert pathlib.Path(p).read_text() == "original\n"


def test_foreign_flock_blocks_cooperating_writer(tmp_path):
    if os.name == "nt":
        pytest.skip("POSIX flock semantics")
    import fcntl

    p = str(tmp_path / "held.txt")
    pathlib.Path(p).write_text("v1\n")
    digest = FileOps._digest_file(p)
    _locking._lock_directory()
    lock_file = _locking._lock_path(p)
    fd = os.open(lock_file, os.O_CREAT | os.O_RDWR, 0o600)
    fcntl.flock(fd, fcntl.LOCK_EX)
    outcome: list[str] = []

    def attempt():
        try:
            FileOps.edit(p, "v1", "v2", digest)
            outcome.append("ok")
        except Exception as exc:  # noqa: BLE001
            outcome.append(f"err:{exc}")

    thread = threading.Thread(target=attempt)
    thread.start()
    thread.join(0.6)
    blocked = thread.is_alive()
    fcntl.flock(fd, fcntl.LOCK_UN)
    os.close(fd)
    thread.join(10)
    assert blocked
    assert outcome == ["ok"]
    assert pathlib.Path(p).read_text() == "v2\n"


def test_delete_digest_checked_under_lock(tmp_path, monkeypatch):
    p = str(tmp_path / "del.txt")
    pathlib.Path(p).write_text("keep\n")
    stale = hashlib.sha256(b"other\n").hexdigest()
    result = FileOps.apply_patch([{"path": p, "action": "delete", "digest": stale}])
    assert result["results"][0]["status"] == "error"
    assert pathlib.Path(p).exists()


def test_six_tool_schemas_unchanged():
    from toolregistry import ToolRegistry

    registry = ToolRegistry(name="filewright")
    registry.register(Filewright, namespace="filewright")
    schemas = registry.get_schemas()
    by_name = {s["function"]["name"]: s["function"] for s in schemas}
    assert set(by_name) == {
        f"filewright-{n}" for n in ("read", "write", "edit", "search", "info", "manage")
    }
    params = {
        name: sorted(fn.get("parameters", {}).get("properties", {}))
        for name, fn in by_name.items()
    }
    assert params["filewright-read"] == sorted(
        [
            "path",
            "offset",
            "limit",
            "format",
            "digest_only",
            "line_numbers",
            "max_size",
            "max_bytes",
        ]
    )
    assert params["filewright-write"] == sorted(
        ["path", "content", "digest", "mode", "offset", "sha256"]
    )
    assert params["filewright-edit"] == sorted(
        [
            "path",
            "old_string",
            "new_string",
            "digest",
            "replace_all",
            "start_line",
            "edits",
        ]
    )
    assert by_name["filewright-search"]["parameters"]["required"] == ["mode"]
    assert by_name["filewright-manage"]["parameters"]["required"] == ["action", "path"]
    # Deferred legacy classes must not leak into the registered surface.
    assert len(schemas) == 6


def test_architecture_owners():
    import inspect

    import filewright.file_ops as ops
    import filewright.tools as tools_mod

    # tools.py is a thin facade: no IO implementation lives there.
    src = inspect.getsource(tools_mod)
    for forbidden in (
        "open(",
        "TextStream",
        "iter_lines",
        "_HashingReader",
        "os.write",
    ):
        assert forbidden not in src, forbidden
    # Text window implementation lives in FileReader, not FileOps/tools.
    assert hasattr(FileReader, "read_text_window")
    assert hasattr(FileReader, "read_dispatch")
    assert "_read_text" not in dir(tools_mod)
    # Shared primitives exist exactly once.
    assert callable(_io.digest_file)
    assert _io.digest_file(str(pathlib.Path(ops.__file__)))
    assert hasattr(_locking, "path_locks")
    # Legacy public API surface intact.
    for name in (
        "read",
        "edit",
        "write",
        "apply_patch",
        "stat",
        "read_chunk",
        "write_chunk",
        "copy",
        "move",
        "delete",
    ):
        assert callable(getattr(FileOps, name)), name
    for name in ("read", "read_pdf", "read_notebook", "read_image"):
        assert callable(getattr(FileReader, name)), name


def test_append_preserves_encoding_without_full_decode(tmp_path):
    p = tmp_path / "u16.txt"
    bom = b"\xff\xfe"
    p.write_bytes(bom + "line1\r\n".encode("utf-16-le"))
    digest = FileOps.read(str(p))["digest"]
    FileOps.write(str(p), "line2\n", digest=digest, mode="append")
    raw = p.read_bytes()
    assert raw.startswith(bom)
    assert raw[len(bom) :].decode("utf-16-le") == "line1\r\nline2\n"

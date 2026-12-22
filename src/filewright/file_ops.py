"""Atomic file operations toolkit for LLM agents.

``FileOps`` owns every mutation and its lifecycle (text read/write/edit,
batch patch, chunked transfer, copy/move/delete).  All byte-level work is
delegated to :mod:`filewright._io` (buffering, encoding, hashing, atomic
commit) and all coordination to :mod:`filewright._locking` (bounded thread
locks plus fail-fast process locks).  ``FileReader`` owns reads; this module
keeps its legacy read methods as thin delegations to that owner.
"""

import base64
import contextlib
import hashlib
import os
import shutil
import stat
from collections import deque
from pathlib import Path
from typing import Any, Literal, TypedDict

try:
    from filewright._path.policy import enforcePolicy  # type: ignore[import-not-found]
except ImportError:

    def enforcePolicy(path, **kw):  # type: ignore[no-redef]
        return


# Guards/path-resolve are optional (not yet committed in all branches); fall back to no-op
try:
    from filewright._path.guards import (
        assertNotProtected,  # type: ignore[import-not-found]
    )
except ImportError:

    def assertNotProtected(_p: str, **_kw: object) -> None:  # type: ignore[no-redef]
        return


try:
    from filewright._path.resolve import (
        resolveDeepestExistingAncestor,  # type: ignore[import-not-found]
    )
except ImportError:

    def resolveDeepestExistingAncestor(p: str) -> str:  # type: ignore[no-redef]
        return os.path.abspath(p)


from filewright._metadata import ToolTag, tool_metadata

from . import _io
from ._io import (
    AtomicTemp,
    LineEndingStats,
    TextStream,
    atomic_write_bytes,
    base_codec,
    cap_bytes,
    copy_streaming,
    digest_bytes,
    digest_file,
    iter_lines,
    normalized_chunks,
    strip_eol,
    truncate_line_bytes,
    write_all,
)
from ._locking import (  # noqa: F401 - legacy re-exports
    LockError,
    canonical_key,
    path_lock,
    path_locks,
)

# Legacy names retained for importers of the previous lock implementation.
__all_locking__ = (path_lock, path_locks)


class _BoundedLockCompatibilityAdapter:
    """Expose the legacy ``_FileLock``/``_path_lock`` names over _locking.

    Kept only so private-name users keep working; new code uses
    :func:`filewright._locking.path_lock`.
    """

    def __init__(self, *args: object, **kwargs: object) -> None:
        raise TypeError("Use filewright._locking.path_lock instead")


FileLock = _BoundedLockCompatibilityAdapter  # legacy private alias target


def _file_lock_cm(path: str):  # legacy ``_FileLock`` semantics, now fail-fast
    return path_lock(path)


class _FileLockCompat:
    def __init__(self, path: str):
        self._cm = path_lock(path)

    def __enter__(self):
        self._cm.__enter__()
        return self

    def __exit__(self, *exc: object) -> None:
        self._cm.__exit__(*exc)


_FileLock = _FileLockCompat


def _path_lock(path: str):  # noqa: ANN202 - legacy helper returning the CM
    return path_lock(path)


# Device files that would hang or produce infinite output.
# Checked by path string only — no I/O — so safe devices like /dev/null stay allowed.
_BLOCKED_DEVICE_PATHS: frozenset[str] = frozenset(
    {
        "/dev/zero",
        "/dev/random",
        "/dev/urandom",
        "/dev/full",
        "/dev/stdin",
        "/dev/tty",
        "/dev/console",
        "/dev/stdout",
        "/dev/stderr",
        "/dev/fd/0",
        "/dev/fd/1",
        "/dev/fd/2",
    }
)

_BINARY_EXTENSIONS: frozenset[str] = frozenset(
    {
        ".zip",
        ".tar",
        ".gz",
        ".tgz",
        ".bz2",
        ".xz",
        ".7z",
        ".rar",
        ".exe",
        ".dll",
        ".so",
        ".dylib",
        ".o",
        ".a",
        ".pyc",
        ".pyo",
        ".class",
        ".jar",
        ".war",
        ".ear",
        ".bin",
        ".dat",
        ".db",
        ".sqlite",
        ".sqlite3",
        ".mp3",
        ".mp4",
        ".avi",
        ".mov",
        ".mkv",
        ".flv",
        ".wav",
        ".ogg",
        ".ico",
        ".woff",
        ".woff2",
        ".ttf",
        ".otf",
        ".eot",
    }
)

# Allowlist: FileOps/FileReader own handlers for these extensions.
_BINARY_ALLOWLIST_EXTS: frozenset[str] = frozenset(
    {
        ".pdf",
        ".ipynb",
        ".png",
        ".jpg",
        ".jpeg",
        ".gif",
        ".webp",
        ".svg",
        ".svgz",
    }
)


class ReadResult(TypedDict, total=False):
    """Result of ``FileOps.read``."""

    digest: str
    is_symlink: bool
    real_path: str
    content: str


class EditResult(TypedDict, total=False):
    """Result of ``FileOps.edit``."""

    diff: str
    digest: str


class WriteResult(TypedDict, total=False):
    """Result of ``FileOps.write``."""

    digest: str


class EditItem(TypedDict, total=False):
    path: str
    action: str
    old_string: str | None
    new_string: str | None
    move_path: str | None
    digest: str | None


class ApplyPatchResult(TypedDict, total=False):
    results: list[dict[str, Any]]
    diff: str
    error: str


_LITERAL_DIGEST_ERROR = "File changed since digest was issued; read it again"


def _count_lines(chunks) -> int:  # type: ignore[no-untyped-def]
    n = 0
    pending_cr = False
    for chunk in chunks:
        if pending_cr:
            n += 1
            pending_cr = False
            if chunk.startswith("\n"):
                chunk = chunk[1:]
        if chunk.endswith("\r"):
            pending_cr = True
            chunk = chunk[:-1]
        n += chunk.count("\n") + chunk.count("\r")
    if pending_cr:
        n += 1
    return n


class _DiffBuilder:
    """Bounded unified-diff context for one streaming replacement."""

    MAX_HUNK_LINES = 64

    def __init__(self, path: str):
        self.path = path
        self.before: deque[str] = deque(maxlen=3)
        self.after: deque[str] = deque(maxlen=3)
        self.before_start = 0
        self.old_start = 0
        self.old_count = 0
        self.new_count = 0
        self.old_lines: list[str] = []
        self.new_lines: list[str] = []
        self.started = False
        self.finished = False
        self.overflow = False

    def _note_overflow(self) -> None:
        if not self.overflow:
            self.overflow = True

    def begin(self, line_no: int) -> None:
        self.started = True
        self.before_start = max(1, line_no - 3)
        self.old_start = line_no

    def feed_before(self, line: str) -> None:
        if not self.started:
            self.before.append(strip_eol(line))

    def feed_old(self, line: str) -> None:
        self.old_count += 1
        if len(self.old_lines) < self.MAX_HUNK_LINES:
            self.old_lines.append(strip_eol(line))
        else:
            self._note_overflow()

    def feed_new(self, line: str) -> None:
        self.new_count += 1
        if len(self.new_lines) < self.MAX_HUNK_LINES:
            self.new_lines.append(strip_eol(line))
        else:
            self._note_overflow()

    def feed_after(self, line: str) -> None:
        if len(self.after) < 3:
            self.after.append(strip_eol(line))

    def finish(self) -> str:
        if not self.started:
            return ""
        self.finished = True
        new_start = max(1, self.before_start)
        old_span = len(self.before) + self.old_count + len(self.after)
        new_span = len(self.before) + self.new_count + len(self.after)
        parts = [
            f"--- a/{self.path}",
            f"+++ b/{self.path}",
            f"@@ -{self.before_start},{old_span} +{new_start},{new_span} @@",
        ]
        parts.extend(" " + line for line in self.before)
        for line in self.old_lines:
            parts.append("-" + truncate_line_bytes(line))
        for line in self.new_lines:
            parts.append("+" + truncate_line_bytes(line))
        parts.extend(" " + line for line in self.after)
        if self.overflow:
            parts.append("... [hunk truncated]")
        return cap_bytes("\n".join(parts))


class _TextPass:
    """Two-pass streaming text transaction shared by edit/write/apply_patch.

    ``scan`` hashes and measures the file without retaining content (apart
    from bounded match candidates).  ``transform`` streams the replacement
    into an :class:`AtomicTemp` inside the same lock, hashing the output as
    it goes, so the returned digest never requires a re-read.
    """

    @staticmethod
    def scan(path: str, old_n: str | None, *, need_match: bool) -> dict[str, Any]:
        stats = LineEndingStats()
        info: dict[str, Any] = {
            "encoding": "utf-8",
            "bom": b"",
            "digest": None,
            "eol": "\n",
            "count": 0,
            "keep": None,  # "all" | "first" | {"pos": int}
            "first_pos": None,
            "first_line": 0,
            "matches": None,
            "line_count": 0,
        }
        with TextStream(path) as stream:
            info["encoding"] = stream.encoding
            info["bom"] = stream.bom
            if need_match:
                tail = ""
                line_no = 1
                pos = 0

                def _counted(gen):  # feed EOL stats from raw (pre-normalised) text
                    for piece in gen:
                        stats.feed(piece)
                        yield piece

                for chunk in normalized_chunks(_counted(stream.chunks())):
                    joined = tail + chunk
                    start = 0
                    while True:
                        idx = joined.find(old_n, start)  # type: ignore[arg-type]
                        if idx == -1:
                            break
                        absolute = pos - len(tail) + idx
                        line_at = line_no - tail.count("\n") + joined[:idx].count("\n")
                        if info["first_pos"] is None:
                            info["first_pos"] = absolute
                            info["first_line"] = line_at
                        info["count"] += 1
                        start = idx + len(old_n)  # type: ignore[arg-type]
                    line_no += chunk.count("\n")
                    holdback = max(0, len(old_n) - 1) if old_n else 0  # type: ignore[arg-type]
                    tail = joined[-holdback:] if holdback else ""
                    pos += len(chunk)
            else:
                for chunk in stream.chunks():
                    stats.feed(chunk)
            info["digest"] = stream.digest
        stats.finish()
        info["eol"] = stats.dominant
        return info

    @staticmethod
    def _encode_chunk(text: str, encoding: str, eol: str) -> bytes:
        if eol == "\r\n":
            text = text.replace("\n", "\r\n")
        return text.encode(base_codec(encoding))

    @staticmethod
    def transform(
        path: str,
        *,
        encoding: str,
        bom: bytes,
        eol: str,
        mode: str,
        old_n: str | None = None,
        new_n: str | None = None,
        replace_pos: int | None = None,
        replacement_override_lines: list[str] | None = None,
        expected_digest: str | None = None,
        count_lines: bool = False,
    ) -> tuple[str, str, int]:
        """Stream *path* through a replacement into an atomic temp file.

        mode: ``copy`` (verbatim, no normalisation), ``replace`` (normalise
        EOL then replace), or ``override`` (write only the override text,
        used for full-content update in apply_patch).
        Returns ``(new_digest, diff, total_new_lines)``.
        """
        hasher = hashlib.sha256()
        diff = _DiffBuilder(path)
        total_new = 0
        new_line_no = 1
        with AtomicTemp(path) as tmp:

            def emit_text(piece: str, *, is_new: bool = False) -> None:
                nonlocal total_new, new_line_no
                if not piece:
                    return
                raw = _TextPass._encode_chunk(piece, encoding, eol)
                hasher.update(raw)
                tmp.write(raw)
                for _ in iter_lines([piece], None):
                    total_new += 1

            def emit_bytes(raw: bytes) -> None:
                hasher.update(raw)
                tmp.write(raw)

            if bom:
                emit_bytes(bom)

            if mode == "override":
                # Unused: full-content updates are written by apply_patch
                # directly.  Kept out of the streaming path on purpose.
                raise ValueError("override mode is handled by apply_patch")

            if mode == "copy":
                with open(path, "rb", buffering=0) as fin:
                    first = True
                    while chunk := fin.read(_io.CHUNK_SIZE):
                        if first and bom and chunk.startswith(bom):
                            chunk = chunk[len(bom) :]
                            first = False
                            if not chunk:
                                continue
                        emit_bytes(chunk)
                    stats_n = 0
                # count lines streamed above
                with TextStream(path) as ts:
                    stats_n = _count_lines(normalized_chunks(ts.chunks(16384)))
                tmp.commit()
                return hasher.hexdigest(), "", stats_n

            # mode == "replace"
            assert old_n is not None and new_n is not None
            keep_all = replace_pos is None
            done_single = False
            tail = ""
            absolute_pos = 0
            cur_line = 1
            replaced_at_line: int | None = None
            with TextStream(path) as stream:
                for chunk in normalized_chunks(stream.chunks()):
                    joined = tail + chunk
                    start = 0
                    piece_start = 0
                    while True:
                        idx = joined.find(old_n, start)
                        if idx == -1:
                            break
                        match_abs = absolute_pos - len(tail) + idx
                        do_replace = keep_all or (
                            not done_single and match_abs == replace_pos
                        )
                        if do_replace and replaced_at_line is None:
                            replaced_at_line = (
                                cur_line - tail.count("\n") + joined[:idx].count("\n")
                            )
                            diff.begin(replaced_at_line)
                        before_text = joined[piece_start:idx]
                        if before_text:
                            if (
                                diff.started
                                and not diff.finished
                                and replaced_at_line is not None
                                and not do_replace
                            ):
                                for ln in iter_lines([before_text], None):
                                    diff.feed_old(ln)
                            elif not diff.started:
                                for ln in iter_lines([before_text], None):
                                    diff.feed_before(ln)
                            emit_text(before_text)
                            cur_line += before_text.count("\n")
                        if do_replace:
                            match_text = joined[idx : idx + len(old_n)]
                            for ln in iter_lines([match_text], None):
                                diff.feed_old(ln)
                            emit_text(new_n, is_new=True)
                            for ln in iter_lines([new_n], None):
                                diff.feed_new(ln)
                            if not keep_all:
                                done_single = True
                        else:
                            emit_text(old_n)
                            if diff.started and not diff.finished:
                                for ln in iter_lines([old_n], None):
                                    diff.feed_old(ln)
                        start = idx + len(old_n)
                        piece_start = start
                        # continue scanning within joined
                    rest = joined[piece_start:]
                    holdback = max(0, len(old_n) - 1)
                    emit_upto = rest[: len(rest) - holdback] if holdback else rest
                    tail = rest[len(rest) - holdback :] if holdback else ""
                    if emit_upto:
                        if not diff.started:
                            for ln in iter_lines([emit_upto], None):
                                diff.feed_before(ln)
                        if (
                            diff.started
                            and not diff.finished
                            and replaced_at_line is not None
                        ):
                            for ln in iter_lines([emit_upto], None):
                                diff.feed_after(ln)
                        emit_text(emit_upto)
                        cur_line += emit_upto.count("\n")
                    absolute_pos += len(chunk)
                # flush tail
                if tail:
                    if not diff.started:
                        for ln in iter_lines([tail], None):
                            diff.feed_before(ln)
                    elif diff.started and not diff.finished:
                        for ln in iter_lines([tail], None):
                            diff.feed_after(ln)
                    emit_text(tail)
                    cur_line += tail.count("\n")
            diff_text = diff.finish()
            tmp.commit()
        return hasher.hexdigest(), diff_text, total_new


def _guarded_path(path: str, *, must_not_be_symlink: bool = True) -> None:
    if must_not_be_symlink:
        FileOps._assert_not_symlink(path)
    try:
        assertNotProtected(
            path if os.path.exists(path) else resolveDeepestExistingAncestor(path)
        )
    except PermissionError:
        raise
    except Exception:
        pass


def _require_digest(path: str, digest: str | None) -> None:
    if digest is None:
        raise ValueError(
            f"digest is required for existing file: {path}. "
            "Call read(path) first and pass the returned digest."
        )


class FileOps:
    """Core file operations with read/edit/write safety semantics."""

    MAX_RESULT_BYTES = _io.MAX_RESULT_BYTES
    MAX_LINE_BYTES = _io.MAX_LINE_BYTES

    # ======================
    #  Internal Helpers (legacy names delegate to _io/_locking/FileReader)
    # ======================

    @staticmethod
    def _detect_encoding(raw: bytes) -> tuple[str, bytes]:
        """Detect file encoding from BOM bytes (delegates to ``_io``)."""
        return (
            _io.detect_encoding(raw[:4]) if len(raw) >= 4 else _io.detect_encoding(raw)
        )

    @staticmethod
    def _detect_line_ending(text: str) -> str:
        return _io.detect_line_ending(text)

    @staticmethod
    def _real_path(path: str) -> str:
        """Return absolute real path."""
        return os.path.realpath(os.path.abspath(path))

    @staticmethod
    def _digest(raw: bytes) -> str:
        """Return SHA-256 digest for *raw* bytes."""
        return digest_bytes(raw)

    @staticmethod
    def _digest_file(path: str, buf_size: int = _io.CHUNK_SIZE) -> str:
        """Return SHA-256 digest by streaming the file."""
        return digest_file(path, buf_size)

    @staticmethod
    def _file_sha256(path: str) -> str:
        return digest_file(path)

    @staticmethod
    def _chunk_sha256(data: bytes) -> str:
        return digest_bytes(data)

    @staticmethod
    def _read_raw(path: str) -> bytes:
        """Read a whole file. Legacy only; new code streams via ``_io``.

        Retained for API compatibility.  Callers that need bounded memory
        must use the streaming helpers in ``_io`` instead.
        """
        with open(path, "rb") as f:
            return f.read()

    @staticmethod
    def _decode(raw: bytes) -> tuple[str, str, bytes]:
        """Decode raw bytes preserving encoding metadata (legacy helper)."""
        return _io.decode_bytes(raw)

    @staticmethod
    def _is_blocked_device(path: str) -> bool:
        """Return True if *path* is a known blocking/infinite device file."""
        return path in _BLOCKED_DEVICE_PATHS or (
            path.startswith("/proc/") and path.endswith(("/fd/0", "/fd/1", "/fd/2"))
        )

    @staticmethod
    def _is_binary_path(path: str) -> bool:
        """Return True if extension looks binary and is not in the allowlist."""
        ext = Path(path).suffix.lower()
        if not ext:
            return False
        if ext in _BINARY_ALLOWLIST_EXTS:
            return False
        return ext in _BINARY_EXTENSIONS

    @staticmethod
    def _safe_resolve(path: str) -> tuple[str, bool, bool]:
        """Resolve path safely, handling UNC/FIFO/device edge cases."""
        if path.startswith("//") or path.startswith("\\\\"):
            return (path, False, False)
        try:
            st = os.lstat(path)
            mode = st.st_mode
            if (
                stat.S_ISFIFO(mode)
                or stat.S_ISSOCK(mode)
                or stat.S_ISCHR(mode)
                or stat.S_ISBLK(mode)
            ):
                return (path, False, False)
            resolved = os.path.realpath(path)
            return (resolved, resolved != path, True)
        except OSError:
            return (path, False, False)

    @staticmethod
    def _read_with_metadata(path: str) -> dict:
        """Single-I/O read returning encoding/BOM/line-ending/content/raw.

        Legacy compatibility: unlike the streaming readers this retains the
        whole file, exactly as the original implementation did.
        """
        raw = FileOps._read_raw(path)
        if len(raw) == 0:
            return {
                "raw": raw,
                "text": "",
                "content": "",
                "encoding": "utf-8",
                "bom": b"",
                "line_ending": "\n",
                "is_symlink": os.path.islink(path),
                "real_path": FileOps._real_path(path),
            }
        text, encoding, bom = FileOps._decode(raw)
        line_ending = FileOps._detect_line_ending(text)
        content = text.replace("\r\n", "\n")
        return {
            "raw": raw,
            "text": text,
            "content": content,
            "encoding": encoding,
            "bom": bom,
            "line_ending": line_ending,
            "is_symlink": os.path.islink(path),
            "real_path": FileOps._real_path(path),
        }

    @staticmethod
    def _assert_not_symlink(path: str) -> None:
        """Reject writes through symlinks (leaf + parent components)."""
        if os.path.islink(path):
            raise ValueError(
                f"Refusing to write through symlink: {path}. "
                "Resolve the symlink and pass the real target path explicitly."
            )
        parent = os.path.dirname(os.path.abspath(path))
        cur = parent
        while True:
            if os.path.exists(cur) and os.path.islink(cur):
                raise ValueError(
                    f"Refusing to write through symlinked parent: {cur} "
                    f"(from {path}). Resolve the symlink and pass the real target path."
                )
            nxt = os.path.dirname(cur)
            if nxt == cur:
                break
            cur = nxt

    @staticmethod
    def _assert_digest(path: str, digest: str | None, raw: bytes) -> None:
        """Require and verify digest for existing file modifications."""
        if digest is None:
            raise ValueError(
                f"digest is required for existing file: {path}. "
                "Call read(path) first and pass the returned digest."
            )
        if digest != FileOps._digest(raw):
            raise ValueError(_LITERAL_DIGEST_ERROR)

    @staticmethod
    def _assert_digest_current(path: str, digest: str) -> None:
        if digest != digest_file(path):
            raise ValueError(_LITERAL_DIGEST_ERROR)

    # ---- Bounded output helpers (delegate to _io) ----

    @staticmethod
    def _truncate_line_bytes(line: str, cap: int | None = None) -> str:
        return truncate_line_bytes(line, cap or FileOps.MAX_LINE_BYTES)

    @staticmethod
    def _cap_bytes(text: str, cap: int | None = None) -> str:
        return cap_bytes(text, cap or FileOps.MAX_RESULT_BYTES)

    DIFF_CAP = 4000
    _TRUNCATE_MARKER = "\n... [diff truncated, showing first {cap} chars] ..."

    @staticmethod
    def _cap_diff(diff: str, cap: int = DIFF_CAP) -> str:
        if len(diff) <= cap:
            return diff
        return diff[:cap] + FileOps._TRUNCATE_MARKER.format(cap=cap)

    @staticmethod
    def _make_patch_diff(path: str, old: str, new: str) -> str:
        """Bounded unified diff for small in-memory texts (legacy helper)."""
        old_lines = old.splitlines()[:512]
        new_lines = new.splitlines()[:512]
        if len(old.splitlines()) > 512 or len(new.splitlines()) > 512:
            return cap_bytes(
                f"--- a/{path}\n+++ b/{path}\n... [diff truncated: large file]"
            )
        import difflib

        raw = "\n".join(
            difflib.unified_diff(
                old_lines,
                new_lines,
                fromfile=f"a/{path}",
                tofile=f"b/{path}",
                lineterm="",
            )
        )
        return FileOps._cap_diff(raw) if len(raw) > FileOps.DIFF_CAP else raw

    @staticmethod
    def _make_diff(ours: str, theirs: str) -> str:
        """Generate unified diff text between two strings (bounded)."""
        import difflib

        return cap_bytes(
            "\n".join(
                difflib.unified_diff(
                    ours.splitlines()[:512], theirs.splitlines()[:512], lineterm=""
                )
            )
        )

    @staticmethod
    def _make_git_conflict(ours: str, theirs: str) -> str:
        """Generate git merge conflict marker text between two strings."""
        return f"<<<<<<< HEAD\n{ours}\n=======\n{theirs}\n>>>>>>> incoming\n"

    # ======================
    #  Atomic commit primitives (legacy names)
    # ======================

    @staticmethod
    def _atomic_write(path: str, data: bytes) -> None:
        """Atomically replace *path* with *data*; raises on failure (no fallback)."""
        atomic_write_bytes(path, data)

    @staticmethod
    def _atomic_write_guarded(
        path: str, data: bytes, expected_digest: str | None = None
    ) -> None:
        """Atomic write with digest re-check and commit in one critical section."""
        with path_lock(path):
            if expected_digest is not None and os.path.exists(path):
                FileOps._assert_digest_current(path, expected_digest)
            atomic_write_bytes(path, data)

    @staticmethod
    def _streaming_replace(
        path: str,
        old_str: str,
        new_str: str,
        digest: str,
        replace_all: bool = False,
        start_line: int | None = None,
    ) -> tuple[str, str]:
        """Streaming edit: two bounded-memory passes under one lock.

        Pass 1 hashes the file for digest validation and locates the match
        (count plus the position nearest ``start_line``).  Pass 2 streams the
        replacement into an ``AtomicTemp`` while hashing the output, so no
        full copy of the file, the new content, or the diff is ever built.
        Returns ``(diff, new_digest)``.
        """
        old_n = old_str.replace("\r\n", "\n")
        new_n = new_str.replace("\r\n", "\n")
        _require_digest(path, digest)
        with path_locks(path):
            scan = _TextPass.scan(path, old_n, need_match=True)
            FileOps._assert_digest_current(path, digest) if scan[
                "digest"
            ] != digest else None
            if scan["digest"] != digest:
                raise ValueError(_LITERAL_DIGEST_ERROR)
            count = scan["count"]
            if count == 0:
                raise ValueError("old_string not found in file")
            if count == 1:
                replace_pos: int | None = scan["first_pos"]
            elif replace_all:
                replace_pos = None
            elif start_line is not None:
                # Re-scan only for the position nearest start_line.  Positions
                # are character offsets in normalised text; track the nearest
                # line during this bounded second scan.
                replace_pos = FileOps._find_nearest(path, old_n, start_line)
            else:
                raise ValueError(
                    f"old_string found {count} times; use replace_all or start_line"
                )
            new_digest, diff, _lines = _TextPass.transform(
                path,
                encoding=scan["encoding"],
                bom=scan["bom"],
                eol=scan["eol"],
                mode="replace",
                old_n=old_n,
                new_n=new_n,
                replace_pos=replace_pos,
                expected_digest=digest,
            )
            # transform commits under the same lock; verify digest chain.
            if digest_file(path) != new_digest:  # pragma: no cover - defensive
                raise RuntimeError("post-commit digest verification failed")
            return FileOps._cap_diff(diff), new_digest

    @staticmethod
    def _find_nearest(path: str, old_n: str, start_line: int) -> int:
        best: int | None = None
        best_distance: int | None = None
        tail = ""
        line_no = 1
        pos = 0
        with TextStream(path) as stream:
            for chunk in normalized_chunks(stream.chunks()):
                joined = tail + chunk
                start = 0
                while True:
                    idx = joined.find(old_n, start)
                    if idx == -1:
                        break
                    line_at = line_no - tail.count("\n") + joined[:idx].count("\n")
                    distance = abs(line_at - start_line)
                    if best_distance is None or distance < best_distance:
                        best_distance = distance
                        best = pos - len(tail) + idx
                    start = idx + len(old_n)
                line_no += chunk.count("\n")
                holdback = max(0, len(old_n) - 1)
                tail = joined[-holdback:] if holdback else ""
                pos += len(chunk)
        assert best is not None
        return best

    # ======================
    #  Public Tools
    # ======================

    @staticmethod
    @tool_metadata(
        tags={ToolTag.READ_ONLY, ToolTag.FILE_SYSTEM},
        read_only_hint=True,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=False,
        title="Read File",
        extra={
            "output_schema": {
                "type": "object",
                "properties": {
                    "digest": {"type": "string"},
                    "is_symlink": {"type": "boolean"},
                    "real_path": {"type": "string"},
                    "content": {"type": "string"},
                },
                "additionalProperties": True,
            }
        },
    )
    def read(
        path: str,
        digest_only: bool = False,
        offset: int | None = None,
        limit: int | None = None,
    ) -> ReadResult:
        """Read a text file and return its digest for safe edits/writes.

        Delegates to ``FileReader.read_text_window`` so legacy and facade
        reads share one streaming implementation.  Without ``offset``/
        ``limit`` the whole file is returned but byte assembly stops at
        ``MAX_RESULT_BYTES``; the digest always covers the entire file.

        Args:
            path: File path to read.
            digest_only: If True, return only metadata (digest, is_symlink,
                real_path) without file content.
            offset: 1-indexed start line. ``content`` then contains only the
                requested slice; ``digest`` and ``real_path`` still reflect
                the full file.
            limit: Max lines to return, counted from ``offset`` (or line 1).

        Returns:
            Dict with ``digest``, ``is_symlink``, ``real_path``, and
            (unless ``digest_only``) ``content``.
        """
        from filewright.file_reader import FileReader

        if FileOps._is_blocked_device(path):
            raise ValueError(
                f"Refusing to read blocked device file: {path}. "
                "This device would block or produce infinite output."
            )
        if FileOps._is_binary_path(path):
            ext = Path(path).suffix.lower()
            raise ValueError(
                f"Refusing to read binary file: {path} ({ext}). "
                "Use FileReader.read_image / read_pdf / read_notebook for those formats."
            )
        if digest_only:
            return ReadResult(
                digest=digest_file(path),
                is_symlink=os.path.islink(path),
                real_path=FileOps._real_path(path),
            )
        window = FileReader.read_text_window(
            path, offset or 1, limit, line_numbers=False
        )
        content = window["content"]
        if offset is not None or limit is not None:
            # Legacy FileOps.read normalised EOLs and re-joined the slice,
            # dropping the trailing newline; preserve that exact behaviour.
            content = content.replace("\r\n", "\n")
            if content.endswith("\n"):
                content = content[:-1]
        return ReadResult(
            digest=window["digest"],
            is_symlink=os.path.islink(path),
            real_path=FileOps._real_path(path),
            content=content,
        )

    @staticmethod
    @tool_metadata(
        tags={ToolTag.DESTRUCTIVE, ToolTag.FILE_SYSTEM},
        read_only_hint=False,
        destructive_hint=True,
        idempotent_hint=False,
        open_world_hint=False,
        title="Edit File",
        extra={
            "output_schema": {
                "type": "object",
                "properties": {
                    "diff": {"type": "string"},
                    "digest": {"type": "string"},
                },
                "additionalProperties": True,
            }
        },
    )
    def edit(
        path: str,
        old_string: str,
        new_string: str,
        digest: str,
        replace_all: bool = False,
        start_line: int | None = None,
    ) -> EditResult:
        """Replace exact string in file.

        Args:
            path: Absolute path to file.
            old_string: Exact text to find. Must not be empty.
            new_string: Replacement text (must differ from old_string).
            digest: SHA-256 digest returned by ``read(path)``.
            replace_all: Replace all occurrences instead of just one.
            start_line: Optional 1-based line number hint for disambiguation.

        Returns:
            Dict with ``diff`` and updated ``digest``.
        """
        if not old_string:
            raise ValueError("old_string must not be empty")
        if old_string == new_string:
            raise ValueError("old_string and new_string are identical")
        _guarded_path(path)
        diff_output, new_digest = FileOps._streaming_replace(
            path, old_string, new_string, digest, replace_all, start_line
        )
        return EditResult(diff=diff_output, digest=new_digest)

    @staticmethod
    @tool_metadata(
        tags={ToolTag.DESTRUCTIVE, ToolTag.FILE_SYSTEM},
        read_only_hint=False,
        destructive_hint=True,
        idempotent_hint=True,
        open_world_hint=False,
        title="Write File",
        extra={
            "output_schema": {
                "type": "object",
                "properties": {"digest": {"type": "string"}},
                "additionalProperties": True,
            }
        },
    )
    def write(
        path: str,
        content: str,
        digest: str | None = None,
        mode: Literal["overwrite", "append"] = "overwrite",
    ) -> WriteResult:
        """Write content to a file.

        Existing files require a digest from ``read(path)``.  New files can be
        created without a digest.  ``mode=\"append\"`` appends content without
        requiring the caller to provide the full original file content.

        Digest validation, encoding sniffing, and the atomic commit all run
        inside one per-path critical section.
        """
        if mode not in {"overwrite", "append"}:
            raise ValueError('mode must be "overwrite" or "append"')
        _guarded_path(path)
        normalised = content.replace("\r\n", "\n")
        with path_locks(path):
            exists = os.path.exists(path)
            if exists:
                _require_digest(path, digest)
                scan = _TextPass.scan(path, None, need_match=False)
                if scan["digest"] != digest:
                    raise ValueError(_LITERAL_DIGEST_ERROR)
                encoding = scan["encoding"]
                bom = scan["bom"]
                eol = scan["eol"]
            else:
                encoding, bom, eol = "utf-8", b"", "\n"
            hasher = hashlib.sha256()
            with AtomicTemp(path) as tmp:
                if exists and mode == "append":
                    # Copy existing bytes verbatim (no decode round-trip).
                    with open(path, "rb", buffering=0) as fin:
                        while chunk := fin.read(_io.CHUNK_SIZE):
                            hasher.update(chunk)
                            tmp.write(chunk)
                    raw_tail = normalised.encode(base_codec(encoding))
                    hasher.update(raw_tail)
                    tmp.write(raw_tail)
                else:
                    if bom:
                        hasher.update(bom)
                        tmp.write(bom)
                    body = (
                        normalised.replace("\n", "\r\n")
                        if eol == "\r\n"
                        else normalised
                    )
                    raw_body = body.encode(base_codec(encoding))
                    hasher.update(raw_body)
                    tmp.write(raw_body)
                tmp.commit()
            return WriteResult(digest=hasher.hexdigest())

    _CHUNKED_ALLOWLISTS: dict[str, frozenset[str]] = {
        "stat": frozenset({"path"}),
        "read_chunk": frozenset({"path", "offset", "length"}),
        "write_chunk": frozenset({"path", "offset", "data_b64", "sha256"}),
        "copy": frozenset({"src", "dst", "overwrite"}),
        "move": frozenset({"src", "dst", "overwrite"}),
        "delete": frozenset({"path", "recursive"}),
        "file_sha256": frozenset({"path"}),
    }

    @staticmethod
    def _check_chunked_kwargs(action: str, kwargs: dict) -> None:
        allowed = FileOps._CHUNKED_ALLOWLISTS[action]
        extra = set(kwargs) - allowed
        if extra:
            raise ValueError(f"{action}: unexpected arguments: {sorted(extra)}")

    # ---- Batch patch: each item is its own locked transaction ----

    @staticmethod
    @tool_metadata(
        tags={ToolTag.DESTRUCTIVE, ToolTag.FILE_SYSTEM},
        read_only_hint=False,
        destructive_hint=True,
        idempotent_hint=False,
        open_world_hint=False,
        title="Apply Patch",
    )
    def apply_patch(edits: list[dict[str, Any]]) -> ApplyPatchResult:
        """Apply several file edits in one call; NOT all-or-nothing.

        Each edit is applied independently (each file write is atomic), in
        order. A failing edit is reported in ``results`` with status
        ``error`` and does not roll back or stop the others, so always
        check every entry in ``results``.  Every item validates its digest
        and commits inside the same per-path critical section.
        """
        if not isinstance(edits, list):
            raise ValueError("edits must be a list")
        results: list[dict[str, Any]] = []
        diff_parts: list[str] = []
        for edit in edits:
            path: str = edit.get("path") or ""
            action: str = (edit.get("action") or "").lower().strip()
            old_string: str | None = edit.get("old_string")
            new_string: str | None = edit.get("new_string")
            move_path: str | None = edit.get("move_path")
            digest: str | None = edit.get("digest")
            if not path:
                results.append(
                    {
                        "path": path,
                        "action": action,
                        "status": "error",
                        "error": "path is required",
                    }
                )
                continue
            if action not in ("add", "update", "delete", "move"):
                results.append(
                    {
                        "path": path,
                        "action": action,
                        "status": "error",
                        "error": f"unknown action: {action}",
                    }
                )
                continue
            try:
                check_path = (
                    resolveDeepestExistingAncestor(path)
                    if not os.path.exists(path)
                    else os.path.realpath(path)
                )
                assertNotProtected(path)
                enforcePolicy(path, operation="write")
                if check_path != path:
                    assertNotProtected(check_path)  # noqa: SIM102
                if action == "move" and move_path:
                    assertNotProtected(move_path)
                    enforcePolicy(move_path, operation="move")
                    if not os.path.exists(move_path):  # noqa: SIM102
                        assertNotProtected(resolveDeepestExistingAncestor(move_path))

                if action == "add":
                    if new_string is None:
                        results.append(
                            {
                                "path": path,
                                "action": action,
                                "status": "error",
                                "error": "new_string required for add",
                            }
                        )
                        continue
                    FileOps._assert_not_symlink(path)
                    with path_locks(path):
                        exists = os.path.exists(path)
                        if exists:
                            if digest is not None:
                                if digest != digest_file(path):
                                    raise ValueError(_LITERAL_DIGEST_ERROR)
                            else:
                                results.append(
                                    {
                                        "path": path,
                                        "action": action,
                                        "status": "error",
                                        "error": f"file already exists: {path}",
                                    }
                                )
                                continue
                        data = new_string.encode("utf-8")
                        atomic_write_bytes(path, data)
                    diff_parts.append(FileOps._make_patch_diff(path, "", new_string))
                    results.append(
                        {
                            "path": path,
                            "action": action,
                            "status": "ok",
                            "digest": digest_bytes(data),
                        }
                    )

                elif action == "update":
                    if not os.path.exists(path):
                        results.append(
                            {
                                "path": path,
                                "action": action,
                                "status": "error",
                                "error": f"file not found: {path}",
                            }
                        )
                        continue
                    if os.path.islink(path):
                        FileOps._assert_not_symlink(path)
                    with path_locks(path):
                        scan = _TextPass.scan(
                            path,
                            old_string.replace("\r\n", "\n") if old_string else None,
                            need_match=old_string is not None
                            and new_string is not None,
                        )
                        if digest is not None and scan["digest"] != digest:
                            raise ValueError(_LITERAL_DIGEST_ERROR)
                        encoding = scan["encoding"]
                        bom = scan["bom"]
                        eol = scan["eol"]
                        if old_string is not None and new_string is not None:
                            old_n = old_string.replace("\r\n", "\n")
                            new_n = new_string.replace("\r\n", "\n")
                            if scan["count"] == 0:
                                results.append(
                                    {
                                        "path": path,
                                        "action": action,
                                        "status": "error",
                                        "error": "old_string not found in file",
                                    }
                                )
                                continue
                            if scan["count"] > 1:
                                results.append(
                                    {
                                        "path": path,
                                        "action": action,
                                        "status": "error",
                                        "error": f"old_string found {scan['count']} times; provide more context",
                                    }
                                )
                                continue
                            new_digest, diff, _ = _TextPass.transform(
                                path,
                                encoding=encoding,
                                bom=bom,
                                eol=eol,
                                mode="replace",
                                old_n=old_n,
                                new_n=new_n,
                                replace_pos=scan["first_pos"],
                            )
                        elif new_string is not None:
                            # Full-content update: stream a fresh atomic file
                            # built from the replacement text only.
                            body = new_string.replace("\r\n", "\n")
                            hasher = hashlib.sha256()
                            with AtomicTemp(path) as tmp:
                                if bom:
                                    hasher.update(bom)
                                    tmp.write(bom)
                                raw_body = (
                                    body.replace("\n", "\r\n").encode(
                                        base_codec(encoding)
                                    )
                                    if eol == "\r\n"
                                    else body.encode(base_codec(encoding))
                                )
                                hasher.update(raw_body)
                                tmp.write(raw_body)
                                tmp.commit()
                            new_digest = hasher.hexdigest()
                            diff = FileOps._make_patch_diff(path, "", "")
                        else:
                            results.append(
                                {
                                    "path": path,
                                    "action": action,
                                    "status": "error",
                                    "error": "new_string required for update",
                                }
                            )
                            continue
                    diff_parts.append(diff)
                    results.append(
                        {
                            "path": path,
                            "action": action,
                            "status": "ok",
                            "digest": new_digest,
                        }
                    )

                elif action == "delete":
                    if not os.path.exists(path):
                        results.append(
                            {
                                "path": path,
                                "action": action,
                                "status": "error",
                                "error": f"file not found: {path}",
                            }
                        )
                        continue
                    if os.path.islink(path):
                        FileOps._assert_not_symlink(path)
                    with path_locks(path):
                        # Digest checked and unlink in the same critical section.
                        if digest is not None and digest != digest_file(path):
                            raise ValueError(_LITERAL_DIGEST_ERROR)
                        total_lines = 0
                        try:
                            with TextStream(path) as ts:
                                total_lines = _count_lines(
                                    normalized_chunks(ts.chunks(16384))
                                )
                        except Exception:
                            total_lines = 0
                        os.unlink(path)
                    diff_parts.append(
                        cap_bytes(
                            f"--- a/{path}\n+++ b/{path}\n"
                            f"@@ -1,{total_lines} +0,0 @@\n... [file deleted]"
                        )
                    )
                    results.append({"path": path, "action": action, "status": "ok"})

                elif action == "move":
                    if not move_path:
                        results.append(
                            {
                                "path": path,
                                "action": action,
                                "status": "error",
                                "error": "move_path required for move",
                            }
                        )
                        continue
                    if not os.path.exists(path):
                        results.append(
                            {
                                "path": path,
                                "action": action,
                                "status": "error",
                                "error": f"file not found: {path}",
                            }
                        )
                        continue
                    FileOps._assert_not_symlink(path)
                    FileOps._assert_not_symlink(move_path)
                    with path_locks(path, move_path):
                        if digest is not None and digest != digest_file(path):
                            raise ValueError(_LITERAL_DIGEST_ERROR)
                        parent = os.path.dirname(os.path.abspath(move_path))
                        if parent and not os.path.exists(parent):
                            os.makedirs(parent, exist_ok=True)
                        copy_streaming(path, move_path)
                        os.unlink(path)
                    diff_parts.append(f"rename from {path}\nrename to {move_path}")
                    results.append(
                        {
                            "path": path,
                            "action": action,
                            "status": "ok",
                            "move_path": move_path,
                        }
                    )
            except ValueError as exc:
                if str(exc) == _LITERAL_DIGEST_ERROR:
                    results.append(
                        {
                            "path": path,
                            "action": action,
                            "status": "error",
                            "error": str(exc),
                        }
                    )
                    continue
                results.append(
                    {
                        "path": path,
                        "action": action,
                        "status": "error",
                        "error": str(exc),
                    }
                )
            except Exception as exc:  # noqa: BLE001
                results.append(
                    {
                        "path": path,
                        "action": action,
                        "status": "error",
                        "error": str(exc),
                    }
                )
        combined = "\n".join(p for p in diff_parts if p)
        return ApplyPatchResult(results=results, diff=FileOps._cap_diff(combined))

    """Chunked binary transfer ops with offset/length, sha256, and allowlist checks."""

    @staticmethod
    @tool_metadata(tags={ToolTag.FILE_SYSTEM, ToolTag.READ_ONLY}, defer=True)  # type: ignore[misc]
    def stat(path: str, **kwargs: Any) -> dict[str, Any]:
        """Return size, mtime, sha256 and is_file/is_dir for *path*."""
        FileOps._check_chunked_kwargs("stat", {"path": path, **kwargs})
        p = Path(path)
        st = p.stat()
        return {
            "path": str(p),
            "size": st.st_size,
            "mtime": st.st_mtime,
            "sha256": digest_file(p),
            "is_file": p.is_file(),
            "is_dir": p.is_dir(),
        }

    @staticmethod
    @tool_metadata(tags={ToolTag.FILE_SYSTEM, ToolTag.READ_ONLY}, defer=True)  # type: ignore[misc]
    def read_chunk(
        path: str, offset: int, length: int, **kwargs: Any
    ) -> dict[str, Any]:
        """Read up to *length* raw bytes at *offset*; return base64 + sha256."""
        FileOps._check_chunked_kwargs(
            "read_chunk", {"path": path, "offset": offset, "length": length, **kwargs}
        )
        if offset < 0 or length <= 0:
            raise ValueError("offset must be >=0 and length must be >0")
        max_chunk = _io.CHUNK_SIZE * 16
        length = min(length, max_chunk)
        p = Path(path)
        size = p.stat().st_size
        if offset > size:
            raise ValueError(f"offset {offset} beyond file size {size}")
        length = min(length, size - offset)
        with open(p, "rb", buffering=0) as f:
            f.seek(offset)
            data = f.read(length)
            while len(data) < length:
                more = f.read(length - len(data))
                if not more:
                    break
                data += more
        return {
            "path": str(p),
            "offset": offset,
            "length": len(data),
            "data_b64": base64.b64encode(data).decode("ascii"),
            "sha256": digest_bytes(data),
        }

    @staticmethod
    @tool_metadata(tags={ToolTag.FILE_SYSTEM, ToolTag.DESTRUCTIVE}, defer=True)  # type: ignore[misc]
    def write_chunk(
        path: str, offset: int, data_b64: str, sha256: str | None = None, **kwargs: Any
    ) -> dict[str, Any]:
        """Write base64-decoded bytes at *offset* in *path* (locked, hashed)."""
        kw: dict[str, Any] = {"path": path, "offset": offset, "data_b64": data_b64}
        if sha256 is not None:
            kw["sha256"] = sha256
        kw.update(kwargs)
        enforcePolicy(path, operation="write")
        FileOps._check_chunked_kwargs("write_chunk", kw)
        try:
            assertNotProtected(
                path if os.path.exists(path) else resolveDeepestExistingAncestor(path)
            )
        except PermissionError:
            raise
        except Exception:
            pass
        if offset < 0:
            raise ValueError("offset must be >=0")
        data = base64.b64decode(data_b64, validate=True)
        if sha256 is not None and digest_bytes(data) != sha256.lower():
            raise ValueError(f"chunk sha256 mismatch: expected {sha256}")
        p = Path(path)
        parent = p.parent
        if str(parent) not in (".", ""):
            parent.mkdir(parents=True, exist_ok=True)
        with path_locks(path):
            existed = p.exists()
            if existed:
                with open(p, "r+b", buffering=0) as f:
                    f.seek(offset)
                    write_all(f.fileno(), data)
                    f.flush()
                    with contextlib.suppress(OSError):
                        os.fsync(f.fileno())
            else:
                with AtomicTemp(str(p)) as tmp:
                    if offset:
                        zero = b"\x00" * _io.CHUNK_SIZE
                        remaining = offset
                        while remaining > 0:
                            piece = zero[: min(remaining, len(zero))]
                            tmp.write(piece)
                            remaining -= len(piece)
                    tmp.write(data)
                    tmp.commit()
        return {
            "path": str(p),
            "offset": offset,
            "written": len(data),
            "sha256": digest_bytes(data),
        }

    @staticmethod
    @tool_metadata(tags={ToolTag.FILE_SYSTEM, ToolTag.DESTRUCTIVE}, defer=True)  # type: ignore[misc]
    def copy(
        src: str, dst: str, overwrite: bool = False, **kwargs: Any
    ) -> dict[str, Any]:
        """Copy file *src* to *dst* (files only; streamed, locked)."""
        enforcePolicy(dst, operation="copy")
        enforcePolicy(src, operation="read")
        FileOps._check_chunked_kwargs(
            "copy", {"src": src, "dst": dst, "overwrite": overwrite, **kwargs}
        )
        try:
            assertNotProtected(
                dst if os.path.exists(dst) else resolveDeepestExistingAncestor(dst)
            )
        except PermissionError:
            raise
        except Exception:
            pass
        s, d = Path(src), Path(dst)
        if not s.exists():
            raise FileNotFoundError(str(s))
        if s.is_dir():
            raise IsADirectoryError(f"copy supports files only: {s}")
        if s.resolve() == d.resolve():
            raise ValueError(f"source and destination are the same file: {s}")
        if d.parent and str(d.parent) != ".":
            d.parent.mkdir(parents=True, exist_ok=True)
        with path_locks(src, dst):
            if d.exists() and not overwrite:
                raise FileExistsError(f"destination exists: {d} (pass overwrite=True)")
            if d.exists() and os.path.samefile(s, d):
                raise ValueError(f"source and destination are the same file: {s}")
            copy_streaming(str(s), str(d))
            result_sha = digest_file(d)
        return {
            "src": str(s),
            "dst": str(d),
            "size": d.stat().st_size,
            "sha256": result_sha,
        }

    @staticmethod
    @tool_metadata(tags={ToolTag.FILE_SYSTEM, ToolTag.DESTRUCTIVE}, defer=True)  # type: ignore[misc]
    def move(
        src: str, dst: str, overwrite: bool = False, **kwargs: Any
    ) -> dict[str, Any]:
        """Move or rename *src* to *dst* (file or directory, locked)."""
        enforcePolicy(dst, operation="move")
        enforcePolicy(src, operation="read")
        FileOps._check_chunked_kwargs(
            "move", {"src": src, "dst": dst, "overwrite": overwrite, **kwargs}
        )
        try:
            assertNotProtected(
                dst if os.path.exists(dst) else resolveDeepestExistingAncestor(dst)
            )
        except PermissionError:
            raise
        except Exception:
            pass
        s, d = Path(src), Path(dst)
        if not s.exists():
            raise FileNotFoundError(str(s))
        if d.exists() and not overwrite:
            raise FileExistsError(f"destination exists: {d} (pass overwrite=True)")
        if d.exists() and os.path.samefile(s, d):
            raise ValueError(f"source and destination are the same file: {s}")
        if d.parent and str(d.parent) != ".":
            d.parent.mkdir(parents=True, exist_ok=True)
        with path_locks(src, dst):
            if d.exists() and overwrite:
                if d.is_dir() and not s.is_dir():
                    raise IsADirectoryError(str(d))
                if d.is_dir():
                    shutil.rmtree(d)
                else:
                    d.unlink()
            shutil.move(str(s), str(d))
        return {"src": str(s), "dst": str(d)}

    @staticmethod
    @tool_metadata(tags={ToolTag.FILE_SYSTEM, ToolTag.DESTRUCTIVE}, defer=True)  # type: ignore[misc]
    def delete(path: str, recursive: bool = False, **kwargs: Any) -> dict[str, Any]:
        """Permanently delete *path* (file or directory); no trash, not undoable."""
        enforcePolicy(path, operation="delete")
        FileOps._check_chunked_kwargs(
            "delete", {"path": path, "recursive": recursive, **kwargs}
        )
        try:
            assertNotProtected(path)
        except PermissionError:
            raise
        except Exception:
            pass
        p = Path(path)
        with path_locks(path):
            if not p.exists() and not p.is_symlink():
                raise FileNotFoundError(str(p))
            if p.is_dir() and not p.is_symlink():
                if recursive:
                    shutil.rmtree(p)
                else:
                    p.rmdir()
            else:
                p.unlink()
        return {"path": str(p), "deleted": True}

"""Shared bounded-memory byte/text IO primitives.

This module is the single implementation of encoding sniffing, streaming
hashing, line iteration, atomic commit, and result capping.  ``FileReader``
(read paths), ``FileOps`` (mutations), ``FileSearch`` (grep), and the thin
``Filewright`` facade all build on these primitives instead of duplicating
IO loops.

Memory contract: no function here loads a whole file into memory.  The
largest single allocation is one input chunk (plus, for line iteration, one
line capped at ``MAX_LINE_BYTES``).  ``read_raw`` is deliberately absent.
"""

from __future__ import annotations

import contextlib
import hashlib
import io
import os
import shutil
import stat
import tempfile
import uuid
from collections.abc import Iterable, Iterator
from pathlib import Path

CHUNK_SIZE = 65536
MAX_RESULT_BYTES = 2 * 1024 * 1024
MAX_LINE_BYTES = 256 * 1024
_TRUNCATION_SUFFIX = " …[truncated]"


# --------------------------------------------------------------------------
# Encoding / EOL metadata
# --------------------------------------------------------------------------


def detect_encoding(prefix: bytes) -> tuple[str, bytes]:
    """Return ``(encoding, bom)`` for the first bytes of a file.

    Mirrors the legacy ``FileOps._detect_encoding`` semantics, including the
    empty-file ``utf-8`` default.
    """
    if prefix.startswith(b"\xef\xbb\xbf"):
        return ("utf-8-sig", b"\xef\xbb\xbf")
    if prefix.startswith(b"\xff\xfe"):
        return ("utf-16-le", b"\xff\xfe")
    if prefix.startswith(b"\xfe\xff"):
        return ("utf-16-be", b"\xfe\xff")
    return ("utf-8", b"")


def base_codec(encoding: str) -> str:
    """Codec to use after the BOM bytes have been consumed manually."""
    return "utf-8" if encoding == "utf-8-sig" else encoding


def detect_line_ending(text: str) -> str:
    """Dominant line ending (``\\r\\n`` or ``\\n``) in *text* (legacy helper)."""
    crlf = text.count("\r\n")
    lf = text.count("\n") - crlf
    return "\r\n" if crlf > lf else "\n"


def decode_bytes(raw: bytes) -> tuple[str, str, bytes]:
    """Decode a small in-memory byte string (legacy helper compatibility)."""
    encoding, bom = detect_encoding(raw)
    body = raw[len(bom) :] if bom else raw
    return body.decode(base_codec(encoding)), encoding, bom


class LineEndingStats:
    """Running CRLF/LF counter tolerant of chunk boundaries."""

    def __init__(self) -> None:
        self.crlf = 0
        self.lf = 0
        self._pending_cr = False

    def feed(self, text: str) -> None:
        if self._pending_cr:
            text = "\r" + text
            self._pending_cr = False
        if text.endswith("\r"):
            self._pending_cr = True
            text = text[:-1]
        crlf = text.count("\r\n")
        self.crlf += crlf
        self.lf += text.count("\n") - crlf

    def finish(self) -> None:
        self._pending_cr = False

    @property
    def dominant(self) -> str:
        return "\r\n" if self.crlf > self.lf else "\n"


# --------------------------------------------------------------------------
# Hashing / digestion
# --------------------------------------------------------------------------


def digest_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def digest_file(path: str | Path, buf_size: int = CHUNK_SIZE) -> str:
    """SHA-256 of a file, streamed in ``buf_size`` chunks."""
    h = hashlib.sha256()
    with open(path, "rb", buffering=0) as f:
        while chunk := f.read(buf_size):
            h.update(chunk)
    return h.hexdigest()


class HashingReader(io.RawIOBase):
    """Raw reader that hashes exactly the bytes consumed downstream."""

    def __init__(self, raw: io.RawIOBase) -> None:
        self._raw = raw
        self.hash = hashlib.sha256()

    def readable(self) -> bool:
        return True

    def readinto(self, buffer) -> int:  # type: ignore[override]
        count = self._raw.readinto(buffer)
        if count is None:
            raise OSError("File read did not complete")
        if count:
            self.hash.update(memoryview(buffer)[:count])
        return count


class TextStream:
    """Hashing text stream with BOM-aware decoding.

    Iterating :meth:`chunks` consumes the file exactly once; :attr:`digest`
    is valid afterwards and covers the BOM bytes too.
    """

    def __init__(self, path: str | Path) -> None:
        self._raw = io.FileIO(path, "rb")
        self._hashing = HashingReader(self._raw)
        self._buffered = io.BufferedReader(self._hashing, buffer_size=CHUNK_SIZE)
        prefix = self._buffered.peek(4)
        self.encoding, self.bom = detect_encoding(prefix)
        if self.bom:
            self._buffered.read(len(self.bom))
        self._reader = io.TextIOWrapper(
            self._buffered, encoding=base_codec(self.encoding), newline=""
        )

    @property
    def digest(self) -> str:
        return self._hashing.hash.hexdigest()

    def chunks(self, size: int = 16384) -> Iterator[str]:
        while True:
            chunk = self._reader.read(size)
            if not chunk:
                return
            yield chunk

    def close(self) -> None:
        with contextlib.suppress(Exception):
            self._reader.detach()
        with contextlib.suppress(Exception):
            self._buffered.close()
        with contextlib.suppress(Exception):
            self._raw.close()

    def __enter__(self) -> TextStream:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()


def normalized_chunks(chunks: Iterable[str]) -> Iterator[str]:
    """Yield text with ``\\r\\n`` folded to ``\\n``, safe across boundaries."""
    pending_cr = False
    for chunk in chunks:
        if pending_cr:
            chunk = "\r" + chunk
            pending_cr = False
        if chunk.endswith("\r"):
            pending_cr = True
            chunk = chunk[:-1]
        if chunk:
            yield chunk.replace("\r\n", "\n")
    if pending_cr:
        yield "\r"


# --------------------------------------------------------------------------
# Bounded line iteration
# --------------------------------------------------------------------------


def _cut_to_bytes(text: str, cap: int) -> str:
    raw = text.encode("utf-8")
    if len(raw) <= cap:
        return text
    cut = raw[:cap]
    while cut:
        try:
            return cut.decode("utf-8")
        except UnicodeDecodeError:
            cut = cut[:-1]
    return ""


def truncate_line_bytes(line: str, cap: int = MAX_LINE_BYTES) -> str:
    if len(line.encode("utf-8")) <= cap:
        return line
    return _cut_to_bytes(line, cap) + _TRUNCATION_SUFFIX


def cap_bytes(text: str, cap: int = MAX_RESULT_BYTES) -> str:
    if len(text.encode("utf-8")) <= cap:
        return text
    return _cut_to_bytes(text, cap) + f"\n…[result truncated at {cap} bytes]"


def strip_eol(line: str) -> str:
    if line.endswith("\r\n"):
        return line[:-2]
    if line.endswith("\n") or line.endswith("\r"):
        return line[:-1]
    return line


class _LineBuilder:
    """Accumulates one logical line, capped at ``cap`` UTF-8 bytes."""

    def __init__(self, cap: int | None) -> None:
        self.cap = cap
        self.parts: list[str] = []
        self.byte_len = 0
        self.truncated = False

    def feed(self, segment: str) -> None:
        if not segment or self.truncated:
            return
        if self.cap is None:
            self.parts.append(segment)
            return
        seg_bytes = len(segment.encode("utf-8"))
        if self.byte_len + seg_bytes <= self.cap:
            self.parts.append(segment)
            self.byte_len += seg_bytes
            return
        room = self.cap - self.byte_len
        head = _cut_to_bytes(segment, room) if room > 0 else ""
        if head:
            self.parts.append(head)
        self.truncated = True

    def take(self, ending: str) -> str:
        line = "".join(self.parts)
        self.parts = []
        self.byte_len = 0
        was_truncated = self.truncated
        self.truncated = False
        if was_truncated:
            line += _TRUNCATION_SUFFIX
        return line + ending


def iter_lines(
    chunks: Iterable[str],
    max_line_bytes: int | None = MAX_LINE_BYTES,
    *,
    strict: bool = False,
) -> Iterator[str]:
    """Yield lines with original endings, splitting on ``\\r\\n``/``\\r``/``\\n``.

    Lines longer than ``max_line_bytes`` UTF-8 bytes are truncated (with a
    marker); the remainder of such a line is consumed but not retained, so
    peak memory stays bounded regardless of input line length.
    """
    builder = _LineBuilder(max_line_bytes)

    def take(ending: str) -> str:
        if strict and builder.truncated:
            raise ValueError(
                f"Line exceeds {max_line_bytes} byte search limit; use byte reads"
            )
        return builder.take(ending)

    pending_cr = False
    for chunk in chunks:
        idx = 0
        if pending_cr:
            pending_cr = False
            yield take("\r\n" if chunk.startswith("\n") else "\r")
            if chunk.startswith("\n"):
                idx = 1
        if "\r" not in chunk and idx < len(chunk):
            # Fast path: LF-only chunk.  Split once instead of scanning per
            # line.  Only the first and last segments can continue a line that
            # spans chunks, so they go through the builder; a segment of at
            # most cap // 4 characters is at most cap UTF-8 bytes and needs
            # no truncation check.
            parts = (chunk[idx:] if idx else chunk).split("\n")
            tail = parts.pop()
            if parts:
                builder.feed(parts[0])
                yield take("\n")
                for seg in parts[1:]:
                    if max_line_bytes is None or len(seg) * 4 <= max_line_bytes:
                        yield seg + "\n"
                    else:
                        builder.feed(seg)
                        yield take("\n")
            builder.feed(tail)
            continue
        while idx < len(chunk):
            next_n = chunk.find("\n", idx)
            next_r = chunk.find("\r", idx)
            if next_n == -1 and next_r == -1:
                builder.feed(chunk[idx:])
                break
            if next_r != -1 and (next_n == -1 or next_r < next_n):
                if next_r == len(chunk) - 1:
                    builder.feed(chunk[idx:next_r])
                    pending_cr = True
                    idx = len(chunk)
                    break
                builder.feed(chunk[idx:next_r])
                if chunk[next_r + 1] == "\n":
                    yield take("\r\n")
                    idx = next_r + 2
                else:
                    yield take("\r")
                    idx = next_r + 1
            else:
                builder.feed(chunk[idx:next_n])
                yield take("\n")
                idx = next_n + 1
    if pending_cr:
        yield take("\r")
        return
    tail = take("")
    if tail:
        yield tail


# --------------------------------------------------------------------------
# Short-write-safe output and atomic commits
# --------------------------------------------------------------------------


def write_all(fd: int, data: bytes) -> None:
    """Write all of *data*, looping over short ``os.write`` counts."""
    view = memoryview(data)
    sent = 0
    while sent < len(view):
        written = os.write(fd, view[sent:])
        if written is None:
            raise OSError("os.write returned None (short write)")
        if written == 0:
            raise OSError("os.write wrote 0 bytes (short write)")
        sent += written


def _fsync_dir(directory: str) -> None:
    if os.name == "nt":  # pragma: no cover - Windows has no dir fsync
        return
    fd = None
    try:
        fd = os.open(directory, os.O_RDONLY)
        os.fsync(fd)
    except OSError:
        pass
    finally:
        if fd is not None:
            with contextlib.suppress(OSError):
                os.close(fd)


class AtomicTemp:
    """A temp file in the target directory, committed by ``os.replace``.

    Failure at any point discards the temp file and propagates; there is no
    non-atomic fallback.
    """

    def __init__(self, path: str) -> None:
        self.path = os.path.abspath(path)
        self.parent = os.path.dirname(self.path) or "."
        self.fd = -1
        self.tmp_path: str | None = None
        self.committed = False
        self._orig_mode: int | None = None

    def __enter__(self) -> AtomicTemp:
        if os.path.exists(self.path):
            with contextlib.suppress(OSError):
                self._orig_mode = stat.S_IMODE(os.stat(self.path).st_mode)
        os.makedirs(self.parent, exist_ok=True)
        self.fd, self.tmp_path = tempfile.mkstemp(
            prefix=f".{Path(self.path).name}.tmp.{os.getpid()}.",
            suffix=f".{uuid.uuid4().hex[:8]}",
            dir=self.parent,
        )
        return self

    def write(self, data: bytes) -> None:
        write_all(self.fd, data)

    def write_iter(self, chunks: Iterable[bytes]) -> None:
        for chunk in chunks:
            if chunk:
                self.write(chunk)

    def commit(self) -> None:
        if self._orig_mode is not None:
            with contextlib.suppress(AttributeError, OSError):
                os.fchmod(self.fd, self._orig_mode)
        os.fsync(self.fd)
        os.close(self.fd)
        self.fd = -1
        if self._orig_mode is not None and self.tmp_path is not None:
            with contextlib.suppress(OSError):
                os.chmod(self.tmp_path, self._orig_mode)
        assert self.tmp_path is not None
        os.replace(self.tmp_path, self.path)
        self.tmp_path = None
        self.committed = True
        _fsync_dir(self.parent)

    def discard(self) -> None:
        if self.fd >= 0:
            with contextlib.suppress(OSError):
                os.close(self.fd)
            self.fd = -1
        if self.tmp_path is not None:
            with contextlib.suppress(OSError):
                os.unlink(self.tmp_path)
            self.tmp_path = None

    def __exit__(self, *exc: object) -> None:
        if not self.committed:
            self.discard()


def atomic_write_bytes(path: str, data: bytes) -> None:
    """Atomically replace *path* with *data*; raises on any failure."""
    with AtomicTemp(path) as tmp:
        tmp.write(data)
        tmp.commit()


def copy_streaming(src: str, dst: str) -> None:
    """Atomically copy *src* bytes onto *dst* without loading either."""
    with AtomicTemp(dst) as tmp, open(src, "rb", buffering=0) as fin:
        while chunk := fin.read(CHUNK_SIZE):
            tmp.write(chunk)
        # Preserve copy2's source permissions and timestamps. Apply metadata
        # to the temporary inode rather than the visible destination.
        assert tmp.tmp_path is not None
        shutil.copystat(src, tmp.tmp_path)
        tmp._orig_mode = None
        tmp.commit()


__all__ = [
    "CHUNK_SIZE",
    "MAX_LINE_BYTES",
    "MAX_RESULT_BYTES",
    "AtomicTemp",
    "HashingReader",
    "LineEndingStats",
    "TextStream",
    "atomic_write_bytes",
    "base_codec",
    "cap_bytes",
    "copy_streaming",
    "decode_bytes",
    "detect_encoding",
    "detect_line_ending",
    "digest_bytes",
    "digest_file",
    "iter_lines",
    "normalized_chunks",
    "strip_eol",
    "truncate_line_bytes",
    "write_all",
]

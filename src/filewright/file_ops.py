"""Atomic file operations toolkit for LLM agents."""

import base64
import contextlib
import difflib
import hashlib
import os
import shutil
import stat
import tempfile
import uuid
from pathlib import Path

try:
    from filewright._path.policy import enforcePolicy  # type: ignore[import-not-found]
except ImportError:

    def enforcePolicy(path, **kw):  # type: ignore[no-redef]
        return


from typing import Any, Literal, TypedDict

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
    import os as _os2

    def resolveDeepestExistingAncestor(p: str) -> str:  # type: ignore[no-redef]
        return _os2.path.abspath(p)


import fcntl
import threading

from filewright._metadata import ToolTag, tool_metadata

# Per-path coordination: thread locks + cooperating-process file locks.
# External (non-cooperating) writers bypass fcntl and can still race; documented.

_path_locks: dict[str, threading.Lock] = {}
_path_locks_guard = threading.Lock()
_lock_files: dict[str, object] = {}  # path -> open fd for fcntl


def _path_lock(path: str) -> threading.Lock:
    key = __import__("os").path.realpath(__import__("os").path.abspath(path))
    with _path_locks_guard:
        if key not in _path_locks:
            _path_locks[key] = threading.Lock()
        return _path_locks[key]


class _FileLock:
    """Cooperating-process advisory lock via fcntl (best-effort, POSIX)."""

    def __init__(self, path: str):
        import os

        self._lock_path = os.path.join(
            os.path.dirname(os.path.abspath(path)) or ".",
            f".{__import__('pathlib').Path(path).name}.lock",
        )
        self._fh = None

    def __enter__(self):
        import os

        try:
            os.makedirs(os.path.dirname(self._lock_path) or ".", exist_ok=True)
            self._fh = open(self._lock_path, "a")
            fcntl.flock(self._fh.fileno(), fcntl.LOCK_EX)
        except OSError:
            pass
        return self

    def __exit__(self, *a):
        import contextlib

        if self._fh is not None:
            with contextlib.suppress(OSError):
                fcntl.flock(self._fh.fileno(), fcntl.LOCK_UN)
                self._fh.close()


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


class FileOps:
    """Core file operations with read/edit/write safety semantics."""

    # ======================
    #  Internal Helpers
    # ======================

    @staticmethod
    def _detect_encoding(raw: bytes) -> tuple[str, bytes]:
        """Detect file encoding from BOM bytes.

        Empty files default to ``utf-8`` (not ``ascii``) so writing emoji/CJK
        into a newly created empty file does not corrupt.
        """
        if raw.startswith(b"\xef\xbb\xbf"):
            return ("utf-8-sig", b"")
        if raw.startswith(b"\xff\xfe"):
            return ("utf-16-le", b"\xff\xfe")
        if raw.startswith(b"\xfe\xff"):
            return ("utf-16-be", b"\xfe\xff")
        return ("utf-8", b"")

    @staticmethod
    def _detect_line_ending(text: str) -> str:
        """Detect dominant line ending in text."""
        crlf_count = text.count("\r\n")
        lf_count = text.count("\n") - crlf_count
        return "\r\n" if crlf_count > lf_count else "\n"

    @staticmethod
    def _real_path(path: str) -> str:
        """Return absolute real path."""
        return os.path.realpath(os.path.abspath(path))

    @staticmethod
    def _digest(raw: bytes) -> str:
        """Return SHA-256 digest for file content."""
        return hashlib.sha256(raw).hexdigest()

    @staticmethod
    def _digest_file(path: str, buf_size: int = 65536) -> str:
        """Return SHA-256 digest by streaming the file without loading it all into memory."""
        h = hashlib.sha256()
        with open(path, "rb") as f:
            while chunk := f.read(buf_size):
                h.update(chunk)
        return h.hexdigest()

    @staticmethod
    def _read_raw(path: str) -> bytes:
        """Read file as bytes."""
        with open(path, "rb") as f:
            return f.read()

    @staticmethod
    def _decode(raw: bytes) -> tuple[str, str, bytes]:
        """Decode raw bytes preserving encoding metadata."""
        encoding, bom = FileOps._detect_encoding(raw)
        text = raw[len(bom) :].decode(encoding) if bom else raw.decode(encoding)
        return text, encoding, bom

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
        """Resolve path safely, handling UNC/FIFO/device edge cases.

        Returns ``(resolved_path, is_symlink, is_canonical)``.
        - UNC paths (``//`` / ``\\\\``) short-circuit before any I/O.
        - FIFOs / sockets / char/block devices short-circuit.
        - Otherwise ``lstat`` then ``realpath``; on failure returns original.
        """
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

        Single-I/O read: one ``read`` yields all
        derived fields. Empty files map to ``utf-8`` (empty->utf8 fallback).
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
        # Leaf check: reject if the path itself is a symlink.
        if os.path.islink(path):
            raise ValueError(
                f"Refusing to write through symlink: {path}. "
                "Resolve the symlink and pass the real target path explicitly."
            )
        # Parent-directory check: walk up to catch a/b/c where ``a`` is a symlink.
        # Only checks components that actually exist on disk; nonexistent parents
        # (new file in new dir) are skipped — they will be mkdir'd by the caller
        # or fail naturally on write.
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
            # Stop once we leave the parent chain — no need to walk to "/"
            # if parent itself is shallow.
            if len(cur) < len(parent) and cur == os.path.dirname(parent):
                # already checked all ancestors of parent; can stop at filesystem root below
                pass
            cur = nxt
            if cur == os.path.dirname(cur):
                # reached filesystem root
                if os.path.islink(cur):
                    raise ValueError(
                        f"Refusing to write through symlink: {cur}. "
                        "Resolve the symlink and pass the real target path explicitly."
                    )
                break

    @staticmethod
    def _assert_digest(path: str, digest: str | None, raw: bytes) -> None:
        """Require and verify digest for existing file modifications."""
        if digest is None:
            raise ValueError(
                f"digest is required for existing file: {path}. "
                "Call read(path) first and pass the returned digest."
            )
        if digest != FileOps._digest(raw):
            raise ValueError("File changed since digest was issued; read it again")

    # ---- Bounded-memory / digest-validated helpers ----

    MAX_RESULT_BYTES = 2 * 1024 * 1024  # byte-bounded result cap
    MAX_LINE_BYTES = 256 * 1024  # truncate huge lines in outputs

    @staticmethod
    def _truncate_line_bytes(line: str, cap: int | None = None) -> str:
        cap = cap or FileOps.MAX_LINE_BYTES
        b = line.encode("utf-8")
        if len(b) <= cap:
            return line
        # cut on valid utf-8 boundary
        cut = b[:cap]
        while cut:
            try:
                return cut.decode("utf-8") + " …[truncated]"
            except UnicodeDecodeError:
                cut = cut[:-1]
        return "…[truncated]"

    @staticmethod
    def _cap_bytes(text: str, cap: int | None = None) -> str:
        cap = cap or FileOps.MAX_RESULT_BYTES
        b = text.encode("utf-8")
        if len(b) <= cap:
            return text
        cut = b[:cap]
        while cut:
            try:
                return cut.decode("utf-8") + f"\n…[result truncated at {cap} bytes]"
            except UnicodeDecodeError:
                cut = cut[:-1]
        return ""

    @staticmethod
    def _atomic_write_guarded(
        path: str, data: bytes, expected_digest: str | None = None
    ) -> None:
        """Atomic write with same-path digest validation under thread+process lock.

        If expected_digest is given, re-check current file digest under lock
        before commit; raises ValueError on mismatch (lost-update prevention).
        Independent paths use independent locks (concurrency).
        Limitation: non-cooperating external writers bypass fcntl and can still race.
        """
        import os

        plock = _path_lock(path)
        with plock, _FileLock(path):
            if expected_digest is not None and os.path.exists(path):
                cur = FileOps._digest_file(path)
                if cur != expected_digest:
                    raise ValueError(
                        "File changed since digest was issued; read it again"
                    )
            FileOps._atomic_write(path, data)

    @staticmethod
    def _streaming_replace(
        path: str,
        old_str: str,
        new_str: str,
        digest: str,
        replace_all: bool = False,
        start_line: int | None = None,
    ) -> tuple[str, str]:
        """Streaming edit that avoids holding two full copies when possible.

        For now uses buffered buffered-IO path (single read) to preserve
        encoding/BOM/EOL exactly; returns (new_text_normalised, diff).
        Future: true chunked streaming if benchmark shows benefit.
        """
        raw = FileOps._read_raw(path)
        FileOps._assert_digest(path, digest, raw)
        if len(raw) == 0:
            text, encoding, bom, line_ending, content = "", "utf-8", b"", "\n", ""
        else:
            text, encoding, bom = FileOps._decode(raw)
            line_ending = FileOps._detect_line_ending(text)
            content = text.replace("\r\n", "\n")
        old_n = old_str.replace("\r\n", "\n")
        new_n = new_str.replace("\r\n", "\n")
        # positions
        positions: list[int] = []
        s = 0
        while True:
            idx = content.find(old_n, s)
            if idx == -1:
                break
            positions.append(idx)
            s = idx + len(old_n)
        n = len(positions)
        if n == 0:
            raise ValueError("old_string not found in file")
        if n == 1:
            pos = positions[0]
            new_content = content[:pos] + new_n + content[pos + len(old_n) :]
        elif replace_all:
            new_content = content.replace(old_n, new_n)
        elif start_line is not None:

            def _pos_to_line(pos: int) -> int:
                return content[:pos].count("\n") + 1

            match_lines = [(pos, _pos_to_line(pos)) for pos in positions]
            closest = min(match_lines, key=lambda x: abs(x[1] - start_line))
            pos = closest[0]
            new_content = content[:pos] + new_n + content[pos + len(old_n) :]
        else:
            raise ValueError(
                f"old_string found {n} times; use replace_all or start_line"
            )
        # bounded diff
        diff_raw = "\n".join(
            __import__("difflib").unified_diff(
                content.splitlines(), new_content.splitlines(), lineterm=""
            )
        )
        diff = FileOps._cap_diff(FileOps._cap_bytes(diff_raw))
        if line_ending == "\r\n":
            new_content = new_content.replace("\n", "\r\n")
        encoded = bom + new_content.encode(encoding)
        FileOps._atomic_write_guarded(path, encoded, expected_digest=digest)
        return diff, FileOps._digest(encoded)

    @staticmethod
    def _atomic_write(path: str, data: bytes) -> None:
        """Write *data* to *path* atomically, cross-platform.

        - Temp file is created in the same directory as *path* (same filesystem → atomic rename).
        - Name is randomised (pid + uuid) to avoid TOCTOU / predictable-name attacks.
        - Original permission bits are preserved when the target already exists.
        - Falls back to a direct (non-atomic) write if the atomic path fails
          (e.g. cross-device rename on some mounts).
        - Works on Linux, macOS, and Windows (``os.replace`` overwrites atomically on all three;
          ``chmod`` is best-effort on Windows where it only affects the read-only flag).
        """
        abs_path = os.path.abspath(path)
        parent = os.path.dirname(abs_path) or "."

        # Preserve permission bits if target exists (best-effort on Windows).
        orig_mode: int | None = None
        target_existed = os.path.exists(abs_path)
        if target_existed:
            with contextlib.suppress(OSError):
                orig_mode = stat.S_IMODE(os.stat(abs_path).st_mode)

        # Ensure parent directory exists.
        if parent and not os.path.exists(parent):
            os.makedirs(parent, exist_ok=True)

        tmp_path: str | None = None
        try:
            # Use a randomised name in the same directory.  ``delete=False`` so
            # we control the lifecycle; ``os.replace`` needs the file closed
            # first on Windows.
            fd, tmp_path = tempfile.mkstemp(
                prefix=f".{Path(abs_path).name}.tmp.{os.getpid()}.",
                suffix=f".{uuid.uuid4().hex[:8]}",
                dir=parent,
            )
            try:
                if orig_mode is not None:
                    with contextlib.suppress(AttributeError, OSError, PermissionError):
                        os.fchmod(fd, orig_mode)  # noqa: SIM105 — suppress is clearer but this branch needs explicit comment
                os.write(fd, data)
                with contextlib.suppress(OSError):
                    os.fsync(fd)
            finally:
                os.close(fd)

            # Apply chmod after close for platforms where fchmod was unavailable.
            if orig_mode is not None:
                with contextlib.suppress(OSError):
                    os.chmod(tmp_path, orig_mode)

            # Atomic replace — overwrites on POSIX and Windows alike.
            os.replace(tmp_path, abs_path)
            tmp_path = None  # successfully moved; don't unlink

        except OSError:
            # Clean up temp file if we created one.
            if tmp_path is not None:
                with contextlib.suppress(OSError):
                    os.unlink(tmp_path)
            # Fallback: direct write (non-atomic but best we can do).
            try:
                with open(abs_path, "wb") as f:
                    f.write(data)
                    try:
                        f.flush()
                        os.fsync(f.fileno())
                    except OSError:
                        pass
                if orig_mode is not None:
                    with contextlib.suppress(OSError):
                        os.chmod(abs_path, orig_mode)
            except OSError:
                raise

        finally:
            if tmp_path is not None:
                with contextlib.suppress(OSError):
                    os.unlink(tmp_path)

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

        Use this before ``edit``/``write``; for plain viewing prefer
        ``FileReader.read`` (line numbers, paging).

        Symlinks are allowed for reading. Writes through symlinks are rejected,
        so callers should pass ``real_path`` to ``edit`` or ``write`` when
        ``is_symlink`` is true.

        Args:
            path: File path to read.
            digest_only: If True, return only metadata (digest, is_symlink,
                real_path) without file content. Useful when the caller only
                needs the digest for a subsequent edit or write.
            offset: 1-indexed start line. ``content`` then contains only the
                requested slice; ``digest`` and ``real_path`` still reflect the
                full file.
            limit: Max lines to return, counted from ``offset`` (or line 1).

        Returns:
            Dict with ``digest``, ``is_symlink``, ``real_path``, and
            (unless ``digest_only``) ``content``.
        """
        # Guards: blocked devices (no I/O) and binary extensions (allowlist bypass).
        if FileOps._is_blocked_device(path):
            raise ValueError(
                f"Refusing to read blocked device file: {path}. "
                "This device would block or produce infinite output."
            )
        # For FileOps.read (raw content path), only warn via binary check when
        # the caller hasn't explicitly asked for a binary-capable reader.
        # Keep behaviour non-breaking: raise only if extension is binary.
        if FileOps._is_binary_path(path):
            ext = Path(path).suffix.lower()
            raise ValueError(
                f"Refusing to read binary file: {path} ({ext}). "
                "Use FileReader.read_image / read_pdf / read_notebook for those formats."
            )
        # Keys ordered so metadata serializes before content — if MCP
        # transport truncates large responses, digest/symlink info survives.
        if digest_only:
            return ReadResult(
                digest=FileOps._digest_file(path),
                is_symlink=os.path.islink(path),
                real_path=FileOps._real_path(path),
            )
        raw = FileOps._read_raw(path)
        # Use single-I/O helper so empty file -> utf-8 and line endings are consistent.
        if len(raw) == 0:
            text = ""
        else:
            text, _encoding, _bom = FileOps._decode(raw)
        # In-range slicing (agent-friendly): offset/limit operate on lines.
        if offset is not None or limit is not None:
            if offset is not None and offset < 1:
                raise ValueError("offset must be >= 1")
            if limit is not None and limit < 1:
                raise ValueError("limit must be >= 1")
            all_lines = text.splitlines()
            start = (offset or 1) - 1
            if limit is not None:
                end = min(start + limit, len(all_lines))
            else:
                end = len(all_lines)
            text = "\n".join(all_lines[start:end])
        return ReadResult(
            digest=FileOps._digest(raw),
            is_symlink=os.path.islink(path),
            real_path=FileOps._real_path(path),
            content=text,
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
        FileOps._assert_not_symlink(path)
        # Protected-root + nonexistent-target hardening (no-op if guards not available)
        try:
            assertNotProtected(
                path
                if __import__("os").path.exists(path)
                else resolveDeepestExistingAncestor(path)
            )
        except PermissionError:
            raise
        except Exception:
            pass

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

        Args:
            path: Destination file path.
            content: Content to write or append.
            digest: Required when the file already exists.
            mode: ``\"overwrite\"`` or ``\"append\"``.

        Returns:
            Dict with updated ``digest``.
        """
        if mode not in {"overwrite", "append"}:
            raise ValueError('mode must be "overwrite" or "append"')
        FileOps._assert_not_symlink(path)
        try:
            assertNotProtected(
                path if os.path.exists(path) else resolveDeepestExistingAncestor(path)
            )
        except PermissionError:
            raise
        except Exception:
            pass

        existing = b""
        if os.path.exists(path):
            existing = FileOps._read_raw(path)
            FileOps._assert_digest(path, digest, existing)

        if mode == "append" and existing:
            existing_text, encoding, bom = FileOps._decode(existing)
            raw = bom + (existing_text + content).encode(encoding)
        elif existing:
            # Overwrite existing file: preserve original encoding instead of
            # silently converting to utf-8 (e.g. utf-16 files would corrupt).
            # Normalise CRLF the same way ``edit`` does.
            _existing_text, encoding, bom = FileOps._decode(existing)
            # Detect dominant line ending of the existing file to preserve it.
            line_ending = FileOps._detect_line_ending(_existing_text)
            normalised = content.replace("\r\n", "\n")
            if line_ending == "\r\n":
                normalised = normalised.replace("\n", "\r\n")
            raw = bom + normalised.encode(encoding)
        else:
            raw = content.encode("utf-8")

        if digest is not None:
            FileOps._atomic_write_guarded(path, raw, expected_digest=digest)
        else:
            FileOps._atomic_write(path, raw)

        return WriteResult(digest=FileOps._digest(raw))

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
    def _check_chunked_kwargs(action: str, kwargs: dict) -> None:  # type: ignore[no-untyped-def]
        allowed = FileOps._CHUNKED_ALLOWLISTS[action]
        extra = set(kwargs) - allowed
        if extra:
            raise ValueError(f"{action}: unexpected arguments: {sorted(extra)}")

    @staticmethod
    def _chunk_sha256(data: bytes) -> str:
        return hashlib.sha256(data).hexdigest()

    @staticmethod
    def _file_sha256(path: str) -> str:  # type: ignore[no-untyped-def]
        h = hashlib.sha256()
        with open(path, "rb") as f:
            for chunk in iter(lambda: f.read(1024 * 1024), b""):
                h.update(chunk)
        return h.hexdigest()

    DIFF_CAP = 4000
    _TRUNCATE_MARKER = "\n... [diff truncated, showing first {cap} chars] ..."

    @staticmethod
    def _cap_diff(diff: str, cap: int = DIFF_CAP) -> str:  # type: ignore[no-untyped-def]
        if len(diff) <= cap:
            return diff
        return diff[:cap] + FileOps._TRUNCATE_MARKER.format(cap=cap)

    @staticmethod
    def _make_patch_diff(path: str, old: str, new: str) -> str:
        return "\n".join(
            difflib.unified_diff(
                old.splitlines(),
                new.splitlines(),
                fromfile=f"a/{path}",
                tofile=f"b/{path}",
                lineterm="",
            )
        )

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
        check every entry in ``results``.

        Args:
            edits: List of edit dicts, each with:
                - path: target file path (required).
                - action: one of ``add`` | ``update`` | ``delete`` | ``move``.
                - old_string: expected substring for ``update`` (optional).
                - new_string: replacement / new content for ``add``/``update``.
                - move_path: destination for ``move``.
                - digest: SHA-256 digest for existing-file guard.

        Returns:
            Dict with ``results`` (per-file status) and combined ``diff``
            string capped at ~4000 chars with a truncate marker.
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
                # Hardening: protected roots + deepest-existing-ancestor resolution for missing targets
                # For missing paths, check the resolved deepest ancestor against protected roots
                check_path = (
                    resolveDeepestExistingAncestor(path)
                    if not os.path.exists(path)
                    else os.path.realpath(path)
                    if os.path.exists(path)
                    else path
                )
                # Use both raw and resolved for guard (belt and suspenders)
                assertNotProtected(path)
                enforcePolicy(path, operation="write")
                if check_path != path:
                    assertNotProtected(check_path)
                if action == "move" and move_path:
                    assertNotProtected(move_path)
                    enforcePolicy(move_path, operation="move")
                    if not os.path.exists(move_path):
                        assertNotProtected(resolveDeepestExistingAncestor(move_path))
                # Dispatch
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
                    if os.path.exists(path):
                        if digest is not None:
                            raw = FileOps._read_raw(path)
                            FileOps._assert_digest(path, digest, raw)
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
                    raw_new = new_string.encode("utf-8")
                    FileOps._atomic_write(path, raw_new)
                    diff_parts.append(FileOps._make_patch_diff(path, "", new_string))
                    results.append(
                        {
                            "path": path,
                            "action": action,
                            "status": "ok",
                            "digest": FileOps._digest(raw_new),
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
                    raw = FileOps._read_raw(path)
                    if digest is not None:
                        FileOps._assert_digest(path, digest, raw)
                    if len(raw) == 0:
                        _text, encoding, bom, line_ending, content = (
                            "",
                            "utf-8",
                            b"",
                            "\n",
                            "",
                        )
                    else:
                        _text, encoding, bom = FileOps._decode(raw)
                        line_ending = FileOps._detect_line_ending(_text)
                        content = _text.replace("\r\n", "\n")
                    if old_string is not None and new_string is not None:
                        old_norm = old_string.replace("\r\n", "\n")
                        new_norm = new_string.replace("\r\n", "\n")
                        if old_norm not in content:
                            results.append(
                                {
                                    "path": path,
                                    "action": action,
                                    "status": "error",
                                    "error": "old_string not found in file",
                                }
                            )
                            continue
                        count = content.count(old_norm)
                        if count > 1:
                            results.append(
                                {
                                    "path": path,
                                    "action": action,
                                    "status": "error",
                                    "error": f"old_string found {count} times; provide more context",
                                }
                            )
                            continue
                        new_content = content.replace(old_norm, new_norm, 1)
                    elif new_string is not None:
                        new_content = new_string.replace("\r\n", "\n")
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
                    diff_parts.append(
                        FileOps._make_patch_diff(path, content, new_content)
                    )
                    if line_ending == "\r\n":
                        new_content = new_content.replace("\n", "\r\n")
                    encoded = bom + new_content.encode(encoding)
                    FileOps._atomic_write(path, encoded)
                    results.append(
                        {
                            "path": path,
                            "action": action,
                            "status": "ok",
                            "digest": FileOps._digest(encoded),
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
                    raw = FileOps._read_raw(path)
                    if digest is not None:
                        FileOps._assert_digest(path, digest, raw)
                    try:
                        t2, _, _ = FileOps._decode(raw)
                        content2 = t2.replace("\r\n", "\n")
                    except Exception:
                        content2 = ""
                    diff_parts.append(FileOps._make_patch_diff(path, content2, ""))
                    os.unlink(path)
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
                    raw = FileOps._read_raw(path)
                    if digest is not None:
                        FileOps._assert_digest(path, digest, raw)
                    parent = os.path.dirname(os.path.abspath(move_path))
                    if parent and not os.path.exists(parent):
                        os.makedirs(parent, exist_ok=True)
                    FileOps._atomic_write(move_path, raw)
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
        """Return size, mtime, sha256 and is_file/is_dir for *path*.

        Use before ``read_chunk``/``write_chunk`` transfers to learn the size
        and verify integrity. Hashes the whole file; for text editing use
        ``read`` instead.

        Args:
            path: File path.
        """
        FileOps._check_chunked_kwargs("stat", {"path": path, **kwargs})
        p = Path(path)
        st = p.stat()
        return {
            "path": str(p),
            "size": st.st_size,
            "mtime": st.st_mtime,
            "sha256": FileOps._file_sha256(p),
            "is_file": p.is_file(),
            "is_dir": p.is_dir(),
        }

    @staticmethod
    @tool_metadata(tags={ToolTag.FILE_SYSTEM, ToolTag.READ_ONLY}, defer=True)  # type: ignore[misc]
    def read_chunk(
        path: str, offset: int, length: int, **kwargs: Any
    ) -> dict[str, Any]:
        """Read up to *length* raw bytes at *offset*; return base64 + sha256.

        For binary or large-file transfer; length is clamped at EOF, so
        compare the returned ``length`` to detect the end. For text use
        ``read``.

        Args:
            path: File path.
            offset: Byte offset (>=0).
            length: Bytes to read (>0).
        """
        FileOps._check_chunked_kwargs(
            "read_chunk", {"path": path, "offset": offset, "length": length, **kwargs}
        )
        if offset < 0 or length <= 0:
            raise ValueError("offset must be >=0 and length must be >0")
        p = Path(path)
        size = p.stat().st_size
        if offset > size:
            raise ValueError(f"offset {offset} beyond file size {size}")
        # Clamp length to EOF
        length = min(length, size - offset)
        with open(p, "rb") as f:
            f.seek(offset)
            data = f.read(length)
        b64 = base64.b64encode(data).decode("ascii")
        return {
            "path": str(p),
            "offset": offset,
            "length": len(data),
            "data_b64": b64,
            "sha256": FileOps._chunk_sha256(data),
        }

    @staticmethod
    @tool_metadata(tags={ToolTag.FILE_SYSTEM, ToolTag.DESTRUCTIVE}, defer=True)  # type: ignore[misc]
    def write_chunk(
        path: str, offset: int, data_b64: str, sha256: str | None = None, **kwargs: Any
    ) -> dict[str, Any]:
        """Write base64-decoded bytes at *offset* in *path*.

        Creates the file (and parent directories) if missing; a missing file
        with ``offset`` > 0 is zero-padded. Overwrites bytes in place and
        does not truncate. Validates per-chunk sha256 when provided. For text
        edits use ``edit``/``write``.

        Args:
            path: File path.
            offset: Byte offset (>=0).
            data_b64: Base64-encoded bytes to write.
            sha256: Optional expected hex sha256 of the decoded bytes.
        """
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
        if sha256 is not None and FileOps._chunk_sha256(data) != sha256.lower():
            raise ValueError(f"chunk sha256 mismatch: expected {sha256}")
        p = Path(path)
        if p.parent and str(p.parent) != ".":
            p.parent.mkdir(parents=True, exist_ok=True)
        # Grow / overwrite at offset
        if p.exists():
            with open(p, "r+b") as f:
                f.seek(offset)
                f.write(data)
        else:
            if offset != 0:
                # Sparse prefix: write zeros then data
                with open(p, "wb") as f:
                    if offset > 0:
                        f.write(b"\x00" * offset)
                    f.write(data)
            else:
                p.write_bytes(data)
        return {
            "path": str(p),
            "offset": offset,
            "written": len(data),
            "sha256": FileOps._chunk_sha256(data),
        }

    @staticmethod
    @tool_metadata(tags={ToolTag.FILE_SYSTEM, ToolTag.DESTRUCTIVE}, defer=True)  # type: ignore[misc]
    def copy(
        src: str, dst: str, overwrite: bool = False, **kwargs: Any
    ) -> dict[str, Any]:
        """Copy file *src* to *dst* (files only; directories are not supported).

        Args:
            src: Source path.
            dst: Destination path.
            overwrite: Allow overwriting *dst* when True.
        """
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
        if d.exists() and not overwrite:
            raise FileExistsError(f"destination exists: {d} (pass overwrite=True)")
        if d.parent and str(d.parent) != ".":
            d.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(s, d)
        return {
            "src": str(s),
            "dst": str(d),
            "size": d.stat().st_size,
            "sha256": FileOps._file_sha256(d),
        }

    @staticmethod
    @tool_metadata(tags={ToolTag.FILE_SYSTEM, ToolTag.DESTRUCTIVE}, defer=True)  # type: ignore[misc]
    def move(
        src: str, dst: str, overwrite: bool = False, **kwargs: Any
    ) -> dict[str, Any]:
        """Move or rename *src* to *dst* (file or directory).

        With ``overwrite`` the existing *dst* is removed first.

        Args:
            src: Source path.
            dst: Destination path.
            overwrite: Allow overwriting *dst* when True.
        """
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
        """Permanently delete *path* (file or directory); no trash, not undoable.

        Args:
            path: Path to delete.
            recursive: Required to delete a non-empty directory.
        """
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
        if not p.exists() and not p.is_symlink():
            raise FileNotFoundError(str(p))
        if p.is_dir() and not p.is_symlink():
            if recursive:
                shutil.rmtree(p)
            else:
                p.rmdir()  # raises OSError if non-empty
        else:
            p.unlink()
        return {"path": str(p), "deleted": True}

    # ======================
    #  Internal Utilities
    # ======================

    @staticmethod
    def _make_diff(ours: str, theirs: str) -> str:
        """Generate unified diff text between two strings."""
        return "\n".join(
            difflib.unified_diff(ours.splitlines(), theirs.splitlines(), lineterm="")
        )

    @staticmethod
    def _make_git_conflict(ours: str, theirs: str) -> str:
        """Generate git merge conflict marker text between two strings."""
        return f"<<<<<<< HEAD\n{ours}\n=======\n{theirs}\n>>>>>>> incoming\n"

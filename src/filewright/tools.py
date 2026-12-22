"""The compact, agent-facing Filewright API.

Register only Filewright with ToolRegistry. The original Python classes remain
available for existing library callers, not as additional agent tools.
"""

import hashlib
import io
import os
import stat
from pathlib import Path
from typing import Any, Literal

from ._metadata import ToolTag, tool_metadata
from .file_ops import FileOps as _FileOps
from .file_reader import _SUPPORTED_IMAGE_EXTENSIONS
from .file_reader import FileReader as _FileReader
from .file_search import FileSearch as _FileSearch
from .path_info import PathInfo as _PathInfo


class _HashingReader(io.RawIOBase):
    """Hash exactly the bytes consumed by the text decoder, including the BOM."""

    def __init__(self, raw: io.FileIO) -> None:
        self._raw = raw
        self.hash = hashlib.sha256()

    def readable(self) -> bool:
        return True

    def readinto(self, buffer) -> int:
        count = self._raw.readinto(buffer)
        if count is None:
            raise OSError("File read did not complete")
        self.hash.update(memoryview(buffer)[:count])
        return count


def _check_readable_file(path: str) -> None:
    if _FileOps._is_blocked_device(path) or _FileOps._is_blocked_device(
        os.path.realpath(path)
    ):
        raise ValueError(f"Refusing to read blocked device: {path}")
    if not stat.S_ISREG(os.stat(path).st_mode):
        raise ValueError(f"Expected a regular file: {path}")


def _read_text(path: str, offset: int, limit: int, line_numbers: bool) -> dict:
    # Stream the whole file once for its digest; retain only the selected lines.
    # The digest and displayed content therefore describe the same byte stream.
    selected: list[str] = []
    total = 0
    with io.FileIO(path, "rb") as raw:
        hashing = _HashingReader(raw)
        with io.BufferedReader(hashing) as buffered:
            encoding, bom = _FileOps._detect_encoding(buffered.peek(4))
            if bom:
                buffered.read(len(bom))
            with io.TextIOWrapper(buffered, encoding=encoding, newline="") as reader:
                for total, line in enumerate(reader, 1):
                    if offset <= total < offset + limit:
                        selected.append(line)
        digest = hashing.hash.hexdigest()

    if line_numbers:
        content = "\n".join(
            f"{n} | {line.rstrip(_LINE_ENDINGS)}"
            for n, line in enumerate(selected, offset)
        )
    else:
        content = "".join(selected)
    # byte-bounded result: truncate content if huge lines would blow budget
    from filewright.file_ops import FileOps as _FO

    content = _FO._cap_bytes(content)
    selected = (
        [_FO._truncate_line_bytes(s) for s in selected]
        if len(content) > _FO.MAX_RESULT_BYTES
        else selected
    )
    return {
        "digest": digest,
        "is_symlink": os.path.islink(path),
        "real_path": os.path.realpath(path),
        "offset": offset,
        "total_lines": total,
        "next_offset": offset + len(selected)
        if offset + len(selected) <= total
        else None,
        "content": content,
    }


_LINE_ENDINGS = "\r\n"


class Filewright:
    """Six filesystem tools. Use read/edit/write for source code, search to locate it."""

    @staticmethod
    @tool_metadata(
        tags={ToolTag.FILE_SYSTEM, ToolTag.READ_ONLY},
        read_only_hint=True,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=False,
    )
    def read(
        path: str,
        offset: int | None = None,
        limit: int | None = None,
        format: Literal["auto", "text", "pdf", "notebook", "image", "bytes"] = "auto",
        digest_only: bool = False,
        line_numbers: bool = False,
        max_size: int | None = None,
    ) -> Any:
        """Read files; automatically detect text, PDF, notebook, image or binary format.

        Text returns exact content, a digest (required by edit/write), total_lines
        and next_offset. Use format=text to read raw notebook JSON. Images return
        native multimodal content; bytes returns base64 and chunk SHA-256.

        Args:
            path: File path.
            offset: Start line/page (1-based), or byte offset (0-based).
            limit: Lines (default 2000), PDF pages (max 20), or bytes (default 8192).
            format: Override automatic format detection; bytes reads raw chunks.
            digest_only: Return whole-file SHA-256 and real path without content.
            line_numbers: Prefix text lines with their numbers (viewing only).
            max_size: Optional image base64 size budget in bytes.
        """
        _check_readable_file(path)
        if format not in {"auto", "text", "pdf", "notebook", "image", "bytes"}:
            raise ValueError(f"Unknown read format: {format}")
        if digest_only:
            return {
                "digest": _FileOps._digest_file(path),
                "is_symlink": os.path.islink(path),
                "real_path": os.path.realpath(path),
            }
        if format == "auto":
            ext = Path(path).suffix.lower()
            if ext == ".pdf":
                format = "pdf"
            elif ext == ".ipynb":
                format = "notebook"
            elif ext in _SUPPORTED_IMAGE_EXTENSIONS:
                format = "image"
            elif _FileOps._is_binary_path(path):
                format = "bytes"
            else:
                format = "text"
        if limit is not None and limit < 1:
            raise ValueError("limit must be >= 1")
        if max_size is not None and (format != "image" or max_size < 1):
            raise ValueError("max_size must be positive and is only for images")
        if line_numbers and format != "text":
            raise ValueError("line_numbers is only for text")
        if format == "bytes":
            return _FileOps.read_chunk(
                path, offset if offset is not None else 0, limit or 8192
            )
        if format in {"image", "notebook"}:
            if offset is not None or limit is not None:
                raise ValueError("Use format=text or bytes to page raw file content")
            if format == "image":
                return (
                    _FileReader.read_image(path)
                    if max_size is None
                    else _FileReader.read_image(path, max_size)
                )
            return _FileReader.read_notebook(path)
        start = offset if offset is not None else 1
        if start < 1:
            raise ValueError("offset must be >= 1 for text and PDF")
        if format == "pdf":
            return _FileReader.read_pdf(
                path, f"{start}-{start + min(limit or 20, 20) - 1}"
            )
        try:
            return _read_text(path, start, limit or 2000, line_numbers)
        except UnicodeDecodeError as exc:
            raise ValueError(
                "File is not supported text; use format='bytes' to read raw data"
            ) from exc

    @staticmethod
    @tool_metadata(
        tags={ToolTag.FILE_SYSTEM, ToolTag.DESTRUCTIVE},
        read_only_hint=False,
        destructive_hint=True,
        idempotent_hint=False,
        open_world_hint=False,
    )
    def write(
        path: str,
        content: str,
        digest: str | None = None,
        mode: Literal["overwrite", "append", "bytes"] = "overwrite",
        offset: int | None = None,
        sha256: str | None = None,
    ) -> dict:
        """Create, overwrite or append files. Prefer edit for local source changes.

        Existing text files require the digest from read; new files do not.
        Bytes mode writes a base64 chunk in place without truncating.

        Args:
            path: Destination file.
            content: Text, or base64 data in bytes mode.
            digest: Existing file digest for overwrite/append.
            mode: overwrite, append, or bytes (raw chunk).
            offset: Byte offset for bytes mode (default 0).
            sha256: Optional checksum of the decoded chunk in bytes mode.
        """
        if mode == "bytes":
            if digest is not None:
                raise ValueError("Use sha256 for chunk integrity, not digest")
            return _FileOps.write_chunk(
                path, offset if offset is not None else 0, content, sha256
            )
        if offset is not None or sha256 is not None:
            raise ValueError("offset and sha256 are only for bytes mode")
        return _FileOps.write(path, content, digest, mode)

    @staticmethod
    @tool_metadata(
        tags={ToolTag.FILE_SYSTEM, ToolTag.DESTRUCTIVE},
        read_only_hint=False,
        destructive_hint=True,
        idempotent_hint=False,
        open_world_hint=False,
    )
    def edit(
        path: str | None = None,
        old_string: str | None = None,
        new_string: str | None = None,
        digest: str | None = None,
        replace_all: bool = False,
        start_line: int | None = None,
        edits: list[dict[str, Any]] | None = None,
    ) -> dict:
        """Modify existing code by exact replacement, or apply a batch of edits.

        Single edit returns diff and updated digest; reread on digest conflict.
        Batch results are independent and may partially succeed: check each status.

        Args:
            path: File to edit (single edit).
            old_string: Exact unique text to replace (not empty).
            new_string: Replacement; empty string deletes old text.
            digest: SHA-256 from read (required for single edit).
            replace_all: Replace every match rather than one.
            start_line: Optional 1-based line hint to disambiguate a match.
            edits: Batch instead of single fields. Each item has path, action (add/update/delete/move), old_string (optional), new_string (add/update), move_path (move), digest (existing-file guard).
        """
        if edits is not None:
            if (
                any(
                    v is not None
                    for v in (path, old_string, new_string, digest, start_line)
                )
                or replace_all
            ):
                raise ValueError("Pass edits alone for a batch, or single-edit fields")
            return _FileOps.apply_patch(edits)
        if path is None or old_string is None or new_string is None or digest is None:
            raise ValueError(
                "Single edit requires path, old_string, new_string and digest"
            )
        return _FileOps.edit(
            path, old_string, new_string, digest, replace_all, start_line
        )

    @staticmethod
    @tool_metadata(
        tags={ToolTag.FILE_SYSTEM, ToolTag.READ_ONLY},
        read_only_hint=True,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=False,
    )
    def search(
        mode: Literal["glob", "grep", "tree"],
        pattern: str | None = None,
        path: str = ".",
        recursive: bool = True,
        file_pattern: str | None = None,
        max_results: int = 50,
        max_depth: int = 3,
        show_hidden: bool = False,
        respect_gitignore: bool | None = None,
    ) -> Any:
        """Find files by glob, matching lines by regex, or display a directory tree.

        Args:
            mode: glob (paths), grep (contents), tree (directory overview).
            pattern: Glob or regex, required for glob/grep.
            path: Search root, or individual file for grep.
            recursive: Recurse for glob/grep.
            file_pattern: File glob filter for grep/tree.
            max_results: Maximum grep matches (default 50, cap 200).
            max_depth: Tree depth (default 3).
            show_hidden: Include hidden entries in tree.
            respect_gitignore: Default auto in Git repos; false includes ignored files.
        """
        if mode == "tree":
            if pattern is not None:
                raise ValueError("Use file_pattern to filter a tree")
            return _FileSearch.tree(
                path, max_depth, show_hidden, file_pattern, respect_gitignore
            )
        if mode not in {"glob", "grep"}:
            raise ValueError(f"Unknown search mode: {mode}")
        if pattern is None:
            raise ValueError("pattern is required for glob/grep")
        if mode == "glob":
            return _FileSearch.glob(pattern, path, recursive, respect_gitignore)
        return _FileSearch.grep(
            pattern, path, recursive, file_pattern, max_results, respect_gitignore
        )

    @staticmethod
    @tool_metadata(
        tags={ToolTag.FILE_SYSTEM, ToolTag.READ_ONLY},
        read_only_hint=True,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=False,
    )
    def info(path: str, checksum: bool = False) -> dict:
        """Get existence, type, size, modification time and permissions.

        Args:
            path: File or directory path.
            checksum: Also compute SHA-256 for a regular file (reads entire file).
        """
        result: dict = dict(_PathInfo.info(path))
        if checksum and result.get("exists") and os.path.isfile(path):
            _check_readable_file(path)
            result.update(_FileOps.stat(path))
        return result

    @staticmethod
    @tool_metadata(
        tags={ToolTag.FILE_SYSTEM, ToolTag.DESTRUCTIVE},
        read_only_hint=False,
        destructive_hint=True,
        idempotent_hint=False,
        open_world_hint=False,
    )
    def manage(
        action: Literal["copy", "move", "delete"],
        path: str,
        destination: str | None = None,
        overwrite: bool = False,
        recursive: bool = False,
    ) -> dict:
        """Copy a file, move/rename a path, or permanently delete a path.

        Args:
            action: copy (files only), move (files/directories), delete.
            path: Source or path to delete.
            destination: Required for copy/move.
            overwrite: Replace existing destination for copy/move.
            recursive: Required to delete nonempty directories.
        """
        if action == "delete":
            if destination is not None or overwrite:
                raise ValueError("Delete uses path and recursive only")
            return _FileOps.delete(path, recursive)
        if action not in {"copy", "move"}:
            raise ValueError(f"Unknown manage action: {action}")
        if destination is None or recursive:
            raise ValueError(
                "Copy/move require destination; recursive is only for delete"
            )
        if action == "copy":
            return _FileOps.copy(path, destination, overwrite)
        return _FileOps.move(path, destination, overwrite)

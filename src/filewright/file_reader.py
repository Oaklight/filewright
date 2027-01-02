"""Multi-format file reader with line numbers and pagination.

``FileReader`` owns every read path and format dispatch: streaming text
windows with whole-file digest, PDF page ranges, notebooks, and images.
``FileOps.read`` and the ``Filewright`` facade both delegate here, so there
is exactly one text-read implementation, built on :mod:`filewright._io`.

Limits: text windows retain at most ``_io.MAX_RESULT_BYTES`` of content and
truncate individual lines at ``_io.MAX_LINE_BYTES``; notebooks and images
are refused above their size guards instead of being loaded whole.
"""

from __future__ import annotations

import base64
import io
import json
import logging
import os
import stat
from pathlib import Path
from typing import TYPE_CHECKING, Any

from . import _io
from ._io import TextStream, iter_lines, strip_eol  # noqa: F401
from ._metadata import ToolTag, tool_metadata

if TYPE_CHECKING:
    from toolregistry.llm import ContentBlock

logger = logging.getLogger(__name__)


def _cut_text_bytes(text: str, cap: int) -> str:
    """Truncate *text* to at most *cap* UTF-8 bytes on a character boundary."""
    raw = text.encode("utf-8")
    if len(raw) <= cap:
        return text
    cut = raw[: max(cap, 0)]
    while cut:
        try:
            return cut.decode("utf-8")
        except UnicodeDecodeError:
            cut = cut[:-1]
    return ""


def _validate_max_bytes(max_bytes: int | None) -> int | None:
    """Validate the optional hard UTF-8 byte cap."""
    if max_bytes is None:
        return None
    if isinstance(max_bytes, bool) or not isinstance(max_bytes, int) or max_bytes < 1:
        raise ValueError(f"max_bytes must be a positive integer, got {max_bytes!r}")
    return max_bytes


# Safety caps
_MAX_FILE_SIZE_BYTES = 10 * 1024 * 1024  # 10 MB for whole-file legacy reads
_MAX_NOTEBOOK_BYTES = 10 * 1024 * 1024
_MAX_IMAGE_INPUT_BYTES = 20 * 1024 * 1024
_MAX_LINES_DEFAULT = 2000
_MAX_PDF_PAGES = 20

# Image constants
_SUPPORTED_IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".gif", ".webp"}
_EXTENSION_TO_MIME = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
}
_MAX_IMAGE_SIZE_BYTES = 5 * 1024 * 1024  # 5 MB base64 budget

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

_BINARY_ALLOWLIST_EXTS: frozenset[str] = frozenset(
    {".pdf", ".ipynb", ".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg", ".svgz"}
)


def is_blocked_device(path: str) -> bool:
    return path in _BLOCKED_DEVICE_PATHS or (
        path.startswith("/proc/") and path.endswith(("/fd/0", "/fd/1", "/fd/2"))
    )


def is_binary_path(path: str) -> bool:
    ext = Path(path).suffix.lower()
    if not ext or ext in _BINARY_ALLOWLIST_EXTS:
        return False
    return ext in _BINARY_EXTENSIONS


def check_readable_file(path: str) -> None:
    """Refuse blocked devices and non-regular files (facade + legacy reads)."""
    if is_blocked_device(path) or is_blocked_device(os.path.realpath(path)):
        raise ValueError(f"Refusing to read blocked device: {path}")
    if not stat.S_ISREG(os.stat(path).st_mode):
        raise ValueError(f"Expected a regular file: {path}")


class FileReader:
    """Multi-format file reader with line numbers and pagination."""

    # ------------------------------------------------------------------
    # Text window: the one streaming text-read implementation
    # ------------------------------------------------------------------

    @staticmethod
    def read_text_window(
        path: str,
        offset: int = 1,
        limit: int | None = None,
        *,
        line_numbers: bool = False,
        max_bytes: int | None = None,
    ) -> dict[str, Any]:
        """Return a byte-bounded text window plus the whole-file digest.

        Streams the file once (hashing every byte, BOM included), counts all
        lines, and retains only lines in ``[offset, offset+limit)`` subject
        to the byte cap and per-line truncation.  ``content`` preserves
        original line endings; ``next_offset`` is ``None`` at end of file.

        ``max_bytes`` is a hard cap on the UTF-8 bytes of ``content`` (the
        historical ``MAX_RESULT_BYTES`` cap applies when omitted).  When a
        line does not fit, paging stops before it and ``next_offset`` points
        at that line; if the first line alone exceeds the cap, a byte-capped
        head of it is returned so paging still advances.
        """
        if offset < 1:
            raise ValueError("offset must be >= 1")
        if limit is not None and limit < 1:
            raise ValueError("limit must be >= 1")
        max_bytes = _validate_max_bytes(max_bytes)
        effective_limit = limit if limit is not None else _MAX_LINES_DEFAULT
        cap = max_bytes if max_bytes is not None else _io.MAX_RESULT_BYTES

        check_readable_file(path)
        retained: list[str] = []
        used = 0
        truncated = False
        total = 0
        digest = ""
        window_end = offset + effective_limit
        with TextStream(path) as stream:
            for line in iter_lines(stream.chunks(16384)):
                total += 1
                if truncated or not (offset <= total < window_end):
                    continue
                piece = f"{total} | {strip_eol(line)}" if line_numbers else line
                piece_bytes = len(piece.encode("utf-8"))
                separator = 1 if line_numbers and retained else 0
                if used + separator + piece_bytes > cap:
                    truncated = True
                    if not retained:
                        head = _cut_text_bytes(piece, cap)
                        if head:
                            retained.append(head)
                            used = len(head.encode("utf-8"))
                    continue
                retained.append(piece)
                used += separator + piece_bytes
            digest = stream.digest

        content = "\n".join(retained) if line_numbers else "".join(retained)
        if truncated and max_bytes is None:
            content += f"\n…[result truncated at {_io.MAX_RESULT_BYTES} bytes]"
        last_returned = offset + len(retained) - 1 if retained else offset - 1
        return {
            "digest": digest,
            "is_symlink": os.path.islink(path),
            "real_path": os.path.realpath(path),
            "offset": offset,
            "total_lines": total,
            "next_offset": (last_returned + 1 if last_returned < total else None)
            if retained
            else (offset if offset <= total else None),
            "content": content,
            "content_bytes": len(content.encode("utf-8")),
            "truncated": truncated,
            "byte_limit": cap,
            "max_bytes": max_bytes,
        }

    @staticmethod
    @tool_metadata(
        defer=True,
        tags={ToolTag.FILE_SYSTEM, ToolTag.READ_ONLY},
        read_only_hint=True,
        idempotent_hint=True,
        open_world_hint=False,
    )
    def read(
        path: str,
        offset: int = 1,
        limit: int | None = None,
        max_bytes: int | None = None,
    ) -> str:
        """Read a text file with line numbers; use for viewing and paging.

        Returns at most 2000 lines per call; the header says how to continue.
        Files over 10 MB are refused unless ``offset`` or ``limit`` is given,
        in which case only the requested window is returned. Not for PDFs,
        notebooks or images (use ``read_pdf``/``read_notebook``/``read_image``),
        and the output has no digest: use ``FileOps.read`` before editing.

        Args:
            path: Path to file.
            offset: Starting line number (1-indexed). Defaults to 1.
            limit: Maximum number of lines to read (>= 1). Defaults to 2000.
            max_bytes: Optional hard cap on UTF-8 bytes of line content.

        Returns:
            File content with line numbers in ``"N | content"`` format.
            Includes a metadata header with file path, total lines, and
            the range actually read.

        Raises:
            FileNotFoundError: If the file does not exist.
            IsADirectoryError: If the path is a directory.
            ValueError: If offset or limit is less than 1.
        """
        if is_blocked_device(path):
            raise ValueError(
                f"Refusing to read blocked device file: {path}. This device would block or produce infinite output."
            )
        if is_binary_path(path):
            ext = Path(path).suffix.lower()
            raise ValueError(
                f"Refusing to read binary file: {path} ({ext}). "
                "Use FileReader.read_image / read_pdf / read_notebook for those formats."
            )
        p = Path(path)
        if not p.exists():
            raise FileNotFoundError(f"File not found: {path}")
        if p.is_dir():
            raise IsADirectoryError(f"Path is a directory, not a file: {path}")
        if offset < 1:
            raise ValueError("offset must be >= 1")
        if limit is not None and limit < 1:
            raise ValueError("limit must be >= 1")
        max_bytes = _validate_max_bytes(max_bytes)
        effective_limit = limit if limit is not None else _MAX_LINES_DEFAULT

        file_size = p.stat().st_size
        if file_size > _MAX_FILE_SIZE_BYTES and offset == 1 and limit is None:
            return (
                f"[File too large: {file_size:,} bytes "
                f"(limit {_MAX_FILE_SIZE_BYTES:,}). "
                f"Pass offset and limit to read a segment, e.g. offset=1, limit=500.]"
            )

        window = FileReader._read_window_numbered(
            path, offset, effective_limit, max_bytes
        )
        total_lines = window["total_lines"]
        selected = window["lines"]

        def _render(lines: list[str]) -> str:
            end = offset - 1 + len(lines)
            width = len(str(max(end, 1)))
            numbered = [
                f"{i + offset:>{width}} | {line}" for i, line in enumerate(lines)
            ]
            range_str = f"{offset}-{end}" if lines else "none"
            header = f"[{path}] lines {range_str} of {total_lines}"
            if end < total_lines:
                header += f" (use offset={end + 1} to read more)"
            return header + "\n" + "\n".join(numbered)

        result = _render(selected)
        if max_bytes is not None:
            while len(result.encode("utf-8")) > max_bytes:
                if len(selected) <= 1:
                    # Keep the header's continuation hint pointing past this
                    # line instead of dropping every line and suggesting the
                    # same offset again; cut the rendered head to the cap.
                    result = _cut_text_bytes(result, max_bytes)
                    break
                selected = selected[:-1]
                result = _render(selected)
        return result

    @staticmethod
    def _read_window_numbered(
        path: str,
        offset: int,
        limit: int,
        max_bytes: int | None = None,
    ) -> dict[str, Any]:
        selected: list[str] = []
        retained_bytes = 0
        total = 0
        truncated = False
        cap = max_bytes if max_bytes is not None else _io.MAX_RESULT_BYTES
        with TextStream(path) as stream:
            for line in iter_lines(stream.chunks(16384)):
                total += 1
                if truncated or not (offset <= total < offset + limit):
                    continue
                clean = strip_eol(line)
                piece_bytes = len(clean.encode("utf-8"))
                if retained_bytes + piece_bytes > cap:
                    truncated = True
                    if not selected:
                        head = _cut_text_bytes(clean, cap)
                        if head:
                            selected.append(head)
                    continue
                selected.append(clean)
                retained_bytes += piece_bytes
        return {"total_lines": total, "lines": selected}

    @staticmethod
    @tool_metadata(
        defer=True,
        tags={ToolTag.FILE_SYSTEM, ToolTag.READ_ONLY},
        read_only_hint=True,
        idempotent_hint=True,
        open_world_hint=False,
    )
    def read_pdf(
        path: str,
        pages: str | None = None,
    ) -> str:
        """Extract text from a PDF file with page range support.

        Args:
            path: Path to PDF file.
            pages: Page range string (e.g. ``"1-5"``, ``"3"``, ``"3-"``).
                Defaults to first 20 pages.

        Returns:
            Extracted text with page markers.

        Raises:
            FileNotFoundError: If the file does not exist.
            ValueError: If page range is invalid or no PDF library available.
        """
        p = Path(path)
        if not p.exists():
            raise FileNotFoundError(f"File not found: {path}")

        start, end = FileReader._parse_page_range(pages) if pages else (0, -1)

        try:
            from pypdf import PdfReader  # noqa: F401

            return FileReader._read_pdf_pypdf(p, start, end)
        except ImportError:
            pass

        try:
            import pdfplumber  # noqa: F401

            return FileReader._read_pdf_pdfplumber(p, start, end)
        except ImportError:
            raise ValueError(
                "No PDF library available. Install with: pip install pypdf"
            ) from None

    @staticmethod
    @tool_metadata(
        defer=True,
        tags={ToolTag.FILE_SYSTEM, ToolTag.READ_ONLY},
        read_only_hint=True,
        idempotent_hint=True,
        open_world_hint=False,
    )
    def read_notebook(path: str) -> str:
        """Read a Jupyter notebook and return formatted cell contents.

        Uses stdlib ``json`` only — no external dependencies.  Refuses
        notebooks over the size guard instead of loading them whole.

        Args:
            path: Path to ``.ipynb`` file.

        Returns:
            All cells with type markers (code/markdown) and outputs.

        Raises:
            FileNotFoundError: If the file does not exist.
            ValueError: If the file is not a valid notebook or is too large.
        """
        p = Path(path)
        if not p.exists():
            raise FileNotFoundError(f"File not found: {path}")
        size = p.stat().st_size
        if size > _MAX_NOTEBOOK_BYTES:
            raise ValueError(
                f"Notebook too large: {size:,} bytes "
                f"(limit {_MAX_NOTEBOOK_BYTES:,}). Use format=text to page it."
            )
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except json.JSONDecodeError as e:
            raise ValueError(f"Invalid notebook JSON: {e}") from e

        if "cells" not in data:
            raise ValueError(f"Not a valid Jupyter notebook (no 'cells' key): {path}")

        lang = "python"
        kernel_info = data.get("metadata", {}).get("kernelspec", {})
        if kernel_info.get("language"):
            lang = kernel_info["language"]

        lines: list[str] = []
        lines.append(f"[Notebook: {path}]")

        for i, cell in enumerate(data["cells"]):
            cell_type = cell.get("cell_type", "unknown")
            source = "".join(cell.get("source", []))

            lines.append(f"\n--- Cell {i + 1} [{cell_type}] ---")

            if cell_type == "code":
                lines.append(f"```{lang}")
                lines.append(source)
                lines.append("```")

                for output in cell.get("outputs", []):
                    output_text = FileReader._extract_notebook_output(output)
                    if output_text:
                        lines.append(f"Output:\n{output_text}")
            else:
                lines.append(source)

        return "\n".join(lines)

    @staticmethod
    @tool_metadata(
        defer=True,
        tags={ToolTag.FILE_SYSTEM, ToolTag.READ_ONLY},
        read_only_hint=True,
        idempotent_hint=True,
        open_world_hint=False,
    )
    def read_image(
        path: str,
        max_size: int = _MAX_IMAGE_SIZE_BYTES,
    ) -> list[ContentBlock]:
        """Read an image file and return as multimodal content blocks.

        Refuses inputs above ``_MAX_IMAGE_INPUT_BYTES`` rather than loading
        them whole; oversized results are downsampled when Pillow exists.

        Args:
            path: Path to image file (.png, .jpg, .jpeg, .gif, .webp).
            max_size: Maximum base64-encoded size in bytes. Defaults to 5 MB.
        """
        from toolregistry.llm import Base64ImageSource, ImageBlock, TextBlock

        p = Path(path)
        if not p.exists():
            raise FileNotFoundError(f"File not found: {path}")

        ext = p.suffix.lower()
        if ext not in _SUPPORTED_IMAGE_EXTENSIONS:
            raise ValueError(
                f"Unsupported image format: '{ext}'. "
                f"Supported: {', '.join(sorted(_SUPPORTED_IMAGE_EXTENSIONS))}"
            )

        raw_size = p.stat().st_size
        if raw_size > _MAX_IMAGE_INPUT_BYTES:
            raise ValueError(
                f"Image too large: {raw_size:,} bytes "
                f"(limit {_MAX_IMAGE_INPUT_BYTES:,})."
            )

        media_type = _EXTENSION_TO_MIME[ext]
        img_data = p.read_bytes()

        b64_data = base64.b64encode(img_data).decode("ascii")

        if len(b64_data) > max_size:
            img_data, media_type = FileReader._downsample_image(
                img_data, media_type, max_size
            )
            b64_data = base64.b64encode(img_data).decode("ascii")

        return [
            TextBlock(
                type="text", text=f"[Image: {p.name} ({media_type}, {raw_size} bytes)]"
            ),
            ImageBlock(
                type="image",
                source=Base64ImageSource(
                    type="base64",
                    media_type=media_type,
                    data=b64_data,
                ),
            ),
        ]

    @staticmethod
    def read_dispatch(
        path: str,
        *,
        offset: int | None = None,
        limit: int | None = None,
        format: str = "auto",
        digest_only: bool = False,
        line_numbers: bool = False,
        max_size: int | None = None,
        max_bytes: int | None = None,
    ) -> Any:
        """Format dispatch shared by the facade (no tool metadata here)."""
        check_readable_file(path)
        if format not in {"auto", "text", "pdf", "notebook", "image", "bytes"}:
            raise ValueError(f"Unknown read format: {format}")
        if digest_only:
            return {
                "digest": _io.digest_file(path),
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
            elif is_binary_path(path):
                format = "bytes"
            else:
                format = "text"
        if limit is not None and limit < 1:
            raise ValueError("limit must be >= 1")
        max_bytes = _validate_max_bytes(max_bytes)
        if max_size is not None and (format != "image" or max_size < 1):
            raise ValueError("max_size must be positive and is only for images")
        if line_numbers and format != "text":
            raise ValueError("line_numbers is only for text")
        if max_bytes is not None and format not in {"text", "bytes"}:
            raise ValueError("max_bytes is only for text and bytes reads")
        if format == "bytes":
            from filewright.file_ops import FileOps

            chunk_length = limit or 8192
            if max_bytes is not None:
                chunk_length = min(chunk_length, max_bytes)
            return FileOps.read_chunk(
                path, offset if offset is not None else 0, chunk_length
            )
        if format in {"image", "notebook"}:
            if offset is not None or limit is not None:
                raise ValueError("Use format=text or bytes to page raw file content")
            if format == "image":
                return (
                    FileReader.read_image(path)
                    if max_size is None
                    else FileReader.read_image(path, max_size)
                )
            return FileReader.read_notebook(path)
        start = offset if offset is not None else 1
        if start < 1:
            raise ValueError("offset must be >= 1 for text and PDF")
        if format == "pdf":
            return FileReader.read_pdf(
                path, f"{start}-{start + min(limit or 20, 20) - 1}"
            )
        try:
            return FileReader.read_text_window(
                path,
                start,
                limit or 2000,
                line_numbers=line_numbers,
                max_bytes=max_bytes,
            )
        except UnicodeDecodeError as exc:
            raise ValueError(
                "File is not supported text; use format='bytes' to read raw data"
            ) from exc

    @staticmethod
    def _downsample_image(
        img_data: bytes,
        media_type: str,
        max_size: int,
    ) -> tuple[bytes, str]:
        """Downsample an image to fit within the base64 size budget."""
        try:
            from PIL import Image
        except ImportError:
            logger.warning(
                "Pillow not installed; returning original image without "
                "compression. Install with: pip install Pillow"
            )
            return img_data, media_type

        current_b64_size = len(base64.b64encode(img_data))
        if current_b64_size == 0:
            return img_data, media_type
        target_ratio = max_size / current_b64_size

        img = Image.open(io.BytesIO(img_data))

        buf = io.BytesIO()

        if media_type == "image/jpeg":
            quality = max(int(85 * target_ratio), 20)
            img = img.convert("RGB") if img.mode != "RGB" else img
            img.save(buf, format="JPEG", quality=quality)
            return buf.getvalue(), "image/jpeg"

        if media_type == "image/png":
            # Convert to JPEG for better compression; handle transparency
            quality = max(int(75 * target_ratio), 15)
            if img.mode in ("RGBA", "LA", "P"):
                background = Image.new("RGB", img.size, (255, 255, 255))
                if img.mode == "P":
                    img = img.convert("RGB")
                background.paste(img, mask=img.split()[-1])
                img = background
            else:
                img = img.convert("RGB")
            img.save(buf, format="JPEG", quality=quality)
            return buf.getvalue(), "image/jpeg"

        if media_type == "image/webp":
            quality = max(int(80 * target_ratio), 15)
            img = img.convert("RGB") if img.mode not in ("RGB", "RGBA") else img
            img.save(buf, format="WEBP", quality=quality)
            return buf.getvalue(), "image/webp"

        if media_type == "image/gif":
            # Extract first frame and convert to JPEG
            quality = max(int(70 * target_ratio), 15)
            img = img.convert("RGB")
            img.save(buf, format="JPEG", quality=quality)
            return buf.getvalue(), "image/jpeg"

        return img_data, media_type

    # --- Private helpers ---

    @staticmethod
    def _parse_page_range(pages: str | None) -> tuple[int, int]:
        """Parse a page range string into (start, end) 0-indexed."""
        if pages is None:
            return (0, -1)

        pages = pages.strip()
        if "-" in pages:
            parts = pages.split("-", 1)
            try:
                start = int(parts[0]) - 1
                end = int(parts[1]) - 1 if parts[1] else -1
            except ValueError:
                raise ValueError(f"Invalid page range: {pages}") from None
        else:
            try:
                start = int(pages) - 1
                end = start
            except ValueError:
                raise ValueError(f"Invalid page range: {pages}") from None

        if start < 0:
            raise ValueError(f"Page numbers must be >= 1, got: {pages}")
        if end != -1 and end < start:
            raise ValueError(f"End page must be >= start page: {pages}")

        return (start, end)

    @staticmethod
    def _clamp_page_range(start: int, end: int, total_pages: int) -> tuple[int, int]:
        """Clamp page range to valid bounds, capped at ``_MAX_PDF_PAGES``."""
        if end == -1:
            end = total_pages - 1
        end = min(end, total_pages - 1)

        if end - start + 1 > _MAX_PDF_PAGES:
            end = start + _MAX_PDF_PAGES - 1

        return (start, end)

    @staticmethod
    def _read_pdf_pypdf(p: Path, start: int, end: int) -> str:
        """Extract text from PDF using pypdf."""
        from pypdf import PdfReader

        reader = PdfReader(str(p))
        total = len(reader.pages)
        start, end = FileReader._clamp_page_range(start, end, total)

        lines: list[str] = [f"[PDF: {p.name}] pages {start + 1}-{end + 1} of {total}"]

        for i in range(start, end + 1):
            text = reader.pages[i].extract_text() or ""
            lines.append(f"\n--- Page {i + 1} ---")
            lines.append(text)

        return "\n".join(lines)

    @staticmethod
    def _read_pdf_pdfplumber(p: Path, start: int, end: int) -> str:
        """Extract text from PDF using pdfplumber."""
        import pdfplumber

        with pdfplumber.open(str(p)) as pdf:
            total = len(pdf.pages)
            start, end = FileReader._clamp_page_range(start, end, total)

            lines: list[str] = [
                f"[PDF: {p.name}] pages {start + 1}-{end + 1} of {total}"
            ]

            for i in range(start, end + 1):
                text = pdf.pages[i].extract_text() or ""
                lines.append(f"\n--- Page {i + 1} ---")
                lines.append(text)

        return "\n".join(lines)

    @staticmethod
    def _extract_notebook_output(output: dict) -> str | None:
        """Extract text from a single notebook cell output."""
        output_type = output.get("output_type", "")

        if output_type == "stream":
            text = "".join(output.get("text", []))
            if len(text) > 10240:
                return f"[Output truncated: {len(text):,} chars]"
            return text

        if output_type in ("execute_result", "display_data"):
            data = output.get("data", {})
            # Prefer text/plain, skip images (not representable as text)
            if "text/plain" in data:
                text = "".join(data["text/plain"])
                if len(text) > 10240:
                    return f"[Output truncated: {len(text):,} chars]"
                return text
            if "text/html" in data:
                return "[HTML output omitted]"
            if any(k.startswith("image/") for k in data):
                return "[Image output omitted]"

        if output_type == "error":
            ename = output.get("ename", "Error")
            evalue = output.get("evalue", "")
            return f"{ename}: {evalue}"

        return None


def _eol_of(line: str) -> str:
    if line.endswith("\r\n"):
        return "\r\n"
    if line.endswith("\n") or line.endswith("\r"):
        return line[-1]
    return ""


def _renumber(retained: list[str], offset: int, truncated: bool) -> str:
    parts: list[str] = []
    for i, piece in enumerate(retained):
        body = strip_eol(piece)
        parts.append(f"{offset + i} | {body}")
    content = "\n".join(parts)
    if truncated:
        content += f"\n…[result truncated at {_io.MAX_RESULT_BYTES} bytes]"
    return content

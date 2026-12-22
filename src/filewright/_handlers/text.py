"""Text file handler — delegates to the shared _io primitives."""

from __future__ import annotations

from filewright._io import decode_bytes, detect_encoding, detect_line_ending
from filewright.file_ops import FileOps as _FileOps

decode = decode_bytes
read_with_metadata = _FileOps._read_with_metadata

__all__ = ["detect_encoding", "detect_line_ending", "decode", "read_with_metadata"]

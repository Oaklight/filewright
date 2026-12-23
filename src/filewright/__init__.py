"""filewright — atomic file operations toolkit for LLM agents.

Denylists (4, intentionally split by concern — keep here as index):
  1. BLOCKED_DEVICE_PATHS  — file_ops.py  — /dev/zero etc., FIFO, blocking devices
  2. SENSITIVE_SUFFIXES    — _path/policy.py — ~/.ssh/authorized_keys, /etc/shadow etc. (when no allowed_roots)
  3. BINARY_EXTENSIONS     — file_ops.py — .zip/.exe/.mp3 etc. refused by FileOps.read
  4. BINARY_ALLOWLIST_EXTS — file_ops.py — .pdf/.ipynb/.png etc. exempted from (3)
If you add a new denylist, document it here.
"""

from filewright._path.ignore import GitIgnoreFilter
from filewright.file_ops import ApplyPatchResult, EditItem, FileOps
from filewright.file_reader import FileReader
from filewright.file_search import FileSearch
from filewright.path_info import PathInfo
from filewright.tools import Filewright

__version__ = "0.14.0.dev1"

__all__ = [
    "ApplyPatchResult",
    "EditItem",
    "FileOps",
    "FileReader",
    "FileSearch",
    "Filewright",
    "GitIgnoreFilter",
    "PathInfo",
    "__version__",
]

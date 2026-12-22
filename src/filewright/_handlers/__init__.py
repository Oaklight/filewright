"""File-format handler delegates (kept for import compatibility).

The real owners are ``FileReader`` (reads), ``FileOps`` (mutations) and
the shared ``_io`` primitives; these modules only re-export them.
"""

from filewright._handlers import binary, text  # noqa: F401

__all__ = ["binary", "text"]

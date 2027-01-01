"""Optional server exposure for filewright — requires ``pip install filewright[server]``.

Core ``filewright`` stays zero-dependency and is never imported by
``toolregistry-hub``'s submodule shim through this module.
"""

from __future__ import annotations

from pathlib import Path

try:
    from toolregistry import ToolRegistry, ToolTag  # noqa: F401
    from toolregistry_server import ServerIdentity
    from toolregistry_server.app import App
    from toolregistry_server.cli import CLI

    _SERVER_AVAILABLE = True
except ImportError:  # pragma: no cover - optional dep
    _SERVER_AVAILABLE = False
    ToolRegistry = None  # type: ignore[assignment,misc]
    ServerIdentity = None  # type: ignore[assignment,misc]
    App = object  # type: ignore[assignment,misc]
    CLI = object  # type: ignore[assignment,misc]
    ToolTag = None  # type: ignore[assignment,misc]

from filewright import Filewright, __version__

SERVER_NAME = "filewright"
SERVER_DESCRIPTION = "Atomic file operations for LLM agents (standalone)"

_DEFAULT_CONFIG = Path(__file__).with_name("data") / "default.yaml"


def _require_server_deps() -> None:
    if not _SERVER_AVAILABLE:
        raise ImportError(
            "filewright server layer requires the [server] extra: "
            "pip install 'filewright[server]' (pulls toolregistry + toolregistry-server)"
        )


def build_registry(**kwargs):
    """Build a :class:`ToolRegistry` with the filewright tools exposed."""
    _require_server_deps()
    registry = ToolRegistry(name="filewright")
    registry.register(Filewright, namespace="filewright")
    return registry


class FilewrightApp(App):  # type: ignore[valid-type,misc]
    """Standalone server app for filewright."""

    def __init__(self, identity=None, **kwargs) -> None:
        _require_server_deps()
        ident = identity or ServerIdentity(
            name=SERVER_NAME,
            version=__version__,
            description=SERVER_DESCRIPTION,
        )
        super().__init__(identity=ident)
        self._filewright_kwargs = kwargs

    def prepare_registry(self, **kwargs):  # type: ignore[override]
        registry = kwargs.get("registry")
        if registry is None:
            registry = build_registry(**self._filewright_kwargs)
        return registry


def build_app(**kwargs) -> App:
    """Create a :class:`FilewrightApp` ready to serve."""
    return FilewrightApp(**kwargs)


class FilewrightCLI(CLI):  # type: ignore[valid-type,misc]
    """``filewright-server`` command line on the toolregistry-server CLI.

    Every serving command (``openapi``, ``mcp``, ``gateway``) defaults
    ``--config`` to the packaged config file.  :class:`FilewrightApp` builds
    its registry directly, so the file only supplies OAuth and gateway
    settings.  Server 0.13 moved the admin panel to the gateway; enable it
    with ``filewright-server gateway --admin --admin-token-file PATH``.
    """

    def __init__(self, app: FilewrightApp | None = None) -> None:
        _require_server_deps()
        super().__init__(app=app or FilewrightApp())

    def configure_subparsers(self, subparsers) -> None:
        for name in ("openapi", "mcp", "gateway"):
            parser = subparsers.get(name)
            if parser is None:
                continue
            parser.set_defaults(config=str(_DEFAULT_CONFIG))

    def dispatch(self, parsed) -> None:
        super().dispatch(parsed)


def main(argv: list[str] | None = None) -> None:
    """CLI entry point for ``filewright-server``."""
    _require_server_deps()
    return FilewrightCLI().main(argv)


if __name__ == "__main__":  # pragma: no cover
    main()

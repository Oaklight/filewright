"""Tests for the standalone filewright server CLI (optional extra)."""

from __future__ import annotations

import argparse

import pytest

pytest.importorskip("toolregistry_server")


def test_cli_exposes_server_subcommands():
    from filewright.server import FilewrightCLI

    parser = FilewrightCLI().create_parser()
    subparsers = next(
        action
        for action in parser._actions
        if isinstance(action, argparse._SubParsersAction)
    )
    for command in ("openapi", "mcp", "gateway", "keys"):
        assert command in subparsers.choices


@pytest.mark.parametrize("command", ["openapi", "mcp", "gateway"])
def test_serving_commands_default_to_packaged_config(command):
    from filewright.server import _DEFAULT_CONFIG, FilewrightCLI

    parsed = FilewrightCLI().create_parser().parse_args([command])
    assert parsed.command == command
    assert parsed.config == str(_DEFAULT_CONFIG)
    assert _DEFAULT_CONFIG.is_file()


def test_old_admin_port_flag_is_not_accepted():
    from filewright.server import FilewrightCLI

    with pytest.raises(SystemExit):
        FilewrightCLI().create_parser().parse_args(["gateway", "--admin-port", "8001"])


def test_app_builds_registry_and_identity():
    from filewright import __version__
    from filewright.server import FilewrightApp, build_app, build_registry

    app = build_app()
    assert isinstance(app, FilewrightApp)
    assert app.identity.name == "filewright"
    assert app.identity.version == __version__

    expected = {
        f"filewright-{name}"
        for name in ("read", "write", "edit", "search", "info", "manage")
    }
    assert {
        schema["function"]["name"] for schema in app.prepare_registry().get_schemas()
    } == expected
    assert {
        schema["function"]["name"] for schema in build_registry().get_schemas()
    } == expected

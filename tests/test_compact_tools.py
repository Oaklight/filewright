"""End-to-end coverage of the six-tool facade and actual tool discovery."""

import base64
import hashlib
import json

import pytest

from filewright import FileOps, FileReader, Filewright


@pytest.mark.parametrize("encoding", ["utf-8", "utf-8-sig", "utf-16-le", "utf-16-be"])
def test_read_window_and_edit_same_digest(tmp_path, encoding):
    p = tmp_path / "example.txt"
    bom = {"utf-16-le": b"\xff\xfe", "utf-16-be": b"\xfe\xff"}.get(encoding, b"")
    raw = bom + "first\r\nsecond\r\nthird".encode(encoding)
    p.write_bytes(raw)
    result = Filewright.read(str(p), offset=2, limit=1)
    assert result["content"] == "second\r\n"
    assert result["digest"] == hashlib.sha256(raw).hexdigest()
    assert result["total_lines"] == 3
    assert result["next_offset"] == 3
    assert Filewright.read(str(p), offset=3)["next_offset"] is None
    assert Filewright.read(str(p), offset=9)["content"] == ""
    assert (
        Filewright.read(str(p), line_numbers=True)["content"]
        == "1 | first\n2 | second\n3 | third"
    )
    edit = Filewright.edit(str(p), "second", "SECOND", result["digest"])
    assert edit["digest"] == FileOps.read(str(p), digest_only=True)["digest"]
    assert p.read_bytes() == bom + "first\r\nSECOND\r\nthird".encode(encoding)


def test_read_default_bounded_and_empty(tmp_path):
    p = tmp_path / "large.txt"
    p.write_text("line\n" * 2500)
    result = Filewright.read(str(p))
    assert result["total_lines"] == 2500
    assert result["next_offset"] == 2001
    assert result["content"].count("\n") == 2000
    p.write_text("")
    assert Filewright.read(str(p))["total_lines"] == 0


def test_write_and_batch_edit(tmp_path):
    p = str(tmp_path / "a.py")
    result = Filewright.write(p, "hello\n")
    with pytest.raises(ValueError, match="digest"):
        Filewright.write(p, "unsafe overwrite")
    Filewright.write(p, "world\n", result["digest"], mode="append")
    fresh = Filewright.read(p)
    batch = Filewright.edit(
        edits=[
            {
                "path": p,
                "action": "update",
                "old_string": "hello",
                "new_string": "hi",
                "digest": fresh["digest"],
            },
            {"path": str(tmp_path / "missing"), "action": "delete"},
        ]
    )
    assert [e["status"] for e in batch["results"]] == ["ok", "error"]
    assert Filewright.read(p)["content"] == "hi\nworld\n"
    with pytest.raises(ValueError, match="digest"):
        Filewright.edit(p, "hi", "hello", fresh["digest"])


def test_binary_read_write_and_info(tmp_path):
    p = str(tmp_path / "file.bin")
    value = b"abcdef"
    digest = hashlib.sha256(value).hexdigest()
    Filewright.write(p, base64.b64encode(value).decode(), mode="bytes", sha256=digest)
    chunk = Filewright.read(p, offset=1, limit=3)
    assert base64.b64decode(chunk["data_b64"]) == b"bcd"
    assert Filewright.read(p, digest_only=True)["digest"] == digest
    assert Filewright.info(p, checksum=True)["sha256"] == digest
    assert Filewright.info(p)["size"] == 6
    assert Filewright.info(str(tmp_path / "missing")) == {"exists": False}


def test_search_and_manage(tmp_path):
    p = str(tmp_path / "a.py")
    q = str(tmp_path / "b.py")
    r = str(tmp_path / "renamed.py")
    Filewright.write(p, "needle\n")
    assert Filewright.search("glob", "*.py", str(tmp_path)) == ["a.py"]
    assert Filewright.search("grep", "needle", str(tmp_path))[0]["line_number"] == 1
    assert "a.py" in Filewright.search("tree", path=str(tmp_path))
    Filewright.manage("copy", p, q)
    Filewright.manage("move", q, r)
    Filewright.manage("delete", r)
    assert not Filewright.info(r)["exists"]
    assert Filewright.info(p)["exists"]


def test_automatic_notebook_and_raw_text(tmp_path):
    p = tmp_path / "test.ipynb"
    p.write_text(
        json.dumps({"cells": [{"cell_type": "markdown", "source": ["hello"]}]})
    )
    assert "hello" in Filewright.read(str(p))
    assert json.loads(Filewright.read(str(p), format="text")["content"])["cells"]


def test_auto_pdf_and_image_preserve_handler_results(tmp_path, monkeypatch):
    pdf = tmp_path / "paper.pdf"
    image = tmp_path / "photo.png"
    pdf.touch()
    image.touch()
    monkeypatch.setattr(
        FileReader, "read_pdf", staticmethod(lambda path, pages=None: (path, pages))
    )
    blocks = [
        {"type": "text", "text": "image"},
        {
            "type": "image",
            "source": {"type": "base64", "media_type": "image/png", "data": "YWJj"},
        },
    ]
    monkeypatch.setattr(
        FileReader, "read_image", staticmethod(lambda path, max_size=None: blocks)
    )
    assert Filewright.read(str(pdf), offset=3, limit=30) == (str(pdf), "3-22")
    assert Filewright.read(str(image)) is blocks


def test_invalid_modes_and_args(tmp_path):
    p = str(tmp_path / "a.txt")
    Filewright.write(p, "hello")
    for args in ({"offset": 0}, {"limit": 0}, {"format": "unsupported"}):
        with pytest.raises(ValueError):
            Filewright.read(p, **args)
    with pytest.raises(ValueError):
        Filewright.edit(path=p, edits=[])
    with pytest.raises(ValueError):
        Filewright.search("grep")
    with pytest.raises(ValueError):
        Filewright.manage("copy", p)
    with pytest.raises(ValueError):
        Filewright.write(p, "x", mode="bytes", digest="a")


def test_exact_agent_surface(tmp_path):
    from toolregistry import ToolRegistry
    from toolregistry.llm import ToolCall

    registry = ToolRegistry(name="filewright")
    registry.register(Filewright, namespace="filewright")
    names = {schema["function"]["name"] for schema in registry.get_schemas()}
    expected = {
        f"filewright-{name}"
        for name in ("read", "write", "edit", "search", "info", "manage")
    }
    assert names == expected
    assert {
        schema["function"]["name"]
        for schema in registry.get_schemas(include_deferred=False)
    } == expected
    assert {name for name in dir(Filewright) if not name.startswith("_")} == {
        n.removeprefix("filewright-") for n in expected
    }

    def call(name, **args):
        return registry.execute_tool_calls(
            [ToolCall(id=name, name=f"filewright-{name}", arguments=json.dumps(args))]
        )[0].result

    p = str(tmp_path / "via_registry.txt")
    call("write", path=p, content="original\n")
    before = json.loads(call("read", path=p))
    call(
        "edit",
        path=p,
        old_string="original",
        new_string="updated",
        digest=before["digest"],
    )
    assert json.loads(call("read", path=p))["content"] == "updated\n"
    img = tmp_path / "tiny.png"
    img.write_bytes(
        base64.b64decode(
            "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+/l9sAAAAASUVORK5CYII="
        )
    )
    result = call("read", path=str(img))
    assert result[1]["type"] == "image"
    assert result[1]["source"]["media_type"] == "image/png"


def test_standalone_server_exact_surface():
    pytest.importorskip("toolregistry_server")
    from filewright.server import build_registry

    expected = {
        f"filewright-{name}"
        for name in ("read", "write", "edit", "search", "info", "manage")
    }
    assert {
        schema["function"]["name"] for schema in build_registry().get_schemas()
    } == expected

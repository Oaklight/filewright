"""Regression tests for read paging, tool tags, and copy/move edge cases."""

import pytest

from filewright import file_reader
from filewright.file_ops import FileOps
from filewright.file_reader import FileReader


def _big_file(tmp_path, monkeypatch, lines=50):
    p = tmp_path / "big.txt"
    p.write_text("".join(f"line {i}\n" for i in range(1, lines + 1)))
    monkeypatch.setattr(file_reader, "_MAX_FILE_SIZE_BYTES", 100)
    return str(p)


def test_large_file_whole_read_refused(tmp_path, monkeypatch):
    out = FileReader.read(_big_file(tmp_path, monkeypatch))
    assert "File too large" in out


def test_large_file_offset_limit_works(tmp_path, monkeypatch):
    out = FileReader.read(_big_file(tmp_path, monkeypatch), offset=10, limit=3)
    assert "lines 10-12 of 50" in out
    assert "10 | line 10" in out
    assert "use offset=13" in out


def test_large_file_limit_only_works(tmp_path, monkeypatch):
    out = FileReader.read(_big_file(tmp_path, monkeypatch), limit=2)
    assert "lines 1-2 of 50" in out


def test_read_offset_past_end_and_bad_limit(tmp_path):
    p = tmp_path / "a.txt"
    p.write_text("a\nb\n")
    assert "none of 2" in FileReader.read(str(p), offset=5)
    with pytest.raises(ValueError):
        FileReader.read(str(p), limit=0)


def test_fileops_read_not_tagged_destructive():
    from filewright._metadata import ToolTag

    tags = FileOps.read.__tool_metadata__["tags"]
    assert ToolTag.DESTRUCTIVE not in tags
    assert ToolTag.READ_ONLY in tags


def test_fileops_read_limit_without_offset(tmp_path):
    p = tmp_path / "a.txt"
    p.write_text("1\n2\n3\n")
    assert FileOps.read(str(p), limit=2)["content"] == "1\n2"


def test_apply_patch_partial_success_documented(tmp_path):
    good = tmp_path / "g.txt"
    r = FileOps.apply_patch(
        [
            {"path": str(good), "action": "add", "new_string": "x"},
            {
                "path": str(tmp_path / "missing.txt"),
                "action": "update",
                "old_string": "a",
                "new_string": "b",
            },
        ]
    )
    statuses = [x["status"] for x in r["results"]]
    assert statuses[1] == "error" and statuses[0] != "error"
    assert good.exists()
    assert "NOT all-or-nothing" in FileOps.apply_patch.__doc__


def test_copy_directory_rejected(tmp_path):
    d = tmp_path / "d"
    d.mkdir()
    with pytest.raises(IsADirectoryError):
        FileOps.copy(str(d), str(tmp_path / "e"))


def test_move_onto_itself_with_overwrite_keeps_file(tmp_path):
    f = tmp_path / "f.txt"
    f.write_text("keep")
    with pytest.raises(ValueError):
        FileOps.move(str(f), str(f), overwrite=True)
    assert f.read_text() == "keep"


@pytest.mark.parametrize(
    ("method", "expected"),
    [
        (
            "stat",
            {
                "read_only_hint": True,
                "destructive_hint": False,
                "idempotent_hint": True,
                "open_world_hint": False,
            },
        ),
        (
            "read_chunk",
            {
                "read_only_hint": True,
                "destructive_hint": False,
                "idempotent_hint": True,
                "open_world_hint": False,
            },
        ),
        (
            "write_chunk",
            {
                "read_only_hint": False,
                "destructive_hint": True,
                "idempotent_hint": False,
                "open_world_hint": False,
            },
        ),
        (
            "copy",
            {
                "read_only_hint": False,
                "destructive_hint": True,
                "idempotent_hint": False,
                "open_world_hint": False,
            },
        ),
        (
            "move",
            {
                "read_only_hint": False,
                "destructive_hint": True,
                "idempotent_hint": False,
                "open_world_hint": False,
            },
        ),
        (
            "delete",
            {
                "read_only_hint": False,
                "destructive_hint": True,
                "idempotent_hint": False,
                "open_world_hint": False,
            },
        ),
        (
            "write",
            {
                "read_only_hint": False,
                "destructive_hint": True,
                "idempotent_hint": False,
                "open_world_hint": False,
            },
        ),
    ],
)
def test_fileops_legacy_declared_execution_hints(method, expected):
    from toolregistry.tools.metadata import ToolMetadata

    decl = getattr(FileOps, method).__tool_metadata__
    assert ToolMetadata(**decl).declared_execution_hints == expected


def test_fileops_write_append_is_not_idempotent():
    from toolregistry.tools.metadata import ToolMetadata

    hints = ToolMetadata(**FileOps.write.__tool_metadata__).declared_execution_hints
    assert hints["idempotent_hint"] is False

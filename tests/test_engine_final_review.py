"""Regressions discovered during independent review of PR #2."""

import hashlib
import random

import pytest

from filewright import FileOps, Filewright
from filewright.file_ops import _match_pieces
from filewright.file_search import FileSearch


@pytest.mark.parametrize("numbered", [False, True])
def test_capped_page_keeps_whole_digest_and_resume(tmp_path, numbered):
    path = tmp_path / "page.txt"
    data = b"x" * 999 + b"\n"
    path.write_bytes(data * 3000)
    first = Filewright.read(str(path), limit=3000, line_numbers=numbered)
    assert first["digest"] == hashlib.sha256(data * 3000).hexdigest()
    assert first["total_lines"] == 3000
    assert 1 < first["next_offset"] <= 3000
    second = Filewright.read(str(path), offset=first["next_offset"], limit=3000)
    assert second["digest"] == first["digest"]
    assert second["next_offset"] is None
    assert second["content"] == (data * (3001 - first["next_offset"])).decode()


def test_matcher_equivalent_to_nonoverlapping_python_replace():
    rng = random.Random(19)
    for _ in range(500):
        text = "".join(rng.choices("abc\n", k=rng.randrange(100)))
        needle = "".join(rng.choices("abc\n", k=rng.randrange(1, 12)))
        width = rng.randrange(1, 10)
        parts = list(
            _match_pieces(
                (text[i : i + width] for i in range(0, len(text), width)), needle
            )
        )
        assert "".join(part for part, _ in parts) == text
        assert sum(match for _, match in parts) == text.count(needle)
        assert "".join(
            "REPLACED" if match else part for part, match in parts
        ) == text.replace(needle, "REPLACED")


def test_boundary_and_nearest_match(tmp_path):
    path = tmp_path / "edit.txt"
    text = "x" * 16381 + "aaaaaaa\n" + "aa\n"
    path.write_bytes(text.encode())
    digest = FileOps._digest_file(str(path))
    FileOps.edit(str(path), "aa", "_", digest, replace_all=True)
    assert path.read_bytes() == text.replace("aa", "_").encode()
    path.write_bytes(text.encode())
    result = FileOps.edit(str(path), "aa", "target", digest, start_line=2)
    assert path.read_bytes() == text.removesuffix("aa\n").encode() + b"target\n"
    assert result["digest"] == FileOps._digest_file(str(path))
    path.write_bytes(b"before\naa\nafter\n")
    result = FileOps.edit(str(path), "aa", "target", FileOps._digest_file(str(path)))
    assert "-aa" in result["diff"] and "+target" in result["diff"]


def test_creation_append_and_stale_delete_digest(tmp_path):
    path = tmp_path / "write.txt"
    result = FileOps.write(str(path), "x\r\n")
    assert path.read_bytes() == b"x\r\n"
    FileOps.write(str(path), "y\r\n", result["digest"], mode="append")
    assert path.read_bytes() == b"x\r\ny\r\n"
    path.unlink()
    with pytest.raises(ValueError, match="changed since digest"):
        FileOps.write(str(path), "stale", result["digest"])
    assert not path.exists()


def test_batch_move_to_itself_is_rejected(tmp_path):
    path = tmp_path / "same.txt"
    path.write_bytes(b"keep")
    result = FileOps.apply_patch(
        [{"path": str(path), "action": "move", "move_path": str(path)}]
    )
    assert result["results"][0]["status"] == "error"
    assert path.read_bytes() == b"keep"


def test_regex_search_matches_before_display_truncation(tmp_path):
    path = tmp_path / "grep.txt"
    path.write_bytes(b"x" * 500_000 + b"needle\n")
    assert len(FileSearch.grep("needle$", str(path))) == 1
    assert FileSearch.grep(r"truncated", str(path)) == []
    path.write_bytes(b"x" * (1024 * 1024 + 1) + b"needle\n")
    with pytest.raises(ValueError, match="search limit"):
        FileSearch.grep("needle", str(path))

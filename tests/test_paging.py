"""Tests for producer-side paging and byte caps in filewright (#277 L1)."""

from __future__ import annotations

import base64
import hashlib
from pathlib import Path

import pytest

from filewright import FileOps, FileReader, Filewright


def _write_lines(tmp_path, count: int, line: str = "aaaa") -> str:
    path = tmp_path / "lines.txt"
    path.write_text("".join(f"{line}{i}\n" for i in range(count)))
    return str(path)


class TestTextPaging:
    def test_first_middle_and_last_page(self, tmp_path):
        path = tmp_path / "ten.txt"
        path.write_text("".join(f"line {i}\n" for i in range(1, 11)))

        first = Filewright.read(str(path), offset=1, limit=3)
        assert first["content"] == "line 1\nline 2\nline 3\n"
        assert first["total_lines"] == 10
        assert first["next_offset"] == 4
        assert first["offset"] == 1

        middle = Filewright.read(str(path), offset=4, limit=3)
        assert middle["content"] == "line 4\nline 5\nline 6\n"
        assert middle["next_offset"] == 7

        last = Filewright.read(str(path), offset=8, limit=5)
        assert last["content"] == "line 8\nline 9\nline 10\n"
        assert last["next_offset"] is None
        assert last["total_lines"] == 10

    def test_offset_past_end(self, tmp_path):
        path = _write_lines(tmp_path, 5)
        result = Filewright.read(str(path), offset=50, limit=3)
        assert result["content"] == ""
        assert result["next_offset"] is None
        assert result["total_lines"] == 5


class TestMaxBytes:
    def test_text_max_bytes_stops_before_crossing_line(self, tmp_path):
        path = tmp_path / "f.txt"
        path.write_text("aaaa\n" * 5)

        first = Filewright.read(str(path), max_bytes=12)
        assert first["content"] == "aaaa\naaaa\n"
        assert len(first["content"].encode("utf-8")) <= 12
        assert first["content_bytes"] <= 12
        assert first["truncated"] is True
        assert first["next_offset"] == 3
        assert first["byte_limit"] == 12

        second = Filewright.read(str(path), offset=3, max_bytes=12)
        assert second["content"] == "aaaa\naaaa\n"
        assert second["next_offset"] == 5

        third = Filewright.read(str(path), offset=5, max_bytes=12)
        assert third["content"] == "aaaa\n"
        assert third["next_offset"] is None
        assert third["truncated"] is False

    def test_max_bytes_limits_line_window(self, tmp_path):
        path = tmp_path / "f.txt"
        path.write_text("aaaa\n" * 5)
        result = Filewright.read(str(path), offset=1, limit=4, max_bytes=6)
        assert result["content"] == "aaaa\n"
        assert result["next_offset"] == 2

    def test_max_bytes_first_line_returns_partial_head(self, tmp_path):
        path = tmp_path / "huge.txt"
        path.write_text("x" * 100 + "\ntail\n")
        result = Filewright.read(str(path), max_bytes=10)
        assert len(result["content"].encode("utf-8")) <= 10
        assert result["content"] == "x" * 10
        assert result["next_offset"] == 2
        assert result["truncated"] is True

    def test_max_bytes_line_numbers_is_hard_cap(self, tmp_path):
        path = tmp_path / "f.txt"
        path.write_text("abcdef\n" * 4)
        result = Filewright.read(str(path), line_numbers=True, max_bytes=30)
        assert len(result["content"].encode("utf-8")) <= 30
        assert result["content"].startswith("1 | abcdef")
        assert result["next_offset"] is not None

    def test_max_bytes_unicode_boundary(self, tmp_path):
        path = tmp_path / "u.txt"
        path.write_text("ééé\n")
        result = Filewright.read(str(path), max_bytes=5)
        assert result["content_bytes"] <= 5
        assert "\ufffd" not in result["content"]

    def test_no_cut_reports_not_truncated(self, tmp_path):
        path = tmp_path / "f.txt"
        path.write_text("abcd\nefgh\n")
        result = Filewright.read(str(path), max_bytes=100)
        assert result["content"] == "abcd\nefgh\n"
        assert result["truncated"] is False
        assert result["next_offset"] is None


class TestBytesPaging:
    def test_bytes_chunk_paging(self, tmp_path):
        path = tmp_path / "data.bin"
        path.write_bytes(b"abcdefgh")

        first = Filewright.read(str(path), format="bytes", offset=0, limit=3)
        assert base64.b64decode(first["data_b64"]) == b"abc"
        assert first["next_offset"] == 3
        assert first["has_more"] is True
        assert first["file_size"] == 8
        assert first["sha256"] == hashlib.sha256(b"abc").hexdigest()

        last = Filewright.read(str(path), format="bytes", offset=3, limit=10)
        assert base64.b64decode(last["data_b64"]) == b"defgh"
        assert last["next_offset"] is None
        assert last["has_more"] is False

    def test_bytes_offset_past_end_is_empty(self, tmp_path):
        path = tmp_path / "data.bin"
        path.write_bytes(b"abc")
        result = Filewright.read(str(path), format="bytes", offset=10, limit=3)
        assert result["length"] == 0
        assert result["data_b64"] == ""
        assert result["next_offset"] is None
        assert result["has_more"] is False

    def test_bytes_max_bytes_caps_chunk_length(self, tmp_path):
        path = tmp_path / "data.bin"
        path.write_bytes(b"abcdefgh")
        result = Filewright.read(
            str(path), format="bytes", offset=0, limit=8, max_bytes=2
        )
        assert result["length"] == 2
        assert base64.b64decode(result["data_b64"]) == b"ab"
        assert result["next_offset"] == 2

    def test_auto_detects_binary_and_applies_max_bytes(self, tmp_path):
        path = tmp_path / "data.bin"
        path.write_bytes(b"abcdefgh")
        result = Filewright.read(str(path), format="auto", max_bytes=3)
        assert base64.b64decode(result["data_b64"]) == b"abc"
        assert result["next_offset"] == 3


class TestFileOpsReadMetadata:
    def test_read_reports_total_lines_and_next_offset(self, tmp_path):
        path = tmp_path / "f.txt"
        path.write_text("1\n2\n3\n4\n")
        result = FileOps.read(str(path), offset=2, limit=2)
        assert result["content"] == "2\n3"
        assert result["total_lines"] == 4
        assert result["next_offset"] == 4

    def test_read_max_bytes(self, tmp_path):
        path = tmp_path / "f.txt"
        path.write_text("aaaa\n" * 4)
        result = FileOps.read(str(path), max_bytes=10)
        assert len(result["content"].encode("utf-8")) <= 10
        assert result["content"] == "aaaa\naaaa\n"
        assert result["next_offset"] == 3
        assert result["digest"] == hashlib.sha256(path.read_bytes()).hexdigest()

    def test_read_offset_past_end(self, tmp_path):
        path = tmp_path / "f.txt"
        path.write_text("1\n2\n")
        result = FileOps.read(str(path), offset=10)
        assert result["content"] == ""
        assert result["total_lines"] == 2
        assert result["next_offset"] is None


class TestValidation:
    @pytest.mark.parametrize(
        ("kwargs", "match"),
        [
            ({"offset": 0}, "offset"),
            ({"limit": 0}, "limit"),
            ({"max_bytes": 0}, "max_bytes"),
            ({"max_bytes": -1}, "max_bytes"),
            ({"max_bytes": True}, "max_bytes"),
        ],
    )
    def test_invalid_text_arguments(self, tmp_path, kwargs, match):
        path = _write_lines(tmp_path, 2)
        with pytest.raises(ValueError, match=match):
            Filewright.read(str(path), **kwargs)

    def test_max_bytes_rejected_for_non_text_formats(self, tmp_path):
        pdf = tmp_path / "a.pdf"
        pdf.write_bytes(b"%PDF-1.4\n")
        with pytest.raises(ValueError, match="max_bytes"):
            Filewright.read(str(pdf), format="pdf", max_bytes=10)

    def test_legacy_reader_rejects_invalid_max_bytes(self, tmp_path):
        path = _write_lines(tmp_path, 2)
        with pytest.raises(ValueError, match="max_bytes"):
            FileReader.read(str(path), max_bytes=0)


class TestLegacyFileReaderPaging:
    def test_read_window_reports_metadata(self, tmp_path):
        path = _write_lines(tmp_path, 3, "abc")
        window = FileReader.read_text_window(str(path), 2, 1, max_bytes=100)
        assert window["offset"] == 2
        assert window["total_lines"] == 3
        assert window["next_offset"] == 3
        assert window["content"] == "abc1\n"
        assert window["truncated"] is False
        assert window["content_bytes"] == len(window["content"].encode())
        assert window["byte_limit"] == 100

    def test_legacy_reader_max_bytes_pages_by_hint(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        line = "a" * 40
        Path("f.txt").write_text((line + "\n") * 5)
        first = FileReader.read("f.txt", max_bytes=110)
        assert len(first.encode("utf-8")) <= 110
        assert "1 | " + line in first
        assert "use offset=2 to read more" in first
        assert "2 | " + line not in first
        second = FileReader.read("f.txt", offset=2, max_bytes=110)
        assert "2 | " + line in second

    def test_legacy_reader_offset_past_end(self, tmp_path):
        path = _write_lines(tmp_path, 2)
        result = FileReader.read(str(path), offset=10)
        assert "lines none of 2" in result

    def test_legacy_reader_tiny_max_bytes_advances_offset(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        Path("f.txt").write_text("abcdef\n" * 3)
        first = FileReader.read("f.txt", max_bytes=54)
        assert len(first.encode("utf-8")) <= 54
        assert "use offset=2 to read more" in first
        assert "use offset=1 to read more" not in first

    def test_legacy_reader_max_bytes_keeps_header_cap_respected(
        self, tmp_path, monkeypatch
    ):
        monkeypatch.chdir(tmp_path)
        Path("f.txt").write_text("abcdef\n" * 3)
        first = FileReader.read("f.txt", max_bytes=20)
        assert len(first.encode("utf-8")) <= 20

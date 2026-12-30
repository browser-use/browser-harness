import pytest

from browser_harness import video


def test_reveal_streams_physical_lines_and_skips_passwords(tmp_path, monkeypatch):
    path = tmp_path / "events.jsonl"
    path.write_bytes((
        '{"helper":"fill","text":"first"}\r\n\r\n'
        '{"helper":"type_text","input":"password","text":"hidden"}\n'
        '{"helper":"fill_input","text":"a\u2028b"}'
    ).encode())
    monkeypatch.setattr(type(path), "read_text", lambda *a, **kw: pytest.fail("whole file read"))
    assert video.load_revealed_text(path) == {1: "first", 4: "a\u2028b"}


def test_reveal_reports_bad_or_missing_events(tmp_path):
    path = tmp_path / "events.jsonl"
    with pytest.raises(video.BriefError, match="cannot read"):
        video.load_revealed_text(path)
    path.write_text("{}\n{", encoding="utf-8")
    with pytest.raises(video.BriefError, match="cannot read"):
        video.load_revealed_text(path)

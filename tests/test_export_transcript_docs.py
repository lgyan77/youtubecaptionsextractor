"""
Tests for exporting transcripts into readable Markdown documents.

The export exists so a whole corpus can be pasted into an AI chat in a few
pieces, so two properties matter above all: a transcript must never be split
across two documents, and the speech itself must survive the reflow unchanged.

The reflow also has to cope with transcripts that carry no sentence
punctuation. An early version split only on sentence ends, which left one
159,707-character paragraph in the output — the unreadable blob the export was
meant to eliminate.
"""

import pathlib
import re
import sys

sys.path.append(str(pathlib.Path(__file__).resolve().parents[1]))

import pandas as pd
import pytest

from src.pipeline.export_transcript_docs import (
    EXCEL_MAX_CELL_CHARS,
    PARAGRAPH_CHARS,
    audit_csv,
    export,
    export_if_needed,
    reflow,
)


def _write_csv(path, rows):
    pd.DataFrame(rows).to_csv(path, index=False, encoding="utf-8-sig")
    return path


def _sections(out_dir):
    """Map videoId -> rendered transcript body, across every part file."""
    found = {}
    for part in sorted(out_dir.glob("part-*.txt")):
        text = part.read_text(encoding="utf-8")
        for match in re.finditer(r"^## \d+\. (\S+)$(.*?)(?=^---$|\Z)", text, re.M | re.S):
            body = re.sub(
                r"^- (Video|Channel|Transcript source|Length):.*$", "", match.group(2), flags=re.M
            )
            assert match.group(1) not in found, "a transcript was rendered twice"
            found[match.group(1)] = body
    return found


def _normalise(text):
    return " ".join(text.replace(">>", " ").split())


@pytest.fixture
def corpus(tmp_path):
    rows = [
        {
            "videoId": f"vid{i}",
            "video_url": f"https://www.youtube.com/watch?v=vid{i}",
            "transcript": " ".join(f"Sentence {i} number {j}." for j in range(200)),
            "channel_handle": "@Test",
            "transcript_source": "api",
        }
        for i in range(6)
    ]
    return _write_csv(tmp_path / "transcripts.csv", rows)


def test_every_transcript_survives_whole_and_intact(corpus, tmp_path):
    out_dir = tmp_path / "docs"
    source = pd.read_csv(corpus, keep_default_na=False, encoding="utf-8-sig")

    export(corpus, out_dir, max_chars=4_000, title="Test")

    rendered = _sections(out_dir)
    assert set(rendered) == set(source["videoId"])
    for _, row in source.iterrows():
        assert _normalise(rendered[row["videoId"]]) == _normalise(row["transcript"])


def test_limit_produces_several_documents_none_over_budget(corpus, tmp_path):
    out_dir = tmp_path / "docs"
    source = pd.read_csv(corpus, keep_default_na=False, encoding="utf-8-sig")
    sizes = dict(zip(source["videoId"], source["transcript"].str.len()))
    # Comfortably above one transcript, well below all six, so documents hold
    # several transcripts each and the limit is what decides the split.
    limit = max(sizes.values()) * 2

    export(corpus, out_dir, max_chars=limit, title="Test")

    parts = sorted(out_dir.glob("part-*.txt"))
    assert 1 < len(parts) < len(source), "the limit should group transcripts, not isolate them"
    for part in parts:
        ids = re.findall(r"^## \d+\. (\S+)$", part.read_text(encoding="utf-8"), re.M)
        # Measure the transcript payload, not the rendered file, which also
        # carries headings and per-video metadata.
        assert sum(sizes[vid] for vid in ids) <= limit, f"{part.name} exceeds the limit"
    assert (out_dir / "index.txt").exists()


def test_transcript_larger_than_limit_gets_its_own_document(tmp_path):
    csv_path = _write_csv(
        tmp_path / "t.csv",
        [
            {"videoId": "small", "transcript": "Short one. Two."},
            {"videoId": "huge", "transcript": " ".join(f"Word{j}." for j in range(5_000))},
            {"videoId": "after", "transcript": "Trailing one. Two."},
        ],
    )
    out_dir = tmp_path / "docs"
    export(csv_path, out_dir, max_chars=1_000, title="Test")

    homes = {}
    for part in sorted(out_dir.glob("part-*.txt")):
        for vid in re.findall(r"^## \d+\. (\S+)$", part.read_text(encoding="utf-8"), re.M):
            homes[vid] = part.name
    assert len({homes["small"], homes["huge"], homes["after"]}) == 3
    assert set(_sections(out_dir)) == {"small", "huge", "after"}


def test_reflow_wraps_text_with_no_sentence_punctuation():
    blob = " ".join(f"word{i}" for i in range(4_000))
    paragraphs = reflow(blob).split("\n\n")

    assert len(paragraphs) > 1
    assert max(len(p) for p in paragraphs) <= PARAGRAPH_CHARS + 50
    assert _normalise(reflow(blob)) == _normalise(blob)


def test_reflow_breaks_at_speaker_markers():
    paragraphs = reflow("First speaker talking. >> Second speaker replying.").split("\n\n")
    assert paragraphs == ["First speaker talking.", "Second speaker replying."]


def test_empty_transcripts_are_excluded_and_reported(tmp_path):
    csv_path = _write_csv(
        tmp_path / "t.csv",
        [
            {"videoId": "has_text", "transcript": "Something said."},
            {"videoId": "blank", "transcript": ""},
            {"videoId": "spaces", "transcript": "   "},
        ],
    )
    out_dir = tmp_path / "docs"
    export(csv_path, out_dir, max_chars=100_000, title="Test")

    assert set(_sections(out_dir)) == {"has_text"}
    index = (out_dir / "index.txt").read_text(encoding="utf-8")
    assert "blank" in index and "spaces" in index


def test_rerun_with_smaller_limit_leaves_no_stale_parts(corpus, tmp_path):
    out_dir = tmp_path / "docs"
    export(corpus, out_dir, max_chars=100_000, title="Test")
    first = {p.name for p in out_dir.glob("part-*.txt")}
    assert len(first) == 1

    export(corpus, out_dir, max_chars=4_000, title="Test")
    second = {p.name for p in out_dir.glob("part-*.txt")}
    assert len(second) > 1
    # Every remaining part belongs to the second run, and each transcript
    # still appears exactly once — _sections asserts no duplicates.
    assert set(_sections(out_dir)) == set(pd.read_csv(corpus, encoding="utf-8-sig")["videoId"])


def test_missing_required_column_is_rejected(tmp_path):
    csv_path = _write_csv(tmp_path / "t.csv", [{"videoId": "a", "notes": "no transcript column"}])
    with pytest.raises(ValueError, match="transcript"):
        export(csv_path, tmp_path / "docs", max_chars=1_000, title="Test")


# --- audit and conditional export -------------------------------------------------


def test_audit_finds_the_largest_cell_and_counts_over_limit_cells(tmp_path):
    oversized = "x" * (EXCEL_MAX_CELL_CHARS + 100)
    csv_path = _write_csv(
        tmp_path / "t.csv",
        [
            {"videoId": "safe", "transcript": "short"},
            {"videoId": "big", "transcript": oversized},
        ],
    )

    audit = audit_csv(csv_path)

    assert audit.max_cell_chars == len(oversized)
    assert audit.max_cell_column == "transcript"
    assert audit.max_cell_video_id == "big"
    assert audit.cells_over_excel_limit == 1
    assert audit.transcript_chars == len("short") + len(oversized)
    assert audit.breaks_spreadsheets


def test_small_spreadsheet_safe_csv_is_left_alone(tmp_path):
    csv_path = _write_csv(tmp_path / "t.csv", [{"videoId": "a", "transcript": "Short. Fine."}])

    written = export_if_needed(csv_path, max_chars=100_000)

    assert written == []
    assert not (tmp_path / "t docs").exists()


def test_oversized_cell_triggers_export_even_when_total_is_small(tmp_path):
    # Total is far below the limit, so only the Excel ceiling justifies exporting.
    csv_path = _write_csv(
        tmp_path / "t.csv", [{"videoId": "a", "transcript": "word " * (EXCEL_MAX_CELL_CHARS // 4)}]
    )

    written = export_if_needed(csv_path, max_chars=10_000_000)

    assert written, "a cell above the spreadsheet limit must trigger the export"
    assert (tmp_path / "t docs" / "index.txt").exists()


def test_total_size_triggers_export_when_every_cell_is_safe(tmp_path):
    rows = [{"videoId": f"v{i}", "transcript": "Sentence one. Sentence two."} for i in range(20)]
    csv_path = _write_csv(tmp_path / "t.csv", rows)
    assert audit_csv(csv_path).cells_over_excel_limit == 0

    written = export_if_needed(csv_path, max_chars=200)

    assert written
    assert len(list((tmp_path / "t docs").glob("part-*.txt"))) > 1


def test_trigger_can_be_set_independently_of_document_size(tmp_path):
    rows = [{"videoId": f"v{i}", "transcript": "Sentence one. Sentence two."} for i in range(20)]
    csv_path = _write_csv(tmp_path / "t.csv", rows)
    total = audit_csv(csv_path).transcript_chars

    # Trigger above the corpus: nothing happens despite a small document size.
    assert export_if_needed(csv_path, max_chars=200, trigger_chars=total + 1) == []

    # Trigger below the corpus: export runs and honours the document size.
    assert export_if_needed(csv_path, max_chars=200, trigger_chars=total - 1)
    assert len(list((tmp_path / "t docs").glob("part-*.txt"))) > 1


def test_absent_csv_is_not_an_error(tmp_path):
    assert export_if_needed(tmp_path / "nope.csv", max_chars=1_000) == []


def test_index_names_documents_that_exceed_the_limit(tmp_path):
    """One transcript above the limit cannot be split, so the index must say so.

    Otherwise an oversized document is only discovered by opening it, which is
    how part-26 of an earlier 295,000-character run went unnoticed.
    """
    big = " ".join(f"Word{j}." for j in range(600))
    csv_path = _write_csv(
        tmp_path / "t.csv",
        [{"videoId": "small", "transcript": "Tiny."}, {"videoId": "huge", "transcript": big}],
    )
    limit = len(big) - 100

    export(csv_path, tmp_path / "docs", max_chars=limit, title="Test")

    names = {p.name for p in (tmp_path / "docs").glob("part-*.txt")}
    assert "part-02-oversized.txt" in names, f"oversized document not marked: {sorted(names)}"
    assert "part-01.txt" in names, "documents within the limit keep their plain name"

    index = (tmp_path / "docs" / "index.txt").read_text(encoding="utf-8")
    assert "Documents over the limit" in index
    assert "100 over" in index
    # The lookup table must point at the real filename, not the plain form.
    assert "| `huge` | `part-02-oversized.txt` |" in index

    section = index.split("## Documents over the limit")[1].split("\n## ")[0]
    listed = [ln for ln in section.splitlines() if ln.startswith("- `part-")]
    assert len(listed) == 1
    assert "`huge` is" in listed[0]


def test_rerun_leaves_hand_edited_files_alone(tmp_path):
    """Only files the exporter generated may be swept.

    The working folder holds hand-renamed and hand-split copies alongside the
    export. Every name below matches a loose "part-*.txt" glob, so a sweep that
    used one would delete days of manual work on the next run.
    """
    out_dir = tmp_path / "docs"
    out_dir.mkdir()
    hand_made = [
        "part-04.md.txt",
        "part-04a.md.txt",
        "part-03 a.md.txt",
        "part-03.b.md.txt",
        "part-07a1.md.txt",
        "part-02 copy.txt",
        "part-26.md-exceeds.txt",
        "part-01.md",
        "index.md",
        "CAA Assessment — Part 1.docx",
    ]
    for name in hand_made:
        (out_dir / name).write_text("keep me", encoding="utf-8")
    (out_dir / "part-09.txt").write_text("stale export", encoding="utf-8")

    csv_path = _write_csv(tmp_path / "t.csv", [{"videoId": "a", "transcript": "Some words."}])
    export(csv_path, out_dir, max_chars=100_000, title="Test")

    for name in hand_made:
        assert (out_dir / name).read_text(encoding="utf-8") == "keep me", f"{name} was touched"
    assert not (out_dir / "part-09.txt").exists(), "stale generated output should be cleared"
    assert (out_dir / "part-01.txt").exists()


def test_oversized_documents_are_replaced_on_rerun(tmp_path):
    """The stale-file sweep must also clear the -oversized name."""
    big = " ".join(f"Word{j}." for j in range(600))
    csv_path = _write_csv(tmp_path / "t.csv", [{"videoId": "huge", "transcript": big}])
    out_dir = tmp_path / "docs"

    export(csv_path, out_dir, max_chars=len(big) - 100, title="Test")
    assert {p.name for p in out_dir.glob("part-*.txt")} == {"part-01-oversized.txt"}

    # A limit above the transcript makes it ordinary again; the old name must go.
    export(csv_path, out_dir, max_chars=len(big) + 100, title="Test")
    assert {p.name for p in out_dir.glob("part-*.txt")} == {"part-01.txt"}


def test_index_stays_quiet_when_nothing_exceeds_the_limit(tmp_path):
    csv_path = _write_csv(tmp_path / "t.csv", [{"videoId": "a", "transcript": "Tiny. Bit."}])

    export(csv_path, tmp_path / "docs", max_chars=100_000, title="Test")

    index = (tmp_path / "docs" / "index.txt").read_text(encoding="utf-8")
    assert "Documents over the limit" not in index
    assert "over the limit" not in index

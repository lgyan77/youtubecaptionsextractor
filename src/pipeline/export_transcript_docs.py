"""Export a transcripts CSV into a handful of readable Markdown documents.

Each document holds whole transcripts only — a video is never split across two
files — so a document can be pasted into an AI chat and analysed on its own.
"""

import argparse
import re
from dataclasses import dataclass
from pathlib import Path

import pandas as pd

from src.utils.logging import get_logger

logger = get_logger(__name__)

# Roughly four characters per token; used only to tell the reader how large a
# paste will be, so a crude ratio is sufficient.
CHARS_PER_TOKEN = 4

# Reflow target for a paragraph of transcript prose. Long enough to read as
# continuous speech, short enough to scan.
PARAGRAPH_CHARS = 700

# Transcript budget per document. Rendered documents also carry a heading, a
# contents list and per-video metadata, measured at up to ~340 characters per
# video and ~6,500 per document, so this sits far enough below 300,000 that a
# finished document stays under it.
DEFAULT_MAX_CHARS = 290_000

# Excel and Numbers cap a cell at 32,767 characters. Beyond that, opening the
# CSV in a spreadsheet truncates the cell and then parses the overflow as fresh
# rows and columns, scattering the rest of the transcript across the sheet and
# destroying it on save. Transcripts routinely exceed this.
EXCEL_MAX_CELL_CHARS = 32_767

# YouTube's API captions use ">>" to mark a change of speaker; WhisperX output
# has no such marker.
SPEAKER_MARKER = ">>"

# Content is Markdown, but saved as .txt so it opens and uploads anywhere plain
# text does.
DOC_EXTENSION = ".txt"
INDEX_NAME = f"index{DOC_EXTENSION}"

# Exactly the names document_name() produces. The stale-file sweep deletes only
# these, because people keep hand-edited copies beside the export
# ("part-04.md.txt", "part-03 a.md.txt") that a looser "part-*.txt" would destroy.
_GENERATED_NAME = re.compile(rf"^part-\d{{2,}}(-oversized)?{re.escape(DOC_EXTENSION)}$")

_SENTENCE_END = re.compile(r"(?<=[.!?])\s+")


@dataclass
class Video:
    video_id: str
    url: str
    channel: str
    source: str
    text: str

    @property
    def chars(self) -> int:
        return len(self.text)

    @property
    def words(self) -> int:
        return len(self.text.split())


def load_videos(csv_path: Path) -> tuple[list[Video], list[str]]:
    """Return videos that have transcript text, plus the ids of those that don't."""
    df = pd.read_csv(csv_path, keep_default_na=False, dtype=str, encoding="utf-8-sig")
    df.columns = [c.lstrip("\ufeff").strip() for c in df.columns]

    missing = [c for c in ("videoId", "transcript") if c not in df.columns]
    if missing:
        raise ValueError(f"{csv_path} is missing required column(s): {', '.join(missing)}")

    videos: list[Video] = []
    empty: list[str] = []
    for row in df.to_dict("records"):
        text = (row.get("transcript") or "").strip()
        video_id = (row.get("videoId") or "").strip()
        if not text:
            empty.append(video_id or "(no id)")
            continue
        videos.append(
            Video(
                video_id=video_id,
                url=(row.get("video_url") or "").strip(),
                channel=(row.get("channel_handle") or "").strip(),
                source=(row.get("transcript_source") or "").strip(),
                text=text,
            )
        )
    return videos, empty


def _split_on_words(text: str, limit: int) -> list[str]:
    """Break text on word boundaries into pieces of at most roughly `limit`."""
    pieces: list[str] = []
    current = ""
    for word in text.split():
        if current and len(current) + len(word) + 1 > limit:
            pieces.append(current)
            current = word
        else:
            current = f"{current} {word}".strip()
    if current:
        pieces.append(current)
    return pieces


def reflow(text: str) -> str:
    """Break a single-line transcript into readable paragraphs.

    Transcripts arrive as one unbroken line, which is unreadable in a Markdown
    viewer. Split on speaker markers first, then group sentences up to roughly
    PARAGRAPH_CHARS. Some transcripts carry no sentence punctuation at all, so
    anything still oversized is wrapped on word boundaries as a fallback.
    """
    blocks = [b.strip() for b in text.split(SPEAKER_MARKER)]
    paragraphs: list[str] = []
    for block in blocks:
        if not block:
            continue
        current = ""
        for sentence in _SENTENCE_END.split(block):
            sentence = sentence.strip()
            if not sentence:
                continue
            if len(sentence) > PARAGRAPH_CHARS:
                if current:
                    paragraphs.append(current)
                    current = ""
                paragraphs.extend(_split_on_words(sentence, PARAGRAPH_CHARS))
            elif current and len(current) + len(sentence) + 1 > PARAGRAPH_CHARS:
                paragraphs.append(current)
                current = sentence
            else:
                current = f"{current} {sentence}".strip()
        if current:
            paragraphs.append(current)
    return "\n\n".join(paragraphs)


def pack(videos: list[Video], max_chars: int) -> list[list[Video]]:
    """Group videos into documents, preserving CSV order.

    Order is kept so the documents read predictably and a video can be found by
    position. A video larger than max_chars gets a document to itself rather
    than being split.
    """
    docs: list[list[Video]] = []
    current: list[Video] = []
    running = 0
    for video in videos:
        if current and running + video.chars > max_chars:
            docs.append(current)
            current, running = [], 0
        current.append(video)
        running += video.chars
        if video.chars > max_chars:
            logger.warning(
                "%s is %d chars, above the %d limit; it gets a document of its own",
                video.video_id,
                video.chars,
                max_chars,
            )
            docs.append(current)
            current, running = [], 0
    if current:
        docs.append(current)
    return docs


def document_name(part: int, videos: list[Video], max_chars: int) -> str:
    """Filename for one document, marking any that exceeds the limit.

    A single transcript longer than the limit cannot be split, so the document
    carrying it is over budget. Saying so in the filename means it is obvious in
    a file listing rather than only after opening it.
    """
    if len(videos) == 1 and videos[0].chars > max_chars:
        return f"part-{part:02d}-oversized{DOC_EXTENSION}"
    return f"part-{part:02d}{DOC_EXTENSION}"


def render_document(videos: list[Video], part: int, total: int, title: str) -> str:
    chars = sum(v.chars for v in videos)
    lines = [
        f"# {title} — part {part} of {total}",
        "",
        f"{len(videos)} transcripts · {chars:,} characters · roughly "
        f"{chars // CHARS_PER_TOKEN:,} tokens.",
        "",
        "Self-contained: every transcript here is complete and none is continued "
        "in another part.",
        "",
        "## Contents",
        "",
    ]
    for i, video in enumerate(videos, 1):
        lines.append(f"{i}. `{video.video_id}` — {video.words:,} words")
    lines.append("")

    for i, video in enumerate(videos, 1):
        lines += [
            "---",
            "",
            f"## {i}. {video.video_id}",
            "",
            f"- Video: {video.url or '(no url)'}",
            f"- Channel: {video.channel or '(unknown)'}",
            f"- Transcript source: {video.source or '(unknown)'}",
            f"- Length: {video.chars:,} characters, {video.words:,} words",
            "",
            reflow(video.text),
            "",
        ]
    return "\n".join(lines)


def render_index(docs: list[list[Video]], empty: list[str], title: str, max_chars: int) -> str:
    total_chars = sum(v.chars for doc in docs for v in doc)
    lines = [
        f"# {title} — index",
        "",
        f"{sum(len(d) for d in docs)} transcripts across {len(docs)} documents · "
        f"{total_chars:,} characters · roughly {total_chars // CHARS_PER_TOKEN:,} tokens.",
        "",
        f"Split at a limit of {max_chars:,} characters per document. Transcripts are "
        "never split, so document sizes vary.",
        "",
        "| Document | Transcripts | Characters | ~Tokens | |",
        "| --- | --- | --- | --- | --- |",
    ]
    oversized: list[tuple[str, Video]] = []
    for i, doc in enumerate(docs, 1):
        chars = sum(v.chars for v in doc)
        name = document_name(i, doc, max_chars)
        over = len(doc) == 1 and doc[0].chars > max_chars
        if over:
            oversized.append((name, doc[0]))
        lines.append(
            f"| `{name}` | {len(doc)} | {chars:,} | {chars // CHARS_PER_TOKEN:,} | "
            f"{'over the limit' if over else ''} |"
        )
    lines.append("")

    if oversized:
        lines += [
            "## Documents over the limit",
            "",
            "A transcript is never split, so one longer than the limit on its own "
            "produces a document above it. These are named `-oversized` so they stand "
            "out in a file listing. Split them by hand if they have to fit.",
            "",
        ]
        for name, video in oversized:
            lines.append(
                f"- `{name}` — `{video.video_id}` is {video.chars:,} characters, "
                f"{video.chars - max_chars:,} over the {max_chars:,} limit."
            )
        lines.append("")

    lines += ["## Where each transcript lives", "", "| Video ID | Document | Words |", "| --- | --- | --- |"]
    for i, doc in enumerate(docs, 1):
        for video in doc:
            lines.append(
                f"| `{video.video_id}` | `{document_name(i, doc, max_chars)}` | {video.words:,} |"
            )
    lines.append("")

    if empty:
        lines += [
            "## Excluded — no transcript text",
            "",
            f"{len(empty)} row(s) in the source CSV had an empty transcript:",
            "",
        ]
        lines += [f"- `{vid}`" for vid in empty]
        lines.append("")
    return "\n".join(lines)


def export(csv_path: Path, out_dir: Path, max_chars: int, title: str) -> list[Path]:
    videos, empty = load_videos(csv_path)
    if not videos:
        raise ValueError(f"No transcripts with text found in {csv_path}")

    docs = pack(videos, max_chars)
    out_dir.mkdir(parents=True, exist_ok=True)

    # Clear previous output so re-running with a different limit cannot leave
    # stale parts behind alongside the new ones.
    for stale in out_dir.iterdir():
        if stale.is_file() and _GENERATED_NAME.match(stale.name):
            stale.unlink()

    written: list[Path] = []
    for i, doc in enumerate(docs, 1):
        path = out_dir / document_name(i, doc, max_chars)
        path.write_text(render_document(doc, i, len(docs), title), encoding="utf-8")
        written.append(path)
        logger.info(
            "Wrote %s (%d transcripts, %d chars)", path.name, len(doc), sum(v.chars for v in doc)
        )

    index = out_dir / INDEX_NAME
    index.write_text(render_index(docs, empty, title, max_chars), encoding="utf-8")
    written.append(index)
    logger.info("Wrote %s", index.name)
    return written


@dataclass
class CsvAudit:
    """Why a transcripts CSV may be unusable as-is."""

    transcript_chars: int
    max_cell_chars: int
    max_cell_column: str
    max_cell_video_id: str
    cells_over_excel_limit: int

    @property
    def breaks_spreadsheets(self) -> bool:
        return self.cells_over_excel_limit > 0

    def too_large_to_paste(self, trigger_chars: int) -> bool:
        return self.transcript_chars > trigger_chars


def audit_csv(csv_path: Path) -> CsvAudit:
    """Measure the two things that make a transcripts CSV unusable.

    Oversized cells corrupt the file when opened in a spreadsheet; overall size
    decides whether it can be pasted into a chat in one piece.
    """
    df = pd.read_csv(csv_path, keep_default_na=False, dtype=str, encoding="utf-8-sig")
    df.columns = [c.lstrip("\ufeff").strip() for c in df.columns]

    transcript_chars = int(df["transcript"].str.len().sum()) if "transcript" in df.columns else 0

    worst = (0, "", "")
    over_limit = 0
    ids = df["videoId"] if "videoId" in df.columns else pd.Series([""] * len(df))
    for column in df.columns:
        lengths = df[column].str.len()
        over_limit += int((lengths > EXCEL_MAX_CELL_CHARS).sum())
        if len(lengths) and lengths.max() > worst[0]:
            row = lengths.idxmax()
            worst = (int(lengths.max()), column, str(ids.iloc[df.index.get_loc(row)]))

    return CsvAudit(
        transcript_chars=transcript_chars,
        max_cell_chars=worst[0],
        max_cell_column=worst[1],
        max_cell_video_id=worst[2],
        cells_over_excel_limit=over_limit,
    )


def export_if_needed(
    csv_path: Path,
    *,
    max_chars: int = DEFAULT_MAX_CHARS,
    trigger_chars: int | None = None,
    out_dir: Path | None = None,
    title: str | None = None,
) -> list[Path]:
    """Export to Markdown only if the CSV cannot be used as it stands.

    Returns the files written, or an empty list when the CSV is already both
    spreadsheet-safe and small enough to paste.
    """
    csv_path = Path(csv_path)
    if not csv_path.exists() or csv_path.stat().st_size == 0:
        logger.info("No transcripts CSV at %s; skipping Markdown export.", csv_path)
        return []

    trigger = max_chars if trigger_chars is None else trigger_chars
    audit = audit_csv(csv_path)

    logger.info(
        "Transcripts CSV audit: %s transcript characters, largest cell %s chars "
        "(column '%s'%s), %s cell(s) above the %s spreadsheet limit.",
        f"{audit.transcript_chars:,}",
        f"{audit.max_cell_chars:,}",
        audit.max_cell_column,
        f", video {audit.max_cell_video_id}" if audit.max_cell_video_id else "",
        audit.cells_over_excel_limit,
        f"{EXCEL_MAX_CELL_CHARS:,}",
    )

    reasons = []
    if audit.breaks_spreadsheets:
        reasons.append(
            f"{audit.cells_over_excel_limit} cell(s) exceed the {EXCEL_MAX_CELL_CHARS:,}-character "
            "spreadsheet limit, so opening this CSV in Excel or Numbers would corrupt it"
        )
    if audit.too_large_to_paste(trigger):
        reasons.append(
            f"{audit.transcript_chars:,} transcript characters exceeds the {trigger:,} limit "
            "for a single document"
        )
    if not reasons:
        logger.info(
            "Transcripts CSV is spreadsheet-safe and under %s characters; no Markdown export needed.",
            f"{trigger:,}",
        )
        return []

    for reason in reasons:
        logger.info("Exporting Markdown because %s.", reason)

    out_dir = out_dir or csv_path.parent / f"{csv_path.stem} docs"
    written = export(csv_path, Path(out_dir), max_chars, title or csv_path.stem)
    logger.info(
        "Readable transcripts written to %s (%d document(s) plus %s).",
        out_dir,
        len(written) - 1,
        INDEX_NAME,
    )
    return written


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("csv", type=Path, help="Transcripts CSV to export.")
    parser.add_argument(
        "--out-dir",
        type=Path,
        default=None,
        help="Output directory. Defaults to a '<csv name> docs' folder beside the CSV.",
    )
    parser.add_argument(
        "--max-chars",
        type=int,
        default=DEFAULT_MAX_CHARS,
        help=f"Character limit per document (default {DEFAULT_MAX_CHARS:,}).",
    )
    parser.add_argument("--title", default=None, help="Document title. Defaults to the CSV name.")
    args = parser.parse_args()

    csv_path = args.csv.expanduser()
    out_dir = args.out_dir or csv_path.parent / f"{csv_path.stem} docs"
    title = args.title or csv_path.stem

    export(csv_path, out_dir.expanduser(), args.max_chars, title)
    print(f"\nDone. Open {out_dir / INDEX_NAME} to see the split.")


if __name__ == "__main__":
    main()

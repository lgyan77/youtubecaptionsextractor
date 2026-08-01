from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from pathlib import Path
import shutil
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed

import yt_dlp
from googleapiclient.discovery import build

from src.config import settings
from src.pipeline.videos import resolve_channel_id, fetch_channel_uploads_playlist_id, fetch_one_video_id_from_uploads
from src.utils.logging import get_logger

logger = get_logger(__name__)


class CheckStatus(str, Enum):
    PASS = "pass"
    WARN = "warn"
    FAIL = "fail"


@dataclass(frozen=True)
class CheckResult:
    name: str
    status: CheckStatus
    detail: str


def _format_results(results: list[CheckResult]) -> str:
    lines: list[str] = []
    for r in results:
        tag = r.status.value.upper()
        lines.append(f"[{tag}] {r.name}: {r.detail}")
    return "\n".join(lines)


def _check_imports_and_versions() -> list[CheckResult]:
    results: list[CheckResult] = []
    # yt-dlp
    try:
        ver = getattr(yt_dlp, "version", None)
        yv = getattr(ver, "__version__", None) if ver is not None else None
        results.append(CheckResult("python_deps", CheckStatus.PASS, f"yt-dlp import ok (version={yv})"))
    except Exception as e:
        results.append(CheckResult("python_deps", CheckStatus.FAIL, f"yt-dlp import failed: {e}"))

    # youtube-transcript-api API surface check (prevents regressions like list_transcripts vs list)
    try:
        from youtube_transcript_api import YouTubeTranscriptApi  # noqa: WPS433 (runtime import)

        has_list = hasattr(YouTubeTranscriptApi(), "list")
        if has_list:
            results.append(CheckResult("youtube_transcript_api", CheckStatus.PASS, "instance API available (YouTubeTranscriptApi().list)"))
        else:
            results.append(CheckResult("youtube_transcript_api", CheckStatus.WARN, "unexpected API surface: missing YouTubeTranscriptApi().list"))
    except Exception as e:
        results.append(CheckResult("youtube_transcript_api", CheckStatus.WARN, f"import failed (transcripts step may break): {e}"))

    # google API client
    try:
        import googleapiclient  # noqa: WPS433 (runtime import)

        results.append(CheckResult("google_api_client", CheckStatus.PASS, f"googleapiclient import ok (version={getattr(googleapiclient, '__version__', None)})"))
    except Exception as e:
        results.append(CheckResult("google_api_client", CheckStatus.FAIL, f"googleapiclient import failed: {e}"))

    return results


def _check_ffmpeg_available() -> CheckResult:
    # yt-dlp can work without ffmpeg for some cases, but having it avoids many failures.
    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg:
        return CheckResult("ffmpeg", CheckStatus.PASS, f"found at {ffmpeg}")
    return CheckResult("ffmpeg", CheckStatus.WARN, "not found in PATH (some yt-dlp formats/conversions may fail)")

def _detect_js_runtime() -> str | None:
    # Keep in sync with audio downloader preferences.
    for rt in ("deno", "node", "bun", "quickjs"):
        if shutil.which(rt):
            return rt
    return None


def _check_js_runtime_available() -> CheckResult:
    rt = _detect_js_runtime()
    if rt:
        return CheckResult("js_runtime", CheckStatus.PASS, f"found: {rt}")
    return CheckResult(
        "js_runtime",
        CheckStatus.WARN,
        "no supported JS runtime found (install one of: node/deno/bun/quickjs; yt-dlp YouTube extraction may be degraded)",
    )


class _YtdlpProbeLogger:
    def __init__(self):
        self.warnings: list[str] = []
        self.errors: list[str] = []

    def warning(self, msg: str) -> None:
        self.warnings.append(str(msg))

    def error(self, msg: str) -> None:
        self.errors.append(str(msg))

    def debug(self, _msg: str) -> None:
        pass


def _check_ytdlp_youtube_health(sample_video_id: str | None) -> list[CheckResult]:
    """
    Best-effort probe to detect common YouTube extraction issues early:
    - HTTP 429 Too Many Requests
    - PO token / visitor_data requirements
    - Missing JS runtime / EJS challenge solver requirements

    Never logs cookies or secrets.
    """
    if not sample_video_id:
        return [CheckResult("ytdlp_probe", CheckStatus.WARN, "skipped (no sample video id available from API preflight)")]

    cookies_path = Path(settings.COOKIES_FILE)
    video_url = f"https://www.youtube.com/watch?v={sample_video_id}"
    probe_logger = _YtdlpProbeLogger()

    ydl_opts = {
        "quiet": True,
        "noplaylist": True,
        "skip_download": True,
        "logger": probe_logger,
        "cookiefile": str(cookies_path) if cookies_path.exists() and cookies_path.stat().st_size > 0 else None,
        # match downloader settings at a high level
        "extractor_args": {"youtube": {"player_client": ["default"]}},
        "remote_components": ["ejs:github"],
        "js_runtimes": {(_detect_js_runtime() or "deno"): {}},
    }

    try:
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(video_url, download=False)
        ok = bool(info and info.get("id"))
    except Exception as e:
        # Most useful signal is in the exception string (e.g., HTTP Error 429)
        msg = str(e)
        if "HTTP Error 429" in msg or "Too Many Requests" in msg:
            return [CheckResult("ytdlp_probe", CheckStatus.WARN, "YouTube returned HTTP 429 (rate limited); expect downloads to be flaky until it cools down")]
        return [CheckResult("ytdlp_probe", CheckStatus.WARN, f"yt-dlp probe failed: {msg.splitlines()[0].strip()}")]

    warn_blob = "\n".join(probe_logger.warnings + probe_logger.errors)
    issues: list[str] = []
    if "HTTP Error 429" in warn_blob or "Too Many Requests" in warn_blob:
        issues.append("HTTP 429 rate limiting detected")
    if "Missing required Visitor Data" in warn_blob or "visitor_data" in warn_blob:
        issues.append("PO-token/visitor_data requirement detected")
    if "challenge solving failed" in warn_blob or "Remote component challenge solver" in warn_blob:
        issues.append("JS challenge solver requirement detected (consider enabling remote components and installing JS runtime)")
    if "No supported JavaScript runtime could be found" in warn_blob:
        issues.append("no JS runtime detected")

    if ok and not issues:
        return [CheckResult("ytdlp_probe", CheckStatus.PASS, "yt-dlp YouTube probe succeeded (no obvious 429/PO-token/JS-challenge warnings)")]

    if issues:
        return [CheckResult("ytdlp_probe", CheckStatus.WARN, "; ".join(issues))]

    return [CheckResult("ytdlp_probe", CheckStatus.WARN, "yt-dlp probe succeeded but warnings were emitted (see logs)")]


def _check_filesystem() -> list[CheckResult]:
    """
    Why this matters:
    - Prevents half-finished runs caused by non-writable folders, missing mounts, or disk-full situations.
    - This pipeline writes multiple large artifacts (audio + transcripts); failing early saves time.
    """
    targets = {
        "data_dir": settings.DATA_DIR,
        "raw_dir": settings.RAW_DIR,
        "audio_dir": settings.AUDIO_DIR,
        "logs_dir": settings.LOG_DIR,
    }
    results: list[CheckResult] = []
    for name, p in targets.items():
        try:
            p.mkdir(parents=True, exist_ok=True)
            test_file = p / ".write_test"
            test_file.write_text("ok", encoding="utf-8")
            test_file.unlink(missing_ok=True)
            results.append(CheckResult(f"filesystem_{name}", CheckStatus.PASS, f"writable: {p}"))
        except Exception as e:
            results.append(CheckResult(f"filesystem_{name}", CheckStatus.FAIL, f"not writable: {p} ({e})"))

    try:
        usage = shutil.disk_usage(settings.DATA_DIR)
        free_mb = usage.free / (1024 * 1024)
        if free_mb < 512:
            results.append(CheckResult("disk_space", CheckStatus.WARN, f"low free space: {free_mb:.0f} MiB free under {settings.DATA_DIR}"))
        else:
            results.append(CheckResult("disk_space", CheckStatus.PASS, f"{free_mb:.0f} MiB free under {settings.DATA_DIR}"))
    except Exception as e:
        results.append(CheckResult("disk_space", CheckStatus.WARN, f"could not determine free space: {e}"))

    return results


def _check_youtube_api_access(channel_url: str) -> tuple[list[CheckResult], str | None]:
    """
    Returns (results, sample_video_id) where sample_video_id may be None.
    """
    if not settings.YOUTUBE_API_KEY:
        return [CheckResult("youtube_api_key", CheckStatus.FAIL, "YOUTUBE_API_KEY not set")], None

    try:
        youtube = build("youtube", "v3", developerKey=settings.YOUTUBE_API_KEY)
    except Exception as e:
        return [CheckResult("youtube_api_client", CheckStatus.FAIL, f"failed to initialize client: {e}")], None

    try:
        channel_id = resolve_channel_id(youtube, channel_url)
        # minimal verify call
        res = youtube.channels().list(part="id", id=channel_id, maxResults=1).execute()
        if not res.get("items"):
            return [CheckResult("youtube_api_access", CheckStatus.FAIL, f"channel not accessible via API (channel_id={channel_id})")], None
        results: list[CheckResult] = [CheckResult("youtube_api_access", CheckStatus.PASS, f"API ok (channel_id={channel_id})")]
    except Exception as e:
        return [CheckResult("youtube_api_access", CheckStatus.FAIL, f"API request failed: {e}")], None

    sample_video_id: str | None = None
    try:
        uploads = fetch_channel_uploads_playlist_id(youtube, channel_id)
        sample_video_id = fetch_one_video_id_from_uploads(youtube, uploads)
        if sample_video_id:
            results.append(CheckResult("youtube_api_sample_video", CheckStatus.PASS, f"found sample video_id={sample_video_id}"))
        else:
            results.append(CheckResult("youtube_api_sample_video", CheckStatus.WARN, "could not fetch a sample video id (channel may be empty or restricted)"))
    except Exception as e:
        results.append(CheckResult("youtube_api_sample_video", CheckStatus.WARN, f"failed to fetch sample video id: {e}"))

    return results, sample_video_id


# YouTube's session cookies are HttpOnly, so `document.cookie` in a browser console
# cannot read them. An export missing all of these authenticates as nobody, which
# fails on age-restricted and members-only videos while still looking well-formed.
_AUTH_COOKIE_NAMES = ("__Secure-1PSID", "__Secure-3PSID", "LOGIN_INFO")

# Netscape cookie rows are: domain, include_subdomains, path, secure, expiry, name, value
_COOKIE_EXPIRY_FIELD = 4
_COOKIE_NAME_FIELD = 5
_COOKIE_FIELD_COUNT = 7

# yt-dlp's wording when a video needs an age-verified account. Kept distinct from
# "Sign in to confirm you're not a bot", which is IP/bot reputation and needs a
# different remedy, so the two are never conflated.
_AGE_GATE_MARKERS = ("sign in to confirm your age", "confirm your age")


def _read_netscape_cookie_rows(path: Path) -> tuple[list[list[str]], str | None]:
    """
    Parse a Netscape cookies file into tab-split rows.

    Returns (rows, error_detail). Callers must only surface cookie names, never values.
    """
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except Exception as e:
        return [], f"unreadable: {e}"

    lines = [ln for ln in (l.strip() for l in text.splitlines()) if ln and not ln.startswith("#")]
    if not lines:
        return [], "file has no cookie rows"
    return [ln.split("\t") for ln in lines], None


def _looks_like_netscape_cookies_file(path: Path) -> tuple[bool, str]:
    rows, error = _read_netscape_cookie_rows(path)
    if error:
        return False, error

    if len(rows[0]) < _COOKIE_FIELD_COUNT:
        return False, "first cookie row does not look like Netscape cookies format (expected tab-separated columns)"
    return True, "format looks like Netscape cookies"


def _check_cookies_auth_names(path: Path) -> CheckResult:
    """
    Verify the cookie file carries YouTube session cookies.

    Only cookie names are inspected and reported; values are never logged.
    """
    rows, error = _read_netscape_cookie_rows(path)
    if error:
        return CheckResult("cookies_auth", CheckStatus.WARN, error)

    names = {row[_COOKIE_NAME_FIELD] for row in rows if len(row) >= _COOKIE_FIELD_COUNT}
    present = [name for name in _AUTH_COOKIE_NAMES if name in names]
    if present:
        return CheckResult("cookies_auth", CheckStatus.PASS, f"session cookies present ({', '.join(present)})")

    return CheckResult(
        "cookies_auth",
        CheckStatus.WARN,
        "no YouTube session cookies found (expected at least one of: "
        + ", ".join(_AUTH_COOKIE_NAMES)
        + "). These are HttpOnly, so a browser-console/document.cookie export cannot capture them "
        "and age-restricted downloads will fail with 'Sign in to confirm your age'. "
        "Re-export with a cookies.txt browser extension from a private window "
        "(see scripts/COOKIES_GUIDE.md)",
    )


def _check_cookies_expiry(path: Path, *, warn_within_days: int | None = None) -> CheckResult:
    """
    Report how long the session cookies remain valid.

    Reads the Netscape expiry column only, so this is offline and deterministic: it
    cannot false-alarm on a network hiccup. Only cookie names are reported, never values.
    """
    if warn_within_days is None:
        warn_within_days = settings.COOKIES_EXPIRY_WARN_DAYS

    rows, error = _read_netscape_cookie_rows(path)
    if error:
        return CheckResult("cookies_expiry", CheckStatus.WARN, error)

    # Expiry <= 0 means a session cookie with no recorded expiry (also how some
    # exporters write "no expiry"), which tells us nothing either way.
    expiries: dict[str, int] = {}
    for row in rows:
        if len(row) < _COOKIE_FIELD_COUNT or row[_COOKIE_NAME_FIELD] not in _AUTH_COOKIE_NAMES:
            continue
        try:
            expiry = int(float(row[_COOKIE_EXPIRY_FIELD]))
        except ValueError:
            continue
        if expiry > 0:
            expiries[row[_COOKIE_NAME_FIELD]] = expiry

    if not expiries:
        return CheckResult(
            "cookies_expiry",
            CheckStatus.PASS,
            "no expiry recorded for session cookies (session-scoped export; cannot verify lifetime)",
        )

    now = int(time.time())
    soonest_name = min(expiries, key=lambda name: expiries[name])
    days_left = (expiries[soonest_name] - now) / 86400

    if days_left <= 0:
        return CheckResult(
            "cookies_expiry",
            CheckStatus.WARN,
            f"session cookies expired {abs(days_left):.1f} days ago ({soonest_name}). "
            "Age-restricted downloads will fail until you re-export "
            "(see scripts/COOKIES_GUIDE.md)",
        )
    if days_left <= warn_within_days:
        return CheckResult(
            "cookies_expiry",
            CheckStatus.WARN,
            f"session cookies expire in {days_left:.1f} days ({soonest_name}); "
            "re-export before starting a long run",
        )
    return CheckResult(
        "cookies_expiry",
        CheckStatus.PASS,
        f"session cookies valid for {days_left:.0f} more days (soonest: {soonest_name})",
    )


def _has_age_gate_signature(messages: list[str]) -> bool:
    joined = " ".join(messages).lower()
    return any(marker in joined for marker in _AGE_GATE_MARKERS)


@dataclass(frozen=True)
class _AgeGateProbe:
    age_gated: bool          # yt-dlp reported the age wall
    age_limit: int | None    # 18 while the canary is still restricted
    error: str | None        # extraction failed outright (e.g. video removed)


def _probe_age_gate(video_id: str, cookies_path: Path | None) -> _AgeGateProbe:
    """
    Ask yt-dlp for the canary's metadata and report whether it hit the age wall.

    'ignore_no_formats_error' keeps metadata available when the age wall (or an
    unrelated format problem) leaves no downloadable formats, so the age-gate
    message is what we classify on rather than the format count, which also drops
    to zero for unrelated reasons such as a failed n-challenge.
    """
    probe_logger = _YtdlpProbeLogger()
    ydl_opts = {
        "quiet": True,
        "noplaylist": True,
        "skip_download": True,
        "ignore_no_formats_error": True,
        "logger": probe_logger,
        "extractor_args": {"youtube": {"player_client": ["default"]}},
    }
    if cookies_path is not None:
        ydl_opts["cookiefile"] = str(cookies_path)

    try:
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(f"https://www.youtube.com/watch?v={video_id}", download=False)
    except Exception as e:
        messages = probe_logger.warnings + probe_logger.errors + [str(e)]
        return _AgeGateProbe(_has_age_gate_signature(messages), None, str(e))

    messages = probe_logger.warnings + probe_logger.errors
    age_limit = (info or {}).get("age_limit")
    return _AgeGateProbe(_has_age_gate_signature(messages), age_limit, None)


def _check_cookies_age_gate(cookies_path: Path, video_id: str | None = None) -> CheckResult:
    """
    Prove the cookies unlock age-restricted content, which the regular probe cannot.

    A single probe is ambiguous: no age-gate message could mean the cookies work, or
    that the canary stopped being restricted. So a clean result is confirmed against
    an anonymous control probe, and if the control also comes back clean the canary
    is no longer a valid instrument and the check reports inconclusive instead of
    passing. That ordering keeps the common (working) case at two requests and the
    broken case at one.
    """
    video_id = video_id or settings.AGE_GATE_CANARY_VIDEO_ID
    if not video_id:
        return CheckResult("cookies_age_gate", CheckStatus.WARN, "skipped (no canary video id configured)")

    authed = _probe_age_gate(video_id, cookies_path)
    if authed.age_gated:
        return CheckResult(
            "cookies_age_gate",
            CheckStatus.WARN,
            f"cookies do not unlock age-restricted videos (canary {video_id} still asks to "
            "confirm your age). Downloads of age-gated videos will fail. Re-export cookies "
            "from a logged-in, age-verified account (see scripts/COOKIES_GUIDE.md)",
        )
    if authed.error and authed.age_limit is None:
        return CheckResult(
            "cookies_age_gate",
            CheckStatus.WARN,
            f"inconclusive: canary {video_id} could not be read ({authed.error[:120]}). "
            "Set AGE_GATE_CANARY_VIDEO_ID to another age-restricted video",
        )

    control = _probe_age_gate(video_id, None)
    if not control.age_gated:
        return CheckResult(
            "cookies_age_gate",
            CheckStatus.WARN,
            f"inconclusive: canary {video_id} is reachable without cookies "
            f"(age_limit={control.age_limit}), so it cannot prove authentication. "
            "Set AGE_GATE_CANARY_VIDEO_ID to a video that requires an age-verified account",
        )

    return CheckResult(
        "cookies_age_gate",
        CheckStatus.PASS,
        f"cookies unlock age-restricted videos (canary {video_id} blocked anonymously, allowed with cookies)",
    )


def _check_cookies_readiness(sample_video_id: str | None) -> list[CheckResult]:
    results: list[CheckResult] = []
    cookies_path = Path(settings.COOKIES_FILE)
    if not cookies_path.exists():
        return [CheckResult("cookies_file", CheckStatus.WARN, f"missing: {cookies_path} (yt-dlp may be more likely to hit PO-token warnings/blocks)")]
    if cookies_path.stat().st_size <= 0:
        return [CheckResult("cookies_file", CheckStatus.WARN, f"empty: {cookies_path}")]

    ok, detail = _looks_like_netscape_cookies_file(cookies_path)
    results.append(CheckResult("cookies_format", CheckStatus.PASS if ok else CheckStatus.WARN, detail))

    # The probe below uses a regular channel video, which needs no account, so it cannot
    # detect a cookie file that is well-formed but missing session cookies. Check names too.
    results.append(_check_cookies_auth_names(cookies_path))
    # Offline, so it runs even when network probes are unavailable.
    results.append(_check_cookies_expiry(cookies_path))

    # Optional probe: does yt-dlp accept these cookies for a real request?
    if not sample_video_id:
        results.append(CheckResult("cookies_probe", CheckStatus.WARN, "skipped (no sample video id available from API preflight)"))
        results.append(CheckResult("cookies_age_gate", CheckStatus.WARN, "skipped (network probes unavailable)"))
        return results

    # Names and expiry only prove the file looks right; this proves it actually works.
    results.append(_check_cookies_age_gate(cookies_path))

    video_url = f"https://www.youtube.com/watch?v={sample_video_id}"
    ydl_opts = {
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "cookiefile": str(cookies_path),
        "extractor_args": {"youtube": {"player_client": ["default"]}},
    }
    try:
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(video_url, download=False)
        if info and info.get("id"):
            results.append(CheckResult("cookies_probe", CheckStatus.PASS, "yt-dlp metadata probe succeeded with provided cookies"))
        else:
            results.append(CheckResult("cookies_probe", CheckStatus.WARN, "yt-dlp probe returned no info; cookies may not be effective"))
    except Exception as e:
        results.append(CheckResult("cookies_probe", CheckStatus.WARN, f"yt-dlp probe failed (cookies may be invalid/blocked): {e}"))

    return results


def run_preflight(channel_url: str, *, strict: bool = False) -> None:
    """
    Runs preflight checks in parallel.

    - strict=False: fails only on FAIL results
    - strict=True: fails on FAIL or WARN results
    """
    results: list[CheckResult] = []
    sample_video_id: str | None = None

    # Run independent checks concurrently.
    with ThreadPoolExecutor(max_workers=5) as ex:
        futures = {
            ex.submit(_check_imports_and_versions): "imports",
            ex.submit(_check_ffmpeg_available): "ffmpeg",
            ex.submit(_check_js_runtime_available): "js_runtime",
            ex.submit(_check_filesystem): "filesystem",
            ex.submit(_check_youtube_api_access, channel_url): "youtube_api",
        }

        for fut in as_completed(futures):
            kind = futures[fut]
            try:
                out = fut.result()
                if kind == "youtube_api":
                    sub_results, sample_video_id = out
                    results.extend(sub_results)
                elif isinstance(out, list):
                    results.extend(out)
                else:
                    results.append(out)
            except Exception as e:
                results.append(CheckResult(f"preflight_{kind}", CheckStatus.FAIL, f"unexpected error: {e}"))

    # Cookies probe depends on sample video id; run it after API check.
    results.extend(_check_cookies_readiness(sample_video_id))
    # yt-dlp probe depends on sample video id as well.
    results.extend(_check_ytdlp_youtube_health(sample_video_id))

    logger.info("Preflight results:\n" + _format_results(results))

    failures = [r for r in results if r.status == CheckStatus.FAIL]
    warnings = [r for r in results if r.status == CheckStatus.WARN]
    if failures or (strict and warnings):
        msg = "Preflight failed" if failures else "Preflight warnings treated as errors (--strict_preflight)"
        raise SystemExit(msg + ":\n" + _format_results(failures or warnings))


def run_preflight_optional(channel_url: str) -> None:
    """
    Runs preflight checks in parallel, but never aborts the pipeline.

    Semantics: downgrade FAIL -> WARN and continue.
    """
    try:
        run_preflight(channel_url, strict=False)
    except SystemExit as e:
        # Convert "fail-fast" into a warning for optional mode.
        logger.warning(str(e).replace("Preflight failed:", "Preflight (optional) warnings:"))


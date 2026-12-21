from pathlib import Path
import json
import time
import argparse
import os
import inspect
import sys
import threading
from contextlib import contextmanager
from typing import Dict, Tuple, Any

try:
    import resource
except ImportError:  # pragma: no cover - POSIX only; project targets macOS/Linux
    resource = None  # type: ignore[assignment]

from src.config.settings import AUDIO_DIR, WHISPER_TRANSCRIPTS_DIR
from src.utils.logging import get_logger

logger = get_logger(__name__)

_MODEL_CACHE: Dict[Tuple[str, str, str], Any] = {}
_MODEL_LOAD_FAILED: set[Tuple[str, str, str]] = set()  # keys that permanently failed after retry

# Distinct exit code so a caller running this module as a subprocess can tell "this machine
# cannot load the model at all" (stop the run) from "this one file failed" (skip it).
MODEL_UNAVAILABLE_EXIT_CODE = 3


class WhisperModelUnavailableError(RuntimeError):
    """
    Raised when the WhisperX model cannot be loaded even after a cache-purge retry.
    This is a run-level failure (not a per-video failure) and should stop the run
    so that videos are not incorrectly marked as errors — they will be retried next run.
    """

def _heartbeat_interval_seconds() -> float:
    raw = os.environ.get("WHISPERX_HEARTBEAT_SECONDS", "").strip()
    if raw:
        try:
            return float(raw)
        except Exception:
            return 0.0
    # Disabled by default. Enable explicitly with WHISPERX_HEARTBEAT_SECONDS.
    return 0.0


@contextmanager
def _heartbeat(label: str, *, details: str) -> Any:
    interval = _heartbeat_interval_seconds()
    if interval <= 0:
        yield
        return

    stop = threading.Event()
    start = time.time()

    def _run() -> None:
        while not stop.wait(interval):
            elapsed = time.time() - start
            logger.info(f"{label}: still working (wall={elapsed:.1f}s) {details}")

    t = threading.Thread(target=_run, name="whisperx-heartbeat", daemon=True)
    t.start()
    try:
        yield
    finally:
        stop.set()
        t.join(timeout=1.0)


def _reconstruct_text(text: str | None, segments_out: list[dict[str, Any]]) -> str:
    t = (text or "").strip()
    if t:
        return t
    words: list[str] = []
    for seg in segments_out:
        w = (seg.get("word") or seg.get("text") or "").strip()
        if w:
            words.append(w)
    return " ".join(words).strip()


def _infer_duration_sec(duration_sec: float, segments_out: list[dict[str, Any]]) -> float:
    if duration_sec > 0:
        return duration_sec
    max_end = 0.0
    for seg in segments_out:
        try:
            max_end = max(max_end, float(seg.get("end", 0.0)))
        except Exception:
            continue
    return max_end


def _peak_rss_mb() -> float | None:
    """
    High-water resident set size for this process in MiB, or None where unsupported.

    ru_maxrss is bytes on macOS but kibibytes on Linux. The value never decreases, so
    under per-file subprocess isolation this reports that file's own peak, whereas an
    in-process run reports the peak across every file handled so far — which is what
    makes the accumulation visible.
    """
    if resource is None:
        return None
    raw = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    divisor = 1024 * 1024 if sys.platform == "darwin" else 1024
    return raw / divisor


def _default_whisperx_batch_size(*, device: str) -> int:
    """
    WhisperX can use a lot of RAM on CPU for long files; keep the default conservative.
    Allow override via WHISPERX_BATCH_SIZE.
    """
    raw = os.environ.get("WHISPERX_BATCH_SIZE", "").strip()
    if raw:
        try:
            v = int(raw)
            if v > 0:
                return v
        except Exception:
            pass
    d = (device or "").lower().strip()
    if d.startswith("cuda") or d == "mps":
        return 16
    return 4


def _ensure_writable_cache_env() -> Path:
    """
    In sandboxed environments, writing to ~/.cache or ~/.matplotlib may be blocked.
    Point common cache locations to a workspace-writable directory under data/.
    """
    cache_root = (AUDIO_DIR.parent / ".cache").resolve()
    try:
        cache_root.mkdir(parents=True, exist_ok=True)
        (cache_root / "matplotlib").mkdir(parents=True, exist_ok=True)
        (cache_root / "huggingface").mkdir(parents=True, exist_ok=True)
        (cache_root / "torch").mkdir(parents=True, exist_ok=True)
        (cache_root / "nltk_data").mkdir(parents=True, exist_ok=True)
    except Exception:
        # Best-effort: even if mkdir fails, setting env vars may still help elsewhere.
        pass

    os.environ.setdefault("XDG_CACHE_HOME", str(cache_root))
    os.environ.setdefault("MPLCONFIGDIR", str(cache_root / "matplotlib"))
    os.environ.setdefault("HF_HOME", str(cache_root / "huggingface"))
    os.environ.setdefault("HUGGINGFACE_HUB_CACHE", str(cache_root / "huggingface" / "hub"))
    os.environ.setdefault("TORCH_HOME", str(cache_root / "torch"))
    os.environ.setdefault("NLTK_DATA", str(cache_root / "nltk_data"))
    return cache_root


# Errors that mean the fetch never arrived: the machine is offline, a proxy refused the
# tunnel, TLS failed, or the transfer backend broke. The cache on disk is not implicated.
_NETWORK_MODEL_MARKERS = (
    "max retries exceeded",
    "connection error",
    "connectionerror",
    "connection refused",
    "connection reset",
    "proxyerror",
    "unable to connect to proxy",
    "tunnel connection failed",
    "certificate verify failed",
    "ssl",
    "name or service not known",
    "temporary failure in name resolution",
    "timed out",
    "cas service error",
    "read timeout",
    "502 bad gateway",
    "503 server error",
    "504 gateway",
)

# Errors that indicate the bytes on disk are corrupt or incomplete, which a re-download fixes.
_CORRUPT_MODEL_MARKERS = (
    "cannot load the target vocabulary",
    "no such file or directory",
    "failed to load",
    "unexpected end of file",
    "invalid load key",
)


def _is_network_model_error(exc: BaseException) -> bool:
    msg = str(exc).lower()
    return any(marker in msg for marker in _NETWORK_MODEL_MARKERS)


def _is_corrupt_model_error(exc: BaseException) -> bool:
    """
    A download that never happened cannot have corrupted the cache, so network faults are
    never treated as corruption. Purging on a proxy or TLS error deletes a perfectly good
    multi-gigabyte model and turns a transient outage into a permanent one.
    """
    if _is_network_model_error(exc):
        return False
    msg = str(exc).lower()
    return any(marker in msg for marker in _CORRUPT_MODEL_MARKERS)


def _purge_model_cache(model_name: str, cache_root: Path) -> bool:
    """Delete the cached model directory so it can be re-downloaded. Returns True if found."""
    hub_dir = cache_root / "huggingface" / "hub"
    # faster-whisper models are stored as models--Systran--faster-whisper-{name}
    candidate = hub_dir / f"models--Systran--faster-whisper-{model_name}"
    if candidate.exists():
        import shutil
        logger.warning(f"Corrupt model cache detected at {candidate} — purging for re-download")
        shutil.rmtree(candidate, ignore_errors=True)
        return True
    logger.warning(f"Model cache not found at {candidate} — skipping purge")
    return False


def _load_model_offline_first(whisperx: object, model_name: str, device: str, compute_type: str) -> object:
    """
    Load from the local cache without contacting Hugging Face when the files are there.

    load_model() resolves the model revision over the network even when every file is
    already cached, so a blocked proxy or an offline machine fails on a model we own.
    Trying local-only first also makes runs reproducible and much faster to start.
    """
    try:
        model = whisperx.load_model(  # type: ignore[attr-defined]
            model_name, device, compute_type=compute_type, local_files_only=True,
        )
        logger.info(f"Loaded WhisperX model '{model_name}' from local cache (no network)")
        return model
    except TypeError:
        # Older whisperx without the local_files_only parameter.
        return whisperx.load_model(model_name, device, compute_type=compute_type)  # type: ignore[attr-defined]
    except OSError as exc:
        # huggingface_hub raises LocalEntryNotFoundError (an OSError) when a file is absent
        # locally. Only that means "fetch it"; anything else — a bad checkpoint, a torch
        # unpickling error — is left to the caller so it is not mistaken for a cache miss
        # and answered with a pointless multi-gigabyte download.
        logger.info(
            f"Model '{model_name}' not fully cached ({exc.__class__.__name__}); fetching from Hugging Face"
        )
        return whisperx.load_model(model_name, device, compute_type=compute_type)  # type: ignore[attr-defined]


def _load_model_with_recovery(
    whisperx: object,
    model_name: str,
    device: str,
    compute_type: str,
    cache_root: Path,
) -> object:
    """
    Load a WhisperX model, recovering from a corrupt cache but never from a network fault.

    A cached model loads without touching the network. Only genuinely corrupt or incomplete
    bytes on disk (missing vocab, truncated file) trigger a purge and re-download; an
    unreachable Hugging Face leaves the cache untouched and stops the run, because deleting
    a good model while the network is down makes the problem permanent.

    If a load fails unrecoverably, the key is added to _MODEL_LOAD_FAILED so that subsequent
    videos fail fast instead of each re-attempting a multi-gigabyte download.
    """
    cache_key = (model_name, device, compute_type)

    # If a previous retry already failed permanently, fail fast without re-downloading.
    if cache_key in _MODEL_LOAD_FAILED:
        raise WhisperModelUnavailableError(
            f"WhisperX model '{model_name}' previously failed to load even after cache purge; "
            "stopping run — videos will be retried in the next run."
        )

    try:
        return _load_model_offline_first(whisperx, model_name, device, compute_type)
    except Exception as first_exc:
        if _is_network_model_error(first_exc):
            _MODEL_LOAD_FAILED.add(cache_key)
            raise WhisperModelUnavailableError(
                f"WhisperX model '{model_name}' could not be fetched: {first_exc!r}. "
                "The cache was left intact. Check that huggingface.co is reachable "
                "(HTTP_PROXY/HTTPS_PROXY may be blocking it) and re-run — "
                "videos will be retried in the next run."
            ) from first_exc
        if not _is_corrupt_model_error(first_exc):
            raise
        logger.warning(
            f"WhisperX model load failed ({first_exc!r}); "
            "attempting cache purge and re-download..."
        )
        _purge_model_cache(model_name, cache_root)
        _MODEL_CACHE.pop(cache_key, None)
        try:
            model = whisperx.load_model(model_name, device, compute_type=compute_type)  # type: ignore[attr-defined]
            logger.info("WhisperX model re-downloaded and loaded successfully after cache purge")
            return model
        except Exception as retry_exc:
            _MODEL_LOAD_FAILED.add(cache_key)
            raise WhisperModelUnavailableError(
                f"WhisperX model '{model_name}' failed to load even after cache purge: {retry_exc!r}. "
                "Stopping run — videos will be retried in the next run."
            ) from retry_exc


def _configure_torch_safe_globals_for_pyannote() -> None:
    """
    PyTorch 2.6 changed torch.load default to weights_only=True.
    Some upstream checkpoints (e.g., pyannote VAD) require allow-listed OmegaConf classes.

    This keeps the safer weights_only behavior and only expands the safe allow-list,
    instead of setting weights_only=False (which can allow arbitrary code execution).
    """
    try:
        import torch
        import omegaconf
        import typing
        import collections

        add_safe_globals = getattr(torch.serialization, "add_safe_globals", None)
        if not callable(add_safe_globals):
            return

        safe_set: set[object] = set()

        # Core builtins / typing used in serialized configs.
        for cls in (
            getattr(typing, "Any", None),
            list,
            dict,
            tuple,
            set,
            int,
            float,
            str,
            bool,
            getattr(collections, "defaultdict", None),
            getattr(getattr(torch, "torch_version", None), "TorchVersion", None),
        ):
            if cls is not None:
                safe_set.add(cls)

        # OmegaConf types commonly appear in configs embedded in checkpoints.
        for cls in (
            getattr(omegaconf.listconfig, "ListConfig", None),
            getattr(omegaconf.dictconfig, "DictConfig", None),
            getattr(omegaconf.base, "ContainerMetadata", None),
            getattr(omegaconf.base, "Metadata", None),
        ):
            if cls is not None:
                safe_set.add(cls)

        nodes_mod = getattr(omegaconf, "nodes", None)
        if nodes_mod is not None:
            for obj in vars(nodes_mod).values():
                if inspect.isclass(obj):
                    safe_set.add(obj)

        # Pyannote types are part of the local installed library; allowlisting all of its
        # core task/model classes avoids repeated "Unsupported global" failures while
        # still keeping weights_only=True.
        try:
            import pyannote.audio.core.task as task_mod  # type: ignore

            for obj in vars(task_mod).values():
                if inspect.isclass(obj):
                    safe_set.add(obj)
        except Exception:
            pass

        try:
            import pyannote.audio.core.model as model_mod  # type: ignore

            for obj in vars(model_mod).values():
                if inspect.isclass(obj):
                    safe_set.add(obj)
        except Exception:
            pass

        safe = list(safe_set)
        if safe:
            add_safe_globals(safe)
            logger.info("Configured torch safe globals for OmegaConf (pyannote compatibility)")
    except Exception as e:
        # Non-fatal; if this doesn't work, WhisperX load will surface the real error.
        logger.warning(f"Could not configure torch safe globals for pyannote: {e}")


def transcribe_audio_files(
    audio_files: list[Path],
    output_dir: Path | str = WHISPER_TRANSCRIPTS_DIR,
    model_name: str = "medium",
    languages_hint: str | None = None,
    device: str = "cpu",
    compute_type: str = "float32",
    diarize: bool = False,
    hf_token: str | None = None,
    *,
    skip_if_exists: bool = True,
) -> Path:
    """
    Transcribe a specific list of audio files (recommended for pipeline use).
    Writes one JSON file per input file (named by audio stem).
    """
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)

    audio_files = [Path(p) for p in audio_files]
    audio_files = [p for p in audio_files if p.exists() and p.is_file()]
    if not audio_files:
        logger.info("No audio files to transcribe")
        return output_dir

    cache_root = _ensure_writable_cache_env()
    import whisperx  # Use whisperx instead of openai-whisper

    _configure_torch_safe_globals_for_pyannote()
    cache_key = (model_name, device, compute_type)
    model = _MODEL_CACHE.get(cache_key)
    if model is None:
        logger.info(f"Loading WhisperX model: {model_name} on {device} ({compute_type})")
        model = _load_model_with_recovery(whisperx, model_name, device, compute_type, cache_root)
        _MODEL_CACHE[cache_key] = model
    else:
        logger.debug(f"Reusing cached WhisperX model: {model_name} on {device} ({compute_type})")

    allowed_langs: list[str] | None = None
    if languages_hint:
        allowed_langs = [lang.strip().lower() for lang in languages_hint.split(",") if lang.strip()]
        logger.info(f"Language hints: {allowed_langs}")
    else:
        logger.info("No language hint provided: using full auto-detection.")

    for audio_file in audio_files:
        out_file = output_dir / f"{audio_file.stem}.json"
        if skip_if_exists and out_file.exists() and out_file.stat().st_size > 0:
            logger.info(f"Skipping (exists): {out_file.name}")
            continue

        start_ts = time.time()
        logger.info(f"Transcribing {audio_file.name}")

        batch_size = _default_whisperx_batch_size(device=device)
        with _heartbeat("WhisperX transcribe", details=f"file={audio_file.name} batch_size={batch_size}"):
            result = model.transcribe(str(audio_file), batch_size=batch_size)
        detected_lang = result.get("language")
        if detected_lang:
            detected_lang = detected_lang.lower()
        duration_sec = float(result.get("duration", 0.0))

        if allowed_langs and detected_lang not in allowed_langs:
            preferred_lang = allowed_langs[0]
            logger.info(
                "Detected language '%s' not in hints %s; re-running with language='%s'",
                detected_lang,
                sorted(allowed_langs),
                preferred_lang,
            )
            with _heartbeat(
                "WhisperX transcribe (rerun)",
                details=f"file={audio_file.name} language={preferred_lang} batch_size={batch_size}",
            ):
                result = model.transcribe(str(audio_file), language=preferred_lang, batch_size=batch_size)
            detected_lang = preferred_lang
            duration_sec = float(result.get("duration", 0.0))
        else:
            logger.info(f"Detected language: {detected_lang}")

        logger.info(f"Aligning segments for {audio_file.name} (lang={detected_lang})")
        alignment_ok = False
        try:
            align_model, metadata = whisperx.load_align_model(language_code=detected_lang, device=device)
            with _heartbeat("WhisperX align", details=f"file={audio_file.name} lang={detected_lang}"):
                result_aligned = whisperx.align(result["segments"], align_model, metadata, str(audio_file), device)
            alignment_ok = True
        except (ValueError, OSError, RuntimeError) as align_err:
            logger.warning(
                "Alignment failed for %s (lang=%s): %s — saving raw transcript without word-level timestamps.",
                audio_file.name,
                detected_lang,
                align_err,
            )

        speaker_segments = None
        if alignment_ok and diarize:
            logger.info("Running speaker diarization...")
            diarize_model = whisperx.DiarizationPipeline(device=device, use_auth_token=hf_token)
            with _heartbeat("WhisperX diarize", details=f"file={audio_file.name}"):
                diarize_segments = diarize_model(str(audio_file))
            with _heartbeat("WhisperX assign speakers", details=f"file={audio_file.name}"):
                result_aligned = whisperx.assign_word_speakers(diarize_segments, result_aligned)
            speaker_segments = diarize_segments

        segments_out = []
        if alignment_ok:
            for seg in result_aligned["word_segments"]:
                seg_out = {
                    "id": seg.get("id"),
                    "start": float(seg.get("start", 0.0)),
                    "end": float(seg.get("end", 0.0)),
                    "text": seg.get("text", "").strip(),
                    "word": seg.get("word", "").strip(),
                }
                if diarize:
                    seg_out["speaker"] = seg.get("speaker")
                segments_out.append(seg_out)
        else:
            for seg in result.get("segments", []):
                segments_out.append({
                    "id": seg.get("id"),
                    "start": float(seg.get("start", 0.0)),
                    "end": float(seg.get("end", 0.0)),
                    "text": seg.get("text", "").strip(),
                    "word": "",
                })

        duration_sec = _infer_duration_sec(duration_sec, segments_out)
        text_out = _reconstruct_text(result.get("text", ""), segments_out)
        json_obj = {
            "file": audio_file.name,
            "model": model_name,
            "language": detected_lang,
            "aligned": alignment_ok,
            "duration_sec": duration_sec,
            "text": text_out,
            "segments": segments_out,
        }
        if diarize and speaker_segments is not None:
            json_obj["speaker_segments"] = speaker_segments

        with out_file.open("w", encoding="utf-8") as f:
            json.dump(json_obj, f, ensure_ascii=False, indent=2)

        elapsed = time.time() - start_ts
        peak_rss = _peak_rss_mb()
        rss_note = f", peak_rss={peak_rss:.0f}MiB" if peak_rss is not None else ""
        logger.info(
            f"Saved transcript: {out_file} (duration={duration_sec:.1f}s, wall={elapsed:.1f}s, "
            f"aligned={alignment_ok}{rss_note})"
        )

    return output_dir


def transcribe_audio_directory(
    input_dir: Path | str = AUDIO_DIR,
    output_dir: Path | str = WHISPER_TRANSCRIPTS_DIR,
    model_name: str = "medium",
    languages_hint: str | None = None,
    device: str = "cpu",
    compute_type: str = "float32",
    diarize: bool = False,
    hf_token: str | None = None,
) -> Path:
    """Transcribe all .webm files in input_dir with WhisperX and write JSON files.

    Parameters
    ----------
    input_dir: directory containing .webm audio files.
    output_dir: directory to write JSON transcript files.
    model_name: Whisper model name (tiny, base, small, medium, large, etc.).
    languages_hint: optional comma-separated list of preferred language codes.
    device: 'cpu' or 'cuda'.
    compute_type: 'float32', 'int8', etc.
    diarize: whether to perform speaker diarization.
    hf_token: HuggingFace token for diarization models (if required).
    """

    input_dir = Path(input_dir)
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)

    if not input_dir.exists():
        raise FileNotFoundError(f"Input audio directory not found: {input_dir}")

    cache_root = _ensure_writable_cache_env()
    import whisperx  # Use whisperx instead of openai-whisper

    _configure_torch_safe_globals_for_pyannote()
    cache_key = (model_name, device, compute_type)
    model = _MODEL_CACHE.get(cache_key)
    if model is None:
        logger.info(f"Loading WhisperX model: {model_name} on {device} ({compute_type})")
        model = _load_model_with_recovery(whisperx, model_name, device, compute_type, cache_root)
        _MODEL_CACHE[cache_key] = model
    else:
        logger.debug(f"Reusing cached WhisperX model: {model_name} on {device} ({compute_type})")

    allowed_langs: list[str] | None = None
    if languages_hint:
        allowed_langs = [lang.strip().lower() for lang in languages_hint.split(",") if lang.strip()]
        logger.info(f"Language hints: {allowed_langs}")
    else:
        logger.info("No language hint provided: using full auto-detection.")

    audio_files = sorted([p for p in input_dir.iterdir() if p.is_file() and p.suffix.lower() == ".webm"])
    if not audio_files:
        logger.warning(f"No .webm files found in {input_dir}")
        return output_dir

    for audio_file in audio_files:
        start_ts = time.time()
        logger.info(f"Transcribing {audio_file.name}")

        batch_size = _default_whisperx_batch_size(device=device)
        with _heartbeat("WhisperX transcribe", details=f"file={audio_file.name} batch_size={batch_size}"):
            result = model.transcribe(str(audio_file), batch_size=batch_size)
        detected_lang = result.get("language")
        if detected_lang:
            detected_lang = detected_lang.lower()
        duration_sec = float(result.get("duration", 0.0))

        if allowed_langs and detected_lang not in allowed_langs:
            preferred_lang = allowed_langs[0]
            logger.info(
                "Detected language '%s' not in hints %s; re-running with language='%s'",
                detected_lang,
                sorted(allowed_langs),
                preferred_lang,
            )
            with _heartbeat(
                "WhisperX transcribe (rerun)",
                details=f"file={audio_file.name} language={preferred_lang} batch_size={batch_size}",
            ):
                result = model.transcribe(str(audio_file), language=preferred_lang, batch_size=batch_size)
            detected_lang = preferred_lang
            duration_sec = float(result.get("duration", 0.0))
        else:
            logger.info(f"Detected language: {detected_lang}")

        logger.info(f"Aligning segments for {audio_file.name} (lang={detected_lang})")
        alignment_ok = False
        try:
            align_model, metadata = whisperx.load_align_model(language_code=detected_lang, device=device)
            with _heartbeat("WhisperX align", details=f"file={audio_file.name} lang={detected_lang}"):
                result_aligned = whisperx.align(result["segments"], align_model, metadata, str(audio_file), device)
            alignment_ok = True
        except (ValueError, OSError, RuntimeError) as align_err:
            logger.warning(
                "Alignment failed for %s (lang=%s): %s — saving raw transcript without word-level timestamps.",
                audio_file.name,
                detected_lang,
                align_err,
            )

        speaker_segments = None
        if alignment_ok and diarize:
            logger.info("Running speaker diarization...")
            diarize_model = whisperx.DiarizationPipeline(device=device, use_auth_token=hf_token)
            with _heartbeat("WhisperX diarize", details=f"file={audio_file.name}"):
                diarize_segments = diarize_model(str(audio_file))
            with _heartbeat("WhisperX assign speakers", details=f"file={audio_file.name}"):
                result_aligned = whisperx.assign_word_speakers(diarize_segments, result_aligned)
            speaker_segments = diarize_segments

        segments_out = []
        if alignment_ok:
            for seg in result_aligned["word_segments"]:
                seg_out = {
                    "id": seg.get("id"),
                    "start": float(seg.get("start", 0.0)),
                    "end": float(seg.get("end", 0.0)),
                    "text": seg.get("text", "").strip(),
                    "word": seg.get("word", "").strip(),
                }
                if diarize:
                    seg_out["speaker"] = seg.get("speaker")
                segments_out.append(seg_out)
        else:
            for seg in result.get("segments", []):
                segments_out.append({
                    "id": seg.get("id"),
                    "start": float(seg.get("start", 0.0)),
                    "end": float(seg.get("end", 0.0)),
                    "text": seg.get("text", "").strip(),
                    "word": "",
                })

        duration_sec = _infer_duration_sec(duration_sec, segments_out)
        text_out = _reconstruct_text(result.get("text", ""), segments_out)
        json_obj = {
            "file": audio_file.name,
            "model": model_name,
            "language": detected_lang,
            "aligned": alignment_ok,
            "duration_sec": duration_sec,
            "text": text_out,
            "segments": segments_out,
        }
        if diarize and speaker_segments is not None:
            json_obj["speaker_segments"] = speaker_segments

        out_file = output_dir / f"{audio_file.stem}.json"
        with out_file.open("w", encoding="utf-8") as f:
            json.dump(json_obj, f, ensure_ascii=False, indent=2)

        elapsed = time.time() - start_ts
        peak_rss = _peak_rss_mb()
        rss_note = f", peak_rss={peak_rss:.0f}MiB" if peak_rss is not None else ""
        logger.info(
            f"Saved transcript: {out_file} (duration={duration_sec:.1f}s, wall={elapsed:.1f}s, "
            f"aligned={alignment_ok}{rss_note})"
        )

    return output_dir


def main() -> None:
    parser = argparse.ArgumentParser(description="Batch transcribe .webm audio files with WhisperX.")
    parser.add_argument(
        "--input_files",
        nargs="*",
        default=None,
        help="Optional list of specific audio files to transcribe. If provided, --input_dir is ignored.",
    )
    parser.add_argument("--input_dir", type=str, default=str(AUDIO_DIR), help="Directory containing .webm files.")
    parser.add_argument("--output_dir", type=str, default=str(WHISPER_TRANSCRIPTS_DIR), help="Directory to write JSON transcripts.")
    # Prefer explicit flag names consistent with the main pipeline CLI.
    parser.add_argument("--whisper_model", dest="model", type=str, default="medium", help="Whisper model name (default: medium).")
    parser.add_argument("--model", dest="model", type=str, help="(Deprecated) Use --whisper_model.")
    parser.add_argument("--languages_hint", type=str, default=None, help="Optional comma-separated list of preferred language codes.")
    parser.add_argument("--whisper_device", dest="device", type=str, default="cpu", help="Device to use: cpu or cuda.")
    parser.add_argument("--device", dest="device", type=str, help="(Deprecated) Use --whisper_device.")
    parser.add_argument("--whisper_compute_type", dest="compute_type", type=str, default="float32", help="Compute type for model (float32, int8, etc.)")
    parser.add_argument("--compute_type", dest="compute_type", type=str, help="(Deprecated) Use --whisper_compute_type.")
    parser.add_argument("--diarize", action="store_true", help="Enable speaker diarization.")
    parser.add_argument("--hf_token", type=str, default=None, help="HuggingFace token for diarization model (if required).")
    parser.add_argument("--skip_if_exists", action="store_true", help="Skip transcription if output JSON exists and is non-empty.")

    args = parser.parse_args()
    try:
        if args.input_files:
            transcribe_audio_files(
                [Path(p) for p in args.input_files],
                output_dir=Path(args.output_dir),
                model_name=args.model,
                languages_hint=args.languages_hint,
                device=args.device,
                compute_type=args.compute_type,
                diarize=args.diarize,
                hf_token=args.hf_token,
                skip_if_exists=bool(args.skip_if_exists),
            )
        else:
            transcribe_audio_directory(
                input_dir=Path(args.input_dir),
                output_dir=Path(args.output_dir),
                model_name=args.model,
                languages_hint=args.languages_hint,
                device=args.device,
                compute_type=args.compute_type,
                diarize=args.diarize,
                hf_token=args.hf_token,
            )
    except WhisperModelUnavailableError as exc:
        logger.error(str(exc))
        raise SystemExit(MODEL_UNAVAILABLE_EXIT_CODE) from exc


if __name__ == "__main__":
    main()


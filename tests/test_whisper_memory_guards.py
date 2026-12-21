import sys, pathlib
sys.path.append(str(pathlib.Path(__file__).resolve().parents[1]))
import inspect

import pandas as pd
import pytest

from src.config import settings
from src.pipeline import pipeline
from src.pipeline.whisper_transcribe import _peak_rss_mb


class TestWatchdogDefaults:
    """
    CPU runs must isolate each file in a subprocess by default: in-process transcription
    ratchets resident memory upwards and turns one oversized file into a run-ending SIGKILL.
    """

    def test_cpu_defaults_to_the_watchdog_subprocess(self):
        assert pipeline._resolve_whisper_watchdog_seconds(None, device="cpu") == settings.WHISPER_CPU_WATCHDOG_SECONDS

    def test_cpu_default_is_actually_enabled(self):
        assert pipeline._resolve_whisper_watchdog_seconds(None, device="cpu") > 0

    @pytest.mark.parametrize("device", ["cuda", "cuda:0", "CUDA", "mps"])
    def test_accelerators_stay_in_process(self, device):
        # GPU memory is freed by the allocator on the device, so paying to reload the
        # model per file would buy nothing.
        assert pipeline._resolve_whisper_watchdog_seconds(None, device=device) == 0

    def test_explicit_zero_forces_in_process(self):
        assert pipeline._resolve_whisper_watchdog_seconds(0, device="cpu") == 0

    def test_explicit_value_is_honoured(self):
        assert pipeline._resolve_whisper_watchdog_seconds(60, device="cpu") == 60

    def test_negative_is_clamped_rather_than_passed_to_a_timeout(self):
        assert pipeline._resolve_whisper_watchdog_seconds(-5, device="cpu") == 0

    def test_unknown_device_is_treated_as_cpu(self):
        assert pipeline._resolve_whisper_watchdog_seconds(None, device="") > 0

    @pytest.mark.parametrize("func", [pipeline.run_pipeline, pipeline.run_pipeline_auto])
    def test_entry_points_default_to_none_not_zero(self, func):
        # A default of 0 here would silently disable isolation for every caller, which is
        # the regression this guards against.
        assert inspect.signature(func).parameters["whisper_watchdog_seconds"].default is None


class TestIsolationModeLogging:
    def test_subprocess_mode_is_logged(self, caplog):
        with caplog.at_level("INFO"):
            pipeline._log_whisper_isolation_mode(7200, device="cpu")
        assert "per-file subprocess" in caplog.text
        assert "7200" in caplog.text

    def test_in_process_mode_warns(self, caplog):
        with caplog.at_level("WARNING"):
            pipeline._log_whisper_isolation_mode(0, device="cpu")
        assert "in-process" in caplog.text


def _drive_run_pipeline(monkeypatch, tmp_path, **run_kwargs):
    """
    Run the real run_pipeline far enough to reach the post-download WhisperX hop,
    recording which transcription path it chose. Every external call is stubbed and all
    output is redirected into tmp_path so the developer's own data/ is never touched.
    """
    from src.pipeline import whisper_transcribe

    monkeypatch.setattr(settings, 'TRANSCRIPTS_CSV', tmp_path / 'transcripts.csv')
    monkeypatch.setattr(settings, 'WHISPER_TRANSCRIPTS_DIR', tmp_path / 'whisper')
    (tmp_path / 'whisper').mkdir()

    videos_csv = tmp_path / 'videos.csv'
    pd.DataFrame({'videoId': ['TEST123'], 'title': ['Test Video']}).to_csv(videos_csv, index=False)
    monkeypatch.setattr(pipeline, 'fetch_channel_videos', lambda *a, **k: videos_csv)
    monkeypatch.setattr(pipeline, 'fetch_transcripts', lambda *a, **k: None)

    calls = {'watchdog': [], 'in_process': []}
    monkeypatch.setattr(
        pipeline, '_run_whisperx_watchdog',
        lambda audio_file, **kw: calls['watchdog'].append(kw),
    )
    monkeypatch.setattr(
        whisper_transcribe, 'transcribe_audio_files',
        lambda files, **kw: calls['in_process'].append(kw),
    )

    def fake_download(transcripts_csv, **kwargs):
        kwargs['on_downloaded'](tmp_path / 'TEST123.webm')
        return ([], [])

    monkeypatch.setattr(pipeline, 'download_audio_from_csv', fake_download)

    pipeline.run_pipeline(
        channel_url='https://www.youtube.com/channel/UC_FAKE',
        download_audio=True,
        optional_preflight=True,
        **run_kwargs,
    )
    return calls


class TestEndToEndIsolationRouting:
    def test_cpu_run_routes_through_the_subprocess_by_default(self, monkeypatch, tmp_path):
        calls = _drive_run_pipeline(monkeypatch, tmp_path, whisper_device='cpu')
        assert len(calls['watchdog']) == 1, "CPU default must isolate transcription in a subprocess"
        assert not calls['in_process']
        assert calls['watchdog'][0]['timeout_seconds'] == settings.WHISPER_CPU_WATCHDOG_SECONDS

    def test_explicit_zero_still_runs_in_process(self, monkeypatch, tmp_path):
        calls = _drive_run_pipeline(
            monkeypatch, tmp_path, whisper_device='cpu', whisper_watchdog_seconds=0,
        )
        assert len(calls['in_process']) == 1, "explicit 0 must remain an escape hatch"
        assert not calls['watchdog']


class TestPeakRss:
    def test_reports_a_plausible_footprint(self):
        peak = _peak_rss_mb()
        if peak is None:
            pytest.skip("resource module unavailable on this platform")
        # Any live interpreter sits well above 1 MiB and far below 1 TiB; this catches the
        # bytes-vs-kibibytes unit error that ru_maxrss invites across platforms.
        assert 1.0 < peak < 1_048_576.0

    def test_never_decreases(self):
        first = _peak_rss_mb()
        if first is None:
            pytest.skip("resource module unavailable on this platform")
        ballast = [b"x" * 1024 for _ in range(2048)]
        assert _peak_rss_mb() >= first
        del ballast

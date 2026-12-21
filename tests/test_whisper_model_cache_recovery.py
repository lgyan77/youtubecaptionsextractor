import sys, pathlib
sys.path.append(str(pathlib.Path(__file__).resolve().parents[1]))
import subprocess

import pytest

from src.pipeline import pipeline
from src.pipeline import whisper_transcribe as wt
from src.pipeline.whisper_transcribe import (
    MODEL_UNAVAILABLE_EXIT_CODE,
    WhisperModelUnavailableError,
    _is_corrupt_model_error,
    _is_network_model_error,
)

# The exact failure that deleted a cached 1.5 GB model on 2026-08-03.
PROXY_ERROR = (
    "ProxyError(MaxRetryError(\"HTTPSConnectionPool(host='huggingface.co', port=443): "
    "Max retries exceeded with url: /api/models/Systran/faster-whisper-medium/revision/main "
    "(Caused by ProxyError('Unable to connect to proxy', "
    "OSError('Tunnel connection failed: 403 Forbidden')))\"))"
)
CAS_ERROR = "Data processing error: CAS service error : Invalid Arguments"


class TestErrorClassification:
    @pytest.mark.parametrize("msg", [
        PROXY_ERROR,
        CAS_ERROR,
        "HTTPSConnectionPool: Max retries exceeded with url: /api/models/x",
        "SSLError: certificate verify failed",
        "ConnectionError: connection refused",
        "requests.exceptions.ReadTimeout: read timeout",
        "503 Server Error: Service Unavailable",
    ])
    def test_network_faults_never_count_as_corruption(self, msg):
        exc = Exception(msg)
        assert _is_network_model_error(exc) is True
        assert _is_corrupt_model_error(exc) is False, "a fetch that never arrived cannot corrupt the cache"

    @pytest.mark.parametrize("msg", [
        "RuntimeError: Cannot load the target vocabulary",
        "unexpected end of file",
        "invalid load key, 'v'",
        "failed to load model.bin",
    ])
    def test_real_corruption_is_still_detected(self, msg):
        assert _is_corrupt_model_error(Exception(msg)) is True


class FakeWhisperx:
    """Stands in for the whisperx module, recording how load_model was called."""

    def __init__(self, *, fail_with=None, fail_local_only=True):
        self.fail_with = fail_with
        self.fail_local_only = fail_local_only
        self.calls = []

    def load_model(self, model_name, device, compute_type=None, local_files_only=False):
        self.calls.append({'local_files_only': local_files_only})
        if local_files_only and self.fail_local_only:
            raise OSError(f"{model_name} is not cached locally")
        if self.fail_with:
            raise RuntimeError(self.fail_with)
        return f"model:{model_name}"


@pytest.fixture(autouse=True)
def _isolate_module_state():
    # _MODEL_LOAD_FAILED and _MODEL_CACHE are process-global by design (so a second video
    # fails fast), which makes them leak between tests unless reset.
    wt._MODEL_LOAD_FAILED.clear()
    wt._MODEL_CACHE.clear()
    yield
    wt._MODEL_LOAD_FAILED.clear()
    wt._MODEL_CACHE.clear()


@pytest.fixture
def cache_root(tmp_path):
    """A cache root holding a model directory that must survive a network failure."""
    model_dir = tmp_path / "huggingface" / "hub" / "models--Systran--faster-whisper-medium"
    model_dir.mkdir(parents=True)
    (model_dir / "model.bin").write_bytes(b"expensive bytes")
    return tmp_path


def _load(fake, cache_root, model_name="medium"):
    return wt._load_model_with_recovery(fake, model_name, "cpu", "float32", cache_root)


class TestNetworkFailuresPreserveTheCache:
    def test_proxy_failure_does_not_delete_the_model(self, cache_root):
        model_dir = cache_root / "huggingface" / "hub" / "models--Systran--faster-whisper-medium"
        fake = FakeWhisperx(fail_with=PROXY_ERROR)

        with pytest.raises(WhisperModelUnavailableError) as excinfo:
            _load(fake, cache_root)

        assert model_dir.exists(), "a proxy error must never purge the cached model"
        assert (model_dir / "model.bin").read_bytes() == b"expensive bytes"
        assert "cache was left intact" in str(excinfo.value)

    def test_network_failure_is_not_retried_per_file(self, cache_root):
        fake = FakeWhisperx(fail_with=PROXY_ERROR)
        with pytest.raises(WhisperModelUnavailableError):
            _load(fake, cache_root, model_name="unique-net-model")
        attempts_after_first = len(fake.calls)

        # A second video must fail fast rather than re-attempt a multi-GB download.
        with pytest.raises(WhisperModelUnavailableError):
            _load(fake, cache_root, model_name="unique-net-model")
        assert len(fake.calls) == attempts_after_first


class TestCorruptCacheStillRecovers:
    def test_corrupt_cache_is_purged_and_reloaded(self, cache_root):
        model_dir = cache_root / "huggingface" / "hub" / "models--Systran--faster-whisper-medium"

        class CorruptUntilPurged(FakeWhisperx):
            """Corrupt bytes keep failing every load until the directory is removed."""

            def load_model(self, model_name, device, compute_type=None, local_files_only=False):
                self.calls.append({'local_files_only': local_files_only})
                if model_dir.exists():
                    raise RuntimeError("Cannot load the target vocabulary")
                return f"model:{model_name}"

        fake = CorruptUntilPurged(fail_local_only=False)
        assert _load(fake, cache_root) == "model:medium"
        assert not model_dir.exists(), "genuine corruption should be purged"


class TestOfflineFirstLoading:
    def test_cached_model_loads_without_network(self, cache_root):
        fake = FakeWhisperx(fail_local_only=False)
        assert _load(fake, cache_root) == "model:medium"
        assert fake.calls == [{'local_files_only': True}], "a cached model must not hit the network"

    def test_falls_back_to_download_when_not_cached(self, cache_root):
        fake = FakeWhisperx(fail_local_only=True)
        assert _load(fake, cache_root, model_name="uncached") == "model:uncached"
        assert [c['local_files_only'] for c in fake.calls] == [True, False]

    def test_non_cache_error_is_not_answered_with_a_download(self, cache_root):
        # A bad checkpoint or torch unpickling failure is not a cache miss, so it must
        # surface rather than triggering a multi-gigabyte re-download.
        class BadCheckpoint(FakeWhisperx):
            def load_model(self, model_name, device, compute_type=None, local_files_only=False):
                self.calls.append({'local_files_only': local_files_only})
                if local_files_only:
                    raise ValueError("Weights only load failed: Unsupported global")
                return f"model:{model_name}"

        fake = BadCheckpoint()
        with pytest.raises(ValueError):
            _load(fake, cache_root, model_name="badckpt")
        assert [c['local_files_only'] for c in fake.calls] == [True]


class TestSubprocessSignalling:
    def test_model_unavailable_exit_code_stops_the_run(self, monkeypatch, tmp_path):
        def fake_run(cmd, **kwargs):
            raise subprocess.CalledProcessError(MODEL_UNAVAILABLE_EXIT_CODE, cmd)

        monkeypatch.setattr(pipeline.subprocess, "run", fake_run)
        with pytest.raises(WhisperModelUnavailableError):
            pipeline._run_whisperx_watchdog(
                tmp_path / "a.webm", output_dir=tmp_path, model="medium", device="cpu",
                compute_type="float32", languages_hint="en", timeout_seconds=60,
            )

    def test_ordinary_failure_stays_a_single_file_failure(self, monkeypatch, tmp_path):
        def fake_run(cmd, **kwargs):
            raise subprocess.CalledProcessError(1, cmd)

        monkeypatch.setattr(pipeline.subprocess, "run", fake_run)
        with pytest.raises(subprocess.CalledProcessError):
            pipeline._run_whisperx_watchdog(
                tmp_path / "a.webm", output_dir=tmp_path, model="medium", device="cpu",
                compute_type="float32", languages_hint="en", timeout_seconds=60,
            )

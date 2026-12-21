"""
Tests for the run-length sleep-prevention lock.

wakepy is optional and platform-dependent, so these inject a fake module rather than
relying on the real one: the contract under test is that the lock is acquired and released
around the run, and that every failure mode still lets the pipeline start.
"""

import sys
import pathlib
import types

sys.path.append(str(pathlib.Path(__file__).resolve().parents[1]))

import pytest

from src.pipeline import pipeline


class FakeMode:
    def __init__(self, active=True, used_method="caffeinate"):
        self.active = active
        self.used_method = used_method
        self.entered = 0
        self.exited = 0

    def __enter__(self):
        self.entered += 1
        return self

    def __exit__(self, *_exc):
        self.exited += 1
        return False


def _install_fake_wakepy(monkeypatch, mode_factory):
    """Put a stand-in wakepy on sys.modules so `from wakepy import keep` resolves to it."""
    keep = types.SimpleNamespace(running=mode_factory)
    monkeypatch.setitem(sys.modules, "wakepy", types.SimpleNamespace(keep=keep))
    return keep


def test_lock_is_held_for_the_run_and_released_after(monkeypatch, caplog):
    mode = FakeMode()
    _install_fake_wakepy(monkeypatch, lambda: mode)

    with caplog.at_level("INFO"):
        with pipeline._keep_awake():
            assert mode.entered == 1
            assert mode.exited == 0

    assert mode.exited == 1
    assert "Sleep prevention active" in caplog.text
    assert "caffeinate" in caplog.text


def test_missing_wakepy_warns_but_still_runs(monkeypatch, caplog):
    # A None entry makes `from wakepy import keep` raise ImportError even when installed.
    monkeypatch.setitem(sys.modules, "wakepy", None)

    with caplog.at_level("WARNING"):
        with pipeline._keep_awake():
            ran = True

    assert ran
    assert "wakepy is not installed" in caplog.text


def test_activation_failure_warns_but_still_runs(monkeypatch, caplog):
    def boom():
        raise RuntimeError("no supported method on this platform")

    _install_fake_wakepy(monkeypatch, boom)

    with caplog.at_level("WARNING"):
        with pipeline._keep_awake():
            ran = True

    assert ran
    assert "Could not prevent sleep" in caplog.text


def test_inactive_mode_is_reported(monkeypatch, caplog):
    _install_fake_wakepy(monkeypatch, lambda: FakeMode(active=False))

    with caplog.at_level("WARNING"):
        with pipeline._keep_awake():
            pass

    assert "could not be activated" in caplog.text


def test_run_failure_propagates_and_releases_the_lock(monkeypatch):
    """The guard around activation must not swallow errors raised by the run itself."""
    mode = FakeMode()
    _install_fake_wakepy(monkeypatch, lambda: mode)

    with pytest.raises(SystemExit):
        with pipeline._keep_awake():
            raise SystemExit("preflight failed")

    assert mode.exited == 1

import sys, pathlib
sys.path.append(str(pathlib.Path(__file__).resolve().parents[1]))
import time
from pathlib import Path

from src.config import settings
from src.pipeline import preflight
from src.pipeline.preflight import CheckStatus, _AgeGateProbe

HEADER = "# Netscape HTTP Cookie File\n\n"

# Cookies readable via document.cookie: well-formed, but useless for authentication.
NON_HTTPONLY_ROWS = [
    "SID",
    "APISID",
    "SAPISID",
    "__Secure-1PAPISID",
    "__Secure-3PAPISID",
    "SIDCC",
]


def _write_cookies(path: Path, names: list[str]) -> Path:
    rows = "".join(f".youtube.com\tTRUE\t/\tTRUE\t-1\t{name}\tdummy-value\n" for name in names)
    path.write_text(HEADER + rows, encoding="utf-8")
    return path


def _results_by_name(results) -> dict:
    return {r.name: r for r in results}


def test_auth_check_warns_when_session_cookies_missing(tmp_path):
    cookies = _write_cookies(tmp_path / "cookies.txt", NON_HTTPONLY_ROWS)

    result = preflight._check_cookies_auth_names(cookies)

    assert result.status is CheckStatus.WARN
    assert "__Secure-1PSID" in result.detail
    # The whole point of the check: don't let a valid-looking file pass silently.
    assert "HttpOnly" in result.detail


def test_auth_check_passes_with_session_cookie(tmp_path):
    cookies = _write_cookies(tmp_path / "cookies.txt", NON_HTTPONLY_ROWS + ["__Secure-1PSID"])

    result = preflight._check_cookies_auth_names(cookies)

    assert result.status is CheckStatus.PASS
    assert "__Secure-1PSID" in result.detail


def test_auth_check_never_leaks_cookie_values(tmp_path):
    cookies = _write_cookies(tmp_path / "cookies.txt", NON_HTTPONLY_ROWS + ["__Secure-3PSID"])

    result = preflight._check_cookies_auth_names(cookies)

    assert "dummy-value" not in result.detail


def test_auth_check_warns_on_empty_cookie_file(tmp_path):
    cookies = tmp_path / "cookies.txt"
    cookies.write_text(HEADER, encoding="utf-8")

    result = preflight._check_cookies_auth_names(cookies)

    assert result.status is CheckStatus.WARN
    assert "no cookie rows" in result.detail


def test_readiness_reports_auth_check_without_network(monkeypatch, tmp_path):
    """A well-formed but unauthenticated file must still surface a cookies_auth WARN."""
    cookies = _write_cookies(tmp_path / "cookies.txt", NON_HTTPONLY_ROWS)
    monkeypatch.setattr(settings, "COOKIES_FILE", cookies)

    # sample_video_id=None skips the yt-dlp probe, keeping this test offline.
    results = _results_by_name(preflight._check_cookies_readiness(None))

    assert results["cookies_format"].status is CheckStatus.PASS
    assert results["cookies_auth"].status is CheckStatus.WARN


def test_readiness_skips_auth_check_when_file_missing(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "COOKIES_FILE", tmp_path / "absent.txt")

    results = _results_by_name(preflight._check_cookies_readiness(None))

    assert results["cookies_file"].status is CheckStatus.WARN
    assert "cookies_auth" not in results


# --- cookie expiry (offline, deterministic) ---------------------------------


def _write_cookies_with_expiry(path: Path, entries: list[tuple[str, int]]) -> Path:
    rows = "".join(
        f".youtube.com\tTRUE\t/\tTRUE\t{expiry}\t{name}\tdummy-value\n" for name, expiry in entries
    )
    path.write_text(HEADER + rows, encoding="utf-8")
    return path


def test_expiry_passes_when_cookies_are_long_lived(tmp_path):
    future = int(time.time()) + 60 * 86400
    cookies = _write_cookies_with_expiry(tmp_path / "cookies.txt", [("__Secure-1PSID", future)])

    result = preflight._check_cookies_expiry(cookies)

    assert result.status is CheckStatus.PASS
    assert "60 more days" in result.detail


def test_expiry_warns_when_already_expired(tmp_path):
    past = int(time.time()) - 2 * 86400
    cookies = _write_cookies_with_expiry(tmp_path / "cookies.txt", [("__Secure-1PSID", past)])

    result = preflight._check_cookies_expiry(cookies)

    assert result.status is CheckStatus.WARN
    assert "expired 2.0 days ago" in result.detail


def test_expiry_warns_when_expiring_soon(tmp_path):
    soon = int(time.time()) + 3 * 86400
    cookies = _write_cookies_with_expiry(tmp_path / "cookies.txt", [("__Secure-3PSID", soon)])

    result = preflight._check_cookies_expiry(cookies, warn_within_days=7)

    assert result.status is CheckStatus.WARN
    assert "expire in 3.0 days" in result.detail


def test_expiry_reports_soonest_expiring_cookie(tmp_path):
    now = int(time.time())
    cookies = _write_cookies_with_expiry(
        tmp_path / "cookies.txt",
        [("__Secure-1PSID", now + 90 * 86400), ("LOGIN_INFO", now + 2 * 86400)],
    )

    result = preflight._check_cookies_expiry(cookies, warn_within_days=7)

    assert result.status is CheckStatus.WARN
    assert "LOGIN_INFO" in result.detail


def test_expiry_treats_sentinel_values_as_no_expiry(tmp_path):
    """Exporters write -1 or 0 for session cookies; that must not read as expired."""
    cookies = _write_cookies_with_expiry(
        tmp_path / "cookies.txt", [("__Secure-1PSID", -1), ("LOGIN_INFO", 0)]
    )

    result = preflight._check_cookies_expiry(cookies)

    assert result.status is CheckStatus.PASS
    assert "no expiry recorded" in result.detail


def test_expiry_ignores_non_auth_cookies(tmp_path):
    """A short-lived analytics cookie must not trigger a session-expiry warning."""
    now = int(time.time())
    cookies = _write_cookies_with_expiry(
        tmp_path / "cookies.txt",
        [("SIDCC", now + 3600), ("__Secure-1PSID", now + 120 * 86400)],
    )

    result = preflight._check_cookies_expiry(cookies)

    assert result.status is CheckStatus.PASS
    assert "__Secure-1PSID" in result.detail


def test_expiry_never_leaks_cookie_values(tmp_path):
    cookies = _write_cookies_with_expiry(
        tmp_path / "cookies.txt", [("__Secure-1PSID", int(time.time()) - 86400)]
    )

    result = preflight._check_cookies_expiry(cookies)

    assert "dummy-value" not in result.detail


# --- age-gate canary probe --------------------------------------------------


def _stub_probes(monkeypatch, *, with_cookies: _AgeGateProbe, without_cookies: _AgeGateProbe):
    """Replace the network probe, returning the control result when cookies are absent."""
    calls: list[bool] = []

    def fake_probe(video_id, cookies_path):
        calls.append(cookies_path is not None)
        return with_cookies if cookies_path is not None else without_cookies

    monkeypatch.setattr(preflight, "_probe_age_gate", fake_probe)
    return calls


def test_age_gate_passes_when_cookies_lift_the_wall(monkeypatch, tmp_path):
    calls = _stub_probes(
        monkeypatch,
        with_cookies=_AgeGateProbe(age_gated=False, age_limit=18, error=None),
        without_cookies=_AgeGateProbe(age_gated=True, age_limit=18, error=None),
    )

    result = preflight._check_cookies_age_gate(tmp_path / "cookies.txt", "VID")

    assert result.status is CheckStatus.PASS
    # The control probe is what makes the pass trustworthy.
    assert calls == [True, False]


def test_age_gate_warns_when_cookies_do_not_authenticate(monkeypatch, tmp_path):
    calls = _stub_probes(
        monkeypatch,
        with_cookies=_AgeGateProbe(age_gated=True, age_limit=18, error=None),
        without_cookies=_AgeGateProbe(age_gated=True, age_limit=18, error=None),
    )

    result = preflight._check_cookies_age_gate(tmp_path / "cookies.txt", "VID")

    assert result.status is CheckStatus.WARN
    assert "do not unlock age-restricted" in result.detail
    # A gated response already proves the canary is valid, so no control probe is needed.
    assert calls == [True]


def test_age_gate_inconclusive_when_canary_is_not_restricted(monkeypatch, tmp_path):
    """The critical false-pass guard: a canary reachable anonymously proves nothing."""
    _stub_probes(
        monkeypatch,
        with_cookies=_AgeGateProbe(age_gated=False, age_limit=0, error=None),
        without_cookies=_AgeGateProbe(age_gated=False, age_limit=0, error=None),
    )

    result = preflight._check_cookies_age_gate(tmp_path / "cookies.txt", "VID")

    assert result.status is CheckStatus.WARN
    assert "inconclusive" in result.detail
    assert "AGE_GATE_CANARY_VIDEO_ID" in result.detail


def test_age_gate_inconclusive_when_canary_was_removed(monkeypatch, tmp_path):
    _stub_probes(
        monkeypatch,
        with_cookies=_AgeGateProbe(age_gated=False, age_limit=None, error="This video has been removed"),
        without_cookies=_AgeGateProbe(age_gated=False, age_limit=None, error="This video has been removed"),
    )

    result = preflight._check_cookies_age_gate(tmp_path / "cookies.txt", "VID")

    assert result.status is CheckStatus.WARN
    assert "inconclusive" in result.detail
    assert "removed" in result.detail


def test_age_gate_signature_ignores_bot_check_wording():
    """'Not a bot' needs a different remedy and must not be read as an age gate."""
    assert not preflight._has_age_gate_signature(["Sign in to confirm you're not a bot"])
    assert preflight._has_age_gate_signature(
        ["ERROR: [youtube] X: Sign in to confirm your age. This video may be inappropriate"]
    )


def test_readiness_reports_expiry_and_skipped_age_gate_offline(monkeypatch, tmp_path):
    cookies = _write_cookies_with_expiry(
        tmp_path / "cookies.txt", [("__Secure-1PSID", int(time.time()) + 90 * 86400)]
    )
    monkeypatch.setattr(settings, "COOKIES_FILE", cookies)

    results = _results_by_name(preflight._check_cookies_readiness(None))

    assert results["cookies_expiry"].status is CheckStatus.PASS
    assert results["cookies_age_gate"].status is CheckStatus.WARN
    assert "skipped" in results["cookies_age_gate"].detail

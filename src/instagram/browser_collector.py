from __future__ import annotations

import re
import time
from dataclasses import dataclass
from pathlib import Path
import shutil
import os

from src.utils.logging import get_logger

logger = get_logger(__name__)


# Matches both old (/p/ID/) and new (/{username}/p/ID/) Instagram URL formats.
_IG_LINK_RE = re.compile(r"^https?://(www\.)?instagram\.com/([A-Za-z0-9._]+/)?(p|reel)/[A-Za-z0-9._-]+/?")


@dataclass(frozen=True)
class CollectResult:
    urls: set[str]
    scrolls: int
    seconds: float


def _normalize_url(url: str) -> str:
    u = (url or "").strip()
    if not u:
        return ""
    # strip query/fragment for stability
    u = u.split("?", 1)[0].split("#", 1)[0]
    if u.endswith("/"):
        return u
    return u + "/"


def extract_post_urls_from_hrefs(hrefs: list[str]) -> set[str]:
    out: set[str] = set()
    for h in hrefs:
        u = _normalize_url(h)
        if not u:
            continue
        if _IG_LINK_RE.match(u):
            out.add(u)
    return out


def _copy_firefox_profile_for_automation(src_profile_dir: Path, dest_root: Path) -> Path:
    """
    Firefox profiles are often locked while Firefox is running, and geckodriver can exit immediately
    when asked to use a locked profile. To avoid this, copy the profile into a workspace-controlled
    directory and remove known lock files.
    """
    src_profile_dir = Path(src_profile_dir).expanduser().resolve()
    if not src_profile_dir.exists() or not src_profile_dir.is_dir():
        raise FileNotFoundError(f"Firefox profile dir not found: {src_profile_dir}")

    dest_root = Path(dest_root).expanduser().resolve()
    dest_root.mkdir(parents=True, exist_ok=True)
    dest = dest_root / "firefox_profile_copy"

    # Copying an entire Firefox profile can take a long time (cache/storage). For our purposes,
    # the minimal requirement is a logged-in cookie jar. We keep a persistent copy and refresh
    # only the important small files each run.
    dest.mkdir(parents=True, exist_ok=True)

    # Minimal files to preserve login/session cookies (best-effort).
    # - cookies.sqlite (+ WAL/SHM) are critical.
    # - prefs.js helps keep profile sane.
    # - storage/ can contain site data; optional but can help.
    files_to_sync = [
        "cookies.sqlite",
        "cookies.sqlite-wal",
        "cookies.sqlite-shm",
        "prefs.js",
        "user.js",
        "key4.db",
        "logins.json",
        "cert9.db",
    ]
    dirs_to_sync: list[str] = []  # storage/ can be 1GB+; session cookies from cookies.sqlite are sufficient

    # Ensure destination doesn't keep stale lock files.
    for name in ("parent.lock", "lock", ".parentlock"):
        try:
            p = dest / name
            if p.exists():
                p.unlink()
        except Exception:
            pass

    # Force a WAL checkpoint on cookies.sqlite so all committed transactions are flushed
    # into the main DB file before we copy it. This prevents the copy from having a stale
    # cookie store when Firefox was recently closed.
    cookies_src = src_profile_dir / "cookies.sqlite"
    if cookies_src.exists():
        try:
            import sqlite3
            con = sqlite3.connect(str(cookies_src), timeout=5)
            con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            con.close()
        except Exception:
            pass  # Best-effort; copy anyway.

    # Sync selected files (fast).
    for name in files_to_sync:
        src = src_profile_dir / name
        if not src.exists():
            continue
        try:
            shutil.copy2(src, dest / name)
        except Exception:
            # Best-effort: if a WAL is locked/missing, cookies.sqlite alone may still work.
            continue

    # Sync selected dirs (bounded best-effort).
    for dname in dirs_to_sync:
        srcd = src_profile_dir / dname
        if not srcd.exists() or not srcd.is_dir():
            continue
        dstd = dest / dname
        # Avoid copying huge caches inside storage if present.
        def _ignore(_dir: str, names: list[str]) -> set[str]:
            ignore: set[str] = set()
            for n in names:
                ln = n.lower()
                if ln in {"cache", "cache2", "startupcache"}:
                    ignore.add(n)
            return ignore

        try:
            if dstd.exists():
                shutil.rmtree(dstd)
            shutil.copytree(srcd, dstd, ignore=_ignore, dirs_exist_ok=False)
        except Exception:
            # If storage is huge or locked, proceed with cookies-only profile copy.
            pass

    # Remove lock files that can prevent startup.
    for name in ("parent.lock", "lock", ".parentlock"):
        try:
            p = dest / name
            if p.exists():
                p.unlink()
        except Exception:
            pass

    # Remove session restore files so Firefox doesn't reopen previous windows.
    for name in ("sessionstore.jsonlz4", "sessionstore.js", "sessionCheckpoints.json"):
        try:
            p = dest / name
            if p.exists():
                p.unlink()
        except Exception:
            pass
    for dname in ("sessionstore-backups",):
        try:
            d = dest / dname
            if d.exists():
                shutil.rmtree(d)
        except Exception:
            pass

    return dest


def _inject_instagram_cookies(driver, profile_dir: Path) -> None:
    """
    Read Instagram session cookies directly from Firefox's cookies.sqlite and inject
    them into the Selenium session. More reliable than profile copy for session transfer.
    """
    import sqlite3
    cookies_db = profile_dir / "cookies.sqlite"
    if not cookies_db.exists():
        logger.warning("[ig] cookies.sqlite not found in profile dir; skipping cookie injection")
        return
    try:
        # Navigate to instagram.com first so the domain is set (required before adding cookies).
        driver.get("https://www.instagram.com")
        time.sleep(1.5)

        con = sqlite3.connect(f"file:{cookies_db}?mode=ro&immutable=1", uri=True, timeout=5)
        rows = con.execute(
            "SELECT name, value, host, path, expiry, isSecure, isHttpOnly, sameSite "
            "FROM moz_cookies WHERE host LIKE '%instagram.com'"
        ).fetchall()
        con.close()

        injected = 0
        for name, value, host, path, expiry, is_secure, is_http_only, same_site in rows:
            try:
                cookie: dict = {
                    "name": name,
                    "value": value,
                    "domain": host.lstrip("."),
                    "path": path,
                    "secure": bool(is_secure),
                }
                if expiry:
                    cookie["expiry"] = int(expiry)
                driver.add_cookie(cookie)
                injected += 1
            except Exception:
                continue
        logger.info(f"[ig] Injected {injected} Instagram cookies from profile")
    except Exception as e:
        logger.warning(f"[ig] Cookie injection failed (will try profile-copy session): {e}")


def _dismiss_ig_modal(driver) -> None:
    """Click away Instagram's login/signup modal if present, to expose publicly visible posts."""
    from selenium.webdriver.common.by import By
    selectors = [
        (By.CSS_SELECTOR, "div[role='dialog'] svg[aria-label='Close']"),
        (By.CSS_SELECTOR, "div[role='dialog'] [aria-label='Close']"),
        (By.XPATH, "//div[@role='dialog']//button[contains(@aria-label,'lose')]"),
        (By.XPATH, "//div[@role='dialog']//div[@role='button'][contains(@aria-label,'lose')]"),
    ]
    for by, sel in selectors:
        try:
            el = driver.find_element(by, sel)
            el.click()
            time.sleep(0.8)
            logger.info("[ig] Dismissed login/signup modal")
            return
        except Exception:
            continue


def collect_profile_post_urls_selenium(
    profile_url: str,
    *,
    browser: str = "firefox",
    user_data_dir: Path | None = None,
    profile: str | None = None,
    work_dir: Path | None = None,
    max_posts: int = 0,
    max_scrolls: int = 0,
    stable_scrolls_to_stop: int = 10,
    scroll_wait_seconds: float = 2.0,
    max_runtime_seconds: int = 0,
) -> CollectResult:
    """
    Collect /p/ and /reel/ URLs from an Instagram profile by scrolling in a real browser.

    This is a robustness fallback when non-browser enumerators break due to infinite scroll / JS changes.

    Notes:
    - Assumes the browser profile is already logged into Instagram (recommended).
    - Stops when no new URLs appear for `stable_scrolls_to_stop` scrolls, or limits reached.
    """
    from selenium import webdriver
    from selenium.webdriver.common.by import By
    from selenium.webdriver.common.keys import Keys
    from selenium.webdriver.firefox.options import Options as FirefoxOptions
    from selenium.webdriver.firefox.service import Service as FirefoxService
    from selenium.webdriver.chrome.options import Options as ChromeOptions

    b = (browser or "firefox").strip().lower()
    start = time.time()
    work_dir = (Path(work_dir).expanduser().resolve() if work_dir else None)

    if b == "firefox":
        opts = FirefoxOptions()
        service = None
        if work_dir is not None:
            work_dir.mkdir(parents=True, exist_ok=True)
            service = FirefoxService(log_output=str(work_dir / "geckodriver.log"))

        # If a user profile dir is provided, copy it to avoid lock conflicts.
        if user_data_dir and work_dir is not None:
            try:
                copied = _copy_firefox_profile_for_automation(Path(user_data_dir), work_dir)
                opts.profile = str(copied)
            except Exception as e:
                raise RuntimeError(
                    f"Failed to prepare Firefox automation profile copy from {user_data_dir}: {e}"
                ) from e
        elif user_data_dir:
            # Best effort without a work dir: attempt direct use (may fail if profile is locked).
            opts.profile = str(Path(user_data_dir).expanduser())

        driver = webdriver.Firefox(options=opts, service=service) if service else webdriver.Firefox(options=opts)
    elif b == "chrome":
        opts = ChromeOptions()
        if user_data_dir:
            opts.add_argument(f"--user-data-dir={str(Path(user_data_dir))}")
            if profile:
                opts.add_argument(f"--profile-directory={profile}")
        driver = webdriver.Chrome(options=opts)
    else:
        raise ValueError(f"Unsupported browser for collector: {browser!r} (expected firefox or chrome)")

    driver.set_page_load_timeout(60)
    try:
        profile_url = (profile_url or "").strip()
        if profile_url and not profile_url.endswith("/"):
            profile_url += "/"

        # Inject Instagram session cookies before navigating to the target profile.
        # This is more reliable than relying on the profile copy alone.
        if user_data_dir:
            _inject_instagram_cookies(driver, Path(user_data_dir))

        logger.info(f"[ig] Browser collector navigating to {profile_url}")
        driver.get(profile_url)
        time.sleep(2.0)

        def _snapshot(tag: str) -> None:
            if work_dir is None:
                return
            try:
                work_dir.mkdir(parents=True, exist_ok=True)
                meta = {
                    "tag": tag,
                    "current_url": getattr(driver, "current_url", ""),
                    "title": getattr(driver, "title", ""),
                }
                (work_dir / f"snapshot_{tag}.json").write_text(str(meta), encoding="utf-8")
                try:
                    html = driver.page_source or ""
                except Exception:
                    html = ""
                (work_dir / f"snapshot_{tag}.html").write_text(html, encoding="utf-8", errors="ignore")
            except Exception:
                return

        # Detect common bot-check / login-wall situations early.
        try:
            html0 = (driver.page_source or "").lower()
        except Exception:
            html0 = ""
        if any(s in html0 for s in ("challenges.cloudflare.com", "turnstile", "cf-turnstile")):
            _snapshot("cloudflare")
            raise RuntimeError(
                "Cloudflare/Turnstile bot-check detected. The collector cannot enumerate posts until this is resolved."
            )
        current_url = ""
        try:
            current_url = (driver.current_url or "").lower()
        except Exception:
            pass
        # Check URL redirect to login (reliable) rather than page source (too many false positives).
        if "/accounts/login" in current_url:
            _snapshot("login_wall")
            raise RuntimeError(
                "Instagram login wall detected. The collector likely needs a logged-in session/cookies."
            )

        urls: set[str] = set()
        stable = 0
        scrolls = 0

        # Focus the page using JavaScript so keyboard scroll works, without clicking on content.
        try:
            driver.execute_script("document.body.focus();")
        except Exception:
            pass

        while True:
            # gather links
            hrefs: list[str] = []
            try:
                anchors = driver.find_elements(By.TAG_NAME, "a")
                for a in anchors:
                    try:
                        h = a.get_attribute("href")
                    except Exception:
                        h = None
                    if h:
                        hrefs.append(h)
            except Exception:
                hrefs = []

            before = len(urls)
            urls |= extract_post_urls_from_hrefs(hrefs)
            after = len(urls)

            if after == before:
                stable += 1
            else:
                stable = 0

            if max_posts and after >= int(max_posts):
                break
            if max_scrolls and scrolls >= int(max_scrolls):
                break
            if stable_scrolls_to_stop and stable >= int(stable_scrolls_to_stop):
                break
            if max_runtime_seconds and (time.time() - start) >= int(max_runtime_seconds):
                break

            # scroll
            scrolls += 1
            try:
                driver.execute_script("window.scrollTo(0, document.body.scrollHeight);")
            except Exception:
                try:
                    driver.find_element(By.TAG_NAME, "body").send_keys(Keys.END)
                except Exception:
                    pass
            time.sleep(max(0.2, float(scroll_wait_seconds)))

        elapsed = time.time() - start
        logger.info(f"[ig] Browser collector found {len(urls)} URLs (scrolls={scrolls}, wall={elapsed:.1f}s)")
        if len(urls) == 0:
            _snapshot("zero_urls")
            raise RuntimeError(
                "No /p/ or /reel/ URLs found. This usually indicates a bot-check, login wall, or a page that did not load posts."
            )
        # If max_posts set, trim deterministically.
        if max_posts and len(urls) > int(max_posts):
            urls = set(list(sorted(urls))[: int(max_posts)])
        return CollectResult(urls=urls, scrolls=scrolls, seconds=elapsed)
    finally:
        try:
            driver.quit()
        except Exception:
            pass


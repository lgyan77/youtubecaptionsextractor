from pathlib import Path
import subprocess
import sys
from src.config.settings import COOKIES_FILE
from src.utils.logging import get_logger

logger = get_logger(__name__)

EXTRACT_SCRIPT = Path('scripts/extract_cookies_selenium.py')


def cookies_present(path: Path = COOKIES_FILE) -> bool:
    p = Path(path)
    return p.exists() and p.stat().st_size > 0


def ensure_cookies(path: Path = COOKIES_FILE, wait_seconds: int = 45, user_data_dir: Path | None = None, profile: str | None = None) -> Path:
    """
    Ensure cookies file exists. If missing/empty, attempt to run Selenium extractor.
    Returns the cookies file path (may remain missing if extractor not available).
    """
    path = Path(path)
    if cookies_present(path):
        logger.info(f"Cookies file present: {path}")
        return path

    if not EXTRACT_SCRIPT.exists():
        logger.warning(f"Cookies extractor script not found at {EXTRACT_SCRIPT}. Skipping extraction.")
        return path

    logger.info("Cookies not found. Launching Selenium extractor...")
    cmd = [sys.executable, str(EXTRACT_SCRIPT), '--output', str(path), '--wait', str(wait_seconds)]
    if user_data_dir:
        cmd += ['--user-data-dir', str(user_data_dir)]
    if profile:
        cmd += ['--profile', profile]

    try:
        subprocess.run(cmd, check=True)
    except subprocess.CalledProcessError as e:
        logger.error(f"Cookies extractor failed: {e}")
    finally:
        if cookies_present(path):
            logger.info(f"Cookies captured: {path}")
        else:
            logger.warning("Cookies still missing after extraction attempt.")
    return path


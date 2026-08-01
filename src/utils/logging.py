import logging
from pathlib import Path
from src.config.settings import LOG_DIR, LOG_LEVEL

_LOG_CONFIGURED = False

def get_logger(name: str = __name__):
    global _LOG_CONFIGURED
    if not _LOG_CONFIGURED:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        log_file = LOG_DIR / 'app.log'
        logging.basicConfig(
            level=getattr(logging, LOG_LEVEL.upper(), logging.INFO),
            format='%(asctime)s %(levelname)s [%(name)s] %(message)s',
            handlers=[
                logging.FileHandler(log_file),
                logging.StreamHandler()
            ]
        )
        _LOG_CONFIGURED = True
    return logging.getLogger(name)


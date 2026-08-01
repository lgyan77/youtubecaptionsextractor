from pathlib import Path
from datetime import datetime, UTC
import shutil
import pandas as pd
import src.config.settings as settings
from src.utils.logging import get_logger

logger = get_logger(__name__)

def write_csv_with_backup(df: pd.DataFrame, path: Path) -> Path:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists() and path.stat().st_size > 0:
        settings.BACKUP_DIR.mkdir(parents=True, exist_ok=True)
        timestamp = datetime.now(UTC).strftime('%Y%m%d-%H%M%S')
        backup_path = settings.BACKUP_DIR / f"{path.stem}_{timestamp}{path.suffix}"
        shutil.copy2(path, backup_path)
        logger.info(f"Backup created: {backup_path}")
    df.to_csv(path, index=False, encoding="utf-8-sig")
    logger.info(f"CSV written: {path} (rows={len(df)})")
    return path

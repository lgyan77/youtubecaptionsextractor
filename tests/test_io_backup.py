import sys, pathlib
sys.path.append(str(pathlib.Path(__file__).resolve().parents[1]))
from pathlib import Path
import pandas as pd
from src.utils.io import write_csv_with_backup
import src.config.settings as settings

def test_backup_creation(tmp_path, monkeypatch):
    # point BACKUP_DIR to temp
    monkeypatch.setattr(settings, 'BACKUP_DIR', tmp_path / 'backups')
    (settings.BACKUP_DIR).mkdir(parents=True, exist_ok=True)
    test_csv = tmp_path / 'sample.csv'
    # create first file manually to ensure non-zero size
    pd.DataFrame({'a':[1]}).to_csv(test_csv, index=False)
    assert test_csv.exists() and test_csv.stat().st_size > 0
    # second write should trigger backup
    df2 = pd.DataFrame({'a':[2]})
    write_csv_with_backup(df2, test_csv)
    backups = list(settings.BACKUP_DIR.glob('sample_*'))
    assert len(backups) == 1

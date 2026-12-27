import os
from pathlib import Path


def history_path() -> Path:
    data_dir = Path(os.environ.get('XDG_DATA_HOME') or Path.home() / '.local/share')
    return data_dir / 'cliptime/history.sqlite3'


def model_cache() -> Path:
    cache_dir = Path(os.environ.get('XDG_CACHE_HOME') or Path.home() / '.cache')
    return cache_dir / 'cliptime/models'

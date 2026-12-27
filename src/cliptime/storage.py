import hashlib
import sqlite3
from contextlib import contextmanager
from importlib.resources import files
from pathlib import Path
from typing import Iterator

from cliptime.model_spec import DIMENSIONS, INPUT_VERSION, MODEL_KEY, REVISION


SCHEMA_VERSION = 1
MAX_CLIP_BYTES = 65536
DAY_MS = 24 * 60 * 60 * 1000


@contextmanager
def open_history(path: Path | None = None) -> Iterator[sqlite3.Connection]:
    if path is not None:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        try:
            path.touch(mode=0o600, exist_ok=False)
        except FileExistsError:
            pass
        if path.is_symlink() or not path.is_file() or path.stat().st_mode & 0o077:
            raise ValueError(f"History must be a private regular file: {path}")

    connection = sqlite3.connect(path if path is not None else ':memory:')
    try:
        connection.row_factory = sqlite3.Row
        connection.execute('PRAGMA foreign_keys = ON')
        connection.execute('PRAGMA secure_delete = ON')
        version = connection.execute('PRAGMA user_version').fetchone()[0]
        if version == 0:
            schema = files('cliptime').joinpath('schema.sql').read_text(encoding='utf-8')
            connection.executescript(f'BEGIN IMMEDIATE;\n{schema}\nCOMMIT;')
        elif version != SCHEMA_VERSION:
            raise ValueError(f'Unsupported history database version {version}')
        yield connection
    finally:
        connection.close()


def save_clip(connection: sqlite3.Connection, body: str, copied_ms: int) -> int:
    with connection:
        return _save_clip(connection, body, copied_ms)


def _save_clip(connection: sqlite3.Connection, body: str, copied_ms: int) -> int:
    payload = body.encode('utf-8')
    if not payload or b'\0' in payload or len(payload) > MAX_CLIP_BYTES:
        raise ValueError('A clip must contain 1–65536 bytes of UTF-8 text without NUL')
    row = connection.execute(
        '''
        INSERT INTO clips (body, body_sha256, byte_size, first_copied_ms, last_copied_ms)
        VALUES (?, ?, ?, ?, ?)
        ON CONFLICT(body_sha256) DO UPDATE SET
            last_copied_ms = max(clips.last_copied_ms, excluded.last_copied_ms)
        WHERE clips.body = excluded.body
        RETURNING id
        ''',
        (body, hashlib.sha256(payload).digest(), len(payload), copied_ms, copied_ms),
    ).fetchone()
    if row is None:
        raise ValueError('Clip digest matches different text')
    return row['id']


def prepare_index_jobs(connection: sqlite3.Connection, now_ms: int) -> None:
    with connection:
        connection.execute(
            'INSERT OR IGNORE INTO embedding_models VALUES (?, ?, ?, ?)',
            (MODEL_KEY, REVISION, INPUT_VERSION, DIMENSIONS),
        )
        connection.execute('UPDATE settings SET active_model_key = ? WHERE active_model_key IS NULL', (MODEL_KEY,))
        connection.execute(
            '''UPDATE embedding_jobs SET state = 'pending', claim_token = NULL, next_attempt_ms = ?
               WHERE state = 'running' ''', (now_ms,),
        )
        _enqueue_missing_embeddings(connection, now_ms)


def recording_epoch(connection: sqlite3.Connection) -> int | None:
    row = connection.execute('SELECT capture_epoch FROM settings WHERE capture_enabled = 1').fetchone()
    return None if row is None else row[0]


def set_recording(connection: sqlite3.Connection, enabled: bool) -> None:
    with connection:
        connection.execute(
            '''UPDATE settings SET capture_enabled = ?, capture_epoch = capture_epoch + 1
               WHERE capture_enabled != ?''', (enabled, enabled),
        )


def record_clip(connection: sqlite3.Connection, body: str, copied_ms: int, epoch: int) -> int | None:
    with connection:
        connection.execute('BEGIN IMMEDIATE')
        if recording_epoch(connection) != epoch:
            return None
        clip_id = _save_clip(connection, body, copied_ms)
        _enqueue_missing_embeddings(connection, copied_ms, clip_id)
        return clip_id


def _enqueue_missing_embeddings(connection: sqlite3.Connection, now_ms: int, clip_id: int | None = None) -> None:
    clip_filter = '' if clip_id is None else ' AND clips.id = ?'
    arguments = (now_ms,) if clip_id is None else (now_ms, clip_id)
    connection.execute(
        '''INSERT INTO embedding_jobs (clip_id, model_key, next_attempt_ms)
           SELECT clips.id, settings.active_model_key, ? FROM clips CROSS JOIN settings
           WHERE settings.active_model_key IS NOT NULL
             AND NOT EXISTS (SELECT 1 FROM clip_embeddings
                             WHERE clip_id = clips.id AND model_key = settings.active_model_key)'''
        + clip_filter + ' ON CONFLICT(clip_id, model_key) DO NOTHING', arguments,
    )


def delete_clip(connection: sqlite3.Connection, clip_id: int) -> bool:
    with connection:
        return connection.execute('DELETE FROM clips WHERE id = ?', (clip_id,)).rowcount == 1


def clear_history(connection: sqlite3.Connection) -> int:
    with connection:
        connection.execute('UPDATE settings SET capture_epoch = capture_epoch + 1')
        return connection.execute('DELETE FROM clips').rowcount


def expire_history(connection: sqlite3.Connection, now_ms: int) -> int:
    with connection:
        return connection.execute(
            '''DELETE FROM clips WHERE last_copied_ms <= ? -
               (SELECT retention_days FROM settings) * ?''', (now_ms, DAY_MS),
        ).rowcount

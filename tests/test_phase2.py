import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from cliptime import storage


def test_capture_controls_and_pending_jobs_survive_restart(tmp_path):
    path = tmp_path / 'data' / 'history.sqlite3'
    with storage.open_history(path) as db:
        storage.prepare_index_jobs(db, 100)
        assert storage.recording_epoch(db) is None
        assert storage.record_clip(db, 'paused', 100, 0) is None
        storage.set_recording(db, True)
        epoch = storage.recording_epoch(db)
        clip_id = storage.record_clip(db, 'sample', 101, epoch)
        assert storage.record_clip(db, 'sample', 102, epoch) == clip_id
        with db:
            db.execute("UPDATE embedding_jobs SET state = 'running', claim_token = 'interrupted'")

    with storage.open_history(path) as db:
        storage.prepare_index_jobs(db, 105)
        assert storage.recording_epoch(db) == epoch
        assert tuple(db.execute('SELECT id, last_copied_ms FROM clips').fetchone()) == (clip_id, 102)
        job = db.execute('SELECT clip_id, state, claim_token FROM embedding_jobs').fetchall()
        assert [tuple(row) for row in job] == [(clip_id, 'pending', None)]
        storage.set_recording(db, False)
        storage.set_recording(db, True)
        assert storage.record_clip(db, 'before pause', 106, epoch) is None
        active_epoch = storage.recording_epoch(db)
        assert storage.clear_history(db) == 1
        assert storage.record_clip(db, 'before clear', 107, active_epoch) is None
        assert db.execute('SELECT count(*) FROM embedding_jobs').fetchone()[0] == 0


def test_expiration_uses_last_copy_and_removes_indexed_data():
    now = 60 * storage.DAY_MS
    with storage.open_history() as db:
        storage.prepare_index_jobs(db, now)
        storage.set_recording(db, True)
        epoch = storage.recording_epoch(db)
        expired = storage.record_clip(db, 'archiveexample', now - 30 * storage.DAY_MS, epoch)
        retained = storage.record_clip(db, 'retainexample', now - 31 * storage.DAY_MS, epoch)
        assert storage.record_clip(db, 'retainexample', now - 1, epoch) == retained
        with db:
            db.execute(
                'INSERT INTO clip_embeddings SELECT ?, active_model_key, 0, zeroblob(1536) FROM settings', (expired,),
            )

        assert storage.expire_history(db, now) == 1
        assert db.execute('SELECT id FROM clips').fetchone()[0] == retained
        assert db.execute('SELECT clip_id FROM embedding_jobs').fetchone()[0] == retained
        assert db.execute('SELECT count(*) FROM clip_embeddings').fetchone()[0] == 0
        assert db.execute("SELECT rowid FROM clip_words WHERE clip_words MATCH 'archiveexample'").fetchone() is None
        assert db.execute("SELECT rowid FROM clip_literals WHERE clip_literals MATCH 'hiveexample'").fetchone() is None


@pytest.mark.skipif(
    any(shutil.which(tool) is None for tool in ('dbus-run-session', 'xvfb-run', 'xauth', 'xclip')),
    reason='Requires Xvfb, xauth, xclip, and an isolated D-Bus session',
)
def test_x11_watcher_in_isolated_session(tmp_path):
    scenario = Path(__file__).with_name('x11_scenario.py')
    result = subprocess.run(
        ['dbus-run-session', '--', 'xvfb-run', '-a', sys.executable, str(scenario)],
        env=os.environ | {
            'XDG_DATA_HOME': str(tmp_path),
            'XDG_SESSION_TYPE': 'x11',
            'CLIPTIME_TEST_PARENT_BUS': os.environ.get('DBUS_SESSION_BUS_ADDRESS', ''),
            'CLIPTIME_TEST_PARENT_DISPLAY': os.environ.get('DISPLAY', ''),
        },
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, timeout=40,
    )
    assert result.returncode == 0, result.stdout

import hashlib
import io
from datetime import datetime
from zoneinfo import ZoneInfo

import numpy as np
import pytest

from cliptime import embeddings
from cliptime.benchmark import print_report, run_benchmark
from cliptime.paths import model_cache
from cliptime.search import parse_query, search
from cliptime.storage import open_history, save_clip


NOW = datetime(2026, 12, 17, 14, 30, tzinfo=ZoneInfo('Asia/Kolkata'))


def test_history_preserves_text_and_recopies_after_reopening(tmp_path):
    path = tmp_path / 'data' / 'history.sqlite3'
    body = '  λ 🚀\n日本語\n'
    with open_history(path) as connection:
        first_id = save_clip(connection, body, 100)
        assert connection.execute('PRAGMA user_version').fetchone()[0] == 1
        assert connection.execute('SELECT capture_enabled FROM settings').fetchone()[0] == 0
    with open_history(path) as connection:
        assert save_clip(connection, body, 200) == first_id
        assert save_clip(connection, body, 150) == first_id
        row = connection.execute('SELECT body, first_copied_ms, last_copied_ms FROM clips').fetchone()
        assert tuple(row) == (body, 100, 200)
    assert path.stat().st_mode & 0o777 == 0o600
    assert path.parent.stat().st_mode & 0o777 == 0o700


@pytest.mark.parametrize('body', ['', 'x\0y', 'λ' * 32769])
def test_invalid_clip_is_rejected(body):
    with open_history() as connection:
        with pytest.raises(ValueError):
            save_clip(connection, body, 100)
        assert connection.execute('SELECT count(*) FROM clips').fetchone()[0] == 0


def test_delete_clears_indexes_and_dependent_rows():
    with open_history() as connection:
        clip_id = save_clip(connection, 'Demo EADDRINUSE: regex x+ (a+b)', 100)
        with connection:
            connection.execute("INSERT INTO embedding_models VALUES ('test', 'test', 1, 384)")
            connection.execute("INSERT INTO clip_embeddings VALUES (?, 'test', 0, zeroblob(1536))", (clip_id,))
            connection.execute(
                "INSERT INTO embedding_jobs (clip_id, model_key, next_attempt_ms) VALUES (?, 'test', 100)", (clip_id,),
            )
        assert search(connection, 'EADDRINUSE:', NOW)[0].clip_id == clip_id
        assert search(connection, 'x+', NOW)[0].clip_id == clip_id
        assert search(connection, '(a+b)', NOW)[0].clip_id == clip_id
        with connection:
            connection.execute('DELETE FROM clips WHERE id = ?', (clip_id,))
        assert search(connection, 'EADDRINUSE:', NOW) == []
        assert connection.execute('SELECT count(*) FROM clip_embeddings').fetchone()[0] == 0
        assert connection.execute('SELECT count(*) FROM embedding_jobs').fetchone()[0] == 0
        for table in ('clip_words', 'clip_literals'):
            assert connection.execute(f'SELECT rowid FROM {table} WHERE {table} MATCH ?', ('EADDRINUSE',)).fetchall() == []


def test_search_orders_recent_clips_and_handles_quotes():
    with open_history() as connection:
        older = save_clip(connection, 'The label is "Copy selected item".', 100)
        newer = save_clip(connection, 'Show the item in its original app.', 200)
        assert [hit.clip_id for hit in search(connection, '', NOW)] == [newer, older]
        assert search(connection, 'label is "Copy selected', NOW)[0].clip_id == older
        assert search(connection, '"Copy selected item"', NOW)[0].clip_id == older


def test_last_week_uses_local_midnight_with_half_open_bounds():
    zone = ZoneInfo('America/New_York')
    now = datetime(2026, 3, 10, 10, tzinfo=zone)
    query = parse_query('sample copied last week', now)
    assert query.text == 'sample'
    assert datetime.fromtimestamp(query.start_ms / 1000, zone) == datetime(2026, 3, 2, tzinfo=zone)
    assert datetime.fromtimestamp(query.end_ms / 1000, zone) == datetime(2026, 3, 9, tzinfo=zone)
    assert (query.end_ms - query.start_ms) / 3_600_000 == 167
    with open_history() as connection:
        inside = save_clip(connection, 'sample at start', query.start_ms)
        save_clip(connection, 'sample at end', query.end_ms)
        assert [hit.clip_id for hit in search(connection, 'sample last week', now)] == [inside]
    assert parse_query('"today"', now).text == '"today"'


def test_install_checks_artifacts_and_can_repeat_offline(monkeypatch, tmp_path):
    data = b'test artifact'
    monkeypatch.setattr(embeddings, 'ARTIFACTS', {'example': hashlib.sha256(data).hexdigest()})
    monkeypatch.setattr(embeddings, 'urlopen', lambda *args, **kwargs: io.BytesIO(b'wrong artifact'))
    with pytest.raises(ValueError, match='checksum'):
        embeddings.install_model(tmp_path)
    assert not (embeddings.model_dir(tmp_path) / 'example').exists()

    monkeypatch.setattr(embeddings, 'urlopen', lambda *args, **kwargs: io.BytesIO(data))
    directory = embeddings.install_model(tmp_path)
    assert (directory / 'example').read_bytes() == data

    def unexpected_network(*args, **kwargs):
        pytest.fail('verified file should be reused offline')

    monkeypatch.setattr(embeddings, 'urlopen', unexpected_network)
    assert embeddings.install_model(tmp_path) == directory


def test_missing_model_keeps_lexical_benchmark_available(tmp_path):
    with pytest.raises(FileNotFoundError, match='model-install'):
        embeddings.MiniLM(tmp_path)
    size, cases = run_benchmark(None)
    assert (size, len(cases)) == (38, 30)
    assert all(case.expected in case.lexical for case in cases if case.kind == 'literal')
    assert all(case.date_range_ok for case in cases)


def test_installed_onnx_model_meets_phase_one_gate(monkeypatch):
    try:
        model = embeddings.MiniLM(model_cache())
    except FileNotFoundError:
        pytest.skip('Install the pinned model with cliptime model-install')

    def unexpected_network(*args, **kwargs):
        pytest.fail('the benchmark uses only local files')

    monkeypatch.setattr(embeddings, 'urlopen', unexpected_network)
    assert model.tokenizer.encode('test', add_special_tokens=False).tokens == ['test']
    vectors = model.encode('word ' * 500 + 'different tail ', include_tail=True)
    assert vectors.shape == (2, 384)
    assert np.allclose(np.linalg.norm(vectors, axis=1), 1, atol=1e-6)
    assert not np.allclose(vectors[0], vectors[1])
    size, cases = run_benchmark(model)
    report = io.StringIO()
    assert print_report(cases, size, with_model=True, output=report), report.getvalue()
    assert all(case.date_range_ok for case in cases)

import json
from dataclasses import dataclass
from datetime import datetime
from importlib.resources import files
from typing import TextIO
from zoneinfo import ZoneInfo

from cliptime.embeddings import MiniLM
from cliptime.model_spec import DIMENSIONS, INPUT_VERSION, REVISION
from cliptime.search import parse_query, search
from cliptime.storage import open_history, save_clip


@dataclass(frozen=True)
class BenchmarkResult:
    kind: str
    query: str
    expected: str
    lexical: tuple[str, ...]
    hybrid: tuple[str, ...]
    date_range_ok: bool


def run_benchmark(embedder: MiniLM | None) -> tuple[int, list[BenchmarkResult]]:
    fixture_file = files('cliptime').joinpath('fixtures/phase1.json')
    fixture = json.loads(fixture_file.read_text(encoding='utf-8'))
    zone = ZoneInfo(fixture['timezone'])
    now = datetime.fromisoformat(fixture['now']).astimezone(zone)
    fixture_ids = {}
    results = []
    with open_history() as connection:
        if embedder is not None:
            with connection:
                connection.execute(
                    'INSERT INTO embedding_models VALUES (?, ?, ?, ?)',
                    (embedder.model_key, REVISION, INPUT_VERSION, DIMENSIONS),
                )
        for clip in fixture['clips']:
            copied = datetime.fromisoformat(clip['copied']).replace(tzinfo=zone)
            clip_id = save_clip(connection, clip['text'], int(copied.timestamp() * 1000))
            fixture_ids[clip_id] = clip['id']
            if embedder is not None:
                vectors = embedder.encode(clip['text'], include_tail=True)
                with connection:
                    connection.executemany(
                        'INSERT INTO clip_embeddings VALUES (?, ?, ?, ?)',
                        [(clip_id, embedder.model_key, chunk, vector.tobytes()) for chunk, vector in enumerate(vectors)],
                    )

        for case in fixture['queries']:
            query = case['text']
            lexical = search(connection, query, now, limit=3)
            hybrid = search(connection, query, now, embedder=embedder, limit=3) if embedder else []
            date_range_ok = True
            if case['kind'] == 'date':
                start, end = [
                    int(datetime.fromisoformat(case[key]).replace(tzinfo=zone).timestamp() * 1000)
                    for key in ('start', 'end')
                ]
                parsed = parse_query(query, now)
                date_range_ok = (parsed.start_ms, parsed.end_ms) == (start, end) and all(
                    start <= hit.last_copied_ms < end for hit in [*lexical, *hybrid]
                )
            results.append(BenchmarkResult(
                kind=case['kind'],
                query=query,
                expected=case['expected'],
                lexical=tuple(fixture_ids[hit.clip_id] for hit in lexical),
                hybrid=tuple(fixture_ids[hit.clip_id] for hit in hybrid),
                date_range_ok=date_range_ok,
            ))
    return len(fixture_ids), results


def print_report(results: list[BenchmarkResult], clip_count: int, *, with_model: bool, output: TextIO) -> bool:
    def hits(cases: list[BenchmarkResult], mode: str) -> int:
        return sum(case.expected in getattr(case, mode) and case.date_range_ok for case in cases)

    print(f'Phase 1 · {clip_count} sample clips, {len(results)} labeled queries · top-three recall', file=output)
    print(f'{"Query type":<14}{"Lexical":>10}{"Hybrid":>10}', file=output)
    groups = {}
    for kind in ('paraphrase', 'literal', 'date', 'opaque'):
        cases = [case for case in results if case.kind == kind]
        lexical_hits = hits(cases, 'lexical')
        hybrid_hits = hits(cases, 'hybrid')
        groups[kind] = (lexical_hits, hybrid_hits)
        baseline = f'{lexical_hits}/{len(cases)}'
        hybrid = f'{hybrid_hits}/{len(cases)}' if with_model else '—'
        print(f'{kind:<14}{baseline:>10}{hybrid:>10}', file=output)

    active_mode = 'hybrid' if with_model else 'lexical'
    misses = [case for case in results if case.kind != 'opaque' and (
        case.expected not in getattr(case, active_mode) or not case.date_range_ok
    )]
    for case in misses:
        found = ', '.join(getattr(case, active_mode)) or 'no results'
        print(f'Miss [{case.kind}] {case.query!r} → expected {case.expected}, got {found}', file=output)
    if not with_model:
        print('Lexical baseline complete. Run with the model to evaluate the Phase 1 gate.', file=output)
        return True

    baseline_paraphrases, hybrid_paraphrases = groups['paraphrase']
    passed = (
        hybrid_paraphrases >= 8 and hybrid_paraphrases > baseline_paraphrases
        and groups['literal'][1] >= 9 and groups['date'][1] == 5
    )
    print(f'Phase 1 acceptance gate: {"PASS" if passed else "FAIL"}', file=output)
    return passed

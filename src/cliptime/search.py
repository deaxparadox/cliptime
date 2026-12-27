import re
import sqlite3
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, time, timedelta
from typing import Protocol

import numpy as np


DATE_SUFFIX = re.compile(r'(?:^|\s+)(?:(?:i copied|copied|from)\s+)?(last week|yesterday|today)$', re.I)
COMMON_WORDS = frozenset('a an for how i in is it of on that the to was you'.split())
SQLITE_MIN_INT = -(2**63)
SQLITE_MAX_INT = 2**63 - 1
SEMANTIC_FLOOR = 0.28


class Embedder(Protocol):
    model_key: str

    def encode(self, text: str, *, include_tail: bool = False) -> np.ndarray: ...


@dataclass(frozen=True)
class SearchQuery:
    text: str
    start_ms: int = SQLITE_MIN_INT
    end_ms: int = SQLITE_MAX_INT


@dataclass(frozen=True)
class SearchHit:
    clip_id: int
    last_copied_ms: int


def parse_query(query: str, now: datetime) -> SearchQuery:
    query = query.strip()
    match = DATE_SUFFIX.search(query)
    if match is None:
        return SearchQuery(query)
    today = now.date()
    date_label = match.group(1).lower()
    if date_label == 'last week':
        end = today - timedelta(days=today.weekday())
        start = end - timedelta(days=7)
    else:
        start = today if date_label == 'today' else today - timedelta(days=1)
        end = start + timedelta(days=1)
    start_ms = int(datetime.combine(start, time.min, now.tzinfo).timestamp() * 1000)
    end_ms = int(datetime.combine(end, time.min, now.tzinfo).timestamp() * 1000)
    return SearchQuery(query[:match.start()].rstrip(), start_ms, end_ms)


def fts_phrase(value: str) -> str:
    return '"' + value.replace('"', '""') + '"'


def search(
    connection: sqlite3.Connection,
    query: str,
    now: datetime,
    *,
    embedder: Embedder | None = None,
    limit: int = 20,
) -> list[SearchHit]:
    if not 1 <= limit <= 100 or '\0' in query:
        raise ValueError('Search requires a valid query and a limit between 1 and 100')
    request = parse_query(query, now)
    start, end = request.start_ms, request.end_ms
    if not request.text:
        rows = connection.execute(
            '''SELECT id, last_copied_ms FROM clips
               WHERE last_copied_ms >= ? AND last_copied_ms < ?
               ORDER BY last_copied_ms DESC, id DESC LIMIT ?''',
            (start, end, limit),
        )
        return [SearchHit(*row) for row in rows]

    fragment = request.text
    if len(fragment) >= 2 and fragment.startswith('"') and fragment.endswith('"'):
        fragment = fragment[1:-1]
    literal = []
    candidate_limit = max(40, limit)
    if len(fragment) >= 3:
        literal = connection.execute(
            '''SELECT c.id, c.last_copied_ms FROM clip_literals
               JOIN clips c ON c.id = clip_literals.rowid
               WHERE clip_literals MATCH ? AND instr(c.body, ?) > 0
                 AND c.last_copied_ms >= ? AND c.last_copied_ms < ?
               ORDER BY c.last_copied_ms DESC, c.id DESC LIMIT ?''',
            (fts_phrase(fragment), fragment, start, end, candidate_limit),
        ).fetchall()
    if fragment and not literal:
        literal = connection.execute(
            '''SELECT id, last_copied_ms FROM clips
               WHERE last_copied_ms >= ? AND last_copied_ms < ? AND instr(body, ?) > 0
               ORDER BY last_copied_ms DESC, id DESC LIMIT ?''',
            (start, end, fragment, candidate_limit),
        ).fetchall()

    words = list(dict.fromkeys(re.findall(r'[^\W_]+', request.text.lower())))
    keywords = [word for word in words if word not in COMMON_WORDS] or words
    lexical = []
    if keywords:
        lexical = connection.execute(
            '''SELECT c.id, c.last_copied_ms FROM clip_words
               JOIN clips c ON c.id = clip_words.rowid
               WHERE clip_words MATCH ? AND c.last_copied_ms >= ? AND c.last_copied_ms < ?
               ORDER BY bm25(clip_words), c.last_copied_ms DESC, c.id DESC LIMIT ?''',
            (' OR '.join(map(fts_phrase, keywords)), start, end, candidate_limit),
        ).fetchall()

    literal_hits = {row['id']: SearchHit(*row) for row in literal}
    if embedder is None or len(literal_hits) >= limit:
        lexical_hits = [SearchHit(*row) for row in lexical if row['id'] not in literal_hits]
        return [*literal_hits.values(), *lexical_hits][:limit]

    rows = connection.execute(
        '''SELECT c.id, c.last_copied_ms, e.vector FROM clip_embeddings e
           JOIN clips c ON c.id = e.clip_id WHERE e.model_key = ?
             AND c.last_copied_ms >= ? AND c.last_copied_ms < ?''',
        (embedder.model_key, start, end),
    ).fetchall()
    semantic: dict[int, tuple[float, int]] = {}
    if rows:
        query_vector = embedder.encode(request.text)[0]
        matrix = np.stack([np.frombuffer(row['vector'], dtype='<f4') for row in rows])
        for row, score in zip(rows, matrix @ query_vector, strict=True):
            clip_id, copied_ms, _ = row
            if score >= SEMANTIC_FLOOR and (clip_id not in semantic or score > semantic[clip_id][0]):
                semantic[clip_id] = (float(score), copied_ms)

    scores: dict[int, float] = defaultdict(float)
    dates: dict[int, int] = {}
    for rank, (clip_id, copied_ms) in enumerate(lexical, 1):
        scores[clip_id] += 1 / (8 + rank)
        dates[clip_id] = copied_ms
    semantic_order = sorted(semantic, key=lambda clip: (*semantic[clip], clip), reverse=True)
    for rank, clip_id in enumerate(semantic_order[:candidate_limit], 1):
        scores[clip_id] += 2 / (8 + rank)
        dates[clip_id] = semantic[clip_id][1]
    ranked = sorted(scores, key=lambda clip: (scores[clip], dates[clip], clip), reverse=True)
    semantic_hits = [SearchHit(clip, dates[clip]) for clip in ranked if clip not in literal_hits]
    return [*literal_hits.values(), *semantic_hits][:limit]

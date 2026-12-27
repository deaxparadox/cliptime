PRAGMA foreign_keys = ON;
PRAGMA secure_delete = ON;

CREATE TABLE embedding_models (
    model_key TEXT PRIMARY KEY,
    artifact_revision TEXT NOT NULL,
    input_version INTEGER NOT NULL CHECK (input_version >= 1),
    dimensions INTEGER NOT NULL CHECK (dimensions = 384)
) STRICT;

CREATE TABLE settings (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    capture_enabled INTEGER NOT NULL DEFAULT 0 CHECK (capture_enabled IN (0, 1)),
    capture_epoch INTEGER NOT NULL DEFAULT 0 CHECK (capture_epoch >= 0),
    retention_days INTEGER NOT NULL DEFAULT 30 CHECK (retention_days > 0),
    active_model_key TEXT REFERENCES embedding_models(model_key)
) STRICT;

INSERT INTO settings (id) VALUES (1);

CREATE TABLE clips (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    body TEXT NOT NULL CHECK (instr(body, char(0)) = 0),
    body_sha256 BLOB NOT NULL UNIQUE CHECK (length(body_sha256) = 32),
    byte_size INTEGER NOT NULL CHECK (byte_size BETWEEN 1 AND 65536),
    first_copied_ms INTEGER NOT NULL,
    last_copied_ms INTEGER NOT NULL CHECK (last_copied_ms >= first_copied_ms),
    CHECK (length(CAST(body AS BLOB)) = byte_size)
) STRICT;

CREATE INDEX clips_by_last_copy ON clips (last_copied_ms DESC, id DESC);

CREATE VIRTUAL TABLE clip_words USING fts5(
    body, content = 'clips', content_rowid = 'id', tokenize = 'unicode61'
);

CREATE VIRTUAL TABLE clip_literals USING fts5(
    body, content = 'clips', content_rowid = 'id', tokenize = 'trigram case_sensitive 1'
);

INSERT INTO clip_words(clip_words, rank) VALUES ('secure-delete', 1);
INSERT INTO clip_literals(clip_literals, rank) VALUES ('secure-delete', 1);

CREATE TRIGGER clips_index_insert AFTER INSERT ON clips BEGIN
    INSERT INTO clip_words(rowid, body) VALUES (new.id, new.body);
    INSERT INTO clip_literals(rowid, body) VALUES (new.id, new.body);
END;

CREATE TRIGGER clips_index_delete AFTER DELETE ON clips BEGIN
    INSERT INTO clip_words(clip_words, rowid, body) VALUES ('delete', old.id, old.body);
    INSERT INTO clip_literals(clip_literals, rowid, body) VALUES ('delete', old.id, old.body);
END;

CREATE TRIGGER clips_body_immutable BEFORE UPDATE OF body, body_sha256, byte_size ON clips
BEGIN
    SELECT RAISE(ABORT, 'clip content is immutable');
END;

CREATE TABLE embedding_jobs (
    clip_id INTEGER NOT NULL REFERENCES clips(id) ON DELETE CASCADE,
    model_key TEXT NOT NULL REFERENCES embedding_models(model_key) ON DELETE CASCADE,
    state TEXT NOT NULL DEFAULT 'pending' CHECK (state IN ('pending', 'running', 'failed')),
    attempts INTEGER NOT NULL DEFAULT 0 CHECK (attempts >= 0),
    next_attempt_ms INTEGER NOT NULL,
    claim_token TEXT,
    PRIMARY KEY (clip_id, model_key),
    CHECK ((state = 'running') = (claim_token IS NOT NULL))
) STRICT;

CREATE INDEX embedding_jobs_ready ON embedding_jobs (model_key, state, next_attempt_ms);

CREATE TABLE clip_embeddings (
    clip_id INTEGER NOT NULL REFERENCES clips(id) ON DELETE CASCADE,
    model_key TEXT NOT NULL REFERENCES embedding_models(model_key) ON DELETE CASCADE,
    chunk_no INTEGER NOT NULL CHECK (chunk_no IN (0, 1)),
    vector BLOB NOT NULL CHECK (length(vector) = 1536),
    PRIMARY KEY (clip_id, model_key, chunk_no)
) STRICT;

CREATE INDEX clip_embeddings_by_model ON clip_embeddings (model_key, clip_id);
PRAGMA user_version = 1;

"""Versioned BM25/dense/RRF retrieval and confirmed-case memory in SQLite."""

import hashlib
import json
import re
import sqlite3
from contextlib import closing
from pathlib import Path

from .vector_client import EmbeddingClient, RetrievalError, normalized, reciprocal_rank_fusion, split_text

from .evidence import DATA


def terms(text):
    words = []
    for part in re.findall(r"[a-z0-9]+|[\u3400-\u9fff]+", text.lower()):
        if part.isascii():
            words.append(part)
        else:
            words.extend(part)
            words.extend(part[i:i + 2] for i in range(len(part) - 1))
    return list(dict.fromkeys(words))


class Knowledge:
    def __init__(self, path):
        self.path = Path(path)
        source = (DATA / "knowledge.md").read_text(encoding="utf-8")
        fingerprint = hashlib.sha256(source.encode()).hexdigest()
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("CREATE VIRTUAL TABLE IF NOT EXISTS docs USING fts5(doc_id UNINDEXED, title UNINDEXED, text UNINDEXED, tokens)")
            db.execute("CREATE TABLE IF NOT EXISTS config (id INTEGER PRIMARY KEY, fingerprint TEXT)")
            db.execute(
                "CREATE TABLE IF NOT EXISTS memories (id TEXT PRIMARY KEY, scenario TEXT, day TEXT, "
                "report_ids TEXT, summary TEXT, saved_at TEXT DEFAULT CURRENT_TIMESTAMP)"
            )
            changed = db.execute("SELECT fingerprint FROM config WHERE id=1").fetchone() != (fingerprint,)
            db.execute("CREATE TABLE IF NOT EXISTS metric_chunks (chunk_id TEXT PRIMARY KEY, doc_id TEXT, title TEXT, "
                       "text TEXT, source TEXT, start INTEGER, end INTEGER, digest TEXT)")
            db.execute("CREATE VIRTUAL TABLE IF NOT EXISTS metric_chunks_fts USING fts5(chunk_id UNINDEXED,tokens)")
            db.execute("CREATE TABLE IF NOT EXISTS metric_vectors (chunk_id TEXT, model TEXT, digest TEXT, vector TEXT, "
                       "PRIMARY KEY(chunk_id,model))")
            db.execute("CREATE TABLE IF NOT EXISTS rag_settings (key TEXT PRIMARY KEY,value TEXT)")
            chunks_ready = db.execute("SELECT value FROM rag_settings WHERE key='corpus'").fetchone() == (fingerprint,)
            if changed:
                db.execute("DELETE FROM docs")
            if not chunks_ready:
                db.execute("DELETE FROM metric_chunks")
                db.execute("DELETE FROM metric_chunks_fts")
            for index, section in enumerate(re.split(r"(?m)^## ", source)[1:], 1):
                title, _, body = section.strip().partition("\n")
                if changed:
                    db.execute("INSERT INTO docs VALUES (?,?,?,?)", (f"KB-{index}", title, body.strip(), " ".join(terms(section))))
                if not chunks_ready:
                    for start, end, chunk in split_text(body.strip()):
                        identifier = f"KB-{index}:{start}-{end}"
                        digest = hashlib.sha256((title + chunk).encode()).hexdigest()
                        db.execute("INSERT INTO metric_chunks VALUES (?,?,?,?,?,?,?,?)",
                                   (identifier, f"KB-{index}", title, chunk, f"knowledge.md#KB-{index}", start, end, digest))
                        db.execute("INSERT INTO metric_chunks_fts VALUES (?,?)", (identifier, " ".join(terms(title + ' ' + chunk))))
            db.execute("DELETE FROM metric_vectors WHERE NOT EXISTS (SELECT 1 FROM metric_chunks c "
                       "WHERE c.chunk_id=metric_vectors.chunk_id AND c.digest=metric_vectors.digest)")
            db.execute("INSERT OR REPLACE INTO config VALUES (1,?)", (fingerprint,))
            db.execute("INSERT OR REPLACE INTO rag_settings VALUES ('corpus',?)", (fingerprint,))

    def search(self, query, limit=3, mode="bm25"):
        return self.search_details(query, limit, mode)["records"]

    def configuration(self):
        with closing(sqlite3.connect(self.path)) as db:
            row = db.execute("SELECT value FROM rag_settings WHERE key='embedding'").fetchone()
        return json.loads(row[0]) if row else None

    def index_vectors(self, url, model, encoder=None):
        encoder = encoder or EmbeddingClient(url, model)
        with closing(sqlite3.connect(self.path)) as db:
            chunks = db.execute("SELECT chunk_id,digest,title,text FROM metric_chunks ORDER BY chunk_id").fetchall()
            cached = set(db.execute("SELECT chunk_id,digest FROM metric_vectors WHERE model=?", (model,)))
        pending = [row for row in chunks if row[:2] not in cached]
        rows = []
        for offset in range(0, len(pending), 16):
            batch = pending[offset:offset+16]
            vectors = encoder.encode([row[2] + '\n' + row[3] for row in batch], "document")
            if len(vectors) != len(batch):
                raise RetrievalError("Embedding batch length mismatch")
            rows.extend((row[0], model, row[1], json.dumps(normalized(vector))) for row, vector in zip(batch,vectors))
        with closing(sqlite3.connect(self.path)) as db, db:
            db.executemany("INSERT OR REPLACE INTO metric_vectors VALUES (?,?,?,?)", rows)
            dimensions = {len(json.loads(row[0])) for row in db.execute(
                "SELECT v.vector FROM metric_vectors v JOIN metric_chunks c ON c.chunk_id=v.chunk_id AND c.digest=v.digest WHERE v.model=?", (model,))}
            if len(dimensions) != 1:
                raise RetrievalError("Inconsistent embedding dimensions")
            db.execute("INSERT OR REPLACE INTO rag_settings VALUES ('embedding',?)", (json.dumps({"url":url,"model":model}),))
        return {"chunks":len(chunks),"embedded":len(rows),"cached":len(chunks)-len(rows),"dimension":next(iter(dimensions)),"model":model}

    def search_details(self, query, limit=3, mode="bm25", encoder=None):
        if mode not in ("bm25", "vector", "hybrid"):
            raise ValueError("Unknown retrieval mode")
        metadata = {"requested_mode": mode, "mode": mode, "degraded": False}
        tokens = terms(query)[:250]
        lexical, semantic, cosine = [], [], {}
        with closing(sqlite3.connect(self.path)) as db:
            chunks = {row[0]: row for row in db.execute("SELECT chunk_id,doc_id,title,text,source,start,end,digest FROM metric_chunks")}
            revision = db.execute("SELECT value FROM rag_settings WHERE key='corpus'").fetchone()[0]
            config = db.execute("SELECT value FROM rag_settings WHERE key='embedding'").fetchone()
            config = json.loads(config[0]) if config else None
            if tokens and mode != "vector":
                match = " OR ".join(f'"{token}"' for token in tokens)
                lexical = [row[0] for row in db.execute("SELECT chunk_id FROM metric_chunks_fts WHERE metric_chunks_fts MATCH ? "
                                                      "ORDER BY bm25(metric_chunks_fts),chunk_id LIMIT 20", (match,))]
            vectors = [] if not config else db.execute("SELECT v.chunk_id,v.vector FROM metric_vectors v JOIN metric_chunks c "
                "ON c.chunk_id=v.chunk_id AND c.digest=v.digest WHERE v.model=?", (config["model"],)).fetchall()
        if not query.strip():
            return {"records":[],"metadata":metadata}
        if mode != "bm25":
            try:
                if not config or len(vectors) != len(chunks):
                    raise RetrievalError("Vector index absent or stale; run rag_cli.py index")
                client = encoder or EmbeddingClient(config["url"],config["model"])
                batch = client.encode([query[-4000:]], "query")
                if len(batch) != 1:
                    raise RetrievalError("Query embedding batch length mismatch")
                vector = normalized(batch[0])
                for identifier, encoded in vectors:
                    stored = normalized(json.loads(encoded))
                    if len(stored) != len(vector):
                        raise RetrievalError("Embedding dimension changed")
                    cosine[identifier] = sum(a*b for a,b in zip(vector,stored))
                semantic = sorted(cosine,key=lambda key:(-cosine[key],key))[:20]
            except RetrievalError as exc:
                if mode == "vector":
                    raise
                metadata.update(mode="bm25",degraded=True,reason=str(exc))
        if metadata["mode"] == "hybrid":
            ranked, scores = reciprocal_rank_fusion(lexical,semantic)
        else:
            ranked, scores = (semantic if mode == "vector" else lexical), {}
        output, seen = [], set()
        for identifier in ranked:
            _,doc_id,title,text,source,start,end,_ = chunks[identifier]
            if doc_id in seen:
                continue
            seen.add(doc_id)
            output.append({"id":doc_id,"title":title,"text":text,"chunk_id":identifier,"source":source,
                           "origin":"self_authored_runbook","revision":revision,"offset":[start,end],
                           "retrieval":{"mode":metadata["mode"],"bm25_rank":lexical.index(identifier)+1 if identifier in lexical else None,
                                        "vector_rank":semantic.index(identifier)+1 if identifier in semantic else None,
                                        "cosine":cosine.get(identifier),"rrf_score":scores.get(identifier)}})
            if len(output) >= max(1,min(limit,10)):
                break
        metadata.update(corpus_sha256=revision,model=config["model"] if config else None,
                        lexical_candidates=len(lexical),vector_candidates=len(semantic))
        return {"records":output,"metadata":metadata}

    def remember(self, scenario, day, report_ids, summary):
        ids = json.dumps(sorted(report_ids))
        key = hashlib.sha256(json.dumps([scenario, day, ids, summary], ensure_ascii=False).encode()).hexdigest()[:16]
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("INSERT OR IGNORE INTO memories (id,scenario,day,report_ids,summary) VALUES (?,?,?,?,?)",
                       (key, scenario, day, ids, summary))
        return key

    def recall(self, query, scenario, day, report_ids):
        with closing(sqlite3.connect(self.path)) as db:
            rows = db.execute("SELECT id,day,report_ids,summary FROM memories WHERE scenario=? "
                              "ORDER BY saved_at DESC,rowid DESC LIMIT 100", (scenario,)).fetchall()
        target = set(report_ids)
        query_terms = {term for term in terms(query) if len(term) >= 2}
        matches = []
        for key, old_day, ids, summary in rows:
            old_ids = set(json.loads(ids))
            if target and not target.intersection(old_ids):
                continue
            overlap = len(query_terms.intersection(terms(summary)))
            if (target and target == old_ids) or overlap:
                matches.append((int(target == old_ids), int(day == old_day), overlap, key, old_day, summary))
        matches.sort(reverse=True)
        return [{"id": key, "day": old_day, "text": summary} for _, _, _, key, old_day, summary in matches[:2]]

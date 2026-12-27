"""Small shared embedding client, chunking and RRF primitives."""
import json
import math
import urllib.request
import urllib.error

class RetrievalError(RuntimeError):
    pass

def split_text(text, size=520, overlap=80):
    """Bounded character chunks with stable offsets; long input is not discarded."""
    if size < 1 or not 0 <= overlap < size:
        raise ValueError("Require size > overlap >= 0")
    start = 0
    while start < len(text):
        end = min(start + size, len(text))
        yield start, end, text[start:end]
        if end == len(text):
            break
        start = end - overlap

def normalized(vector):
    if not isinstance(vector, (list, tuple)) or not vector:
        raise RetrievalError("Embedding must be a nonempty numeric vector")
    if any(isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) for v in vector):
        raise RetrievalError("Embedding contains invalid values")
    norm = math.sqrt(sum(v * v for v in vector))
    if not math.isfinite(norm) or norm == 0:
        raise RetrievalError("Embedding has invalid norm")
    return [v / norm for v in vector]

def reciprocal_rank_fusion(lexical, semantic, k=60):
    scores = {}
    for ranking in (lexical, semantic):
        for rank, identifier in enumerate(dict.fromkeys(ranking), 1):
            scores[identifier] = scores.get(identifier, 0.0) + 1.0 / (k + rank)
    return sorted(scores, key=lambda key: (-scores[key], key)), scores

class EmbeddingClient:
    def __init__(self, url, model, timeout=20):
        if not (url.startswith("https://") or url.startswith("http://127.0.0.1:")):
            raise ValueError("Use HTTPS or an explicit loopback embedding service")
        self.url, self.model, self.timeout = url, model, timeout

    def encode(self, texts, kind):
        request = urllib.request.Request(
            self.url,
            data=json.dumps({"model": self.model, "input": texts, "input_type": kind}).encode(),
            headers={"Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                data = json.loads(response.read(12_000_001))
            if data.get("model") != self.model:
                raise RetrievalError("Embedding model identity changed; rebuild the vector index")
            rows = sorted(data["data"], key=lambda item: item["index"])
            if [row["index"] for row in rows] != list(range(len(texts))):
                raise RetrievalError("Embedding response does not match the input batch")
            return [normalized(row["embedding"]) for row in rows]
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise RetrievalError(f"Embedding service unavailable ({type(exc).__name__})") from exc

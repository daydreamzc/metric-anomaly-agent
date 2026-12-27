"""Build the local vector index, search passages and run a small retrieval smoke set."""

import argparse
import json
import os
from pathlib import Path
from time import perf_counter

from metric_agent.retrieval import Knowledge
from metric_agent.vector_client import RetrievalError

ROOT = Path(__file__).resolve().parent


def evaluate(knowledge, cases):
    results = {}
    for mode in ("bm25", "vector", "hybrid"):
        rows = []
        for case in cases:
            started = perf_counter()
            answer = knowledge.search_details(case["query"], 3, mode)
            ids = [row["id"] for row in answer["records"]]
            rank = ids.index(case["expected"]) + 1 if case["expected"] in ids else None
            rows.append({**case, "retrieved": ids, "rank": rank, "metadata": answer["metadata"],
                         "elapsed_ms": round((perf_counter()-started)*1000, 2)})
        results[mode] = {"samples": len(rows), "hit_at_1": sum(row["rank"] == 1 for row in rows)/len(rows),
                         "recall_at_3": sum(row["rank"] is not None for row in rows)/len(rows),
                         "mrr_at_3": sum(1/row["rank"] if row["rank"] else 0 for row in rows)/len(rows),
                         "mean_ms": sum(row["elapsed_ms"] for row in rows)/len(rows), "queries": rows}
    return {"evaluation": "local_embedding_retrieval_smoke", "dataset": "20 manually authored queries over 5 self-authored runbook sections",
            "limitations": "Not a held-out benchmark or a live LLM/Agent success-rate evaluation.", "modes": results}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("index", "search", "evaluate"))
    parser.add_argument("--data-dir", type=Path, default=Path(os.getenv("METRIC_AGENT_DATA_DIR") or ROOT / ".data"))
    parser.add_argument("--runtime", type=Path, default=ROOT / "rag_runtime.json")
    parser.add_argument("--query")
    parser.add_argument("--mode", choices=("bm25", "vector", "hybrid"), default="hybrid")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    if args.output and args.output.exists():
        parser.error("Output already exists; choose a new file")
    args.data_dir.mkdir(parents=True, exist_ok=True)
    knowledge = Knowledge(args.data_dir / "knowledge.sqlite3")
    try:
        if args.command == "index":
            runtime = json.loads(args.runtime.read_text(encoding="utf-8-sig"))
            result = knowledge.index_vectors(f"http://127.0.0.1:{int(runtime['port'])}/v1/embeddings", runtime["model_id"])
        elif args.command == "search":
            if not args.query:
                parser.error("search requires --query")
            result = knowledge.search_details(args.query, 3, args.mode)
        else:
            result = evaluate(knowledge, json.loads((ROOT / "rag_eval_cases.json").read_text(encoding="utf-8")))
    except (RetrievalError, OSError, ValueError) as exc:
        parser.exit(1, f"Retrieval failed: {exc}\n")
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        with args.output.open("x", encoding="utf-8") as output:
            json.dump(result, output, ensure_ascii=False, indent=2)
    print(json.dumps(result if args.command != "evaluate" else {key:{k:v for k,v in row.items() if k != "queries"}
          for key,row in result["modes"].items()}, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()

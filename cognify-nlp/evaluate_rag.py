"""
Evaluate the retrieval step used by POST /analyze.

/analyze splits a transcript with semantic_chunk(), keeps the chunks closest to
the user's goal with retrieve_relevant_chunks(), and passes the first
PROMPT_CHARS characters to the LLM. This script runs those same functions on a
labelled test set and reports whether the passage that answers the goal gets
through.

Usage (from cognify-nlp/, with GEMINI_API_KEY set in the environment or .env):
    python evaluate_rag.py
    python evaluate_rag.py --thresholds 0.4 0.6 0.7 0.8
Only the Gemini embedding API is called. No database is read or written.

Metrics, averaged over all goals:
    hit        share of goals where the whole answer passage was retrieved
    precision  share of retrieved sentences that belong to the answer passage
    delivered  like hit, but counting only text that fits in the LLM prompt
    chunks     mean chunks per transcript (1.0 means splitting did nothing)
Baselines: `lead` is the start of the transcript with no retrieval, and
`keyword` ranks true passages by word overlap with the goal.
"""
import argparse
import json
import os
import re
import sys
import time
from pathlib import Path

from services import semantic_chunking as sc

DATA = Path(__file__).parent / "eval_data" / "transcripts.json"
PRODUCTION_THRESHOLD = 0.4  # value passed by routers/analyze.py
TOP_K = 3                   # value passed by routers/analyze.py
PROMPT_CHARS = 1000         # slice applied by services/insight.py


class CachedEmbedder:
    """Embeds each distinct text once and retries when rate limited."""

    def __init__(self, inner, retries=4, wait=20):
        self.inner, self.retries, self.wait, self.cache = inner, retries, wait, {}

    def _call(self, fn, arg):
        for attempt in range(self.retries + 1):
            try:
                return fn(arg)
            except Exception as exc:
                limited = "429" in str(exc) or "RESOURCE_EXHAUSTED" in str(exc)
                if not limited or attempt == self.retries:
                    raise
                print(f"Rate limited, retrying in {self.wait}s", file=sys.stderr)
                time.sleep(self.wait)

    def embed_documents(self, texts):
        missing = [t for t in dict.fromkeys(texts) if ("d", t) not in self.cache]
        if missing:
            for text, vec in zip(missing, self._call(self.inner.embed_documents, missing)):
                self.cache["d", text] = vec
        return [self.cache["d", t] for t in texts]

    def embed_query(self, text):
        if ("q", text) not in self.cache:
            self.cache["q", text] = self._call(self.inner.embed_query, text)
        return self.cache["q", text]


def words(text):
    return {w for w in re.findall(r"[a-z]+", text.lower()) if len(w) > 3}


def keyword_context(passages, goal, k=TOP_K):
    ranked = sorted(passages, key=lambda p: len(words(p) & words(goal)), reverse=True)
    return "\n\n...\n\n".join(ranked[:k])


def score(context, answer, passages):
    gold = sc.split_into_sentences(answer)
    everything = [s for p in passages for s in sc.split_into_sentences(p)]
    found = [s for s in everything if s in context]
    return {
        "hit": float(all(s in context for s in gold)),
        "precision": sum(s in gold for s in found) / len(found) if found else 0.0,
        "delivered": float(all(s in context[:PROMPT_CHARS] for s in gold)),
    }


def mean(rows):
    return {k: sum(r[k] for r in rows) / len(rows) for k in rows[0]}


def load_cases(path=DATA):
    cases = json.loads(Path(path).read_text())
    for case in cases:
        for q in case["goals"]:
            if not 0 <= q["answer"] < len(case["passages"]):
                raise ValueError(f"Bad answer index in '{case['title']}': {q}")
    return cases


def evaluate(cases, thresholds):
    """Return {system name: averaged metrics}. The embedder must be initialised."""
    results = {}
    rows = {"lead": [], "keyword": []}
    for case in cases:
        passages, text = case["passages"], " ".join(case["passages"])
        for q in case["goals"]:
            answer = passages[q["answer"]]
            rows["lead"].append(score(text[:PROMPT_CHARS], answer, passages))
            rows["keyword"].append(score(keyword_context(passages, q["goal"]), answer, passages))
    for name, r in rows.items():
        results[name] = mean(r)

    for threshold in thresholds:
        r, counts = [], []
        for case in cases:
            passages = case["passages"]
            chunks = sc.semantic_chunk(" ".join(passages), threshold)
            counts.append(len(chunks))
            for q in case["goals"]:
                context = sc.retrieve_relevant_chunks(chunks, q["goal"], TOP_K)
                r.append(score(context, passages[q["answer"]], passages))
        results[f"semantic@{threshold:g}"] = {**mean(r), "chunks": sum(counts) / len(counts)}
    return results


def main():
    parser = argparse.ArgumentParser(description="Evaluate transcript retrieval")
    parser.add_argument("--thresholds", type=float, nargs="+", default=[PRODUCTION_THRESHOLD])
    parser.add_argument("--out", default="rag_evaluation_results.json")
    args = parser.parse_args()

    from dotenv import load_dotenv
    load_dotenv()
    key = os.getenv("GEMINI_API_KEY")
    if not key:
        sys.exit("GEMINI_API_KEY is not set. Add it to cognify-nlp/.env and run again.")

    from langchain_google_genai import GoogleGenerativeAIEmbeddings
    sc.init_semantic_chunking(CachedEmbedder(GoogleGenerativeAIEmbeddings(
        model="models/gemini-embedding-001", google_api_key=key)))

    cases = load_cases()
    n = sum(len(c["goals"]) for c in cases)
    results = evaluate(cases, args.thresholds)

    print(f"\n{n} goals over {len(cases)} transcripts, top_k={TOP_K}")
    print(f"{'system':16}{'hit':>8}{'precision':>11}{'delivered':>11}{'chunks':>8}")
    for name, m in results.items():
        chunks = f"{m['chunks']:.1f}" if "chunks" in m else "-"
        print(f"{name:16}{m['hit']:8.1%}{m['precision']:11.1%}{m['delivered']:11.1%}{chunks:>8}")
    Path(args.out).write_text(json.dumps({"goals": n, "top_k": TOP_K, "results": results}, indent=2))
    print(f"\nSaved to {args.out}")


if __name__ == "__main__":
    main()

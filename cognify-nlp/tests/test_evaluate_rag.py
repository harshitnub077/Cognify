"""Offline tests for evaluate_rag.py. They use a fake embedder, not Gemini."""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import evaluate_rag as ev
from services import semantic_chunking as sc


class PassageEmbedder:
    """Gives each passage its own axis, so topic changes are unambiguous."""

    def __init__(self, cases, floor=0.0):
        self.axis, self.calls, self.floor = {}, 0, floor
        for case in cases:
            for i, passage in enumerate(case["passages"]):
                for s in sc.split_into_sentences(passage):
                    self.axis[s] = i
            for q in case["goals"]:
                self.axis[q["goal"]] = q["answer"]

    def _vec(self, text):
        first = text if text in self.axis else sc.split_into_sentences(text)[0]
        return [1.0 if i == self.axis[first] else self.floor for i in range(24)]

    def embed_documents(self, texts):
        self.calls += 1
        return [self._vec(t) for t in texts]

    def embed_query(self, text):
        return self._vec(text)


@pytest.fixture
def cases():
    return ev.load_cases()


@pytest.fixture(autouse=True)
def reset_embedder():
    yield
    sc.init_semantic_chunking(None)


def test_dataset_is_labelled(cases):
    assert sum(len(c["goals"]) for c in cases) == 40
    sentences = [s for c in cases for p in c["passages"] for s in sc.split_into_sentences(p)]
    assert len(sentences) == len(set(sentences))


def test_transcripts_are_too_long_to_skip_retrieval(cases):
    assert ev.evaluate(cases, [])["lead"]["hit"] < 0.5


def test_perfect_embedder_finds_every_answer(cases):
    sc.init_semantic_chunking(PassageEmbedder(cases))
    m = ev.evaluate(cases, [0.4])["semantic@0.4"]
    assert m["hit"] == m["delivered"] == 1.0
    assert m["chunks"] == 24
    assert m["precision"] == pytest.approx(1 / 3, abs=0.03)


def test_threshold_is_respected(cases):
    # Unrelated passages have cosine similarity of about 0.96 here.
    sc.init_semantic_chunking(PassageEmbedder(cases, floor=0.5))
    r = ev.evaluate(cases, [0.4, 0.98])
    assert r["semantic@0.4"]["chunks"] == 1
    assert r["semantic@0.98"]["chunks"] == 24


def test_score_detects_text_cut_by_prompt_limit():
    passages = ["Filler text here. " + "x" * ev.PROMPT_CHARS + ".", "The answer."]
    m = ev.score(" ".join(passages), passages[1], passages)
    assert m["hit"] == 1.0 and m["delivered"] == 0.0


def test_embedder_caches_and_retries():
    class Flaky:
        calls = 0

        def embed_documents(self, texts):
            self.calls += 1
            if self.calls == 1:
                raise RuntimeError("429 RESOURCE_EXHAUSTED")
            return [[1.0] for _ in texts]

    inner = Flaky()
    emb = ev.CachedEmbedder(inner, wait=0)
    assert emb.embed_documents(["a", "a"]) == [[1.0], [1.0]]
    emb.embed_documents(["a"])
    assert inner.calls == 2

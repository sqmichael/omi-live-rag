"""Tests for POST /search/people — structured peer candidates for sq-co.

These mock FAISS/Zilliz/embedding layers and exercise the endpoint wrapper
shape. Full integration with a live Zilliz collection is covered by manual
smoke test (see the plan, §Task 3).
"""

from __future__ import annotations

import numpy as np
import pytest
from fastapi.testclient import TestClient

import main
from main import app


@pytest.fixture
def client():
    return TestClient(app)


@pytest.fixture
def mock_model(monkeypatch):
    """Stub state.model so the endpoint passes its 'model loaded' gate.

    Returns a deterministic 4-dim unit vector — real FAISS/Zilliz calls
    are mocked elsewhere so the vector just needs to be an ndarray.
    """

    class _M:
        def encode(self, texts, normalize_embeddings=False, prompt_name=None):
            return np.array([[0.1, 0.2, 0.3, 0.4]], dtype=np.float32)

    monkeypatch.setattr(main.state, "model", _M())
    return _M


def _fake_merge_hit(person_id: str, name: str, score: float, **extra) -> dict:
    return {
        "person_id": person_id,
        "name": name,
        "score": score,
        "match_sources": extra.get("match_sources", ["faiss", "zilliz"]),
        "offers": extra.get("offers", []),
        "skills": extra.get("skills", []),
        "title": extra.get("title"),
        "company": extra.get("company"),
        "zilliz_label": extra.get("zilliz_label"),
    }


def test_empty_text_returns_empty_candidates(client, mock_model):
    resp = client.post("/search/people", json={"text": "  ", "top_k": 3})
    assert resp.status_code == 200
    body = resp.json()
    assert body["candidates"] == []


def test_returns_structured_candidates(client, mock_model, monkeypatch):
    monkeypatch.setattr(
        main,
        "search_people_faiss",
        lambda vec, k: [
            _fake_merge_hit("p1", "Hansel", 0.72, offers=["agents"], title="Eng")
        ],
    )

    async def fake_zilliz(text, k):
        return [
            {
                "person_id": "p1",
                "name": "",
                "score": 0.68,
                "label": "building agents",
                "match_sources": ["zilliz"],
            }
        ]

    monkeypatch.setattr(main, "search_people_zilliz", fake_zilliz)

    resp = client.post("/search/people", json={"text": "AI agents", "top_k": 3})
    assert resp.status_code == 200
    body = resp.json()
    assert len(body["candidates"]) == 1
    c = body["candidates"][0]
    assert c["person_id"] == "p1"
    assert c["name"] == "Hansel"
    # merge_people_results keeps the higher score (faiss 0.72 vs zilliz 0.68)
    assert c["score"] >= 0.68
    assert "latency_ms" in body
    assert "total" in body["latency_ms"]


def test_threshold_filters_low_score(client, mock_model, monkeypatch):
    monkeypatch.setattr(
        main,
        "search_people_faiss",
        lambda vec, k: [_fake_merge_hit("p1", "Low", 0.10)],
    )

    async def fake_zilliz(text, k):
        return []

    monkeypatch.setattr(main, "search_people_zilliz", fake_zilliz)

    resp = client.post(
        "/search/people", json={"text": "x", "top_k": 3, "min_score": 0.5}
    )
    assert resp.status_code == 200
    assert resp.json()["candidates"] == []


def test_unnamed_zilliz_only_hit_skipped(client, mock_model, monkeypatch):
    """Zilliz-only hits without a resolved name aren't actionable for intros."""
    monkeypatch.setattr(main, "search_people_faiss", lambda vec, k: [])

    async def fake_zilliz(text, k):
        return [{"person_id": "pX", "name": "", "score": 0.80, "label": "something"}]

    monkeypatch.setattr(main, "search_people_zilliz", fake_zilliz)

    resp = client.post("/search/people", json={"text": "x", "top_k": 3})
    assert resp.status_code == 200
    assert resp.json()["candidates"] == []

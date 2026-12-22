"""Unit tests for the deterministic CI corpus sampling helper (KAN-395 Track E)."""

from __future__ import annotations

from pathlib import Path
import sys

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "tests"))

from conftest import FULL_CORPUS_TESTS_ENV, MAX_CORPUS_SAMPLE, select_corpus_sample  # noqa: E402


def test_select_corpus_sample_small_and_deterministic(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(FULL_CORPUS_TESTS_ENV, raising=False)
    assert MAX_CORPUS_SAMPLE == 60

    small = [f"PMC0000/PMC{i:07d}" for i in range(21)]
    assert select_corpus_sample(small) == small

    large = [f"PMC{i // 100:04d}/PMC{i:07d}" for i in range(500)]
    first = select_corpus_sample(large, max_items=10)
    second = select_corpus_sample(large, max_items=10)
    assert first == second
    assert len(first) == 10
    assert first[0] == large[0]
    assert first[-1] == large[-1]
    assert len(set(first)) == 10
    assert first == [item for item in large if item in set(first)]


def test_select_corpus_sample_edge_cases_and_validation(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(FULL_CORPUS_TESTS_ENV, raising=False)
    assert select_corpus_sample([]) == []
    assert select_corpus_sample(["a", "b", "c"], max_items=1) == ["a"]
    assert select_corpus_sample(["a", "b", "c"], max_items=3) == ["a", "b", "c"]

    with pytest.raises(ValueError, match="positive"):
        select_corpus_sample(["a", "b"], max_items=0)
    with pytest.raises(ValueError, match="positive"):
        select_corpus_sample(["a", "b"], max_items=-5)
    with pytest.raises(ValueError, match="key must be provided"):
        select_corpus_sample(["a", "b", "c"], max_items=2, pinned_keys=("b",))


def test_select_corpus_sample_pinned_keys_and_env_override(monkeypatch: pytest.MonkeyPatch) -> None:
    items = [f"p{i:03d}" for i in range(200)]
    pinned = ("p005", "p100", "p190", "missing")

    monkeypatch.delenv(FULL_CORPUS_TESTS_ENV, raising=False)
    bounded = select_corpus_sample(items, max_items=10, pinned_keys=pinned, key=lambda x: x)
    assert len(bounded) == 10
    assert {"p005", "p100", "p190"} <= set(bounded)
    assert bounded == [x for x in items if x in set(bounded)]
    # Repeatability with pinned keys
    assert select_corpus_sample(items, max_items=10, pinned_keys=pinned, key=lambda x: x) == bounded

    # Single remaining budget slot picks the first non-pinned entry
    single_slot = select_corpus_sample(items, max_items=4, pinned_keys=pinned, key=lambda x: x)
    assert single_slot == ["p000", "p005", "p100", "p190"]

    # When matching pinned entries already meet or exceed max_items, none are dropped
    many_pinned = select_corpus_sample(items, max_items=2, pinned_keys=("p005", "p100", "p190"), key=lambda x: x)
    assert many_pinned == ["p005", "p100", "p190"]

    # Non-"1" env values stay bounded
    for val in ("0", "false", "", "yes"):
        monkeypatch.setenv(FULL_CORPUS_TESTS_ENV, val)
        assert len(select_corpus_sample(items, max_items=10)) == 10

    # A4B_FULL_CORPUS_TESTS=1 disables bounding
    monkeypatch.setenv(FULL_CORPUS_TESTS_ENV, "1")
    assert select_corpus_sample(items, max_items=10, pinned_keys=pinned, key=lambda x: x) == items
    assert select_corpus_sample(items, max_items=10, full_corpus=False) != items

    monkeypatch.delenv(FULL_CORPUS_TESTS_ENV, raising=False)
    assert select_corpus_sample(items, max_items=10, full_corpus=True) == items

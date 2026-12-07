"""Slow Europe PMC: per-try timeouts and the worst case inside the check and the gate job."""

from __future__ import annotations

from pathlib import Path
import sys
from typing import Any

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "scripts"))

import ci_paper_gate as gate  # noqa: E402

PAPER_GATE_YML = REPO_ROOT / ".github" / "workflows" / "paper_gate.yml"


def _wf() -> dict[str, Any]:
    return yaml.safe_load(PAPER_GATE_YML.read_text(encoding="utf-8"))


def test_gate_check_timeouts_leave_room_in_the_gate_job() -> None:
    assert gate.CHECK_PAPER_TIMEOUT_S == 420
    worst_s = 2 * gate.CHECK_PAPER_TIMEOUT_S + gate.SITE_EXPORT_TIMEOUT_S + 5 * 60  # check-paper, check-data, export, setup
    assert _wf()["jobs"]["gate"]["timeout-minutes"] == 25
    assert _wf()["jobs"]["gate"]["timeout-minutes"] * 60 >= worst_s


def test_per_try_fetch_timeout_is_60s_with_three_tries(monkeypatch: pytest.MonkeyPatch) -> None:
    sys.path.insert(0, str(REPO_ROOT / "src"))
    from a4b import paper_text

    assert paper_text.TIMEOUT_SECONDS == 60 and paper_text.TRIES == 3
    seen: list[float] = []

    class _Opener:
        def open(self, req: Any, timeout: float) -> Any:
            seen.append(timeout)
            raise TimeoutError("read timed out")

    monkeypatch.setattr(paper_text, "_OPENER", _Opener())
    monkeypatch.setattr(paper_text, "PAUSE_SECONDS", 0)
    with pytest.raises(paper_text.PaperTextError, match="after 3 tries"):
        paper_text._fetch_bundle("PMC1234567")
    assert seen == [60, 60, 60]


def test_licence_lookup_uses_60s_and_two_tries(monkeypatch: pytest.MonkeyPatch) -> None:
    sys.path.insert(0, str(REPO_ROOT / "src"))
    from a4b import paper_search

    seen: list[float] = []

    class _Opener:
        def open(self, req: Any, timeout: float) -> Any:
            seen.append(timeout)
            raise TimeoutError("read timed out")

    monkeypatch.setattr(paper_search.urllib.request, "build_opener", lambda *a, **k: _Opener())
    with pytest.raises(paper_search.SearchError):
        paper_search.fetch_epmc_licence("PMC1234567")
    assert seen == [60, 60]


def test_worst_case_check_paper_fetch_fits_inside_the_gate_timeout() -> None:
    sys.path.insert(0, str(REPO_ROOT / "src"))
    from a4b import paper_search, paper_text

    fetch = paper_text.TRIES * paper_text.TIMEOUT_SECONDS + (paper_text.TRIES - 1) * paper_text.PAUSE_SECONDS
    licence = 2 * paper_search.REQUEST_TIMEOUT_SECONDS
    assert fetch == 190 and licence == 120
    assert fetch + licence + 60 <= gate.CHECK_PAPER_TIMEOUT_S

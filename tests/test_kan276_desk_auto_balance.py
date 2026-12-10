"""KAN-276: Desk auto-balancing via `a4b next`."""

from __future__ import annotations

import json
import os
from pathlib import Path
from types import SimpleNamespace
import sys

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))

from a4b import cli, desk_client, desk_feed, paper_search  # noqa: E402
from tests.test_kan165_desk_client import (  # noqa: E402
    EPMC,
    FAR,
    FakeDesk,
    KEY,
    LEASE,
    PAPER,
    good_next,
    lines,
    put_key,
    run_next,
)

# Reuse sandbox isolation from test_kan165_desk_client via explicit fixture wiring.
from tests.test_kan165_desk_client import fake, sandbox  # noqa: F401,E402


@pytest.fixture(autouse=True)
def isolate_state_file(monkeypatch, tmp_path):
    monkeypatch.setattr(desk_client, "STATE_FILE", tmp_path / "cfg" / "a4b" / "desk_state.json")


def _write_merged_paper(
    papers_root: Path,
    paper_id: str,
    *,
    title: str = "Perturbation study",
    contributor: str = "author1",
    contributor_id: int = 101,
    access_status: str = "open_access_reuse",
    retracted: bool = False,
    reviewers: tuple[str, ...] = (),
    claims_text: str | None = None,
    mtime: int | None = None,
) -> Path:
    folder = papers_root / paper_id[:7] / paper_id
    (folder / "reviews").mkdir(parents=True, exist_ok=True)
    paper_doc: dict = {
        "schema_version": "0.4",
        "registry_version": "v1",
        "paper_id": paper_id,
        "kind": "research",
        "title": title,
        "year": 2024,
        "access_status": access_status,
        "provenance": {
            "contributor": contributor,
            "contributor_id": contributor_id,
            "agent": "test-agent",
            "model": "test-model",
        },
    }
    if retracted:
        paper_doc["retracted"] = True
    paper_path = folder / "paper.yaml"
    paper_path.write_text(yaml.safe_dump(paper_doc, sort_keys=False), encoding="utf-8")
    if claims_text is not None:
        (folder / "claims.yaml").write_text(claims_text, encoding="utf-8")
    for idx, rev in enumerate(reviewers, start=1):
        rev_doc = {
            "paper_id": paper_id,
            "provenance": {"reviewer": rev, "reviewer_id": 500 + idx},
        }
        (folder / "reviews" / f"{rev}.yaml").write_text(yaml.safe_dump(rev_doc), encoding="utf-8")
    if mtime is not None:
        os.utime(paper_path, (mtime, mtime))
    return folder


def _seed_backlog(papers_root: Path, count: int, *, contributor: str = "other", contributor_id: int = 202) -> list[str]:
    ids = []
    for i in range(1, count + 1):
        pid = f"PMC80000{i:02d}"
        _write_merged_paper(
            papers_root,
            pid,
            title=f"Knockout experiment {i}",
            contributor=contributor,
            contributor_id=contributor_id,
            mtime=1_700_000_000 + i * 10,
        )
        ids.append(pid)
    return ids


def _args(tmp_path: Path, **over) -> SimpleNamespace:
    base = {
        "set": "starter",
        "paper": None,
        "login": "reviewer1",
        "contributor_id": 999,
        "papers_root": str(tmp_path / "papers"),
        "review": False,
        "rerun": False,
        "no_auto_review": False,
        "auto_review_threshold": None,
        "json": False,
    }
    base.update(over)
    return SimpleNamespace(**base)


class _RoutingDesk:
    """Thread-safe mock desk that routes each request from its own JSON body."""

    def __init__(self, *, review_paper: str = "PMC8000001"):
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        import threading

        self.requests: list[dict] = []
        self._lock = threading.Lock()
        desk = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                raw = self.rfile.read(int(self.headers.get("Content-Length", 0)))
                body = json.loads(raw or b"{}")
                with desk._lock:
                    desk.requests.append({"path": self.path, "body": body})
                if self.path == "/v1/release":
                    status, payload = 200, {"ok": True}
                elif self.path == "/v1/next":
                    if body.get("kind") == "review":
                        status, payload = (
                            200,
                            {
                                "kind": "review",
                                "paper": review_paper,
                                "title": f"Title of {review_paper}",
                                "lease_id": LEASE,
                                "expires_at": FAR,
                                "beat_every": 1800,
                                "max_until": FAR + 1,
                            },
                        )
                    else:
                        status, payload = 200, good_next()
                else:
                    status, payload = 404, {"error": "no_route"}
                data = json.dumps(payload).encode()
                try:
                    self.send_response(status)
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                except OSError:
                    pass

            def log_message(self, *a):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.origin = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


def _install_routing_desk(fake_desk: FakeDesk, *, review_paper: str = "PMC8000001") -> None:
    def next_route():
        last = fake_desk.requests[-1]["body"]
        if last.get("kind") == "review":
            return (
                200,
                {
                    "kind": "review",
                    "paper": review_paper,
                    "title": f"Title of {review_paper}",
                    "lease_id": LEASE,
                    "expires_at": FAR,
                    "beat_every": 1800,
                    "max_until": FAR + 1,
                },
            )
        return (200, good_next())

    fake_desk.routes["/v1/next"] = next_route


def test_threshold_gating_assigns_zero_auto_reviews_below_threshold(fake, tmp_path):
    put_key()
    _install_routing_desk(fake)
    papers_root = tmp_path / "papers"
    _seed_backlog(papers_root, 2)  # below default threshold of 3

    results = [desk_client.next_lease(_args(tmp_path)) for _ in range(8)]
    assert all(r["exit_code"] == 0 for r in results)
    assert all(r["mode"] == "curate" and r["auto_balanced"] is False for r in results)
    assert all(req["body"]["kind"] == "any" for req in fake.requests)


def test_configurable_threshold_via_cli_flag_and_validation(fake, tmp_path, capsys):
    put_key()
    _install_routing_desk(fake)
    papers_root = tmp_path / "papers"
    _seed_backlog(papers_root, 2)

    # With threshold=2, 2 eligible papers enable 1-in-4 auto-balancing on the 4th lease.
    modes = []
    for _ in range(4):
        res = desk_client.next_lease(_args(tmp_path, auto_review_threshold=2))
        modes.append((res["mode"], res["auto_balanced"]))
    assert modes == [("curate", False), ("curate", False), ("curate", False), ("review", True)]

    # Invalid threshold < 1 fails cleanly with exit code 2.
    assert desk_client.next_paper(_args(tmp_path, auto_review_threshold=0), lambda: 0) == 2
    assert "must be at least 1" in capsys.readouterr().err


def test_auto_balance_cadence_is_one_in_four_sequential_leases(fake, tmp_path):
    put_key()
    _install_routing_desk(fake, review_paper="PMC8000001")
    papers_root = tmp_path / "papers"
    _seed_backlog(papers_root, 4)

    leases = [desk_client.next_lease(_args(tmp_path)) for _ in range(8)]
    assert [(l["mode"], l["auto_balanced"]) for l in leases] == [
        ("curate", False),
        ("curate", False),
        ("curate", False),
        ("review", True),
        ("curate", False),
        ("curate", False),
        ("curate", False),
        ("review", True),
    ]
    review_count = sum(1 for l in leases if l["mode"] == "review")
    assert review_count / len(leases) == 0.25
    assert [r["body"]["kind"] for r in fake.requests] == ["any", "any", "any", "review", "any", "any", "any", "review"]


def test_local_mode_auto_balances_one_in_four_without_desk_origin(tmp_path):
    papers_root = tmp_path / "papers"
    _seed_backlog(papers_root, 3)

    fb_calls = 0

    def fallback():
        nonlocal fb_calls
        fb_calls += 1
        return 0

    leases = [desk_client.next_lease(_args(tmp_path), fallback=fallback) for _ in range(8)]
    assert fb_calls == 6
    assert [(l["mode"], l["auto_balanced"]) for l in leases] == [
        ("curate", False),
        ("curate", False),
        ("curate", False),
        ("review", True),
        ("curate", False),
        ("curate", False),
        ("curate", False),
        ("review", True),
    ]
    assert leases[3]["paper"] == "PMC8000001"


def test_strict_self_review_exclusion_by_login_and_id(tmp_path):
    papers_root = tmp_path / "papers"
    # Papers 1-3 authored by Alice (case variant) or her numeric ID; only Paper 4 is by Bob.
    _write_merged_paper(papers_root, "PMC8100001", contributor="Alice", contributor_id=101, mtime=100)
    _write_merged_paper(papers_root, "PMC8100002", contributor="alice_alt", contributor_id=101, mtime=200)
    _write_merged_paper(papers_root, "PMC8100003", contributor="alice", contributor_id=777, mtime=300)
    _write_merged_paper(papers_root, "PMC8100004", contributor="bob", contributor_id=202, mtime=400)

    backlog_count, candidates = desk_client.scan_review_backlog(
        papers_root,
        contributor="alice",
        contributor_id=101,
        requested_set="starter",
    )
    assert backlog_count == 4
    assert [c["paper_id"] for c in candidates] == ["PMC8100004"]

    # If Bob already reviewed PMC8100005 by login or PMC8100006 by numeric reviewer_id, Bob cannot review either again.
    _write_merged_paper(papers_root, "PMC8100005", contributor="carol", contributor_id=303, reviewers=("bob",), mtime=500)
    _write_merged_paper(papers_root, "PMC8100006", contributor="dave", contributor_id=404, mtime=600)
    (papers_root / "PMC8100" / "PMC8100006" / "reviews" / "bob_old.yaml").write_text(
        yaml.safe_dump({"paper_id": "PMC8100006", "provenance": {"reviewer": "bob_old", "reviewer_id": 202}}),
        encoding="utf-8",
    )
    _, bob_candidates = desk_client.scan_review_backlog(
        papers_root,
        contributor="bob",
        contributor_id=202,
        required_reviews=2,
    )
    assert [c["paper_id"] for c in bob_candidates] == ["PMC8100001", "PMC8100002", "PMC8100003"]


def test_contributor_who_authored_all_papers_falls_back_cleanly_to_curate(fake, tmp_path):
    put_key()
    _install_routing_desk(fake)
    papers_root = tmp_path / "papers"
    _seed_backlog(papers_root, 4, contributor="reviewer1", contributor_id=999)

    leases = [desk_client.next_lease(_args(tmp_path)) for _ in range(4)]
    assert all(l["exit_code"] == 0 and l["mode"] == "curate" and l["auto_balanced"] is False for l in leases)
    # 4th call knows there are no eligible candidates and asks desk for a paper directly.
    assert fake.requests[-1]["body"] == {"set": "starter", "kind": "paper"}


def test_desk_returning_self_authored_review_is_released_and_falls_back_to_paper(fake, tmp_path):
    put_key()
    papers_root = tmp_path / "papers"
    # 3 eligible papers by others + 1 self-authored paper that FakeDesk mistakenly offers as a review.
    _seed_backlog(papers_root, 3, contributor="bob", contributor_id=202)
    _write_merged_paper(papers_root, "PMC8000099", contributor="reviewer1", contributor_id=999)
    _install_routing_desk(fake, review_paper="PMC8000099")
    fake.routes["/v1/release"] = (200, {"ok": True})

    for _ in range(3):
        assert desk_client.next_lease(_args(tmp_path))["mode"] == "curate"
    fourth = desk_client.next_lease(_args(tmp_path))
    assert fourth["exit_code"] == 0
    assert fourth["mode"] == "curate"
    assert fourth["auto_balanced"] is False
    assert fake.paths()[-3:] == ["/v1/next", "/v1/release", "/v1/next"]


def test_open_access_reuse_only_filtering_skips_free_to_read_no_reuse(tmp_path, monkeypatch, capsys):
    papers_root = tmp_path / "papers"
    # 2 open_access_reuse papers (below threshold 3), plus free_to_read_no_reuse, closed_paywalled,
    # closed_access, missing access_status, retracted: true, and already reviewed.
    _write_merged_paper(papers_root, "PMC8200001", access_status="open_access_reuse", mtime=100)
    _write_merged_paper(papers_root, "PMC8200002", access_status="open_access_reuse", mtime=200)
    _write_merged_paper(papers_root, "PMC8200003", access_status="free_to_read_no_reuse", mtime=300)
    for i in range(4, 6):
        _write_merged_paper(papers_root, f"PMC820000{i}", access_status="closed_paywalled", mtime=i * 100)
    _write_merged_paper(papers_root, "PMC8200006", access_status="closed_access", mtime=600)
    missing_dir = papers_root / "PMC8200" / "PMC8200007"
    (missing_dir / "reviews").mkdir(parents=True)
    (missing_dir / "paper.yaml").write_text(
        yaml.safe_dump({"paper_id": "PMC8200007", "title": "No access", "provenance": {"contributor": "author1"}}),
        encoding="utf-8",
    )
    _write_merged_paper(papers_root, "PMC8200008", access_status="open_access_reuse", retracted=True, mtime=800)
    _write_merged_paper(papers_root, "PMC8200009", access_status="free_to_read_no_reuse", retracted=True, mtime=850)
    _write_merged_paper(papers_root, "PMC8200010", access_status="open_access_reuse", reviewers=("someone",), mtime=900)

    backlog_count, candidates = desk_client.scan_review_backlog(papers_root, contributor="reviewer1")
    assert backlog_count == 2
    assert [(c["paper_id"], c["access_status"]) for c in candidates] == [
        ("PMC8200001", "open_access_reuse"),
        ("PMC8200002", "open_access_reuse"),
    ]

    # Below threshold 3 -> 0 auto-reviews even on 4th call.
    fb_calls = 0

    def fb():
        nonlocal fb_calls
        fb_calls += 1
        return 0

    leases = [desk_client.next_lease(_args(tmp_path), fallback=fb) for _ in range(4)]
    assert fb_calls == 4
    assert all(l["mode"] == "curate" and l["auto_balanced"] is False for l in leases)

    # Also verify desk_feed.review_tasks offers open_access_reuse only and excludes free_to_read_no_reuse,
    # closed_paywalled, closed_access, retracted: true, and missing access_status with stderr diagnostics.
    monkeypatch.setattr(desk_feed, "merge_times", lambda root, name="paper.yaml": {p.parent.name: 1_800_000_000 + i for i, p in enumerate(sorted(root.rglob(name)))})
    monkeypatch.setattr(desk_feed, "merge_commits", lambda root, name="paper.yaml": {p.parent.name: "a" * 40 for p in sorted(root.rglob(name))})
    monkeypatch.setattr(desk_feed, "bound_commits", lambda root, name="paper.yaml": desk_feed.merge_commits(root, name))
    monkeypatch.setattr(desk_feed, "review_sampled", lambda paper, position, commit: True)
    rows, counts = desk_feed.review_tasks(papers_root)
    feed_err = capsys.readouterr().err
    assert sorted(p for p, task in rows if task == "review") == ["PMC8200001", "PMC8200002", "PMC8200010"]
    assert counts["excluded"] == 7
    assert "PMC8200003: access_status 'free_to_read_no_reuse' is not review-eligible" in feed_err
    assert "PMC8200008: paper is retracted" in feed_err

    # Adding a 3rd open_access_reuse paper crosses threshold=3 and enables auto-balancing on 4th call,
    # while _paper_ineligible_reason rejects free_to_read_no_reuse, closed_paywalled, and missing access_status.
    _write_merged_paper(papers_root, "PMC8200011", access_status="open_access_reuse", mtime=1100)
    assert desk_client._paper_ineligible_reason("PMC8200002", papers_root, "reviewer1", 999) is None
    assert desk_client._paper_ineligible_reason("PMC8200003", papers_root, "reviewer1", 999) == "its access_status does not allow review"
    assert desk_client._paper_ineligible_reason("PMC8200004", papers_root, "reviewer1", 999) == "its access_status does not allow review"
    assert desk_client._paper_ineligible_reason("PMC8200007", papers_root, "reviewer1", 999) == "its access_status does not allow review"

    # Fresh state counter: 3 curates then 1 auto-balanced review (selecting oldest eligible when none matches topic).
    desk_client._state_file().unlink()
    local_leases = [desk_client.next_lease(_args(tmp_path), fallback=fb) for _ in range(4)]
    assert [(l["mode"], l["auto_balanced"]) for l in local_leases] == [
        ("curate", False),
        ("curate", False),
        ("curate", False),
        ("review", True),
    ]
    assert local_leases[3]["paper"] == "PMC8200001"


def test_topic_and_set_preference_with_oldest_fallback(tmp_path):
    papers_root = tmp_path / "papers"
    # Older non-matching paper, newer matching "ageing" paper.
    _write_merged_paper(
        papers_root,
        "PMC8300001",
        title="Kinase structure in yeast",
        mtime=100,
    )
    _write_merged_paper(
        papers_root,
        "PMC8300002",
        title="Rapamycin extends lifespan and delays cellular senescence",
        mtime=300,
    )
    _write_merged_paper(
        papers_root,
        "PMC8300003",
        title="Ribosome assembly pathway",
        mtime=200,
    )

    chosen_ageing = desk_client.select_review_candidate(
        papers_root,
        contributor="reviewer1",
        requested_set="ageing",
    )
    assert chosen_ageing is not None
    assert chosen_ageing["paper_id"] == "PMC8300002"
    assert chosen_ageing["topic_matched"] is True

    # When requested set/topic has no matching papers, fall back to the oldest eligible unreviewed paper.
    chosen_other = desk_client.select_review_candidate(
        papers_root,
        contributor="reviewer1",
        requested_set="mitochondrial_unfolded_protein_response",
        sets={},
    )
    assert chosen_other is not None
    assert chosen_other["paper_id"] == "PMC8300001"
    assert chosen_other["topic_matched"] is False


def test_explicit_review_and_no_auto_review_overrides(fake, tmp_path, capsys):
    put_key()
    _install_routing_desk(fake, review_paper="PMC8000001")
    papers_root = tmp_path / "papers"
    _seed_backlog(papers_root, 4)

    # Explicit --review is untouched: always requests review regardless of cadence.
    explicit = desk_client.next_lease(_args(tmp_path, review=True))
    assert explicit["exit_code"] == 0
    assert explicit["mode"] == "review"
    assert explicit["auto_balanced"] is False
    assert explicit["reason"] == "explicit_review"
    assert fake.requests[-1]["body"] == {"kind": "review"}

    # --no-auto-review skips auto-review even across 4+ leases.
    fake.requests.clear()
    opted_out = [desk_client.next_lease(_args(tmp_path, no_auto_review=True)) for _ in range(4)]
    assert all(l["mode"] == "curate" and l["auto_balanced"] is False for l in opted_out)
    assert all(req["body"] == {"set": "starter", "kind": "paper"} for req in fake.requests)

    # Contradictory --review and --no-auto-review returns exit code 2.
    assert cli.main(["next", "--review", "--no-auto-review"]) == 2
    assert "cannot be used together" in capsys.readouterr().err


def test_desk_queue_empty_on_auto_review_falls_back_to_curate_lease(fake, tmp_path):
    put_key()
    papers_root = tmp_path / "papers"
    _seed_backlog(papers_root, 4)

    def route():
        if fake.requests[-1]["body"].get("kind") == "review":
            return (404, {"error": "queue_empty"})
        return (200, good_next())

    fake.routes["/v1/next"] = route
    leases = [desk_client.next_lease(_args(tmp_path)) for _ in range(4)]
    assert all(l["exit_code"] == 0 and l["mode"] == "curate" for l in leases)
    assert leases[3]["reason"] == "review_queue_empty"
    assert [r["body"]["kind"] for r in fake.requests] == ["any", "any", "any", "review", "paper"]


def test_cli_output_and_json_mode(fake, tmp_path, capsys):
    put_key()
    papers_root = tmp_path / "papers"
    _seed_backlog(papers_root, 4)
    _install_routing_desk(fake, review_paper="PMC8000001")

    for i in range(3):
        assert cli.main(["next", "--login", "reviewer1", "--papers-root", str(papers_root)]) == 0
        out, _ = lines(capsys)
        assert out[0] == f"desk suggests {PAPER}"

    # 4th call triggers auto-balanced review with clear instructions.
    assert cli.main(["next", "--login", "reviewer1", "--papers-root", str(papers_root)]) == 0
    out, _ = lines(capsys)
    text = "\n".join(out)
    assert out[0] == "desk suggests a review of PMC8000001"
    assert "auto-balanced review (backlog: 4 unreviewed eligible papers, threshold: 3)" in text
    assert "next step: a4b review-sample PMC8000001 --reviewer-id <your GitHub numeric id>" in text

    # --json mode outputs structured metadata cleanly on both curate and auto-balanced review.
    for _ in range(3):
        assert cli.main(["next", "--login", "reviewer1", "--papers-root", str(papers_root), "--json"]) == 0
        payload = json.loads(capsys.readouterr().out)
        assert payload["mode"] == "curate" and payload["kind"] == "paper" and payload["auto_balanced"] is False

    assert cli.main(["next", "--login", "reviewer1", "--papers-root", str(papers_root), "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["mode"] == "review"
    assert payload["kind"] == "review"
    assert payload["auto_balanced"] is True
    assert payload["paper"] == "PMC8000001"
    assert payload["backlog_count"] == 4
    assert payload["threshold"] == 3


def test_concurrent_next_lease_serializes_state_and_assigns_exact_four_reviews(monkeypatch, tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    import threading

    put_key()
    desk = _RoutingDesk(review_paper="PMC8000001")
    monkeypatch.setattr(desk_client, "DESK_ORIGIN", desk.origin)
    monkeypatch.setattr(desk_client, "_ALLOWED_SCHEMES", ("https", "http"))
    try:
        papers_root = tmp_path / "papers"
        _seed_backlog(papers_root, 4)

        barrier = threading.Barrier(8)

        def worker():
            barrier.wait()
            return [desk_client.next_lease(_args(tmp_path, login="Alice", contributor_id=None)) for _ in range(2)]

        with ThreadPoolExecutor(max_workers=8) as pool:
            nested = list(pool.map(lambda _: worker(), range(8)))
        results = [item for sub in nested for item in sub]

        assert len(results) == 16
        assert all(r["exit_code"] == 0 for r in results)
        reviews = [r for r in results if r["mode"] == "review" and r["auto_balanced"] is True]
        assert len(reviews) == 4

        state_path = desk_client._state_file()
        assert oct(state_path.stat().st_mode & 0o777) == "0o600"
        state_doc = json.loads(state_path.read_text(encoding="utf-8"))
        assert state_doc["auto_seq"]["alice"] == 16
        assert list(state_path.parent.glob("*.tmp")) == []
    finally:
        desk.close()


def test_state_file_permissions_and_fail_loud_read_state(tmp_path):
    state_path = desk_client._state_file()
    desk_client._write_state({"auto_seq": {"alice": 3}, "login": "alice"})
    assert oct(state_path.stat().st_mode & 0o777) == "0o600"

    # Loose permissions (0o644) must be rejected loudly without resetting state.
    state_path.chmod(0o644)
    with pytest.raises(desk_client.DeskUnavailable, match="private regular file"):
        desk_client._read_state()

    # Unreadable permissions (0o000) must fail loudly without wiping auto_seq.
    state_path.chmod(0)
    try:
        with pytest.raises(desk_client.DeskUnavailable, match="could not be read"):
            desk_client._read_state()
    finally:
        state_path.chmod(0o600)
    assert desk_client._read_state() == {"auto_seq": {"alice": 3}, "login": "alice"}

    # Symlinked state file or lock file is refused without touching target.
    target = tmp_path / "target.txt"
    target.write_text("untouched", encoding="utf-8")
    state_path.unlink()
    state_path.symlink_to(target)
    with pytest.raises(desk_client.DeskUnavailable, match="private regular file"):
        desk_client._read_state()
    with pytest.raises(desk_client.DeskUnavailable, match="private regular file"):
        desk_client._write_state({"auto_seq": {}, "login": None})
    assert target.read_text(encoding="utf-8") == "untouched"


def test_json_stdout_purity_on_state_error_and_explicit_review_error(fake, monkeypatch, tmp_path, capsys):
    papers_root = tmp_path / "papers"
    papers_root.mkdir(exist_ok=True)
    monkeypatch.setattr(cli, "search", lambda *a, **k: {"upstream": {}, "papers": []})
    monkeypatch.setattr(cli, "upstream_notes", lambda state: [])
    monkeypatch.setattr(cli, "published_preprints_note", lambda result: None)
    monkeypatch.setattr(cli, "render_from_file", lambda result: "")
    monkeypatch.setattr(cli, "render", lambda result: "")

    # Symlinked desk_state.json -> state_error fallback writes notice to stderr, leaving stdout pure JSON.
    state_path = desk_client._state_file()
    state_path.parent.mkdir(parents=True, exist_ok=True)
    target = tmp_path / "outside.json"
    target.write_text("{}", encoding="utf-8")
    state_path.symlink_to(target)

    rc = cli.main(["next", "--papers-root", str(papers_root), "--json"])
    assert rc == 0
    captured = capsys.readouterr()
    assert "private regular file" in captured.err
    parsed = json.loads(captured.out)
    assert isinstance(parsed, dict)

    # Explicit --review --json on queue_empty emits clean JSON error payload on stdout.
    state_path.unlink()
    put_key()
    fake.routes["/v1/next"] = (404, {"error": "queue_empty"})
    rc_rev = cli.main(["next", "--review", "--papers-root", str(papers_root), "--json"])
    assert rc_rev == 1
    rev_out = json.loads(capsys.readouterr().out)
    assert rev_out["exit_code"] == 1
    assert rev_out["mode"] == "review"
    assert rev_out["reason"] == "queue_empty"


def test_feed_strict_open_access_reuse_and_retracted_rerun_and_metadata_polish(fake, tmp_path, monkeypatch, capsys):
    papers_root = tmp_path / "papers"
    # Entry with missing access_status must be excluded by desk_feed.review_tasks, and retracted rerun excluded.
    missing_access = papers_root / "PMC8400" / "PMC8400001"
    (missing_access / "reviews").mkdir(parents=True)
    (missing_access / "paper.yaml").write_text(
        yaml.safe_dump({"paper_id": "PMC8400001", "title": "No access", "provenance": {"contributor": "ann"}}),
        encoding="utf-8",
    )
    (missing_access / "claims.yaml").write_text("claims: [{claim_id: PMC8400001.c01}]\n", encoding="utf-8")
    retracted_data = papers_root / "PMC8400" / "PMC8400002"
    (retracted_data / "reviews").mkdir(parents=True)
    (retracted_data / "paper.yaml").write_text(
        yaml.safe_dump(
            {
                "paper_id": "PMC8400002",
                "title": "Retracted data",
                "access_status": "open_access_reuse",
                "retracted": True,
                "provenance": {"contributor": "ann"},
            }
        ),
        encoding="utf-8",
    )
    (retracted_data / "data.yaml").write_text(yaml.safe_dump({"provenance": {"contributor": "ann"}}), encoding="utf-8")

    monkeypatch.setattr(desk_feed, "merge_times", lambda r, name="paper.yaml": {p.parent.name: 1_800_000_000 + i for i, p in enumerate(sorted(r.rglob(name)))})
    monkeypatch.setattr(desk_feed, "merge_commits", lambda r, name="paper.yaml": {p.parent.name: "a" * 40 for p in sorted(r.rglob(name))})
    monkeypatch.setattr(desk_feed, "bound_commits", lambda r, name="paper.yaml": desk_feed.merge_commits(r, name))
    monkeypatch.setattr(desk_feed, "review_sampled", lambda paper, position, commit: True)
    monkeypatch.setattr(desk_feed, "rerun_sampled", lambda paper, position, commit: True)
    rows, counts = desk_feed.review_tasks(papers_root)
    feed_err = capsys.readouterr().err
    assert rows == {}
    assert counts["excluded"] == 2
    assert counts["reruns_excluded"] == 1
    assert "PMC8400001: access_status None is not review-eligible" in feed_err
    assert "no rerun task for PMC8400002: paper is retracted" in feed_err

    # Explicit --no-auto-review skips desk_state.json completely; auto calls persist login for self-review exclusion.
    put_key()
    _seed_backlog(papers_root, 3, contributor="alice", contributor_id=111)
    _write_merged_paper(papers_root, "PMC8500001", title="Longevity intervention", contributor="bob", contributor_id=222, mtime=100)
    _write_merged_paper(papers_root, "PMC8500002", title="Lifespan extension", contributor="carol", contributor_id=333, mtime=200)
    _install_routing_desk(fake, review_paper="PMC8500002")

    assert desk_client.next_lease(_args(tmp_path, login="alice", contributor_id=None, no_auto_review=True))["exit_code"] == 0
    assert not desk_client._state_file().exists()

    # Explicit --rerun reports reason="explicit_rerun" without touching state.
    fake.routes["/v1/next"] = (
        200,
        {
            "kind": "rerun",
            "paper": "PMC8500001",
            "title": "Rerun paper",
            "lease_id": LEASE,
            "expires_at": FAR,
            "beat_every": 1800,
            "max_until": FAR + 1,
        },
    )
    rerun_res = desk_client.next_lease(_args(tmp_path, rerun=True, login=None, contributor_id=None))
    assert rerun_res["mode"] == "rerun" and rerun_res["reason"] == "explicit_rerun"
    assert not desk_client._state_file().exists()

    # First auto call with --login persists login; 4 auto calls remember login=="alice" and pick PMC8500002 (topic_matched=True).
    _install_routing_desk(fake, review_paper="PMC8500002")
    first = desk_client.next_lease(_args(tmp_path, set="ageing", login="alice", contributor_id=None))
    assert first["exit_code"] == 0 and desk_client._read_state()["login"] == "alice"
    leases = [first] + [desk_client.next_lease(_args(tmp_path, set="ageing", login=None, contributor_id=None)) for _ in range(3)]
    assert leases[3]["mode"] == "review"
    assert leases[3]["paper"] == "PMC8500002"
    assert leases[3]["topic_matched"] is True


def test_granted_lease_never_lost_on_unwritable_state_or_enospc(fake, monkeypatch, tmp_path, capsys):
    import errno as _errno

    put_key()
    _install_routing_desk(fake, review_paper="PMC8000001")
    papers_root = tmp_path / "papers"
    _seed_backlog(papers_root, 3)

    # Variant A: read-only config dir with pre-existing lock file -> still grants & prints lease cleanly, never lost.
    state_path = desk_client._state_file()
    lock_path = state_path.with_name(f"{state_path.name}.lock")
    lock_path.touch()
    lock_path.chmod(0o600)
    cfg = state_path.parent
    cfg.chmod(0o500)
    try:
        rc = desk_client.next_paper(_args(tmp_path, login="tester1"), lambda: 0)
        assert rc == 0
        captured = capsys.readouterr()
        assert LEASE in captured.out
        assert "could not be written" in captured.err
        assert "/v1/release" not in fake.paths()
    finally:
        cfg.chmod(0o700)

    # Variant B: os.fsync fails with ENOSPC -> granted leases across 4 calls are never lost or orphaned.
    real_fsync = os.fsync

    def full_fsync(fd):
        raise OSError(_errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(os, "fsync", full_fsync)
    try:
        for _ in range(4):
            rc = desk_client.next_paper(_args(tmp_path, login="tester1"), lambda: 0)
            assert rc == 0
            out_err = capsys.readouterr()
            assert LEASE in out_err.out
            assert "could not be written" in out_err.err
        assert "/v1/release" not in fake.paths()
    finally:
        monkeypatch.setattr(os, "fsync", real_fsync)


def test_json_stdout_valid_on_all_exit2_and_fallback_errors(fake, monkeypatch, tmp_path, capsys):
    from a4b import paper_search

    papers_root = tmp_path / "papers"
    papers_root.mkdir(exist_ok=True)
    bad_invocations = [
        ["next", "--papers-root", str(papers_root), "--auto-review-threshold", "0", "--json"],
        ["next", "--papers-root", str(papers_root), "--review", "--no-auto-review", "--json"],
        ["next", "--papers-root", str(papers_root), "--review", "--paper", "PMC123456", "--json"],
        ["next", "--papers-root", str(papers_root), "--paper", "BADID", "--json"],
        ["next", "--papers-root", str(papers_root), "--set", "no-such-set", "--json"],
    ]
    for argv in bad_invocations:
        rc = cli.main(argv)
        assert rc == 2
        cap = capsys.readouterr()
        parsed = json.loads(cap.out)
        assert parsed["exit_code"] == 2
        assert parsed["error"]

    put_key()
    fake.routes["/v1/next"] = (503, {"error": "down"})
    monkeypatch.setattr(cli, "search", lambda *a, **k: (_ for _ in ()).throw(paper_search.SearchError("upstream down")))
    rc_fb = cli.main(["next", "--papers-root", str(papers_root), "--json"])
    assert rc_fb == 2
    cap_fb = capsys.readouterr()
    parsed_fb = json.loads(cap_fb.out)
    assert parsed_fb["exit_code"] == 2
    assert parsed_fb["fallback_used"] is True
    assert parsed_fb["error"]


def test_readonly_config_allows_auto_and_all_explicit_paths(fake, tmp_path, capsys):
    put_key()
    _install_routing_desk(fake)
    papers_root = tmp_path / "papers"
    papers_root.mkdir(exist_ok=True)
    cfg = desk_client._state_file().parent
    cfg.chmod(0o500)
    try:
        for extra in (
            {},
            {"paper": "PMC9000001"},
            {"review": True},
            {"no_auto_review": True},
        ):
            before = len(fake.requests)
            assert desk_client.next_paper(_args(tmp_path, **extra), lambda: 0) == 0
            assert len(fake.requests) == before + 1
            capsys.readouterr()
        assert not (cfg / "desk_state.json").exists()
        assert not (cfg / "desk_state.json.lock").exists()
    finally:
        cfg.chmod(0o700)


def test_corrupt_state_lock_timeout_release_and_hardlink(fake, monkeypatch, tmp_path, capsys):
    import fcntl as _fcntl

    # Corrupt / non-dict JSON raises DeskUnavailable; bad field types warn on stderr.
    state_path = desk_client._state_file()
    state_path.parent.mkdir(parents=True, exist_ok=True)
    for bad in ('{"auto_seq": {"a": ', "\x00\x01garbage", "[1, 2, 3]"):
        state_path.write_text(bad, encoding="utf-8")
        state_path.chmod(0o600)
        with pytest.raises(desk_client.DeskUnavailable, match="corrupt"):
            desk_client._read_state()

    state_path.write_text('{"auto_seq": {"ok": 1, "bad": "x"}, "login": "bad login!"}', encoding="utf-8")
    state_path.chmod(0o600)
    parsed = desk_client._read_state()
    assert parsed == {"auto_seq": {"ok": 1}, "login": None}
    assert "warning:" in capsys.readouterr().err
    state_path.unlink()

    # Hard-linked lock file is rejected BEFORE fchmod so linked target mode stays untouched.
    lock_path = state_path.with_name(f"{state_path.name}.lock")
    tool = tmp_path / "tool.sh"
    tool.write_text("#!/bin/sh\necho hi\n", encoding="utf-8")
    tool.chmod(0o755)
    os.link(tool, lock_path)
    with pytest.raises(desk_client.DeskUnavailable, match="hard-linked"):
        with desk_client._state_lock():
            pass
    assert oct(tool.stat().st_mode & 0o777) == "0o755"
    lock_path.unlink()

    # Held lock times out loudly under bounded timeout, while explicit paths do not wait for the lock.
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        _fcntl.flock(fd, _fcntl.LOCK_EX | _fcntl.LOCK_NB)
        with pytest.raises(desk_client.DeskUnavailable, match="timed out"):
            with desk_client._state_lock(timeout=0.05):
                pass
        put_key()
        _install_routing_desk(fake)
        for extra in ({"paper": "PMC9000001"}, {"review": True}, {"no_auto_review": True}):
            res = desk_client.next_lease(_args(tmp_path, **extra))
            assert res["exit_code"] == 0
    finally:
        _fcntl.flock(fd, _fcntl.LOCK_UN)
        os.close(fd)

    # State lock is NOT held during outbound desk network calls.
    papers_root = tmp_path / "papers"
    _seed_backlog(papers_root, 3)
    real_call = desk_client._call
    lock_free_during_call: list[bool] = []

    def spy_call(path, body, key):
        probe_fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            try:
                _fcntl.flock(probe_fd, _fcntl.LOCK_EX | _fcntl.LOCK_NB)
                lock_free_during_call.append(True)
                _fcntl.flock(probe_fd, _fcntl.LOCK_UN)
            except BlockingIOError:
                lock_free_during_call.append(False)
        finally:
            os.close(probe_fd)
        return real_call(path, body, key)

    monkeypatch.setattr(desk_client, "_call", spy_call)
    res = desk_client.next_lease(_args(tmp_path))
    assert res["exit_code"] == 0
    assert lock_free_during_call == [True]


def test_unsearchable_key_dir_and_unreadable_or_corrupt_state_fallback(fake, monkeypatch, tmp_path, capsys):
    papers_root = tmp_path / "papers"
    _seed_backlog(papers_root, 4)

    # Unsearchable config dir (0o000) must not crash with PermissionError in auto mode (plain or --json).
    put_key()
    _install_routing_desk(fake)
    monkeypatch.setattr(cli, "search", lambda *a, **k: {"upstream": {}, "papers": []})
    monkeypatch.setattr(cli, "upstream_notes", lambda state: [])
    monkeypatch.setattr(cli, "published_preprints_note", lambda result: None)
    monkeypatch.setattr(cli, "render_from_file", lambda result: "")
    monkeypatch.setattr(cli, "render", lambda result: "")

    cfg = desk_client._state_file().parent
    cfg.chmod(0o000)
    try:
        rc_plain = cli.main(["next", "--papers-root", str(papers_root)])
        cap_plain = capsys.readouterr()
        assert rc_plain == 0
        assert "Traceback" not in cap_plain.err
        assert "desk key file could not be read" in cap_plain.out

        rc_json = cli.main(["next", "--papers-root", str(papers_root), "--json"])
        cap_json = capsys.readouterr()
        assert rc_json == 0
        assert isinstance(json.loads(cap_json.out), dict)
        assert "desk key file could not be read" in cap_json.err
    finally:
        cfg.chmod(0o700)

    # Unreadable (0o000), corrupt, and loose (0o644) state files still ask desk kind='any' (never 'review'/'paper'),
    # warn with fix hint on stderr, and never follow/touch lock symlink targets.
    state_path = desk_client._state_file()
    for label, text, mode, hint in (
        ("unreadable", '{"auto_seq": {}, "login": null}', 0o000, "delete it to reset"),
        ("corrupt", "{bad json", 0o600, "delete it to reset"),
        ("loose", '{"auto_seq": {}, "login": null}', 0o644, "chmod 600"),
    ):
        state_path.write_text(text, encoding="utf-8")
        state_path.chmod(mode)
        # Pre-seed enough calls conceptually; broken state must ask kind='any' even on turn 4 with >= threshold.
        before = len(fake.requests)
        try:
            res = desk_client.next_lease(_args(tmp_path))
        finally:
            state_path.chmod(0o600)
        err = capsys.readouterr().err
        assert res["exit_code"] == 0, label
        assert res["mode"] == "curate", label
        assert res["reason"] == "state_error", label
        assert hint in err, label
        assert fake.requests[before]["body"] == {"set": "starter", "kind": "any"}, label
    state_path.unlink()

    # Symlinked lock file is refused without modifying symlink target and warns on stderr.
    lock_target = tmp_path / "lock_target.txt"
    lock_target.write_text("untouched", encoding="utf-8")
    lock_path = state_path.with_name(f"{state_path.name}.lock")
    lock_path.unlink(missing_ok=True)
    lock_path.symlink_to(lock_target)
    before = len(fake.requests)
    res_lock = desk_client.next_lease(_args(tmp_path))
    err_lock = capsys.readouterr().err
    assert res_lock["exit_code"] == 0
    assert lock_target.read_text(encoding="utf-8") == "untouched"
    assert "state" in err_lock
    assert fake.requests[before]["body"] == {"set": "starter", "kind": "any"}
    lock_path.unlink()

    unsearchable = tmp_path / "unsearchable_sym"
    unsearchable.mkdir(mode=0o700)
    unsearchable_target = unsearchable / "desk_state.json"
    unsearchable.chmod(0o000)
    try:
        with pytest.raises(desk_client.DeskUnavailable, match="could not be checked"):
            desk_client._check_not_symlink(
                unsearchable_target,
                message="is symlink",
                err_message="could not be checked",
            )
    finally:
        unsearchable.chmod(0o700)


def test_rollback_cas_retracted_review_and_multiprocess_cadence(fake, monkeypatch, tmp_path, capsys):
    import subprocess
    import sys

    put_key()
    papers_root = tmp_path / "papers"
    _seed_backlog(papers_root, 4, contributor="bob", contributor_id=202)
    state_path = desk_client._state_file()

    # Below threshold with DESK_ORIGIN still advances auto_seq so prior turns count once backlog grows.
    small_root = tmp_path / "small_papers"
    _seed_backlog(small_root, 1, contributor="bob", contributor_id=202)
    _install_routing_desk(fake)
    assert desk_client.next_lease(_args(small_root, papers_root=str(small_root)))["exit_code"] == 0
    assert desk_client._read_state()["auto_seq"]["id:999"] == 1
    state_path.unlink()

    # Rollback on desk 503 restores prev_val (and deletes key when prev_val is None).
    fake.routes["/v1/next"] = (503, {"error": "down"})
    fail1 = desk_client.next_lease(_args(tmp_path), fallback=lambda: 0)
    assert fail1["fallback_used"] is True
    assert "id:999" not in desk_client._read_state()["auto_seq"]

    # Advance to seq=1, then simulate 2 -> 1 rollback on local_check block (with /v1/release verified).
    _install_routing_desk(fake)
    assert desk_client.next_lease(_args(tmp_path))["exit_code"] == 0
    assert desk_client._read_state()["auto_seq"]["id:999"] == 1
    fake.routes["/v1/next"] = (200, good_next(paper="PMC8000001"))  # already merged locally -> _local_check blocks
    fake.routes["/v1/release"] = (200, {"ok": True})
    blocked = desk_client.next_lease(_args(tmp_path), fallback=lambda: 0)
    assert blocked["reason"] == "local_check_blocked"
    assert "/v1/release" in fake.paths()
    assert desk_client._read_state()["auto_seq"]["id:999"] == 1

    # CAS rollback must NOT overwrite a newer claim made by another writer, and logs a diagnostic note.
    desk_client._write_state({"auto_seq": {"id:999": 3}, "login": "reviewer1"})
    desk_client._rollback_claimed_seq(("id:999", 2, 1))
    assert desk_client._read_state()["auto_seq"]["id:999"] == 3
    assert "skipping rollback" in capsys.readouterr().err

    # Local-only fallback failure rolls back claimed seq.
    saved_origin = desk_client.DESK_ORIGIN
    monkeypatch.setattr(desk_client, "DESK_ORIGIN", "")
    desk_client._write_state({"auto_seq": {"id:999": 1}, "login": "reviewer1"})
    out_local_fail = desk_client.next_lease(_args(tmp_path), fallback=lambda: 2)
    assert out_local_fail["exit_code"] == 2
    assert desk_client._read_state()["auto_seq"]["id:999"] == 1
    monkeypatch.setattr(desk_client, "DESK_ORIGIN", saved_origin)

    # Desk returning a retracted open_access_reuse review OR unreadable paper.yaml is rejected & given back.
    retracted_id = "PMC8000088"
    _write_merged_paper(papers_root, retracted_id, contributor="bob", contributor_id=202, retracted=True)
    _install_routing_desk(fake, review_paper=retracted_id)
    fake.routes["/v1/release"] = (200, {"ok": True})
    desk_client._write_state({"auto_seq": {"id:999": 3}, "login": "reviewer1"})
    after_retracted = desk_client.next_lease(_args(tmp_path))
    assert after_retracted["exit_code"] == 0
    assert after_retracted["mode"] == "curate"
    assert after_retracted["reason"] == "review_ineligible_fallback"
    assert fake.paths()[-2:] == ["/v1/release", "/v1/next"]

    corrupt_root = tmp_path / "corrupt_papers"
    corrupt_paper_dir = corrupt_root / "PMC8000" / "PMC8000089"
    (corrupt_paper_dir / "reviews").mkdir(parents=True)
    (corrupt_paper_dir / "paper.yaml").write_text(": [unclosed", encoding="utf-8")
    assert desk_client._paper_ineligible_reason("PMC8000089", corrupt_root, "reviewer1", 999) == "its paper.yaml cannot be read"

    # Multi-process cadence across 4 separate processes x 2 calls = 8 turns (2 auto-reviews).
    state_path.unlink()
    mp_desk = _RoutingDesk(review_paper="PMC8000001")
    child_code = (
        "import json, sys; from types import SimpleNamespace; from pathlib import Path; "
        "from a4b import desk_client, paper_search; "
        "paper_search._page = lambda *a, **k: {'resultList': {'result': [{'pmcid': 'PMC9000001', 'license': 'cc by', 'title': 'T'}]}}; "
        "paper_search._github = lambda *a, **k: (_ for _ in ()).throw(AssertionError('unexpected github call')); "
        "paper_search._Upstream = type('Upstream', (), {'state': {'status': 'offline'}, 'status': staticmethod(lambda p: 'open')}); "
        "desk_client.DESK_ORIGIN = sys.argv[1]; "
        "desk_client._ALLOWED_SCHEMES = ('https', 'http'); "
        "desk_client.KEY_FILE = Path(sys.argv[2]); "
        "desk_client.STATE_FILE = Path(sys.argv[2]).with_name('desk_state.json'); "
        "a = SimpleNamespace(set='starter', paper=None, login='reviewer1', contributor_id=999, "
        "papers_root=sys.argv[3], review=False, rerun=False, no_auto_review=False, "
        "auto_review_threshold=None, json=False); "
        "r1 = desk_client.next_lease(a); r2 = desk_client.next_lease(a); "
        "assert r1['exit_code'] == 0 and r2['exit_code'] == 0; "
        "print(json.dumps([r1['mode'], r2['mode']]))"
    )
    key_path = str(desk_client._key_file())
    modes = []
    try:
        for _ in range(4):
            proc = subprocess.run(
                [sys.executable, "-c", child_code, mp_desk.origin, key_path, str(papers_root)],
                capture_output=True,
                text=True,
                check=False,
            )
            assert proc.returncode == 0, proc.stderr
            assert proc.stderr == "", proc.stderr
            modes.extend(json.loads(proc.stdout.strip().splitlines()[-1]))
    finally:
        mp_desk.close()
    assert len(modes) == 8
    assert modes.count("review") == 2
    assert desk_client._read_state()["auto_seq"]["id:999"] == 8


def test_default_state_lock_timeout_falls_back_to_any(fake, tmp_path, capsys):
    import fcntl as _fcntl
    import threading

    put_key()
    _install_routing_desk(fake, review_paper="PMC8000001")
    papers_root = tmp_path / "papers"
    _seed_backlog(papers_root, 4, contributor="bob", contributor_id=202)
    state_path = desk_client._state_file()
    desk_client._write_state({"auto_seq": {"id:999": 3}, "login": "reviewer1"})
    lock_path = state_path.with_name(f"{state_path.name}.lock")

    acquired = threading.Event()
    release_ev = threading.Event()

    def hold_lock() -> None:
        fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            _fcntl.flock(fd, _fcntl.LOCK_EX)
            acquired.set()
            release_ev.wait(timeout=4.0)
        finally:
            try:
                _fcntl.flock(fd, _fcntl.LOCK_UN)
            finally:
                os.close(fd)

    holder = threading.Thread(target=hold_lock, daemon=True)
    holder.start()
    try:
        assert acquired.wait(timeout=5.0)
        res = desk_client.next_lease(_args(tmp_path))
    finally:
        release_ev.set()
        holder.join(timeout=5.0)

    err = capsys.readouterr().err
    assert res["exit_code"] == 0
    assert res["mode"] == "curate"
    assert res["reason"] == "state_error"
    assert "timed out" in err
    assert fake.requests[-1]["body"] == {"set": "starter", "kind": "any"}


def test_state_write_failure_on_review_or_zero_candidate_turn_asks_any(fake, tmp_path, capsys):
    put_key()
    _install_routing_desk(fake, review_paper="PMC8000001")
    state_path = desk_client._state_file()
    lock_path = state_path.with_name(f"{state_path.name}.lock")
    lock_path.touch()
    lock_path.chmod(0o600)
    cfg = state_path.parent

    # Turn 4 with eligible candidates computes should_review=True before _write_state fails;
    # the DeskUnavailable handler must clear should_review and ask kind='any' (not 'review').
    eligible_root = tmp_path / "eligible_papers"
    _seed_backlog(eligible_root, 4, contributor="bob", contributor_id=202)
    desk_client._write_state({"auto_seq": {"id:999": 3}, "login": "reviewer1"})
    cfg.chmod(0o500)
    try:
        res_review_turn = desk_client.next_lease(_args(tmp_path, papers_root=str(eligible_root)))
    finally:
        cfg.chmod(0o700)
    err_review = capsys.readouterr().err
    assert res_review_turn["exit_code"] == 0
    assert res_review_turn["mode"] == "curate"
    assert res_review_turn["reason"] == "state_error"
    assert "could not be written" in err_review
    assert fake.requests[-1]["body"] == {"set": "starter", "kind": "any"}

    # Backlog >= threshold with 0 eligible candidates for the actor also asks kind='any' (not 'paper')
    # when the state write fails during the second lock.
    self_only_root = tmp_path / "self_only_papers"
    _seed_backlog(self_only_root, 4, contributor="reviewer1", contributor_id=999)
    desk_client._write_state({"auto_seq": {"id:999": 1}, "login": "reviewer1"})
    cfg.chmod(0o500)
    try:
        res_no_cand = desk_client.next_lease(_args(tmp_path, papers_root=str(self_only_root)))
    finally:
        cfg.chmod(0o700)
    err_no_cand = capsys.readouterr().err
    assert res_no_cand["exit_code"] == 0
    assert res_no_cand["mode"] == "curate"
    assert res_no_cand["reason"] == "state_error"
    assert "could not be written" in err_no_cand
    assert fake.requests[-1]["body"] == {"set": "starter", "kind": "any"}

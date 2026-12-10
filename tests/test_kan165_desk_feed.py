"""KAN-165 part 3: the feed script. Every network call is replaced; a test fails if one gets through."""

from pathlib import Path
from datetime import date, datetime, timedelta, timezone
import json
import os
import hashlib
import socket
import subprocess
import urllib.error
import urllib.request

import pytest
import yaml

from a4b import desk_feed, paper_search
from a4b.desk_feed import FeedError
from a4b.paper_search import SearchError

REAL_CLAIMS_TIMES = desk_feed.claims_times
REAL_REVIEW_TIMES = desk_feed.review_times
REAL_MERGE_TIMES = desk_feed.merge_times
REAL_MERGE_COMMITS = desk_feed.merge_commits
REAL_FILED_COMMITS = desk_feed.filed_commits
REAL_PR_AUTHOR = desk_feed.merged_pr_author
REAL_AUTHOR_ID = lambda commit: (found := REAL_PR_AUTHOR(commit)) and found.id
REAL_BOUND_COMMITS = desk_feed.bound_commits
TODAY = date(2026, 12, 5)
NOW = datetime(2026, 12, 5, 12, tzinfo=timezone.utc)
SETS = {"alpha": {"query": "qa", "description": "d"}, "beta": {"query": "qb", "description": "d"}}


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    def refuse(*a, **k):
        raise AssertionError("a test reached the network")
    monkeypatch.setattr(socket, "create_connection", refuse)
    monkeypatch.setattr(urllib.request.OpenerDirector, "open", refuse)
    monkeypatch.setattr(desk_feed, "_today", lambda: TODAY)
    monkeypatch.setattr(desk_feed, "_now", lambda: NOW)
    monkeypatch.setattr(desk_feed, "merge_times", lambda root, name="paper.yaml": {p.parent.name: 1_800_000_000 + i for i, p in enumerate(sorted(root.rglob(name)))})
    monkeypatch.setattr(desk_feed, "merge_commits", lambda root, name="paper.yaml": {
        p.parent.name: ("a" if name == "paper.yaml" else "b") + f"{int(p.parent.name[3:]):039x}" for p in sorted(root.rglob(name))})
    monkeypatch.setattr(desk_feed, "bound_commits", lambda root, name="paper.yaml": desk_feed.merge_commits(root, name))
    monkeypatch.setattr(desk_feed, "filed_commits", lambda root: {
        (f.parent.parent.name, f.parent.name, f.stem.lower()): "c" + f"{sum(map(ord, f.stem.lower())):039x}"
        for f in sorted(root.rglob("*.yaml")) if f.parent.name in ("reviews", "reproductions")})
    monkeypatch.setattr(desk_feed, "merged_pr_author", fake_author_id)
    monkeypatch.setattr(desk_feed, "claims_times", lambda root, papers=None: {})
    monkeypatch.setattr(desk_feed, "review_times", lambda root: {
        (f.parent.parent.name, f.stem.lower()): 1_800_000_000 for f in sorted(root.rglob("*.yaml")) if f.parent.name == "reviews"})


def fake_author_id(commit):
    """Paper commits start with a, data commits with b, filed-file commits with c: the id is a fixed function of them,
    and every data commit is authored by account 5, the data contributor id the tests write."""
    return 5 if commit[0] == "b" else int(commit[1:], 16) + {"a": 100, "c": 0}[commit[0]]


def topics_file(tmp_path, topics):
    path = tmp_path / "topics.yaml"
    path.write_text(yaml.safe_dump({"topics": topics}))
    return path


def topic(**over):
    return {"id": "t1", "label": "Priority topic (test)", "query": "qt", "expires": TODAY + timedelta(days=10), **over}


def pmc(n, title=None):
    return {"pmcid": f"PMC{n}", "title": title or f"Title {n}", "status": "open"}


def fake_search(monkeypatch, results):
    calls = []

    def search(query, limit, papers_root, **kw):
        calls.append((query, limit, kw))
        rows = [dict(r) for r in results.get(query, [])]
        return {"papers": rows, "hit_count": len(rows)}

    monkeypatch.setattr(paper_search, "search", search)
    return calls


def fake_github(monkeypatch, pulls=(), pull_by_number=None):
    asked = []

    def github(path):
        asked.append(path)
        if path.startswith("pulls?"):
            page = int(path.rsplit("page=", 1)[1])
            return list(pulls)[(page - 1) * 100: page * 100]
        return (pull_by_number or {})[int(path.split("/")[1])]

    monkeypatch.setattr(paper_search, "_github", github)
    return asked


class FakeDesk:
    """The Worker's feed route, in memory."""

    def __init__(self):
        self.papers, self.leases, self.reviews, self.requests = {}, {}, {}, []
        self.review_leases = set()

    def post(self, body):
        self.requests.append(body)
        op = body["op"]
        if op == "papers":
            rows = sorted(r for r in self.papers if r > body["after"] and self.papers[r]["state"] == "queued")[:480]
            return {"papers": [{"paper": p, **{k: self.papers[p].get(k) for k in ("title", "lane", "topic", "set", "rank")}} for p in rows],
                    "more": len(rows) == 480}
        if op == "reviews":
            rows = sorted(k for k in self.reviews if f"{k[0]}:{k[1]}" > body["after"] and self.reviews[k]["state"] == "queued")[:480]
            return {"reviews": [{"paper": p, "task": t, **{k: self.reviews[(p, t)][k] for k in ("title", "contributor", "login", "merged_at", "slots", "filed", "filed_ids", "bound")}}
                                for p, t in rows], "more": len(rows) == 480}
        if op == "leases":
            rows = sorted(pr for pr in self.leases if pr > body["after"])[:480]
            return {"leases": [{"pr": pr, "paper": self.leases[pr]} for pr in rows], "more": len(rows) == 480}
        assert len(sum((v for k, v in body.items() if k != "op"), [])) <= 480
        changed = {"upserted": 0, "done": 0, "removed": 0, "returned": 0, "review_upserted": 0, "review_done": 0, "review_removed": 0}
        for r in body.get("review_remove", []):
            key = (r["paper"], r["task"])
            if key in self.reviews and self.reviews[key]["state"] == "queued" and key not in self.review_leases:
                del self.reviews[key]
                changed["review_removed"] += 1
        for r in body.get("review_done", []):
            key = (r["paper"], r["task"])
            if key in self.reviews and self.reviews[key]["state"] == "queued":
                self.reviews[key]["state"] = "done"
                changed["review_done"] += 1
        for r in body.get("review_upsert", []):
            key = (r["paper"], r["task"])
            new = {k: r[k] for k in ("title", "contributor", "login", "merged_at", "slots", "filed", "filed_ids", "bound")} | {"state": "queued"}
            if key not in self.reviews or (self.reviews[key]["state"] == "queued" and self.reviews[key] != new):
                self.reviews[key] = new
                changed["review_upserted"] += 1
        for p in body.get("done", []):
            self.leases = {pr: q for pr, q in self.leases.items() if q != p}
            if p in self.papers and self.papers[p]["state"] == "queued":
                self.papers[p]["state"] = "done"
                changed["done"] += 1
        for pr in body.get("return_prs", []):
            changed["returned"] += self.leases.pop(pr, None) is not None
        for p in body.get("remove", []):
            if p in self.papers and self.papers[p]["state"] == "queued" and p not in self.leases.values():
                del self.papers[p]
                changed["removed"] += 1
        for r in body.get("upsert", []):
            new = {"title": r["title"], "lane": r["lane"], "topic": r.get("topic"), "set": r.get("set"), "rank": r["rank"], "state": "queued"}
            old = self.papers.get(r["paper"])
            if old is None or (old["state"] == "queued" and {k: old[k] for k in new} != new):
                self.papers[r["paper"]] = new
                changed["upserted"] += 1
        return {"ok": True, "changed": changed}


def setup_run(monkeypatch, tmp_path, results, *, topics=(), pulls=(), merged=(), pull_by_number=None):
    monkeypatch.setattr(paper_search, "load_sets", lambda: SETS)
    fake_search(monkeypatch, results)
    asked = fake_github(monkeypatch, pulls, pull_by_number)
    root = tmp_path / "papers"
    for n in merged:
        (root / f"PMC{n}").mkdir(parents=True)
        (root / f"PMC{n}" / "paper.yaml").write_text(f"paper_id: PMC{n}\n")
    root.mkdir(exist_ok=True)
    monkeypatch.setenv("DESK_ORIGIN", "https://desk.example")
    monkeypatch.setenv("DESK_FEED_SECRET", "s" * 40)
    desk = FakeDesk()
    monkeypatch.setattr(desk_feed.Desk, "post", lambda self, body: desk.post(body))
    return {"topics": topics_file(tmp_path, list(topics)), "root": root, "desk": desk, "asked": asked,
            "env": {"DESK_ORIGIN": "https://desk.example", "DESK_FEED_SECRET": "s" * 40}}


def go(ctx, dry_run=False, env=None):
    return desk_feed.run(ctx["topics"], ctx["root"], dry_run, ctx["env"] if env is None else env)


RESULTS = {"qa": [pmc(1), pmc(2), pmc(3)], "qb": [pmc(4), pmc(2), pmc(5)], "qt": [pmc(6), pmc(1), pmc(7)]}


class TestTopics:
    def test_the_committed_file_is_valid_and_has_no_topics(self):
        assert desk_feed.load_topics(desk_feed.TOPICS_FILE, TODAY) == ([], 0)

    def test_zero_topics_in_either_spelling(self, tmp_path):
        for text in ("topics: []\n", "topics:\n"):
            path = tmp_path / "t.yaml"
            path.write_text(text)
            assert desk_feed.load_topics(path, TODAY) == ([], 0)

    def test_active_and_expired_topics(self, tmp_path):
        path = topics_file(tmp_path, [topic(), topic(id="t2", expires=TODAY - timedelta(days=1)), topic(id="t3", expires=TODAY + timedelta(days=30))])
        active, expired = desk_feed.load_topics(path, TODAY)
        assert [t["id"] for t in active] == ["t1", "t3"] and expired == 1

    @pytest.mark.parametrize("bad", [
        topic(label="Bad <label>"), topic(label=""), topic(label="x" * 81), topic(id="bad id"), topic(id="x" * 41), topic(query="(open"),
        topic(query=" "), topic(expires="2026-12-20"), topic(expires=TODAY + timedelta(days=31)), {**topic(), "extra": 1}, {"id": "t1"},
    ])
    def test_a_malformed_topic_stops_the_feed(self, tmp_path, bad):
        with pytest.raises(FeedError):
            desk_feed.load_topics(topics_file(tmp_path, [bad]), TODAY)

    def test_duplicate_ids_too_many_topics_and_a_missing_file(self, tmp_path):
        with pytest.raises(FeedError, match="unique"):
            desk_feed.load_topics(topics_file(tmp_path, [topic(), topic()]), TODAY)
        with pytest.raises(FeedError, match="at most 5"):
            desk_feed.load_topics(topics_file(tmp_path, [topic(id=f"t{i}") for i in range(6)]), TODAY)
        with pytest.raises(FeedError, match="not found"):
            desk_feed.load_topics(tmp_path / "none.yaml", TODAY)


class TestQueue:
    def test_sources_interleave_and_the_first_source_keeps_a_shared_paper(self, monkeypatch, tmp_path):
        calls = fake_search(monkeypatch, RESULTS)
        queue, counts = desk_feed.build_queue(SETS, [{"id": "t1", "query": "qt"}], tmp_path, set())
        assert list(queue) == ["PMC1", "PMC4", "PMC6", "PMC2", "PMC5", "PMC7", "PMC3"]
        assert queue["PMC1"] == {"paper": "PMC1", "title": "Title 1", "lane": "general", "set": "alpha"}
        assert queue["PMC6"] == {"paper": "PMC6", "title": "Title 6", "lane": "sponsor", "topic": "t1"}
        assert queue["PMC2"]["set"] == "alpha" and queue["PMC4"]["set"] == "beta"
        assert counts["by_source"] == {"alpha": 3, "beta": 2, "t1": 2}
        assert [c[0] for c in calls] == ["qa", "qb", "qt"]
        assert all(c[1] == desk_feed.PER_SOURCE and c[2] == {"order": "relevance", "upstream": False} for c in calls)

    def test_merged_and_claimed_papers_are_left_out_and_bad_titles_are_named(self, monkeypatch, tmp_path, capsys):
        fake_search(monkeypatch, {"qa": [pmc(1), pmc(2), pmc(3, "bad\ntitle"), pmc(4, "x" * 301), pmc(5, " "), pmc(6, "‮")]})
        queue, counts = desk_feed.build_queue({"alpha": SETS["alpha"]}, [], tmp_path, {"PMC1"})
        assert list(queue) == ["PMC2", "PMC4"] and counts["skipped"] == 1 and counts["invalid"] == 3
        assert queue["PMC4"]["title"] == "x" * 200
        err = capsys.readouterr().err
        assert all(f"PMC{n}" in err for n in (3, 5, 6)) and "PMC4" not in err

    def test_titles_are_measured_in_utf16_units_and_sent_as_printable_ascii(self, monkeypatch, tmp_path, capsys):
        emoji = "a" * 290 + "\U0001F600" * 8
        fake_search(monkeypatch, {"qa": [pmc(1, emoji), pmc(2, "x" * 290 + "\U0001F600" * 5), pmc(3, "bad\ud800x"), pmc(4, "Caf\u00e9  au   lait"),
                                         pmc(5, "\u03b1\u03b2"), pmc(6)]})
        queue, counts = desk_feed.build_queue({"alpha": SETS["alpha"]}, [], tmp_path, set())
        assert list(queue) == ["PMC1", "PMC2", "PMC4", "PMC6"] and counts["invalid"] == 2
        assert queue["PMC4"]["title"] == "Caf au lait" and queue["PMC2"]["title"] == "x" * 200 and queue["PMC1"]["title"] == "a" * 200
        err = capsys.readouterr().err
        assert all(f"PMC{n}" in err for n in (3, 5)) and "PMC2" not in err and "PMC1" not in err
        assert desk_feed.title_problem("\ud800") and desk_feed.title_problem("a" * 3000) is None

    def test_a_source_that_returns_fewer_rows_than_expected_is_listed_as_short(self, monkeypatch, tmp_path):
        monkeypatch.setattr(paper_search, "search", lambda *a, **k: {"papers": [pmc(n) for n in range(1, 101)], "hit_count": 5000})
        queue, counts = desk_feed.build_queue({"alpha": SETS["alpha"]}, [], tmp_path, set())
        assert counts["short"] == {"alpha": (100, 200)} and len(queue) == 100
        monkeypatch.setattr(paper_search, "search", lambda *a, **k: {"papers": [pmc(n) for n in range(1, 101)], "hit_count": 100})
        assert desk_feed.build_queue({"alpha": SETS["alpha"]}, [], tmp_path, set())[1]["short"] == {}

    def test_non_open_rows_are_ignored(self, monkeypatch, tmp_path):
        fake_search(monkeypatch, {"qa": [{**pmc(1), "status": "entered"}, pmc(2)]})
        assert list(desk_feed.build_queue({"alpha": SETS["alpha"]}, [], tmp_path, set())[0]) == ["PMC2"]


class TestPlan:
    def queue(self, *ns):
        return {f"PMC{n}": {"paper": f"PMC{n}", "title": f"Title {n}", "lane": "general", "set": "alpha"} for n in ns}

    def held(self, n, rank, **over):
        return {"paper": f"PMC{n}", "title": f"Title {n}", "lane": "general", "topic": None, "set": "alpha", "rank": rank, **over}

    def test_only_new_or_changed_rows_are_sent_and_ranks_never_move(self):
        plan = desk_feed.plan_changes([self.held(1, 7), self.held(2, 3, title="Old"), self.held(3, 9)], [], set(), set())
        items, refusals = desk_feed.build_items(plan, self.queue(1, 2, 4, 5), [], {"alpha": 4}, set())
        assert refusals == []
        assert [(k, v["paper"], v["rank"]) for k, v in items if k == "upsert"] == [("upsert", "PMC2", 3), ("upsert", "PMC4", 10), ("upsert", "PMC5", 11)]
        assert [v for k, v in items if k == "remove"] == ["PMC3"]

    def test_a_merged_paper_goes_done_not_removed(self):
        plan = desk_feed.plan_changes([self.held(1, 1), self.held(2, 2)], [], {"PMC1"}, set())
        items, _ = desk_feed.build_items(plan, self.queue(2), [], {"alpha": 1}, set())
        assert items == [("done", "PMC1")]

    def test_a_paper_marked_done_is_not_upserted_in_the_same_run(self):
        plan = desk_feed.plan_changes([self.held(1, 1)], [], set(), set())
        plan["done"].add("PMC1")
        items, _ = desk_feed.build_items(plan, self.queue(1), [], {"alpha": 1}, set())
        assert items == [("done", "PMC1")]

    def test_leases_with_an_open_pull_request_are_left_alone(self):
        leases = [{"pr": 5, "paper": "PMC1"}, {"pr": 6, "paper": "PMC2"}, {"pr": 7, "paper": "PMC3"}]
        plan = desk_feed.plan_changes([self.held(n, n) for n in (1, 2, 3)], leases, {"PMC2"}, {5})
        assert plan["done"] == {"PMC2"} and plan["check"] == [{"pr": 7, "paper": "PMC3"}] and plan["leased"] == {"PMC1", "PMC2", "PMC3"}

    def test_closed_leases_are_checked_newest_first(self):
        leases = [{"pr": n, "paper": f"PMC{n}"} for n in (3, 9, 5)]
        assert [l["pr"] for l in desk_feed.plan_changes([], leases, set(), set())["check"]] == [9, 5, 3]

    def settle(self, pulls, checks, merged=("PMC3",)):
        plan = {"done": set(), "merged": set(merged), "check": [{"pr": pr, "paper": p} for pr, p in checks]}
        returned, left = desk_feed.settle_closed(plan, lambda pr: {"number": pr, **pulls[pr]})
        return plan, returned, left

    def test_only_a_pull_request_that_says_closed_settles_its_lease(self):
        pulls = {7: {"state": "closed", "merged": True, "base": {"ref": "main"}}, 8: {"state": "closed", "merged": False},
                 9: {"state": "open", "merged": False}, 10: {"merged": False}, 11: {"state": "closed", "merged": True, "base": {"ref": "dev"}},
                 12: {"state": "closed", "merged": True, "base": {"ref": "main"}}}
        plan, returned, left = self.settle(pulls, [(7, "PMC3"), (8, "PMC4"), (9, "PMC5"), (10, "PMC6"), (11, "PMC3"), (12, "PMC8")])
        assert returned == [8] and plan["done"] == {"PMC3"} and left == 4

    def test_a_pull_request_with_another_number_leaves_the_lease(self):
        plan = {"done": set(), "merged": set(), "check": [{"pr": 31, "paper": "PMC1"}]}
        assert desk_feed.settle_closed(plan, lambda pr: {"number": 99, "state": "closed", "merged": False}) == ([], 1)

    def test_an_open_pull_request_missing_from_the_list_is_not_returned(self, monkeypatch, tmp_path):
        results = {"qa": [pmc(1), pmc(2)], "qb": []}
        pulls = {31: {"number": 31, "state": "open", "merged": False, "head": {"ref": "PMC1"}, "title": "PMC1: x"}}
        ctx = setup_run(monkeypatch, tmp_path, results, pull_by_number=pulls)
        go(ctx)
        ctx["desk"].leases = {31: "PMC1"}
        summary = go(ctx)
        assert summary["sent"]["return_prs"] == 0 and ctx["desk"].leases == {31: "PMC1"} and summary["closed_checks_deferred"] == 1

    def test_a_list_that_shifts_by_one_does_not_return_the_skipped_pull_request(self, monkeypatch, tmp_path):
        ctx = setup_run(monkeypatch, tmp_path, {"qa": [pmc(1)], "qb": []})
        go(ctx)
        ctx["desk"].leases = {500: "PMC1"}
        victim = {"number": 500, "state": "open", "merged": False, "head": {"ref": "PMC1"}, "title": "PMC1: x"}
        listing = [{"number": 1000 + i, "state": "open"} for i in range(100)] + [victim]
        seen = {"shifted": False}

        def github(path):
            if not path.startswith("pulls?"):
                return victim
            page = int(path.rsplit("page=", 1)[1])
            if page == 2 and not seen["shifted"]:
                listing.pop(0)
                seen["shifted"] = True
            return listing[(page - 1) * 100: page * 100]

        monkeypatch.setattr(paper_search, "_github", github)
        assert go(ctx)["sent"]["return_prs"] == 0 and ctx["desk"].leases == {500: "PMC1"}

    def test_checks_per_run_are_bounded(self):
        plan = {"done": set(), "merged": set(), "check": [{"pr": n, "paper": f"PMC{n}"} for n in range(1, 131)]}
        asked = []
        returned, left = desk_feed.settle_closed(plan, lambda pr: asked.append(pr) or {"number": pr, "state": "closed", "merged": False})
        assert len(asked) == len(returned) == desk_feed.MAX_PR_CHECKS and left == 30

    def test_batches_respect_the_item_and_byte_limits(self):
        items = [("upsert", {"paper": f"PMC{i}", "title": "t", "lane": "general", "set": "a", "rank": i}) for i in range(1100)]
        sizes = [sum(len(v) for v in b.values()) for b in desk_feed.batches(items)]
        assert sizes == [480, 480, 140]
        big = [("upsert", {"title": "é" * 300}) for _ in range(400)]
        for b in desk_feed.batches(big):
            assert len(json.dumps(b, ensure_ascii=False).encode()) < 256 * 1024
        assert len(list(desk_feed.batches(big))) > 1
        assert list(desk_feed.batches([])) == []


class TestRun:
    def test_dry_run_reads_and_counts_and_sends_nothing(self, monkeypatch, tmp_path):
        ctx = setup_run(monkeypatch, tmp_path, RESULTS, topics=[topic()], merged=[7])
        summary = go(ctx, dry_run=True, env={})
        assert ctx["desk"].requests == []
        assert summary["wanted"] == 6 and summary["topics"] == 1 and summary["merged_papers"] == 1
        assert "sent" not in summary

    def test_dry_run_through_the_command_line_prints_json(self, monkeypatch, tmp_path, capsys):
        ctx = setup_run(monkeypatch, tmp_path, RESULTS)
        monkeypatch.delenv("DESK_FEED_SECRET", raising=False)
        assert desk_feed.main(["--dry-run", "--topics", str(ctx["topics"]), "--papers-root", str(ctx["root"])]) == 0
        assert json.loads(capsys.readouterr().out)["wanted"] == 5
        assert ctx["desk"].requests == []

    def test_a_missing_origin_or_secret_is_an_error_and_a_failure_exits_1(self, monkeypatch, tmp_path, capsys):
        ctx = setup_run(monkeypatch, tmp_path, RESULTS)
        for env in ({}, {"DESK_ORIGIN": "https://desk.example"}, {"DESK_FEED_SECRET": "x"}, {"DESK_ORIGIN": "http://desk.example", "DESK_FEED_SECRET": "x"},
                    {"DESK_ORIGIN": "https://desk.example/path", "DESK_FEED_SECRET": "x"}):
            with pytest.raises(FeedError):
                go(ctx, env=env)
        monkeypatch.delenv("DESK_ORIGIN", raising=False)
        assert desk_feed.main(["--topics", str(ctx["topics"]), "--papers-root", str(ctx["root"])]) == 1
        assert "DESK_ORIGIN" in capsys.readouterr().err
        assert ctx["desk"].requests == []

    def test_first_run_fills_the_queue_and_the_second_run_sends_nothing(self, monkeypatch, tmp_path):
        ctx = setup_run(monkeypatch, tmp_path, RESULTS, topics=[topic()], merged=[7])
        first = go(ctx)
        assert first["changed"]["upserted"] == 6 and first["requests"] == 1
        assert sorted(ctx["desk"].papers) == ["PMC1", "PMC2", "PMC3", "PMC4", "PMC5", "PMC6"]
        assert {p["lane"] for p in ctx["desk"].papers.values()} == {"general", "sponsor"}
        assert {n: p["rank"] for n, p in ctx["desk"].papers.items()} == {"PMC1": 1, "PMC4": 2, "PMC6": 3, "PMC2": 4, "PMC5": 5, "PMC3": 6}
        ctx["desk"].requests.clear()
        second = go(ctx)
        assert second["requests"] == 0 and second["sent"] == dict.fromkeys(desk_feed.APPLY_KEYS, 0)
        assert {r["op"] for r in ctx["desk"].requests} == {"papers", "leases", "reviews"}

    def test_leases_are_listed_before_the_pull_request_snapshot(self, monkeypatch, tmp_path):
        ctx = setup_run(monkeypatch, tmp_path, RESULTS)
        order = []
        real_post, real_github = desk_feed.Desk.post, paper_search._github
        monkeypatch.setattr(desk_feed.Desk, "post", lambda self, body: order.append(body["op"]) or real_post(self, body))
        monkeypatch.setattr(paper_search, "_github", lambda path: order.append("github") or real_github(path))
        go(ctx)
        assert order.index("leases") < order.index("github")

    def test_a_merged_pull_request_ends_done_and_a_closed_one_returns_the_paper(self, monkeypatch, tmp_path):
        results = {"qa": [pmc(1), pmc(2), pmc(3)], "qb": []}
        pulls = {31: {"number": 31, "state": "closed", "merged": True, "base": {"ref": "main"}, "head": {"ref": "PMC1"}, "title": "PMC1: x"},
                 32: {"number": 32, "state": "closed", "merged": False, "head": {"ref": "PMC2"}, "title": "PMC2: x"}}
        ctx = setup_run(monkeypatch, tmp_path, results, pull_by_number=pulls)
        go(ctx)
        (tmp_path / "papers" / "PMC1").mkdir()
        (tmp_path / "papers" / "PMC1" / "paper.yaml").write_text("paper_id: PMC1\n")
        ctx["desk"].leases = {31: "PMC1", 32: "PMC2", 33: "PMC3"}
        open_pull = {"number": 33, "state": "open", "head": {"ref": "PMC3"}, "title": "PMC3: x"}
        monkeypatch.setattr(paper_search, "_github", lambda path: [open_pull] if path.startswith("pulls?") else pulls[int(path.split("/")[1])])
        summary = go(ctx)
        assert {k: v for k, v in summary["changed"].items() if not k.startswith("review")} == {"upserted": 0, "done": 1, "removed": 0, "returned": 1}
        assert ctx["desk"].papers["PMC1"]["state"] == "done"
        assert ctx["desk"].leases == {33: "PMC3"}
        assert ctx["desk"].papers["PMC2"]["state"] == "queued"

    def test_an_open_pull_request_by_someone_else_takes_its_paper_off_the_queue(self, monkeypatch, tmp_path):
        ctx = setup_run(monkeypatch, tmp_path, {"qa": [pmc(1), pmc(2)], "qb": []})
        go(ctx)
        other = {"number": 40, "state": "open", "head": {"ref": "PMC2"}, "title": "PMC2: x"}
        fake_github(monkeypatch, [other])
        assert go(ctx)["changed"]["removed"] == 1
        assert list(ctx["desk"].papers) == ["PMC1"]

    def test_a_pull_request_takes_a_paper_only_when_branch_and_title_both_name_it(self):
        pulls = [{"number": 1, "head": {"ref": "PMC1"}, "title": "PMC2: x"}, {"number": 2, "head": {"ref": "PMC3"}, "title": "unrelated"},
                 {"number": 3, "head": {"ref": "other"}, "title": "PMC4: x"}, {"number": 4, "head": {"ref": "PMC5"}, "title": "PMC5: x"}]
        assert desk_feed.claimed_papers(pulls, NOW) == {"PMC5"}

    def test_a_paper_that_reached_main_is_marked_done(self, monkeypatch, tmp_path):
        ctx = setup_run(monkeypatch, tmp_path, {"qa": [pmc(1), pmc(2)], "qb": []})
        go(ctx)
        (tmp_path / "papers" / "PMC2").mkdir()
        (tmp_path / "papers" / "PMC2" / "paper.yaml").write_text("paper_id: PMC2\n")
        assert go(ctx)["changed"]["done"] == 1
        assert ctx["desk"].papers["PMC2"]["state"] == "done"

    def broken_search(self, monkeypatch, make):
        monkeypatch.setattr(paper_search, "search", lambda query, *a, **k: make(query))

    def test_removals_up_to_a_tenth_of_the_held_papers_are_sent(self, monkeypatch, tmp_path):
        ctx = setup_run(monkeypatch, tmp_path, {"qa": [pmc(n) for n in range(1, 101)], "qb": []})
        go(ctx)
        fake_search(monkeypatch, {"qa": [pmc(n) for n in range(1, 91)], "qb": []})
        summary = go(ctx)
        assert summary["changed"]["removed"] == 10 and len(ctx["desk"].papers) == 90 and summary["refusals"] == []

    def test_a_search_error_a_short_answer_or_zero_rows_never_delete_the_queue(self, monkeypatch, tmp_path, capsys):
        ctx = setup_run(monkeypatch, tmp_path, {"qa": [pmc(n) for n in range(1, 31)], "qb": []})
        go(ctx)
        held = dict(ctx["desk"].papers)

        def refuse(query):
            raise SearchError("connection reset")

        short = lambda q: {"papers": [pmc(n) for n in range(1, 11)] if q == "qa" else [], "hit_count": 5000 if q == "qa" else 0}
        zero = lambda q: {"papers": [], "hit_count": 0}
        for make, message in ((refuse, "connection reset"), (short, "fewer than the 200 expected"), (zero, "returned no rows")):
            self.broken_search(monkeypatch, make)
            summary = go(ctx)
            assert ctx["desk"].papers == held and any(message in r for r in summary["refusals"])
            assert not [r for r in ctx["desk"].requests if r["op"] == "apply" and "remove" in r]
        self.broken_search(monkeypatch, refuse)
        assert desk_feed.main(["--topics", str(ctx["topics"]), "--papers-root", str(ctx["root"])]) == 1
        assert "connection reset" in capsys.readouterr().err

    def test_a_dry_run_search_error_still_stops(self, monkeypatch, tmp_path):
        ctx = setup_run(monkeypatch, tmp_path, RESULTS)
        self.broken_search(monkeypatch, lambda q: (_ for _ in ()).throw(SearchError("connection reset")))
        with pytest.raises(SearchError):
            go(ctx, dry_run=True, env={})
        assert desk_feed.main(["--dry-run", "--topics", str(ctx["topics"]), "--papers-root", str(ctx["root"])]) == 1

    def test_a_failed_search_still_sends_done_and_returned_but_no_upserts_or_removals(self, monkeypatch, tmp_path, capsys):
        pulls = {32: {"number": 32, "state": "closed", "merged": False}}
        ctx = setup_run(monkeypatch, tmp_path, {"qa": [pmc(1), pmc(2), pmc(3)], "qb": []}, pull_by_number=pulls)
        go(ctx)
        (tmp_path / "papers" / "PMC1").mkdir()
        (tmp_path / "papers" / "PMC1" / "paper.yaml").write_text("paper_id: PMC1\n")
        ctx["desk"].leases = {32: "PMC2"}
        self.broken_search(monkeypatch, lambda q: (_ for _ in ()).throw(SearchError("connection reset")))
        assert desk_feed.main(["--topics", str(ctx["topics"]), "--papers-root", str(ctx["root"])]) == 1
        assert ctx["desk"].papers["PMC1"]["state"] == "done" and ctx["desk"].leases == {} and sorted(ctx["desk"].papers) == ["PMC1", "PMC2", "PMC3"]
        assert "connection reset" in capsys.readouterr().err

    def test_the_cap_withholds_only_removals_and_exits_1(self, monkeypatch, tmp_path, capsys):
        ctx = setup_run(monkeypatch, tmp_path, {"qa": [pmc(n) for n in range(1, 101)], "qb": []})
        go(ctx)
        fake_search(monkeypatch, {"qa": [pmc(n) for n in range(1, 80)] + [pmc(500)], "qb": []})
        (tmp_path / "papers" / "PMC1").mkdir()
        (tmp_path / "papers" / "PMC1" / "paper.yaml").write_text("paper_id: PMC1\n")
        assert desk_feed.main(["--topics", str(ctx["topics"]), "--papers-root", str(ctx["root"])]) == 1
        assert len(ctx["desk"].papers) == 101 and ctx["desk"].papers["PMC1"]["state"] == "done" and "PMC500" in ctx["desk"].papers
        err = capsys.readouterr().err
        assert "21 papers to delete of 100 held exceed the limit of 10" in err and "21 remove items withheld" in err

    def test_a_short_source_sends_its_rows_and_withholds_removals(self, monkeypatch, tmp_path):
        ctx = setup_run(monkeypatch, tmp_path, {"qa": [pmc(n) for n in range(1, 21)], "qb": []})
        go(ctx)
        rows = {"qa": {"papers": [pmc(n) for n in range(1, 6)] + [pmc(99)], "hit_count": 5000}, "qb": {"papers": [], "hit_count": 0}}
        monkeypatch.setattr(paper_search, "search", lambda q, *a, **k: rows[q])
        summary = go(ctx)
        assert "PMC99" in ctx["desk"].papers and len(ctx["desk"].papers) == 21 and summary["sent"]["remove"] == 0
        assert any("fewer than the 200 expected" in r for r in summary["refusals"])

    def test_leased_papers_under_open_pull_requests_do_not_count_and_the_feed_runs_twice(self, monkeypatch, tmp_path):
        ctx = setup_run(monkeypatch, tmp_path, {"qa": [pmc(n) for n in range(1, 101)], "qb": []})
        go(ctx)
        opened = [{"number": 1000 + n, "head": {"ref": f"PMC{n}"}, "title": f"PMC{n}: x", "state": "open"} for n in range(1, 31)]
        pulls = {2000: {"number": 2000, "state": "closed", "merged": True, "base": {"ref": "main"}},
                 2001: {"number": 2001, "state": "closed", "merged": False}}
        (tmp_path / "papers" / "PMC90").mkdir()
        (tmp_path / "papers" / "PMC90" / "paper.yaml").write_text("paper_id: PMC90\n")
        ctx["desk"].leases = {**{1000 + n: f"PMC{n}" for n in range(1, 31)}, 2000: "PMC90", 2001: "PMC91"}
        fake_search(monkeypatch, {"qa": [pmc(n) for n in range(1, 101)], "qb": []})
        monkeypatch.setattr(paper_search, "_github", lambda path: opened if path.startswith("pulls?") else pulls[int(path.split("/")[1])])
        codes = [desk_feed.main(["--topics", str(ctx["topics"]), "--papers-root", str(ctx["root"])]) for _ in range(2)]
        assert codes == [0, 0]
        assert ctx["desk"].papers["PMC90"]["state"] == "done" and 2000 not in ctx["desk"].leases and 2001 not in ctx["desk"].leases
        assert all(f"PMC{n}" in ctx["desk"].papers for n in range(1, 31))

    def test_stranger_pull_requests_naming_queued_papers_do_not_freeze_the_feed(self, monkeypatch, tmp_path):
        ctx = setup_run(monkeypatch, tmp_path, {"qa": [pmc(n) for n in range(1, 201)], "qb": []})
        go(ctx)
        strangers = [{"number": 1000 + n, "head": {"ref": f"PMC{n}"}, "title": f"PMC{n}: x", "state": "open"} for n in range(1, 42)]
        fake_github(monkeypatch, strangers)
        assert [desk_feed.main(["--topics", str(ctx["topics"]), "--papers-root", str(ctx["root"])]) for _ in range(2)] == [0, 0]
        assert len(ctx["desk"].papers) == 159

    def test_a_topic_that_expired_with_sixty_held_rows_is_removed_without_a_refusal(self, monkeypatch, tmp_path, capsys):
        results = {"qa": [pmc(n) for n in range(1, 201)], "qb": [], "qt": [pmc(n) for n in range(1001, 1061)]}
        ctx = setup_run(monkeypatch, tmp_path, results, topics=[topic()])
        go(ctx)
        assert len(ctx["desk"].papers) == 260
        ctx["topics"] = topics_file(tmp_path, [topic(expires=TODAY - timedelta(days=1))])
        assert desk_feed.main(["--topics", str(ctx["topics"]), "--papers-root", str(ctx["root"])]) == 0
        assert len(ctx["desk"].papers) == 200 and "60 papers of source 't1'" in capsys.readouterr().err

    def test_21_of_200_drifting_out_of_a_full_window_withhold_removals_and_exit_1(self, monkeypatch, tmp_path):
        ctx = setup_run(monkeypatch, tmp_path, {"qa": [pmc(n) for n in range(1, 201)], "qb": []})
        go(ctx)
        fake_search(monkeypatch, {"qa": [pmc(n) for n in range(22, 222)], "qb": []})
        summary = go(ctx)
        assert len(ctx["desk"].papers) == 221 and summary["sent"]["upsert"] == 21 and summary["sent"]["remove"] == 0
        assert any("21 papers to delete of 200 held exceed the limit of 20" in r for r in summary["refusals"])

    def test_a_small_queue_may_lose_up_to_the_floor(self, monkeypatch, tmp_path):
        ctx = setup_run(monkeypatch, tmp_path, {"qa": [pmc(n) for n in range(1, 9)], "qb": []})
        go(ctx)
        fake_search(monkeypatch, {"qa": [pmc(20)], "qb": []})
        assert go(ctx)["changed"]["removed"] == 8

    def test_an_incomplete_pull_request_snapshot_stops_the_run_before_anything_is_sent(self, monkeypatch, tmp_path):
        ctx = setup_run(monkeypatch, tmp_path, RESULTS)
        full = [{"number": n} for n in range(1, 1001)]
        fake_github(monkeypatch, full)
        with pytest.raises(FeedError, match="partial"):
            go(ctx)
        assert not [r for r in ctx["desk"].requests if r["op"] == "apply"]

    def test_stale_drafts_do_not_claim_papers(self):
        old = (NOW - timedelta(hours=7)).strftime("%Y-%m-%dT%H:%M:%SZ")
        new = (NOW - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
        pulls = [{"number": 1, "draft": True, "updated_at": old, "head": {"ref": "PMC1"}, "title": "PMC1: x"},
                 {"number": 2, "draft": True, "updated_at": new, "head": {"ref": "PMC2"}, "title": "PMC2: x"},
                 {"number": 3, "draft": False, "updated_at": old, "head": {"ref": "PMC3"}, "title": "PMC3: x"},
                 {"number": 4, "head": {"ref": "PPR9"}, "title": "PPR9: x"}]
        assert desk_feed.claimed_papers(pulls, NOW) == {"PMC2", "PMC3"}


class TestRealSearch:
    """The feed reaches Europe PMC only through paper_search.search, so its query builder and licence check apply."""

    def record(self, n, licence):
        return {"pmcid": f"PMC{n}", "id": f"{n}", "title": f"Title {n}", "license": licence, "source": "MED", "journalInfo": {"journal": {"title": "J"}}}

    def run_with(self, monkeypatch, tmp_path, records):
        queries = []

        def page(query, cursor, size):
            queries.append(query)
            return {"hitCount": len(records), "resultList": {"result": records}, "nextCursorMark": None}

        monkeypatch.setattr(paper_search, "_page", page)
        monkeypatch.setattr(paper_search, "load_sets", lambda: {"alpha": SETS["alpha"]})
        fake_github(monkeypatch)
        root = tmp_path / "papers"
        root.mkdir()
        monkeypatch.setattr(desk_feed.Desk, "post", lambda self, body: pytest.fail("sent"))
        summary = desk_feed.run(topics_file(tmp_path, [topic(query='cancer OR "x y"')]), root, True, {})
        return summary, queries

    def test_queries_are_built_with_the_licence_filter_and_the_topic_in_parentheses(self, monkeypatch, tmp_path):
        summary, queries = self.run_with(monkeypatch, tmp_path, [self.record(1, "cc by")])
        assert queries[0].startswith("(qa) AND ") and queries[1].startswith('(cancer OR "x y") AND ')
        assert all('LICENSE:"cc0" OR LICENSE:"cc by"' in q for q in queries)
        assert summary["wanted"] == 1

    def test_a_record_outside_the_reuse_licences_stops_the_feed(self, monkeypatch, tmp_path):
        with pytest.raises(SearchError, match="outside"):
            self.run_with(monkeypatch, tmp_path, [self.record(1, "cc by-nc")])


class TestDeskTransport:
    def real_post(self, monkeypatch, behaviour):
        seen = {}

        def opened(self, request, timeout=None):
            seen.update(url=request.full_url, headers=dict(request.header_items()), body=request.data)
            return behaviour(request)

        monkeypatch.setattr(urllib.request.OpenerDirector, "open", opened)
        return seen

    class Reply:
        def __init__(self, raw):
            self.raw = raw

        def read(self, n=-1):
            return self.raw[:n]

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def test_a_request_goes_to_the_desk_only_with_the_secret_and_no_other_detail(self, monkeypatch):
        seen = self.real_post(monkeypatch, lambda r: self.Reply(b'{"ok": true}'))
        assert desk_feed.Desk("https://desk.example", "s3cret").post({"op": "papers", "after": ""}) == {"ok": True}
        assert seen["url"] == "https://desk.example/v1/feed"
        headers = {k.lower(): v for k, v in seen["headers"].items()}
        assert headers["authorization"] == "Bearer s3cret" and headers["user-agent"] == "Python-urllib/3"
        assert set(headers) == {"content-type", "authorization", "user-agent"}

    def test_errors_carry_a_status_and_a_fixed_code_never_desk_text_or_the_secret(self, monkeypatch):
        def refuse(request):
            raise urllib.error.HTTPError(request.full_url, 400, "x", {}, __import__("io").BytesIO(b'{"error": "bad_request"}'))

        self.real_post(monkeypatch, refuse)
        with pytest.raises(FeedError) as e:
            desk_feed.Desk("https://desk.example", "s3cret").post({})
        assert str(e.value) == "the desk answered 400 bad_request"

        def hostile(request):
            raise urllib.error.HTTPError(request.full_url, 500, "x", {}, __import__("io").BytesIO(b'{"error": "<script>s3cret"}'))

        self.real_post(monkeypatch, hostile)
        with pytest.raises(FeedError) as e:
            desk_feed.Desk("https://desk.example", "s3cret").post({})
        assert str(e.value) == "the desk answered 500" and "s3cret" not in str(e.value)

    def test_an_answer_that_is_not_an_object_is_an_error(self, monkeypatch):
        self.real_post(monkeypatch, lambda r: self.Reply(b"[1]"))
        with pytest.raises(FeedError, match="not a JSON object"):
            desk_feed.Desk("https://desk.example", "x").post({})

    def test_paging_follows_the_cursor_and_refuses_a_malformed_page(self, monkeypatch):
        desk = desk_feed.Desk("https://desk.example", "x")
        pages = iter([{"papers": [{"paper": "PMC1"}], "more": True}, {"papers": [{"paper": "PMC2"}], "more": False}])
        cursors = []
        monkeypatch.setattr(desk_feed.Desk, "post", lambda self, body: cursors.append(body["after"]) or next(pages))
        assert [r["paper"] for r in desk.pages("papers", "papers", "paper")] == ["PMC1", "PMC2"] and cursors == ["", "PMC1"]
        monkeypatch.setattr(desk_feed.Desk, "post", lambda self, body: {"papers": "x", "more": False})
        with pytest.raises(FeedError, match="malformed"):
            desk.pages("papers", "papers", "paper")


CLAIMS = "claims: []\n"
CLAIMS_SHA = hashlib.sha256(CLAIMS.encode()).hexdigest()
REVIEW = f"claims_sha256: {CLAIMS_SHA}\n"


def write_paper(root, n, contributor_id=7, title=None, reviewers=(), login=None, shard="PMC1", data=None, receipts=()):
    """A paper folder. `login` defaults to one per contributor id; `data` is a contributor (id, login) for a data.yaml."""
    folder = root / shard / f"PMC{n}"
    (folder / "reviews").mkdir(parents=True, exist_ok=True)
    login = login if login is not None else f"user{contributor_id}"
    prov = {**({"contributor": login} if login else {}), **({"contributor_id": contributor_id} if contributor_id is not None else {})}
    (folder / "paper.yaml").write_text(yaml.safe_dump({"paper_id": f"PMC{n}", "title": title or f"Paper {n}", "access_status": "open_access_reuse", "provenance": prov}))
    (folder / "claims.yaml").write_text(CLAIMS)
    for who in reviewers:
        (folder / "reviews" / f"{who}.yaml").write_text(yaml.safe_dump({"claims_sha256": CLAIMS_SHA}))
    if data is not None:
        (folder / "reproductions").mkdir(exist_ok=True)
        (folder / "data.yaml").write_text(yaml.safe_dump({"provenance": {k: v for k, v in zip(("contributor_id", "contributor"), data) if v is not None}}))
        for who in receipts:
            (folder / "reproductions" / f"{who}.yaml").write_text("x: 1\n")
    return folder


COMMIT = "a" * 40
FILED_CY = "c" + f"{sum(map(ord, 'cy')):039x}"


class TestReviews:
    def test_the_draw_depends_on_the_merge_commit_and_has_no_unsalted_form(self):
        ids = [f"PMC{n}" for n in range(1, 2001)]
        other = "b" * 40
        mine = {p for p in ids if desk_feed.review_sampled(p, 1, COMMIT)}
        assert mine != {p for p in ids if desk_feed.review_sampled(p, 1, other)}
        assert {p for p in ids if desk_feed.rerun_sampled(p, 1, COMMIT)} != {p for p in ids if desk_feed.rerun_sampled(p, 1, other)}
        with pytest.raises(TypeError):
            desk_feed.review_sampled("PMC1", 1)
        with pytest.raises(TypeError):
            desk_feed.rerun_sampled("PMC1", 1)

    def test_sampling_is_a_fixed_draw_from_sha256_of_the_id_at_10_and_30_percent(self):
        ids = [f"PMC{n}" for n in range(1, 20001)]
        later = [p for p in ids if desk_feed.review_sampled(p, 5, COMMIT)]
        first = [p for p in ids if desk_feed.review_sampled(p, 4, COMMIT)]
        assert 0.09 < len(later) / len(ids) < 0.11 and 0.28 < len(first) / len(ids) < 0.32
        assert set(later) <= set(first)
        assert [desk_feed.review_sampled(p, 9, COMMIT) for p in ids[:200]] == [desk_feed.review_sampled(p, 9, COMMIT) for p in ids[:200]]
        assert [p for p in ids[:40] if desk_feed.review_sampled(p, 1, COMMIT)] == [
            "PMC2", "PMC3", "PMC5", "PMC11", "PMC15", "PMC20", "PMC23", "PMC26", "PMC27", "PMC36", "PMC40"]
        assert all(desk_feed.review_sampled(p, 0, COMMIT) for p in ids)

    def test_rerun_sampling_uses_the_review_rates_with_its_own_draw(self):
        ids = [f"PMC{n}" for n in range(1, 20001)]
        later = [p for p in ids if desk_feed.rerun_sampled(p, 5, COMMIT)]
        first = [p for p in ids if desk_feed.rerun_sampled(p, 4, COMMIT)]
        assert 0.09 < len(later) / len(ids) < 0.11 and 0.28 < len(first) / len(ids) < 0.32
        assert all(desk_feed.rerun_sampled(p, 0, COMMIT) for p in ids[:200])
        both = sum(desk_feed.review_sampled(p, 5, COMMIT) and desk_feed.rerun_sampled(p, 5, COMMIT) for p in ids)
        assert 0.005 < both / len(ids) < 0.015

    def test_reruns_are_numbered_per_data_contributor_in_data_merge_order(self, monkeypatch, tmp_path):
        root = tmp_path / "papers"
        write_paper(root, 1, data=(5, "dana"))
        write_paper(root, 2, data=(None, "Dana"))
        write_paper(root, 3, data=(6, "eve"))
        write_paper(root, 4)
        seen = []
        monkeypatch.setattr(desk_feed, "review_sampled", lambda paper, position, commit: False)
        monkeypatch.setattr(desk_feed, "rerun_sampled", lambda paper, position, commit: seen.append((paper, position)) or paper != "PMC1")
        monkeypatch.setattr(desk_feed, "merge_times", lambda r, name="paper.yaml": {"PMC1": 1, "PMC2": 2, "PMC3": 3, "PMC4": 4} if name == "paper.yaml" else {"PMC1": 30, "PMC2": 20, "PMC3": 10})
        rows, counts = desk_feed.review_tasks(root)
        assert seen == [("PMC3", 0), ("PMC2", 0), ("PMC1", 1)]
        assert sorted(rows) == [("PMC2", "rerun"), ("PMC3", "rerun")]
        assert counts["reruns"] == 3 and counts["reruns_sampled"] == 2

    def test_papers_are_numbered_per_contributor_login_in_merge_order(self, monkeypatch, tmp_path):
        root = tmp_path / "papers"
        for n in (30, 10, 20, 40, 50, 60, 70):
            write_paper(root, n, contributor_id=None, login="Ann")
        write_paper(root, 80, contributor_id=8, login="bob")
        write_paper(root, 90, contributor_id=9, login="ANN")
        write_paper(root, 91, contributor_id=77, login="")
        write_paper(root, 92, contributor_id=77, login="")
        order = {"PMC30": 1, "PMC10": 2, "PMC20": 3, "PMC40": 4, "PMC50": 5, "PMC60": 6, "PMC70": 7, "PMC80": 8, "PMC90": 9, "PMC91": 10, "PMC92": 11}
        monkeypatch.setattr(desk_feed, "merge_times", lambda r, name="paper.yaml": {k: 1_800_000_000 + v for k, v in order.items()})
        seen = {}
        monkeypatch.setattr(desk_feed, "review_sampled", lambda paper, position, commit: seen.setdefault(paper, position) or True)
        desk_feed.review_tasks(root)
        assert seen == {"PMC30": 0, "PMC10": 1, "PMC20": 2, "PMC40": 3, "PMC50": 4, "PMC60": 5, "PMC70": 6, "PMC80": 0, "PMC90": 7,
                        "PMC91": 0, "PMC92": 1}

    def test_merge_time_ties_are_broken_by_paper_id(self, monkeypatch, tmp_path):
        root = tmp_path / "papers"
        for n in (2, 1):
            write_paper(root, n, login="same")
        monkeypatch.setattr(desk_feed, "merge_times", lambda r, name="paper.yaml": {"PMC1": 5, "PMC2": 5})
        seen = []
        monkeypatch.setattr(desk_feed, "review_sampled", lambda paper, position, commit: seen.append((paper, position)) or False)
        desk_feed.review_tasks(root)
        assert seen == [("PMC1", 0), ("PMC2", 1)]

    def test_review_rows_carry_login_id_merge_time_open_slots_and_filed_logins(self, monkeypatch, tmp_path):
        root = tmp_path / "papers"
        write_paper(root, 1, contributor_id=7, login="Ann", title="A title")
        write_paper(root, 2, contributor_id=None, login="Bob", reviewers=["Cy"])
        write_paper(root, 3, contributor_id=9, login="", reviewers=["cy", "dee"])
        monkeypatch.setattr(desk_feed, "review_sampled", lambda paper, position, commit: True)
        rows, counts = desk_feed.review_tasks(root, resolve=fake_author_id)
        assert rows[("PMC1", "review")] == {"paper": "PMC1", "task": "review", "title": "PMC1", "contributor": 101, "login": "ann",
                                            "merged_at": 1_800_000_000, "slots": 2, "filed": [], "filed_ids": [], "bound": "a" + f"{1:039x}"}
        assert rows[("PMC2", "review")] == {"paper": "PMC2", "task": "review", "title": "PMC2", "contributor": 102, "login": "bob",
                                            "merged_at": 1_800_000_001, "slots": 1, "filed": ["cy"], "filed_ids": [fake_author_id(FILED_CY)],
                                            "bound": "a" + f"{2:039x}"}
        assert rows[("PMC3", "review")]["slots"] == 0 and rows[("PMC3", "review")]["login"] is None
        assert counts == {"merged": 3, "sampled": 3, "excluded": 0, "reruns": 0, "reruns_sampled": 0, "reruns_excluded": 0,
                          "id_lookups": 5, "claims_unreadable": 0, "id_deferred": 0, "association_deferred": 0, "filed_unbound": 0}

    def test_a_sampled_paper_without_a_contributor_is_excluded_named_and_counted_but_a_bad_title_is_not(self, monkeypatch, tmp_path, capsys):
        root = tmp_path / "papers"
        write_paper(root, 1, contributor_id=None, login="")
        write_paper(root, 2, title="   ")
        write_paper(root, 3, contributor_id=None, login="Not A Login")
        write_paper(root, 4)
        monkeypatch.setattr(desk_feed, "review_sampled", lambda paper, position, commit: True)
        rows, counts = desk_feed.review_tasks(root)
        assert list(rows) == [("PMC2", "review"), ("PMC4", "review")] and counts["sampled"] == 4 and counts["excluded"] == 2
        err = capsys.readouterr().err
        assert "PMC1: no provenance.contributor or provenance.contributor_id" in err and "title" not in err and "PMC3:" in err

    def test_reruns_cover_papers_with_data_and_count_receipts_from_other_accounts_only(self, monkeypatch, tmp_path):
        root = tmp_path / "papers"
        write_paper(root, 1, data=(5, "Dana"), receipts=["ann"])
        write_paper(root, 2, data=(None, "Dana"), receipts=["dana", "ann", "bob"])
        write_paper(root, 3, data=(5, None), receipts=["dana"])
        write_paper(root, 4)
        monkeypatch.setattr(desk_feed, "review_sampled", lambda paper, position, commit: False)
        monkeypatch.setattr(desk_feed, "rerun_sampled", lambda paper, position, commit: True)
        rows, counts = desk_feed.review_tasks(root, resolve=fake_author_id)
        assert sorted(rows) == [("PMC1", "rerun"), ("PMC2", "rerun"), ("PMC3", "rerun")]
        one = rows[("PMC1", "rerun")]
        assert (one["contributor"], one["login"], one["slots"], one["filed"]) == (5, "dana", 1, ["ann"])
        assert rows[("PMC2", "rerun")]["slots"] == 0 and rows[("PMC2", "rerun")]["login"] == "dana"
        assert rows[("PMC3", "rerun")]["filed"] == ["dana"] and rows[("PMC3", "rerun")]["slots"] == 1
        assert counts["reruns"] == 3 and counts["reruns_excluded"] == 0

    def test_a_rerun_is_dated_by_the_data_file_and_a_data_file_without_a_contributor_is_excluded(self, monkeypatch, tmp_path, capsys):
        root = tmp_path / "papers"
        write_paper(root, 1, data=(5, "dana"))
        write_paper(root, 2, data=(None, None))
        monkeypatch.setattr(desk_feed, "review_sampled", lambda paper, position, commit: False)
        monkeypatch.setattr(desk_feed, "rerun_sampled", lambda paper, position, commit: True)
        monkeypatch.setattr(desk_feed, "merge_times", lambda r, name="paper.yaml": {"PMC1": 10, "PMC2": 10} if name == "paper.yaml" else {"PMC1": 99, "PMC2": 99})
        rows, counts = desk_feed.review_tasks(root)
        assert list(rows) == [("PMC1", "rerun")] and rows[("PMC1", "rerun")]["merged_at"] == 99
        assert counts["reruns_excluded"] == 1 and "PMC2: no provenance" in capsys.readouterr().err
        monkeypatch.setattr(desk_feed, "merge_times", lambda r, name="paper.yaml": {"PMC1": 10, "PMC2": 10} if name == "paper.yaml" else {})
        with pytest.raises(FeedError, match="data.yaml of PMC1.*full clone"):
            desk_feed.review_tasks(root)

    def test_papers_outside_the_pmc_form_are_not_reviewed_and_an_empty_root_needs_no_git(self, monkeypatch, tmp_path):
        root = tmp_path / "papers"
        write_paper(root, 1)
        (root / "PPR9").mkdir()
        (root / "PPR9" / "paper.yaml").write_text("paper_id: PPR9\n")
        monkeypatch.setattr(desk_feed, "review_sampled", lambda paper, position, commit: True)
        assert list(desk_feed.review_tasks(root)[0]) == [("PMC1", "review")]
        empty = tmp_path / "none"
        empty.mkdir()
        monkeypatch.setattr(desk_feed, "merge_times", lambda *a: pytest.fail("git was read"))
        assert desk_feed.review_tasks(empty) == ({}, {"merged": 0, "sampled": 0, "excluded": 0, "reruns": 0, "reruns_sampled": 0, "reruns_excluded": 0,
                                                       "id_lookups": 0, "claims_unreadable": 0, "id_deferred": 0, "association_deferred": 0, "filed_unbound": 0})

    def test_a_paper_missing_from_the_history_stops_the_feed(self, monkeypatch, tmp_path):
        root = tmp_path / "papers"
        write_paper(root, 1)
        monkeypatch.setattr(desk_feed, "merge_times", lambda r, name="paper.yaml": {})
        with pytest.raises(FeedError, match="PMC1.*full clone"):
            desk_feed.review_tasks(root)

    def test_merge_times_read_the_first_add_of_each_paper_from_git(self, monkeypatch, tmp_path):
        repo = tmp_path / "repo"
        env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "none", "GIT_COMMITTER_NAME": "t",
               "GIT_COMMITTER_EMAIL": "none", "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull}

        def git(*args, when=None):
            e = {**env, **({"GIT_COMMITTER_DATE": when, "GIT_AUTHOR_DATE": when} if when else {})}
            subprocess.run(["git", *args], cwd=repo, env=e, check=True, capture_output=True)

        repo.mkdir()
        git("init", "-q", "-b", "main")
        write_paper(repo / "papers", 1)
        git("add", "papers")
        git("commit", "-q", "-m", "one", when="2026-12-01T00:00:00Z")
        git("checkout", "-q", "-b", "side")
        write_paper(repo / "papers", 2)
        git("add", "papers")
        git("commit", "-q", "-m", "two", when="2026-12-02T00:00:00Z")
        git("checkout", "-q", "main")
        git("merge", "-q", "--no-ff", "side", "-m", "merge", when="2026-12-03T00:00:00Z")
        write_paper(repo / "papers", 1, title="edited", data=(5, "dana"))
        git("add", "papers")
        git("commit", "-q", "-m", "edit", when="2026-12-04T00:00:00Z")
        monkeypatch.chdir(repo)
        base = 1_796_083_200
        assert REAL_MERGE_TIMES(Path("papers")) == {"PMC1": base, "PMC2": base + 2 * 86400}
        assert REAL_MERGE_TIMES(Path("papers"), "data.yaml") == {"PMC1": base + 3 * 86400}

    def test_review_items_send_new_and_changed_open_tasks_and_finish_held_ones(self):
        def row(n, slots, task="review"):
            return {"paper": f"PMC{n}", "task": task, "title": "t", "contributor": 7, "login": "a", "merged_at": 5, "slots": slots, "filed": []}
        rows = {(f"PMC{n}", "review"): row(n, s) for n, s in ((1, 2), (2, 1), (3, 0), (4, 0), (5, 2))}
        rows[("PMC1", "rerun")] = row(1, 0, "rerun")
        held = {("PMC2", "review"): row(2, 2), ("PMC3", "review"): row(3, 1), ("PMC5", "review"): row(5, 2), ("PMC1", "rerun"): row(1, 1, "rerun")}
        assert desk_feed.review_items(rows, held) == [
            ("review_done", {"paper": "PMC1", "task": "rerun"}), ("review_upsert", row(1, 2)), ("review_upsert", row(2, 1)),
            ("review_done", {"paper": "PMC3", "task": "review"})]

    def test_a_run_sends_tasks_once_updates_slots_and_filed_logins_and_marks_them_done(self, monkeypatch, tmp_path):
        ctx = setup_run(monkeypatch, tmp_path, {"qa": [], "qb": []})
        write_paper(ctx["root"], 1, contributor_id=7, data=(5, "dana"))
        monkeypatch.setattr(desk_feed, "review_sampled", lambda paper, position, commit: True)
        first = go(ctx)
        assert first["changed"]["review_upserted"] == 2 and first["reviews"]["sampled"] == 1 and first["reviews"]["reruns"] == 1
        assert ctx["desk"].reviews[("PMC1", "review")]["login"] == "user7" and ctx["desk"].reviews[("PMC1", "rerun")]["contributor"] == 5
        assert ctx["desk"].reviews[("PMC1", "review")]["contributor"] == 101
        assert go(ctx)["sent"]["review_upsert"] == 0
        write_paper(ctx["root"], 1, contributor_id=7, reviewers=["ann"], data=(5, "dana"), receipts=["bob"])
        assert go(ctx)["changed"]["review_upserted"] == 2
        assert ctx["desk"].reviews[("PMC1", "review")]["filed"] == ["ann"] and ctx["desk"].reviews[("PMC1", "rerun")]["filed"] == ["bob"]
        write_paper(ctx["root"], 1, contributor_id=7, reviewers=["ann", "cy"], data=(5, "dana"), receipts=["bob", "eve"])
        assert go(ctx)["changed"]["review_done"] == 2
        assert {t["state"] for t in ctx["desk"].reviews.values()} == {"done"}
        assert go(ctx)["sent"]["review_done"] == 0

    def test_a_dry_run_counts_review_tasks_and_sends_nothing(self, monkeypatch, tmp_path):
        ctx = setup_run(monkeypatch, tmp_path, {"qa": [], "qb": []})
        write_paper(ctx["root"], 1)
        monkeypatch.setattr(desk_feed, "review_sampled", lambda paper, position, commit: True)
        assert go(ctx, dry_run=True, env={})["reviews"]["sampled"] == 1 and ctx["desk"].requests == []


GIT_ENV = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "none", "GIT_COMMITTER_NAME": "t",
           "GIT_COMMITTER_EMAIL": "none", "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull}


def git_in(repo, *args):
    return subprocess.run(["git", *args], cwd=repo, env=GIT_ENV, check=True, capture_output=True, text=True).stdout.strip()


def queued(paper, task="review"):
    return {(paper, task): {"paper": paper, "task": task, "contributor": None, "filed": [], "filed_ids": [], "slots": 1}}


class TestBinding:
    def one_paper(self, tmp_path, monkeypatch, **kw):
        root = tmp_path / "papers"
        write_paper(root, 1, **kw)
        monkeypatch.setattr(desk_feed, "review_sampled", lambda paper, position, commit: True)
        monkeypatch.setattr(desk_feed, "rerun_sampled", lambda paper, position, commit: True)
        return root

    def test_the_row_carries_the_pull_request_author_and_not_the_id_written_in_the_yaml(self, monkeypatch, tmp_path):
        root = self.one_paper(tmp_path, monkeypatch, contributor_id=7, login="Ann", data=(5, "dana"))
        asked = []
        rows, counts = desk_feed.review_tasks(root, resolve=lambda c: asked.append(c) or fake_author_id(c))
        assert rows[("PMC1", "review")]["contributor"] == 101 and rows[("PMC1", "rerun")]["contributor"] == 5
        assert asked == ["b" + f"{1:039x}", "a" + f"{1:039x}"] and counts["id_lookups"] == 2

    def test_a_task_whose_author_cannot_be_found_is_excluded_named_and_counted_per_kind(self, monkeypatch, tmp_path, capsys):
        root = self.one_paper(tmp_path, monkeypatch, data=(5, "dana"))
        rows, counts = desk_feed.review_tasks(root, resolve=lambda c: None)
        assert rows == {} and counts["excluded"] == 1 and counts["reruns_excluded"] == 1
        err = capsys.readouterr().err
        assert "no review task for PMC1: no merged pull request author found" in err and "no rerun task for PMC1" in err

    def test_held_ids_are_reused_so_only_new_tasks_cost_a_lookup(self, monkeypatch, tmp_path):
        root = self.one_paper(tmp_path, monkeypatch, reviewers=["cy"])
        asked = []
        resolve = lambda c: asked.append(c) or fake_author_id(c)
        rows, _ = desk_feed.review_tasks(root, resolve=resolve)
        assert len(asked) == 2
        asked.clear()
        again, counts = desk_feed.review_tasks(root, {k: dict(v) for k, v in rows.items()}, resolve)
        assert asked == [] and counts["id_lookups"] == 0 and again == rows

    def test_lookups_are_capped_newest_first_and_a_capped_task_keeps_its_held_row_or_waits(self, monkeypatch, tmp_path, capsys):
        root = tmp_path / "papers"
        for n in (1, 2, 3, 4):
            write_paper(root, n, contributor_id=n, login=f"u{n}")
        monkeypatch.setattr(desk_feed, "review_sampled", lambda paper, position, commit: True)
        monkeypatch.setattr(desk_feed, "MAX_ID_LOOKUPS", 1)
        held = {("PMC1", "review"): {"paper": "PMC1", "task": "review", "contributor": 101, "filed": [], "filed_ids": [], "slots": 2, "bound": "a" + f"{1:039x}"}}
        held |= queued("PMC2")
        (root / "PMC1" / "PMC1" / "reviews" / "ann.yaml").write_text(REVIEW)
        rows, counts = desk_feed.review_tasks(root, held, fake_author_id)
        assert sorted(rows) == [("PMC1", "review"), ("PMC2", "review")]
        assert rows[("PMC1", "review")] == {**held[("PMC1", "review")], "slots": 1} and rows[("PMC2", "review")]["contributor"] == 102
        assert counts["id_lookups"] == 1 and counts["id_deferred"] == 2
        assert "no review task for PMC4 yet" in capsys.readouterr().err

    def test_a_dry_run_binds_nothing_and_makes_no_lookup(self, monkeypatch, tmp_path):
        ctx = setup_run(monkeypatch, tmp_path, {"qa": [], "qb": []})
        write_paper(ctx["root"], 1, data=(5, "dana"))
        monkeypatch.setattr(desk_feed, "review_sampled", lambda paper, position, commit: True)
        monkeypatch.setattr(desk_feed, "merged_pr_author", lambda c: pytest.fail("looked up"))
        assert go(ctx, dry_run=True, env={})["reviews"]["id_lookups"] == 0

    def test_review_slots_follow_the_fresh_file_count_whoever_filed_them(self, monkeypatch, tmp_path):
        root = self.one_paper(tmp_path, monkeypatch, reviewers=["ann", "ann2"])
        same = lambda c: 101 if c[0] == "a" else 900
        rows, _ = desk_feed.review_tasks(root, queued("PMC1"), same)
        row = rows[("PMC1", "review")]
        assert row["slots"] == 0 and row["filed"] == ["ann", "ann2"] and row["filed_ids"] == [900]
        two = lambda c: 101 if c[0] == "a" else fake_author_id(c)
        assert desk_feed.review_tasks(root, queued("PMC1"), two)[0][("PMC1", "review")]["slots"] == 0

    def test_a_file_merged_by_the_contributor_still_counts_as_a_review_and_an_unbound_file_is_counted(self, monkeypatch, tmp_path, capsys):
        root = self.one_paper(tmp_path, monkeypatch, reviewers=["me", "zed"])
        monkeypatch.setattr(desk_feed, "filed_commits", lambda r: {("PMC1", "reviews", "me"): "c" + "1".zfill(39)})
        rows, counts = desk_feed.review_tasks(root, queued("PMC1"), lambda c: 101)
        row = rows[("PMC1", "review")]
        assert row["slots"] == 0 and row["filed_ids"] == [] and counts["filed_unbound"] == 1
        assert "reviews/me.yaml was merged by the contributor" in capsys.readouterr().err

    def test_reruns_count_receipts_by_author_too(self, monkeypatch, tmp_path):
        root = self.one_paper(tmp_path, monkeypatch, data=(5, "dana"), receipts=["ann", "ann2"])
        monkeypatch.setattr(desk_feed, "review_sampled", lambda paper, position, commit: False)
        rows, _ = desk_feed.review_tasks(root, queued("PMC1", "rerun"), lambda c: 5 if c[0] == "b" else 900)
        assert rows[("PMC1", "rerun")]["slots"] == 1 and rows[("PMC1", "rerun")]["filed_ids"] == [900]

    def test_a_reviews_or_reproductions_file_that_is_not_a_login_excludes_its_task_only(self, monkeypatch, tmp_path, capsys):
        root = tmp_path / "papers"
        write_paper(root, 1, reviewers=["good name"], data=(5, "dana"), receipts=["BAD_NAME"])
        write_paper(root, 2, reviewers=["ann"])
        monkeypatch.setattr(desk_feed, "review_sampled", lambda paper, position, commit: True)
        monkeypatch.setattr(desk_feed, "rerun_sampled", lambda paper, position, commit: True)
        rows, counts = desk_feed.review_tasks(root, resolve=fake_author_id)
        assert sorted(rows) == [("PMC2", "review")] and counts["excluded"] == 1 and counts["reruns_excluded"] == 1
        err = capsys.readouterr().err
        assert "PMC1: reviews/ holds files whose names are not logins: good name" in err and "reproductions/ holds files" in err

    def test_a_malformed_data_yaml_excludes_that_rerun_and_the_batch_goes_on(self, monkeypatch, tmp_path, capsys):
        root = tmp_path / "papers"
        write_paper(root, 1, data=(5, "dana"))
        write_paper(root, 2, data=(5, "dana"))
        (root / "PMC1" / "PMC1" / "data.yaml").write_text("a: [unclosed\n")
        (root / "PMC1" / "PMC2" / "data.yaml").write_text("- not\n- a mapping\n")
        write_paper(root, 3, data=(5, "dana"))
        monkeypatch.setattr(desk_feed, "review_sampled", lambda paper, position, commit: False)
        monkeypatch.setattr(desk_feed, "rerun_sampled", lambda paper, position, commit: True)
        rows, counts = desk_feed.review_tasks(root, resolve=fake_author_id)
        assert sorted(rows) == [("PMC3", "rerun")] and counts["reruns"] == 3 and counts["reruns_excluded"] == 2
        assert "no rerun task for PMC1: data.yaml is unreadable" in capsys.readouterr().err


class TestAuthorLookup:
    SHA = "ab" * 20

    def github(self, monkeypatch, answer):
        asked = []
        monkeypatch.setattr(paper_search, "_github", lambda path: asked.append(path) or answer)
        return asked

    def test_it_reads_the_commit_pulls_and_takes_the_merged_one_with_that_merge_commit(self, monkeypatch):
        asked = self.github(monkeypatch, [
            {"merged_at": None, "merge_commit_sha": self.SHA, "user": {"id": 1, "login": "closed"}},
            {"merged_at": "2026-12-01T00:00:00Z", "merge_commit_sha": "cd" * 20, "user": {"id": 2, "login": "other"}},
            {"merged_at": "2026-12-01T00:00:00Z", "merge_commit_sha": self.SHA, "author_association": "NONE", "user": {"id": 77, "login": "ann"}}])
        assert REAL_AUTHOR_ID(self.SHA) == 77 and asked == [f"commits/{self.SHA}/pulls"]

    @pytest.mark.parametrize("answer", [[], [{"merged_at": "t", "merge_commit_sha": "ab" * 20, "user": None}],
                                        [{"merged_at": "t", "merge_commit_sha": "ab" * 20, "user": {"id": 10137, "login": "x"}}],
                                        [{"merged_at": "t", "merge_commit_sha": "ab" * 20, "user": {"id": 5, "login": "Ghost"}}],
                                        [{"merged_at": "t", "merge_commit_sha": "ab" * 20, "user": {"id": True, "login": "x"}}],
                                        [{"merged_at": "t", "merge_commit_sha": "ab" * 20, "user": {"id": "5", "login": "x"}}]])
    def test_no_usable_author_is_none(self, monkeypatch, answer):
        self.github(monkeypatch, answer)
        assert REAL_AUTHOR_ID(self.SHA) is None

    def test_a_bad_commit_or_answer_stops_the_feed(self, monkeypatch):
        self.github(monkeypatch, {"message": "x"})
        with pytest.raises(FeedError, match="not a list"):
            REAL_AUTHOR_ID(self.SHA)
        with pytest.raises(FeedError, match="40 lowercase hex"):
            REAL_AUTHOR_ID("../../x")


class TestHistory:
    def repo(self, tmp_path, monkeypatch):
        repo = tmp_path / "repo"
        repo.mkdir()
        git_in(repo, "init", "-q", "-b", "main")
        monkeypatch.chdir(repo)
        return repo

    def test_the_merge_commit_of_each_file_is_read_with_its_time_from_the_same_log(self, monkeypatch, tmp_path):
        repo = self.repo(tmp_path, monkeypatch)
        write_paper(repo / "papers", 1, reviewers=["Ann"])
        git_in(repo, "add", "papers")
        git_in(repo, "commit", "-q", "-m", "one")
        first = git_in(repo, "rev-parse", "HEAD")
        write_paper(repo / "papers", 1, reviewers=["Ann", "bob"], data=(5, "dana"), receipts=["cy"])
        git_in(repo, "add", "papers")
        git_in(repo, "commit", "-q", "-m", "two")
        second = git_in(repo, "rev-parse", "HEAD")
        assert REAL_MERGE_COMMITS(Path("papers")) == {"PMC1": first}
        assert REAL_MERGE_COMMITS(Path("papers"), "data.yaml") == {"PMC1": second}
        assert REAL_FILED_COMMITS(Path("papers")) == {("PMC1", "reviews", "ann"): first, ("PMC1", "reviews", "bob"): second,
                                                      ("PMC1", "reproductions", "cy"): second}

    def test_a_shallow_clone_stops_the_feed(self, monkeypatch, tmp_path):
        repo = self.repo(tmp_path, monkeypatch)
        for n in (1, 2):
            write_paper(repo / "papers", n)
            git_in(repo, "add", "papers")
            git_in(repo, "commit", "-q", "-m", f"p{n}")
        shallow = tmp_path / "shallow"
        git_in(tmp_path, "clone", "-q", "--depth", "1", f"file://{repo}", str(shallow))
        monkeypatch.chdir(shallow)
        for call in (REAL_MERGE_TIMES, REAL_MERGE_COMMITS, REAL_FILED_COMMITS):
            with pytest.raises(FeedError, match="shallow clone"):
                call(Path("papers"))
        monkeypatch.chdir(repo)
        assert set(REAL_MERGE_TIMES(Path("papers"))) == {"PMC1", "PMC2"}


class TestRemoval:
    def row(self, n, task="review", slots=2):
        return {"paper": f"PMC{n}", "task": task, "title": "t", "contributor": 7, "login": "a", "merged_at": 5, "slots": slots, "filed": [], "filed_ids": [], "bound": "d" * 40}

    def test_a_held_task_that_is_no_longer_wanted_is_removed_and_a_done_one_is_not(self):
        held = {("PMC1", "review"): self.row(1), ("PMC2", "review"): self.row(2), ("PMC2", "rerun"): self.row(2, "rerun")}
        rows = {("PMC2", "review"): self.row(2), ("PMC3", "review"): self.row(3, slots=0)}
        assert desk_feed.review_items(rows, held) == [("review_remove", {"paper": "PMC1", "task": "review"}),
                                                       ("review_remove", {"paper": "PMC2", "task": "rerun"})]

    def test_a_run_removes_vanished_tasks_but_keeps_a_leased_one_and_applies_a_cap(self, monkeypatch, tmp_path, capsys):
        ctx = setup_run(monkeypatch, tmp_path, {"qa": [], "qb": []})
        monkeypatch.setattr(desk_feed, "review_sampled", lambda paper, position, commit: True)
        for n in range(1, 16):
            ctx["desk"].reviews[(f"PMC{900 + n}", "review")] = {**self.row(900 + n), "state": "queued"}
        ctx["desk"].review_leases.add(("PMC901", "review"))
        summary = go(ctx)
        assert summary["sent"]["review_remove"] == 0 and any("15 review tasks to remove of 15 held exceed the limit of 10" in r for r in summary["refusals"])
        assert len(ctx["desk"].reviews) == 15
        for n in range(5, 16):
            del ctx["desk"].reviews[(f"PMC{900 + n}", "review")]
        summary = go(ctx)
        assert summary["sent"]["review_remove"] == 4 and summary["changed"]["review_removed"] == 3 and summary["refusals"] == []
        assert sorted(ctx["desk"].reviews) == [("PMC901", "review")]


class TestRunBinding:
    def test_a_run_binds_ids_from_the_desk_held_rows_and_sends_the_bound_id(self, monkeypatch, tmp_path):
        ctx = setup_run(monkeypatch, tmp_path, {"qa": [], "qb": []})
        write_paper(ctx["root"], 1, contributor_id=7)
        monkeypatch.setattr(desk_feed, "review_sampled", lambda paper, position, commit: True)
        calls = []
        monkeypatch.setattr(desk_feed, "merged_pr_author", lambda c: calls.append(c) or fake_author_id(c))
        go(ctx)
        assert ctx["desk"].reviews[("PMC1", "review")]["contributor"] == 101 and len(calls) == 1
        go(ctx)
        assert len(calls) == 1

    def test_a_task_with_no_author_is_not_queued_and_the_run_counts_it(self, monkeypatch, tmp_path):
        ctx = setup_run(monkeypatch, tmp_path, {"qa": [], "qb": []})
        write_paper(ctx["root"], 1)
        monkeypatch.setattr(desk_feed, "review_sampled", lambda paper, position, commit: True)
        monkeypatch.setattr(desk_feed, "merged_pr_author", lambda c: None)
        summary = go(ctx)
        assert ctx["desk"].reviews == {} and summary["reviews"]["excluded"] == 1


class TestRound4:
    def sampled(self, monkeypatch):
        monkeypatch.setattr(desk_feed, "review_sampled", lambda paper, position, commit: True)
        monkeypatch.setattr(desk_feed, "rerun_sampled", lambda paper, position, commit: True)

    def test_a_re_added_paper_is_bound_to_the_newest_add_but_dated_and_drawn_from_the_first(self, monkeypatch, tmp_path):
        repo = tmp_path / "repo"
        repo.mkdir()
        git_in(repo, "init", "-q", "-b", "main")
        monkeypatch.chdir(repo)
        write_paper(repo / "papers", 1, data=(5, "dana"))
        git_in(repo, "add", "papers")
        git_in(repo, "commit", "-q", "-m", "first")
        first = git_in(repo, "rev-parse", "HEAD")
        git_in(repo, "rm", "-q", "-r", "papers")
        git_in(repo, "commit", "-q", "-m", "delete")
        write_paper(repo / "papers", 1, login="mallory", data=(9, "mallory"))
        git_in(repo, "add", "papers")
        git_in(repo, "commit", "-q", "-m", "again")
        again = git_in(repo, "rev-parse", "HEAD")
        assert REAL_MERGE_COMMITS(Path("papers")) == {"PMC1": first} and REAL_BOUND_COMMITS(Path("papers")) == {"PMC1": again}
        assert REAL_MERGE_COMMITS(Path("papers"), "data.yaml") == {"PMC1": first}
        assert REAL_BOUND_COMMITS(Path("papers"), "data.yaml") == {"PMC1": again}

    def test_a_renamed_paper_folder_keeps_its_first_add_for_the_history_check_but_has_no_bound_add(self, monkeypatch, tmp_path):
        repo = tmp_path / "repo"
        repo.mkdir()
        git_in(repo, "init", "-q", "-b", "main")
        monkeypatch.chdir(repo)
        write_paper(repo / "papers", 1)
        git_in(repo, "add", "papers")
        git_in(repo, "commit", "-q", "-m", "one")
        (repo / "papers" / "PMC2").mkdir()
        git_in(repo, "mv", "papers/PMC1/PMC1", "papers/PMC2/PMC1")
        git_in(repo, "commit", "-q", "-m", "move")
        moved = git_in(repo, "rev-parse", "HEAD")
        assert REAL_MERGE_COMMITS(Path("papers")) == {"PMC1": moved} and REAL_BOUND_COMMITS(Path("papers")) == {}

    def test_the_task_follows_the_bound_commit_a_held_id_is_re_resolved_when_it_changes(self, monkeypatch, tmp_path):
        root = tmp_path / "papers"
        write_paper(root, 1)
        self.sampled(monkeypatch)
        old_bound = "e" * 40
        held = {("PMC1", "review"): {"paper": "PMC1", "task": "review", "contributor": 55, "filed": [], "filed_ids": [], "slots": 2, "bound": old_bound}}
        asked = []
        monkeypatch.setattr(desk_feed, "bound_commits", lambda r, name="paper.yaml": {"PMC1": "f" * 40})
        rows, counts = desk_feed.review_tasks(root, held, lambda c: asked.append(c) or 777)
        assert asked == ["f" * 40] and rows[("PMC1", "review")]["contributor"] == 777 and rows[("PMC1", "review")]["bound"] == "f" * 40
        monkeypatch.setattr(desk_feed, "bound_commits", lambda r, name="paper.yaml": {"PMC1": old_bound})
        asked.clear()
        rows, _ = desk_feed.review_tasks(root, held, lambda c: asked.append(c) or 777)
        assert asked == [] and rows[("PMC1", "review")]["contributor"] == 55

    def test_a_rerun_whose_data_yaml_id_is_not_the_pull_request_author_is_excluded(self, monkeypatch, tmp_path, capsys):
        root = tmp_path / "papers"
        write_paper(root, 1, data=(5, "mallory"))
        write_paper(root, 2, data=(None, "ok"))
        self.sampled(monkeypatch)
        monkeypatch.setattr(desk_feed, "review_sampled", lambda paper, position, commit: False)
        rows, counts = desk_feed.review_tasks(root, resolve=lambda c: 666)
        assert list(rows) == [("PMC2", "rerun")] and counts["reruns_excluded"] == 1
        assert "PMC1: data.yaml names contributor id 5, but its pull request author is 666" in capsys.readouterr().err
        rows, _ = desk_feed.review_tasks(root, resolve=lambda c: 5)
        assert sorted(rows) == [("PMC1", "rerun"), ("PMC2", "rerun")]

    def test_a_retitled_paper_is_still_reviewed_and_its_first_paper_always_is(self, monkeypatch, tmp_path):
        root = tmp_path / "papers"
        write_paper(root, 1, title="A study of TSC2⁢ signalling\tin mice")
        write_paper(root, 2, title="αβγ", login="other")
        write_paper(root, 3, title="   ", login="third")
        rows, counts = desk_feed.review_tasks(root, resolve=fake_author_id)
        assert sorted(rows) == [("PMC1", "review"), ("PMC2", "review"), ("PMC3", "review")] and counts["excluded"] == 0
        assert {r["title"] for r in rows.values()} == {"PMC1", "PMC2", "PMC3"}

    def test_case_variant_filed_names_collapse_to_one_and_the_row_stays_valid(self, monkeypatch, tmp_path):
        root = tmp_path / "papers"
        folder = write_paper(root, 1)
        (folder / "reviews" / "Bob.yaml").write_text(REVIEW)
        (folder / "reviews" / "bob.yaml").write_text(REVIEW)
        self.sampled(monkeypatch)
        rows, _ = desk_feed.review_tasks(root, queued("PMC1"), fake_author_id)
        row = rows[("PMC1", "review")]
        assert row["filed"] == ["bob"] and len(row["filed_ids"]) == 1 and row["slots"] == 1

    def test_a_never_held_task_with_two_files_is_bound_too_and_goes_after_the_others(self, monkeypatch, tmp_path):
        root = tmp_path / "papers"
        write_paper(root, 1, reviewers=["ann", "ann2"])
        write_paper(root, 2, login="other")
        self.sampled(monkeypatch)
        order = []
        rows, _ = desk_feed.review_tasks(root, resolve=lambda c: order.append(c) or (500 if c[0] == "c" else fake_author_id(c)))
        assert order[0] == "a" + f"{2:039x}" and rows[("PMC1", "review")]["slots"] == 0 and rows[("PMC1", "review")]["filed_ids"] == [500]

    def test_held_tasks_whose_files_changed_are_bound_before_new_tasks(self, monkeypatch, tmp_path):
        root = tmp_path / "papers"
        write_paper(root, 1, reviewers=["ann"])
        write_paper(root, 2, login="other")
        self.sampled(monkeypatch)
        monkeypatch.setattr(desk_feed, "MAX_ID_LOOKUPS", 1)
        held = {("PMC1", "review"): {"paper": "PMC1", "task": "review", "contributor": 101, "filed": [], "filed_ids": [], "slots": 2, "bound": "a" + f"{1:039x}"}}
        rows, counts = desk_feed.review_tasks(root, held, fake_author_id)
        assert rows[("PMC1", "review")]["filed_ids"] != [] and ("PMC2", "review") not in rows and counts["id_deferred"] == 1

    def test_a_missing_author_is_looked_up_once_per_commit_in_a_run(self, monkeypatch, tmp_path):
        root = tmp_path / "papers"
        write_paper(root, 1)
        write_paper(root, 2, login="other")
        self.sampled(monkeypatch)
        monkeypatch.setattr(desk_feed, "bound_commits", lambda r, name="paper.yaml": {"PMC1": "9" * 40, "PMC2": "9" * 40})
        asked = []
        rows, counts = desk_feed.review_tasks(root, resolve=lambda c: asked.append(c))
        assert rows == {} and asked == ["9" * 40] and counts["excluded"] == 2

    def test_a_lookup_error_defers_that_task_only_and_leaves_out_a_held_row_with_a_stale_bound(self, monkeypatch, tmp_path, capsys):
        root = tmp_path / "papers"
        write_paper(root, 1)
        write_paper(root, 2, login="two")
        write_paper(root, 3, login="three")
        self.sampled(monkeypatch)
        held = {("PMC1", "review"): {"paper": "PMC1", "task": "review", "contributor": None, "filed": [], "filed_ids": [], "slots": 2, "bound": ""}}

        def resolve(commit):
            if commit.endswith("1") or commit.endswith("2"):
                raise FeedError("GitHub: GitHub answered 502")
            return 42

        rows, counts = desk_feed.review_tasks(root, held, resolve)
        assert sorted(rows) == [("PMC3", "review")]
        assert counts["id_deferred"] == 2 and "no review task for PMC2 this run: GitHub: GitHub answered 502" in capsys.readouterr().err

    def test_a_lookup_error_keeps_a_held_row_whose_bound_is_current(self, monkeypatch, tmp_path):
        root = tmp_path / "papers"
        write_paper(root, 1, reviewers=("bob",))
        self.sampled(monkeypatch)
        bound = desk_feed.bound_commits(root)["PMC1"]
        held = {("PMC1", "review"): {"paper": "PMC1", "task": "review", "contributor": 107, "login": "user7", "filed": [], "filed_ids": [],
                                     "slots": 2, "bound": bound, "title": "PMC1", "merged_at": 5}}

        def failing(commit):
            raise FeedError("GitHub: GitHub answered 502")

        rows, counts = desk_feed.review_tasks(root, held, failing)
        assert rows[("PMC1", "review")] == {**held[("PMC1", "review")], "slots": 1} and counts["id_deferred"] == 1

    def test_a_run_survives_a_lookup_error_and_still_sends_paper_items(self, monkeypatch, tmp_path):
        ctx = setup_run(monkeypatch, tmp_path, {"qa": [pmc(1)], "qb": []})
        write_paper(ctx["root"], 9)
        self.sampled(monkeypatch)
        monkeypatch.setattr(desk_feed, "merged_pr_author", lambda c: (_ for _ in ()).throw(FeedError("GitHub: down")))
        summary = go(ctx)
        assert summary["reviews"]["id_deferred"] == 1 and "PMC1" in ctx["desk"].papers and ctx["desk"].reviews == {}


class TestRound5:
    PrAuthor = desk_feed.PrAuthor

    def sampled(self, monkeypatch):
        monkeypatch.setattr(desk_feed, "review_sampled", lambda paper, position, commit: True)

    def held_stale(self):
        return {("PMC1", "review"): {"paper": "PMC1", "task": "review", "contributor": 1001, "login": "alice", "filed": [], "filed_ids": [],
                                     "slots": 2, "bound": "e" * 40, "title": "PMC1", "merged_at": 5}}

    def test_a_held_row_whose_bound_commit_changed_is_left_out_when_the_lookup_fails(self, monkeypatch, tmp_path):
        root = tmp_path / "papers"
        write_paper(root, 1, login="mallory")
        self.sampled(monkeypatch)
        held = self.held_stale()

        def failing(commit):
            raise FeedError("GitHub: GitHub answered 502")

        rows, counts = desk_feed.review_tasks(root, held, failing)
        assert rows == {} and counts["id_deferred"] == 1
        assert desk_feed.review_items(rows, held) == [("review_remove", {"paper": "PMC1", "task": "review"})]

    def test_a_held_row_whose_bound_commit_changed_is_left_out_when_the_budget_is_used_up(self, monkeypatch, tmp_path):
        root = tmp_path / "papers"
        write_paper(root, 1, login="mallory")
        self.sampled(monkeypatch)
        monkeypatch.setattr(desk_feed, "MAX_ID_LOOKUPS", 0)
        held = self.held_stale()
        rows, counts = desk_feed.review_tasks(root, held, fake_author_id)
        assert rows == {} and counts["id_deferred"] == 1 and counts["id_lookups"] == 0

    def test_a_folder_moved_through_a_pull_request_has_no_add_and_its_task_is_excluded_named_and_removed(self, monkeypatch, tmp_path, capsys):
        repo = tmp_path / "repo"
        repo.mkdir()
        git_in(repo, "init", "-q", "-b", "main")
        monkeypatch.chdir(repo)
        write_paper(repo / "papers", 1, login="alice", data=(5, "alice"))
        git_in(repo, "add", "papers")
        git_in(repo, "commit", "-q", "-m", "alice adds")
        (repo / "papers" / "PMC2").mkdir()
        git_in(repo, "mv", "papers/PMC1/PMC1", "papers/PMC2/PMC1")
        git_in(repo, "commit", "-q", "-m", "owner moves")
        for name, real in (("merge_times", REAL_MERGE_TIMES), ("merge_commits", REAL_MERGE_COMMITS),
                           ("bound_commits", REAL_BOUND_COMMITS), ("filed_commits", REAL_FILED_COMMITS)):
            monkeypatch.setattr(desk_feed, name, real)
        self.sampled(monkeypatch)
        monkeypatch.setattr(desk_feed, "rerun_sampled", lambda paper, position, commit: True)
        held = {("PMC1", "review"): {**self.held_stale()[("PMC1", "review")]}, ("PMC1", "rerun"): {**self.held_stale()[("PMC1", "review")], "task": "rerun"}}
        rows, counts = desk_feed.review_tasks(repo / "papers", held, lambda c: pytest.fail("looked up"))
        assert rows == {} and counts["excluded"] == 1 and counts["reruns_excluded"] == 1
        err = capsys.readouterr().err
        assert "no review task for PMC1: paper.yaml arrived by a move" in err and "no rerun task for PMC1: data.yaml arrived by a move" in err
        assert [kind for kind, _ in desk_feed.review_items(rows, held)] == ["review_remove", "review_remove"]

    def test_a_paper_restored_by_a_maintainer_for_someone_else_is_excluded(self, monkeypatch, tmp_path, capsys):
        root = tmp_path / "papers"
        write_paper(root, 1, login="Alice")
        self.sampled(monkeypatch)
        for association in ("OWNER", "MEMBER", "COLLABORATOR"):
            rows, counts = desk_feed.review_tasks(root, resolve=lambda c, a=association: self.PrAuthor(1, "owner", a))
            assert rows == {} and counts["excluded"] == 1, association
        assert "added by a maintainer (owner) but names contributor alice" in capsys.readouterr().err

    def test_logins_are_not_compared_for_other_authors_and_a_maintainers_own_paper_is_kept(self, monkeypatch, tmp_path):
        root = tmp_path / "papers"
        write_paper(root, 1, login="Alice")
        self.sampled(monkeypatch)
        for association in ("NONE", "CONTRIBUTOR", "FIRST_TIME_CONTRIBUTOR"):
            rows, _ = desk_feed.review_tasks(root, resolve=lambda c, a=association: self.PrAuthor(7, "someone_else", a))
            assert rows[("PMC1", "review")]["contributor"] == 7, association
        rows, _ = desk_feed.review_tasks(root, resolve=lambda c: self.PrAuthor(7, "alice", "OWNER"))
        assert rows[("PMC1", "review")]["contributor"] == 7

    def test_the_real_lookup_reads_author_association_and_the_login(self, monkeypatch):
        sha = "ab" * 20
        monkeypatch.setattr(paper_search, "_github", lambda path: [{"merged_at": "t", "merge_commit_sha": sha, "author_association": "OWNER",
                                                                   "user": {"id": 3, "login": "Owner"}}])
        assert REAL_PR_AUTHOR(sha) == desk_feed.PrAuthor(3, "owner", "OWNER")

    @pytest.mark.parametrize("association", [None, 5, "", "owner", "STRANGER"])
    def test_a_missing_or_unknown_author_association_stops_the_lookup(self, monkeypatch, association):
        sha = "ab" * 20
        pull = {"merged_at": "t", "merge_commit_sha": sha, "user": {"id": 3, "login": "x"}}
        if association is not None:
            pull["author_association"] = association
        monkeypatch.setattr(paper_search, "_github", lambda path: [pull])
        with pytest.raises(desk_feed.AssociationError, match="author_association"):
            REAL_PR_AUTHOR(sha)

    @pytest.mark.parametrize("association", ["OWNER", "MEMBER", "COLLABORATOR", "CONTRIBUTOR", "FIRST_TIME_CONTRIBUTOR", "FIRST_TIMER", "MANNEQUIN", "NONE"])
    def test_every_documented_association_is_accepted(self, monkeypatch, association):
        sha = "ab" * 20
        monkeypatch.setattr(paper_search, "_github", lambda path: [{"merged_at": "t", "merge_commit_sha": sha, "author_association": association,
                                                                   "user": {"id": 3, "login": "x"}}])
        assert REAL_PR_AUTHOR(sha).association == association


class TestFollowups:
    PrAuthor = desk_feed.PrAuthor

    def setup(self, monkeypatch, root, moved=False):
        monkeypatch.setattr(desk_feed, "review_sampled", lambda paper, position, commit: True)
        monkeypatch.setattr(desk_feed, "rerun_sampled", lambda paper, position, commit: True)
        if moved:
            monkeypatch.setattr(desk_feed, "bound_commits", lambda r, name="paper.yaml": {
                p.parent.name: ("e" if name == "paper.yaml" else "f") + f"{int(p.parent.name[3:]):039x}" for p in sorted(r.rglob(name))})

    def test_a_restored_paper_by_a_stranger_is_excluded_when_the_login_differs(self, monkeypatch, tmp_path, capsys):
        root = tmp_path / "papers"
        write_paper(root, 1, login="alice")
        self.setup(monkeypatch, root, moved=True)
        rows, counts = desk_feed.review_tasks(root, resolve=lambda c: self.PrAuthor(7 if c[0] in "ef" else 100, "mallory", "NONE"))
        assert rows == {} and counts["excluded"] == 1 and "added again (mallory) but names contributor alice" in capsys.readouterr().err
        rows, _ = desk_feed.review_tasks(root, resolve=lambda c: self.PrAuthor(7, "alice", "NONE"))
        assert rows[("PMC1", "review")]["contributor"] == 7

    def test_a_first_add_is_never_compared(self, monkeypatch, tmp_path):
        root = tmp_path / "papers"
        write_paper(root, 1, login="alice")
        self.setup(monkeypatch, root)
        rows, _ = desk_feed.review_tasks(root, resolve=lambda c: self.PrAuthor(7, "renamed_account", "NONE"))
        assert rows[("PMC1", "review")]["contributor"] == 7

    def test_a_maintainer_rerun_for_someone_else_is_excluded(self, monkeypatch, tmp_path, capsys):
        root = tmp_path / "papers"
        write_paper(root, 1, login="alice", data=(5, "alice"))
        self.setup(monkeypatch, root)
        resolve = lambda c: self.PrAuthor(5, "owner" if c[0] == "b" else "alice", "OWNER" if c[0] == "b" else "NONE")
        rows, counts = desk_feed.review_tasks(root, resolve=resolve)
        assert ("PMC1", "rerun") not in rows and ("PMC1", "review") in rows and counts["reruns_excluded"] == 1
        assert "no rerun task for PMC1: its yaml was added by a maintainer (owner) but names contributor alice" in capsys.readouterr().err

    def test_a_restored_rerun_by_a_stranger_is_excluded_when_the_login_differs(self, monkeypatch, tmp_path):
        root = tmp_path / "papers"
        write_paper(root, 1, login="alice", data=(5, "alice"))
        self.setup(monkeypatch, root, moved=True)
        rows, counts = desk_feed.review_tasks(root, resolve=lambda c: self.PrAuthor(5 if c[0] in "ef" else 100, "mallory", "NONE"))
        assert rows == {} and counts["reruns_excluded"] == 1

    def test_a_maintainer_add_with_nothing_to_compare_is_excluded(self, monkeypatch, tmp_path, capsys):
        root = tmp_path / "papers"
        write_paper(root, 1, login="", contributor_id=7, data=(None, "alice"))
        self.setup(monkeypatch, root)
        rows, counts = desk_feed.review_tasks(root, resolve=lambda c: self.PrAuthor(7, "owner", "MEMBER"))
        assert rows == {} and counts["excluded"] == 1 and counts["reruns_excluded"] == 1
        err = capsys.readouterr().err
        assert "no review task for PMC1: its review yaml was added by a maintainer (owner) but names no login" in err
        assert "no rerun task for PMC1: its rerun yaml was added by a maintainer (owner) but names no contributor_id" in err
        rows, _ = desk_feed.review_tasks(root, resolve=lambda c: self.PrAuthor(7, "owner", "NONE"))
        assert ("PMC1", "review") in rows and ("PMC1", "rerun") in rows


class TestStaleReviews:
    PrAuthor = desk_feed.PrAuthor

    def sampled(self, monkeypatch):
        monkeypatch.setattr(desk_feed, "review_sampled", lambda paper, position, commit: True)

    def stale(self, folder, who):
        (folder / "reviews" / f"{who}.yaml").write_text("claims_sha256: " + "f" * 64 + "\n")

    def test_a_stale_review_frees_its_slot_but_its_filer_stays_listed(self, monkeypatch, tmp_path):
        root = tmp_path / "papers"
        folder = write_paper(root, 1, reviewers=("bob", "cy"))
        self.sampled(monkeypatch)
        row = desk_feed.review_tasks(root, resolve=fake_author_id)[0][("PMC1", "review")]
        assert row["slots"] == 0 and row["filed"] == ["bob", "cy"]
        self.stale(folder, "cy")
        row = desk_feed.review_tasks(root, resolve=fake_author_id)[0][("PMC1", "review")]
        assert row["slots"] == 1 and row["filed"] == ["bob", "cy"] and len(row["filed_ids"]) == 2
        self.stale(folder, "bob")
        row = desk_feed.review_tasks(root, resolve=fake_author_id)[0][("PMC1", "review")]
        assert row["slots"] == 2 and row["filed"] == ["bob", "cy"] and len(row["filed_ids"]) == 2

    def test_a_dry_run_counts_only_fresh_reviews(self, monkeypatch, tmp_path):
        root = tmp_path / "papers"
        folder = write_paper(root, 1, reviewers=("bob", "cy"))
        self.stale(folder, "bob")
        self.sampled(monkeypatch)
        row = desk_feed.review_tasks(root)[0][("PMC1", "review")]
        assert row["slots"] == 1 and row["filed"] == ["bob", "cy"]

    def test_a_task_with_a_stale_review_is_not_reused_from_a_held_row_and_a_done_task_is_sent_again(self, monkeypatch, tmp_path):
        root = tmp_path / "papers"
        folder = write_paper(root, 1, reviewers=("bob", "cy"))
        self.sampled(monkeypatch)
        rows, _ = desk_feed.review_tasks(root, resolve=fake_author_id)
        done = {("PMC1", "review"): {**rows[("PMC1", "review")], "slots": 0}}
        assert desk_feed.review_items(rows, {}) == []
        self.stale(folder, "cy")
        held = {("PMC1", "review"): {**done[("PMC1", "review")], "slots": 2}}
        rows, _ = desk_feed.review_tasks(root, held, fake_author_id)
        assert rows[("PMC1", "review")]["slots"] == 1
        assert [kind for kind, _ in desk_feed.review_items(rows, {})] == ["review_upsert"]

    def test_a_review_the_desk_cannot_read_counts_as_fresh_as_in_the_gate(self, monkeypatch, tmp_path):
        root = tmp_path / "papers"
        folder = write_paper(root, 1, reviewers=("bob", "dee"))
        (folder / "reviews" / "bob.yaml").write_text("x: 1\n")
        self.stale(folder, "dee")
        self.sampled(monkeypatch)
        row = desk_feed.review_tasks(root, resolve=fake_author_id)[0][("PMC1", "review")]
        assert row["slots"] == 1 and row["filed"] == ["bob", "dee"]
        (folder / "reviews" / "dee.yaml").write_text(": : [\n")
        assert desk_feed.review_tasks(root, resolve=fake_author_id)[0][("PMC1", "review")]["slots"] == 0
        self.stale(folder, "dee")
        (folder / "claims.yaml").unlink()
        assert desk_feed.review_tasks(root, resolve=fake_author_id)[0][("PMC1", "review")]["slots"] == 0

    def test_more_reviewers_than_the_desk_can_list_exclude_the_task(self, monkeypatch, tmp_path):
        root = tmp_path / "papers"
        write_paper(root, 1, reviewers=tuple(f"u{i}" for i in range(desk_feed.FILED_MAX + 1)))
        self.sampled(monkeypatch)
        rows, counts = desk_feed.review_tasks(root, resolve=fake_author_id)
        assert rows == {} and counts["excluded"] == 1

    def test_real_git_corrected_claims_offer_the_paper_again_to_a_third_account_only(self, monkeypatch, tmp_path):
        repo = tmp_path / "repo"
        repo.mkdir()
        git_in(repo, "init", "-q", "-b", "main")
        monkeypatch.chdir(repo)
        folder = write_paper(repo / "papers", 1, login="alice")
        git_in(repo, "add", "papers")
        git_in(repo, "commit", "-q", "-m", "alice")
        for who in ("bob", "cy"):
            (folder / "reviews" / f"{who}.yaml").write_text(REVIEW)
            git_in(repo, "add", "papers")
            git_in(repo, "commit", "-q", "-m", who)
        for name, real in (("merge_times", REAL_MERGE_TIMES), ("merge_commits", REAL_MERGE_COMMITS),
                           ("bound_commits", REAL_BOUND_COMMITS), ("filed_commits", REAL_FILED_COMMITS)):
            monkeypatch.setattr(desk_feed, name, real)
        self.sampled(monkeypatch)
        ids = {"alice": 1, "bob": 2, "cy": 3}
        resolve = lambda commit: self.PrAuthor(ids[git_in(repo, "log", "-1", "--format=%s", commit)], None, "NONE")
        rows, _ = desk_feed.review_tasks(repo / "papers", resolve=resolve)
        assert rows[("PMC1", "review")]["slots"] == 0
        (folder / "claims.yaml").write_text("claims: [{id: c1}]\n")
        git_in(repo, "commit", "-q", "-am", "alice")
        rows, _ = desk_feed.review_tasks(repo / "papers", resolve=resolve)
        row = rows[("PMC1", "review")]
        assert row["slots"] == 2 and row["contributor"] == 1 and row["filed"] == ["bob", "cy"] and row["filed_ids"] == [2, 3]
        assert [kind for kind, _ in desk_feed.review_items(rows, {})] == ["review_upsert"]

    def test_an_unknown_association_defers_the_task_and_makes_the_run_a_refusal_but_a_gateway_error_does_not(self, monkeypatch, tmp_path):
        ctx = setup_run(monkeypatch, tmp_path, {"qa": [pmc(1)], "qb": []})
        write_paper(ctx["root"], 9)
        self.sampled(monkeypatch)
        monkeypatch.setattr(desk_feed, "merged_pr_author", lambda c: (_ for _ in ()).throw(desk_feed.AssociationError("no association")))
        summary = go(ctx)
        assert summary["reviews"]["association_deferred"] == 1 and summary["reviews"]["id_deferred"] == 1
        assert any("author_association" in r for r in summary["refusals"])
        monkeypatch.setattr(desk_feed, "merged_pr_author", lambda c: (_ for _ in ()).throw(FeedError("GitHub: down")))
        summary = go(ctx)
        assert summary["reviews"]["association_deferred"] == 0 and summary["reviews"]["id_deferred"] == 1
        assert not any("author_association" in r for r in summary["refusals"])

    def test_a_re_adder_who_is_the_held_contributor_is_not_compared_by_login(self, monkeypatch, tmp_path):
        root = tmp_path / "papers"
        write_paper(root, 1, login="alice")
        monkeypatch.setattr(desk_feed, "review_sampled", lambda paper, position, commit: True)
        monkeypatch.setattr(desk_feed, "bound_commits", lambda r, name="paper.yaml": {"PMC1": "e" * 40})
        held = {("PMC1", "review"): {"paper": "PMC1", "task": "review", "contributor": 7, "login": "alice", "filed": [], "filed_ids": [],
                                     "slots": 2, "bound": "d" * 40, "title": "PMC1", "merged_at": 5}}
        rows, _ = desk_feed.review_tasks(root, held, lambda c: self.PrAuthor(7, "alice_renamed", "NONE"))
        assert rows[("PMC1", "review")]["contributor"] == 7
        rows, counts = desk_feed.review_tasks(root, held, lambda c: self.PrAuthor(8 if c[0] == "e" else 100, "alice_renamed", "NONE"))
        assert rows == {} and counts["excluded"] == 1
        rows, counts = desk_feed.review_tasks(root, held, lambda c: self.PrAuthor(7, "owner", "OWNER"))
        assert rows == {} and counts["excluded"] == 1

    def test_a_re_add_by_the_first_adder_after_a_rename_is_kept_with_no_held_row(self, monkeypatch, tmp_path):
        root = tmp_path / "papers"
        write_paper(root, 1, login="alice")
        monkeypatch.setattr(desk_feed, "review_sampled", lambda paper, position, commit: True)
        monkeypatch.setattr(desk_feed, "bound_commits", lambda r, name="paper.yaml": {"PMC1": "e" * 40})
        asked = []
        rows, _ = desk_feed.review_tasks(root, {}, lambda c: asked.append(c) or self.PrAuthor(7, "alice_renamed", "NONE"))
        assert rows[("PMC1", "review")]["contributor"] == 7 and asked == ["e" * 40, "a" + f"{1:039x}"]
        rows, counts = desk_feed.review_tasks(root, {}, lambda c: self.PrAuthor(7 if c[0] == "e" else 8, "alice_renamed", "NONE"))
        assert rows == {} and counts["excluded"] == 1

    def lifecycle_repo(self, monkeypatch, tmp_path):
        repo = tmp_path / "repo"
        repo.mkdir()
        git_in(repo, "init", "-q", "-b", "main")
        monkeypatch.chdir(repo)

        def commit(when, who):
            env = {**GIT_ENV, "GIT_COMMITTER_DATE": f"{when} +0000", "GIT_AUTHOR_DATE": f"{when} +0000"}
            subprocess.run(["git", "add", "-A", "papers"], cwd=repo, env=env, check=True)
            subprocess.run(["git", "commit", "-q", "-m", who], cwd=repo, env=env, check=True)

        folder = write_paper(repo / "papers", 1, login="alice")
        commit(1_700_000_000, "alice")
        for n, who in enumerate(("bob", "cy")):
            (folder / "reviews" / f"{who}.yaml").write_text(REVIEW)
            commit(1_700_000_100 + n, who)
        for name, real in (("merge_times", REAL_MERGE_TIMES), ("merge_commits", REAL_MERGE_COMMITS), ("bound_commits", REAL_BOUND_COMMITS),
                           ("filed_commits", REAL_FILED_COMMITS), ("claims_times", REAL_CLAIMS_TIMES), ("review_times", REAL_REVIEW_TIMES)):
            monkeypatch.setattr(desk_feed, name, real)
        self.sampled(monkeypatch)
        ids = {"alice": 1, "bob": 2, "cy": 3}
        looked = []
        resolve = lambda c: looked.append(c) or self.PrAuthor(ids[git_in(repo, "log", "-1", "--format=%s", c)], None, "NONE")
        return repo, folder, commit, resolve, looked

    def test_real_git_a_claims_edit_reopens_dated_by_the_edit_and_a_revert_closes_it_again(self, monkeypatch, tmp_path):
        repo, folder, commit, resolve, looked = self.lifecycle_repo(monkeypatch, tmp_path)
        papers = repo / "papers"
        held = {}
        rows, _ = desk_feed.review_tasks(papers, held, resolve)
        assert rows[("PMC1", "review")]["slots"] == 0
        (folder / "claims.yaml").write_text("claims: [{id: c1}]\n")
        commit(1_700_900_000, "alice")
        rows, _ = desk_feed.review_tasks(papers, held, resolve)
        row = rows[("PMC1", "review")]
        assert row["slots"] == 2 and row["merged_at"] == 1_700_900_000
        held = {("PMC1", "review"): row}
        looked.clear()
        rows, counts = desk_feed.review_tasks(papers, held, resolve)
        assert rows == held and looked == [] and counts["id_lookups"] == 0
        (folder / "claims.yaml").write_text(CLAIMS)
        commit(1_700_900_500, "alice")
        rows, _ = desk_feed.review_tasks(papers, held, resolve)
        assert rows[("PMC1", "review")]["slots"] == 0 and rows[("PMC1", "review")]["merged_at"] == 1_700_000_000
        assert desk_feed.review_items(rows, held) == [("review_done", {"paper": "PMC1", "task": "review"})]

    def test_real_git_a_task_with_a_stale_review_costs_no_lookups_when_nothing_changed(self, monkeypatch, tmp_path):
        repo, folder, commit, resolve, looked = self.lifecycle_repo(monkeypatch, tmp_path)
        (folder / "claims.yaml").write_text("claims: [{id: c1}]\n")
        commit(1_700_900_000, "alice")
        (folder / "reviews" / "dee.yaml").write_text(f"claims_sha256: {hashlib.sha256((folder / 'claims.yaml').read_bytes()).hexdigest()}\n")
        commit(1_700_900_100, "bob")
        rows, _ = desk_feed.review_tasks(repo / "papers", {}, resolve)
        row = rows[("PMC1", "review")]
        assert row["slots"] == 1 and row["filed"] == ["bob", "cy", "dee"] and len(looked) >= 4
        looked.clear()
        again, counts = desk_feed.review_tasks(repo / "papers", {("PMC1", "review"): row}, resolve)
        assert again[("PMC1", "review")] == row and looked == [] and counts["id_lookups"] == 0

    def test_a_symlinked_claims_file_leaves_that_paper_out_and_fails_the_run_but_not_the_others(self, monkeypatch, tmp_path, capsys):
        ctx = setup_run(monkeypatch, tmp_path, {"qa": [pmc(1)], "qb": []})
        bad = write_paper(ctx["root"], 8, reviewers=("bob",))
        (bad / "claims.yaml").unlink()
        (bad / "claims.yaml").symlink_to(bad / "paper.yaml")
        write_paper(ctx["root"], 9, reviewers=("bob",))
        self.sampled(monkeypatch)
        summary = go(ctx)
        assert summary["reviews"]["claims_unreadable"] == 1
        assert any("claims.yaml is a symlink" in r for r in summary["refusals"])
        assert sorted(paper for paper, _ in ctx["desk"].reviews) == ["PMC9"]
        assert "no review task for PMC8: claims.yaml cannot be read" in capsys.readouterr().err

    def test_a_kept_held_row_gets_its_slots_from_the_fresh_count_on_a_lookup_error_and_on_a_spent_budget(self, monkeypatch, tmp_path):
        root = tmp_path / "papers"
        write_paper(root, 1, reviewers=("bob", "cy", "dee"))
        self.sampled(monkeypatch)
        bound = desk_feed.bound_commits(root)["PMC1"]
        held = {("PMC1", "review"): {"paper": "PMC1", "task": "review", "contributor": 101, "login": "user7", "filed": ["bob", "cy"], "filed_ids": [],
                                     "slots": 2, "bound": bound, "title": "PMC1", "merged_at": 5}}

        def failing(commit):
            raise FeedError("GitHub: GitHub answered 502")

        rows, counts = desk_feed.review_tasks(root, held, failing)
        assert rows[("PMC1", "review")]["slots"] == 0 and rows[("PMC1", "review")]["filed"] == ["bob", "cy"] and counts["id_deferred"] == 1
        assert desk_feed.review_items(rows, held) == [("review_done", {"paper": "PMC1", "task": "review"})]
        monkeypatch.setattr(desk_feed, "MAX_ID_LOOKUPS", 0)
        rows, _ = desk_feed.review_tasks(root, held, fake_author_id)
        assert rows[("PMC1", "review")]["slots"] == 0

    def test_twenty_review_files_are_full_whatever_their_freshness(self, monkeypatch, tmp_path):
        root = tmp_path / "papers"
        folder = write_paper(root, 1, reviewers=tuple(f"u{i}" for i in range(desk_feed.REVIEW_MAX_FILES)))
        for i in range(18):
            self.stale(folder, f"u{i}")
        self.sampled(monkeypatch)
        assert desk_feed.REVIEW_MAX_FILES == 20
        assert desk_feed.review_tasks(root, resolve=fake_author_id)[0][("PMC1", "review")]["slots"] == 0
        assert desk_feed.review_tasks(root)[0][("PMC1", "review")]["slots"] == 0
        (folder / "reviews" / "u19.yaml").unlink()
        row = desk_feed.review_tasks(root, resolve=fake_author_id)[0][("PMC1", "review")]
        assert row["slots"] == 1 and len(row["filed"]) == 19

    def test_a_re_add_check_is_charged_to_the_lookup_budget(self, monkeypatch, tmp_path):
        root = tmp_path / "papers"
        write_paper(root, 1, login="alice")
        monkeypatch.setattr(desk_feed, "review_sampled", lambda paper, position, commit: True)
        monkeypatch.setattr(desk_feed, "bound_commits", lambda r, name="paper.yaml": {"PMC1": "e" * 40})
        monkeypatch.setattr(desk_feed, "MAX_ID_LOOKUPS", 1)
        asked = []
        rows, counts = desk_feed.review_tasks(root, {}, lambda c: asked.append(c) or self.PrAuthor(7, "alice_renamed", "NONE"))
        assert rows == {} and asked == [] and counts["id_deferred"] == 1
        monkeypatch.setattr(desk_feed, "MAX_ID_LOOKUPS", 2)
        rows, _ = desk_feed.review_tasks(root, {}, lambda c: self.PrAuthor(7, "alice_renamed", "NONE"))
        assert ("PMC1", "review") in rows

    def history(self, monkeypatch, tmp_path):
        repo = tmp_path / "repo"
        repo.mkdir()
        git_in(repo, "init", "-q", "-b", "main")
        monkeypatch.chdir(repo)

        def run(when, *args):
            env = {**GIT_ENV, "GIT_COMMITTER_DATE": f"{when} +0000", "GIT_AUTHOR_DATE": f"{when} +0000"}
            subprocess.run(["git", *args], cwd=repo, env=env, check=True, capture_output=True)

        def commit(when, who):
            run(when, "add", "-A", "papers")
            run(when, "commit", "-q", "-m", who)

        folder = write_paper(repo / "papers", 1, login="alice")
        commit(1_700_000_000, "alice")
        (folder / "reviews" / "bob.yaml").write_text(REVIEW)
        commit(1_700_000_100, "bob")
        for name, real in (("merge_times", REAL_MERGE_TIMES), ("merge_commits", REAL_MERGE_COMMITS), ("bound_commits", REAL_BOUND_COMMITS),
                           ("filed_commits", REAL_FILED_COMMITS), ("claims_times", REAL_CLAIMS_TIMES), ("review_times", REAL_REVIEW_TIMES)):
            monkeypatch.setattr(desk_feed, name, real)
        self.sampled(monkeypatch)
        ids = {"alice": 1, "bob": 2}
        resolve = lambda c: self.PrAuthor(ids.get(git_in(repo, "log", "-1", "--format=%s", c), 9), None, "NONE")
        return repo, folder, run, commit, resolve

    def test_real_git_later_edits_do_not_move_the_reopen_date_and_a_day_later_the_default_path_offers_it(self, monkeypatch, tmp_path):
        repo, folder, run, commit, resolve = self.history(monkeypatch, tmp_path)
        first = 1_700_100_000
        for n, when in enumerate((first, first + 60_000, first + 120_000)):
            (folder / "claims.yaml").write_text(f"claims: [{{id: c{n}}}]\n")
            commit(when, "alice")
            row = desk_feed.review_tasks(repo / "papers", resolve=resolve)[0][("PMC1", "review")]
            assert row["merged_at"] == first and row["slots"] == 2
        now = first + 86_400 + 1
        assert row["merged_at"] <= now - 86_400

    def test_real_git_a_new_review_that_goes_stale_moves_the_date(self, monkeypatch, tmp_path):
        repo, folder, run, commit, resolve = self.history(monkeypatch, tmp_path)
        (folder / "claims.yaml").write_text("claims: [{id: c1}]\n")
        commit(1_700_100_000, "alice")
        (folder / "reviews" / "cy.yaml").write_text("claims_sha256: " + hashlib.sha256((folder / "claims.yaml").read_bytes()).hexdigest() + "\n")
        commit(1_700_200_000, "cy")
        (folder / "claims.yaml").write_text("claims: [{id: c2}]\n")
        commit(1_700_300_000, "alice")
        row = desk_feed.review_tasks(repo / "papers", resolve=resolve)[0][("PMC1", "review")]
        assert row["slots"] == 2 and row["merged_at"] == 1_700_300_000

    def test_real_git_a_merge_commit_on_the_first_parent_line_dates_the_reopen_and_side_commits_are_ignored(self, monkeypatch, tmp_path):
        repo, folder, run, commit, resolve = self.history(monkeypatch, tmp_path)
        git_in(repo, "checkout", "-q", "-b", "side")
        (folder / "claims.yaml").write_text("claims: [{id: c1}]\n")
        commit(1_700_150_000, "alice")
        git_in(repo, "checkout", "-q", "main")
        (folder / "reviews" / "other.txt").write_text("x\n")
        commit(1_700_160_000, "alice")
        run(1_700_900_000, "merge", "--no-ff", "-q", "-m", "alice", "side")
        assert desk_feed.claims_times(repo / "papers") == {"PMC1": [1_700_000_000, 1_700_900_000]}
        row = desk_feed.review_tasks(repo / "papers", resolve=resolve)[0][("PMC1", "review")]
        assert row["slots"] == 2 and row["merged_at"] == 1_700_900_000

    def test_a_git_time_that_cannot_be_read_is_a_feed_error(self, monkeypatch, tmp_path):
        class Done:
            returncode, stderr = 0, ""
            stdout = "@notatime\npapers/PMC1/PMC1/claims.yaml\n"
        monkeypatch.setattr(desk_feed.subprocess, "run", lambda *a, **k: Done())
        with pytest.raises(FeedError, match="unreadable time"):
            REAL_CLAIMS_TIMES(tmp_path)

    def review_of(self, claims: str) -> str:
        from a4b.claims_hash import claims_content_sha256

        raw = claims.encode()
        return yaml.safe_dump({"claims_sha256": hashlib.sha256(raw).hexdigest(), "claims_content_sha256": claims_content_sha256(raw)})

    def test_twenty_review_files_that_are_all_stale_are_still_full_and_nineteen_are_not(self, monkeypatch, tmp_path):
        root = tmp_path / "papers"
        folder = write_paper(root, 1, reviewers=tuple(f"u{i}" for i in range(desk_feed.REVIEW_MAX_FILES)))
        for i in range(desk_feed.REVIEW_MAX_FILES):
            self.stale(folder, f"u{i}")
        self.sampled(monkeypatch)
        assert desk_feed.review_tasks(root, resolve=fake_author_id)[0][("PMC1", "review")]["slots"] == 0
        assert desk_feed.review_tasks(root)[0][("PMC1", "review")]["slots"] == 0
        (folder / "reviews" / "u19.yaml").unlink()
        row = desk_feed.review_tasks(root, resolve=fake_author_id)[0][("PMC1", "review")]
        assert row["slots"] == 2 and len(row["filed"]) == 19

    def test_real_git_the_reopen_date_never_precedes_the_merge(self, monkeypatch, tmp_path):
        repo = tmp_path / "repo"
        repo.mkdir()
        git_in(repo, "init", "-q", "-b", "main")
        monkeypatch.chdir(repo)

        def commit(when, who, *paths):
            env = {**GIT_ENV, "GIT_COMMITTER_DATE": f"{when} +0000", "GIT_AUTHOR_DATE": f"{when} +0000"}
            subprocess.run(["git", "add", "-A", *paths], cwd=repo, env=env, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-q", "-m", who], cwd=repo, env=env, check=True, capture_output=True)

        folder = write_paper(repo / "papers", 1, login="alice")
        commit(1_700_000_000, "alice", "papers/PMC1/PMC1/claims.yaml")
        commit(1_700_500_000, "alice", "papers")
        self.stale(folder, "cy")
        commit(1_700_600_000, "cy", "papers")
        for name, real in (("merge_times", REAL_MERGE_TIMES), ("merge_commits", REAL_MERGE_COMMITS), ("bound_commits", REAL_BOUND_COMMITS),
                           ("filed_commits", REAL_FILED_COMMITS), ("claims_times", REAL_CLAIMS_TIMES), ("review_times", REAL_REVIEW_TIMES)):
            monkeypatch.setattr(desk_feed, name, real)
        self.sampled(monkeypatch)
        assert desk_feed.claims_times(repo / "papers")["PMC1"] == [1_700_000_000]
        row = desk_feed.review_tasks(repo / "papers", resolve=lambda c: self.PrAuthor(1, None, "NONE"))[0][("PMC1", "review")]
        assert row["merged_at"] == 1_700_500_000

    def test_real_git_a_review_staled_by_no_later_edit_dates_the_reopen_at_the_newest_claims_edit(self, monkeypatch, tmp_path):
        repo, folder, run, commit, resolve = self.history(monkeypatch, tmp_path)
        (folder / "claims.yaml").write_text("claims: [{id: c1}]\n")
        commit(1_700_100_000, "alice")
        self.stale(folder, "cy")
        commit(1_700_200_000, "cy")
        row = desk_feed.review_tasks(repo / "papers", resolve=resolve)[0][("PMC1", "review")]
        assert row["merged_at"] == 1_700_100_000

    def test_real_git_an_edit_in_the_same_second_as_the_newest_stale_review_is_not_later(self, monkeypatch, tmp_path):
        repo, folder, run, commit, resolve = self.history(monkeypatch, tmp_path)
        (folder / "reviews" / "bob.yaml").unlink()
        (folder / "claims.yaml").write_text("claims: [{id: c1}]\n")
        commit(1_700_050_000, "alice")
        (folder / "reviews" / "cy.yaml").write_text(self.review_of("claims: [{id: c1}]\n"))
        commit(1_700_100_000, "cy")
        (folder / "claims.yaml").write_text("claims: [{id: c2}]\n")
        commit(1_700_100_000, "alice")
        (folder / "claims.yaml").write_text("claims: [{id: c3}]\n")
        commit(1_700_200_000, "alice")
        row = desk_feed.review_tasks(repo / "papers", resolve=resolve)[0][("PMC1", "review")]
        assert row["slots"] == 2 and row["merged_at"] == 1_700_200_000

    def test_real_git_only_stale_reviews_choose_the_reopen_date(self, monkeypatch, tmp_path):
        repo, folder, run, commit, resolve = self.history(monkeypatch, tmp_path)
        (folder / "reviews" / "bob.yaml").unlink()
        (folder / "claims.yaml").write_text("claims: [{id: c1}]\n")
        commit(1_700_050_000, "alice")
        (folder / "reviews" / "stale.yaml").write_text(self.review_of("claims: [{id: c1}]\n"))
        commit(1_700_100_000, "stale")
        (folder / "claims.yaml").write_text("claims: [{id: c2}]\n")
        commit(1_700_200_000, "alice")
        (folder / "claims.yaml").write_text("claims: [{id: c3}]\n")
        commit(1_700_300_000, "alice")
        (folder / "reviews" / "fresh.yaml").write_text(self.review_of("claims: [{id: c3}]\n"))
        commit(1_700_500_000, "fresh")
        row = desk_feed.review_tasks(repo / "papers", resolve=resolve)[0][("PMC1", "review")]
        assert row["slots"] == 1 and row["merged_at"] == 1_700_200_000

    def test_real_git_a_stale_review_with_no_add_time_stops_the_feed(self, monkeypatch, tmp_path):
        repo, folder, run, commit, resolve = self.history(monkeypatch, tmp_path)
        (folder / "claims.yaml").write_text("claims: [{id: c1}]\n")
        commit(1_700_100_000, "alice")
        self.stale(folder, "untracked")
        with pytest.raises(FeedError, match="no add time in git for the stale review"):
            desk_feed.review_tasks(repo / "papers", resolve=resolve)

    def test_a_kept_row_keeps_filed_and_filed_ids_together_so_the_next_run_looks_the_filer_up(self, monkeypatch, tmp_path):
        root = tmp_path / "papers"
        write_paper(root, 1, reviewers=("bob",))
        self.sampled(monkeypatch)
        bound = desk_feed.bound_commits(root)["PMC1"]
        held = {("PMC1", "review"): {"paper": "PMC1", "task": "review", "contributor": 107, "login": "user7", "filed": [], "filed_ids": [],
                                     "slots": 2, "bound": bound, "title": "PMC1", "merged_at": 5}}

        def failing(commit):
            raise FeedError("GitHub: GitHub answered 502")

        rows, counts = desk_feed.review_tasks(root, held, failing)
        row = rows[("PMC1", "review")]
        assert row["filed"] == [] and row["filed_ids"] == [] and row["slots"] == 1 and counts["id_deferred"] == 1
        looked = []
        rows2, _ = desk_feed.review_tasks(root, rows, lambda c: looked.append(c) or fake_author_id(c))
        row2 = rows2[("PMC1", "review")]
        assert row2["filed"] == ["bob"] and len(row2["filed_ids"]) == 1 and looked

    def test_the_first_add_read_is_made_once_for_a_run(self, monkeypatch, tmp_path):
        repo, folder, run, commit, resolve = self.history(monkeypatch, tmp_path)
        (folder / "claims.yaml").write_text("claims: [{id: c1}]\n")
        commit(1_700_100_000, "alice")
        self.stale(folder, "cy")
        commit(1_700_200_000, "cy")
        calls = []
        real_run = subprocess.run
        monkeypatch.setattr(desk_feed.subprocess, "run", lambda cmd, *a, **k: calls.append(cmd) or real_run(cmd, *a, **k))
        desk_feed.review_tasks(repo / "papers", resolve=resolve)
        plain = [c for c in calls if "log" in c and "--no-renames" in c and "--diff-filter=A" in c]
        assert len(plain) == 1

    def test_a_path_that_is_not_utf8_is_a_feed_error(self, monkeypatch, tmp_path):
        repo, folder, run, commit, resolve = self.history(monkeypatch, tmp_path)
        with open(os.path.join(os.fsencode(str(folder)), b"\xff.txt"), "w") as f:
            f.write("x\n")
        commit(1_700_100_000, "alice")
        for call in (lambda: desk_feed._adds(repo / "papers", True), lambda: desk_feed.claims_times(repo / "papers"),
                     lambda: desk_feed.review_tasks(repo / "papers", resolve=resolve)):
            with pytest.raises(FeedError, match="not UTF-8"):
                call()

    def test_the_desk_and_the_gate_share_their_limits(self):
        import sys as _sys

        _sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
        import ci_paper_gate

        assert desk_feed.REVIEW_MAX_FILES == ci_paper_gate.REVIEW_MAX_FILES
        assert desk_feed.REVIEW_SLOTS == ci_paper_gate.REVIEW_SLOTS
        assert desk_feed.FILED_MAX >= desk_feed.REVIEW_MAX_FILES

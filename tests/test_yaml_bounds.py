"""Every reader of a landed YAML file loads whatever the gate lets land, whatever the caller's stack depth.

Nesting is counted at compose time over every sequence and mapping node, and an int scalar is refused on its text
before it is built. The end-to-end tests run the real check-paper CLI, run_check, run_merge and the review tally
(only subprocesses, the OT materialiser and the registry load are stubbed). Fixture data are synthetic."""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from typing import Any

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))
sys.path.insert(0, str(REPO_ROOT / "scripts"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import ci_paper_gate as gate  # noqa: E402
from a4b import data_tables, paper_check_v02, reviews, site as site_mod, yaml_bounds  # noqa: E402
from a4b.yaml_bounds import IntTooLong, YamlTooDeep, bounded_load  # noqa: E402
import test_kan216_gate_reviews as gt  # noqa: E402
from test_kan216_gate_reviews import switches_on_and_no_network  # noqa: E402,F401
from test_kan216_site import DISEASE, _write_v03_entry, reg, views  # noqa: E402,F401

REAL_RUN = subprocess.run
REAL_EXPORT, REAL_CLAIMS_MAP, REAL_CLAIMS_MAP_INPUT = site_mod.export_site_data, site_mod.claims_map, site_mod.claims_map_input
LIMIT = yaml_bounds.MAX_YAML_DEPTH
GATE_CI_FRAME = 3


def _nest(kind: str, n: int) -> str:
    """A document with exactly n nested sequence and mapping nodes."""
    if kind == "list":
        return "[" * n + "]" * n
    if kind == "map":
        return "{a: " * (n - 1) + "{}" + "}" * (n - 1)
    if kind in ("pairs", "omap"):
        p = n // 2
        return f"!!{kind} [{{k: " * p + ("1" if n % 2 == 0 else "[]") + "}]" * p
    if kind == "set":
        return "[" * (n - 1) + "!!set {k: null}" + "]" * (n - 1)
    raise ValueError(kind)


KINDS = ["list", "map", "pairs", "omap", "set"]


def _stack_depth() -> int:
    f, n = sys._getframe(1), 0
    while f is not None:
        n += 1
        f = f.f_back
    return n


def _call_with_frames_left(frames_left: int, fn: Any, *args: Any) -> Any:
    old = sys.getrecursionlimit()
    sys.setrecursionlimit(_stack_depth() + frames_left)
    try:
        return fn(*args)
    finally:
        sys.setrecursionlimit(old)


# ------------------------------------------------------------------ the loader


@pytest.mark.parametrize("kind", KINDS)
def test_the_limit_counts_every_container_node_whatever_its_tag(kind: str) -> None:
    assert bounded_load(_nest(kind, LIMIT)) is not None
    for n in (LIMIT + 1, 161, 5000):
        with pytest.raises(YamlTooDeep, match=f"exceeds {LIMIT}"):
            bounded_load(_nest(kind, n))


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("frames_left", [150, 400, 900])
def test_the_boundary_does_not_depend_on_how_deep_the_caller_is(kind: str, frames_left: int) -> None:
    assert _call_with_frames_left(frames_left, bounded_load, _nest(kind, LIMIT)) is not None
    for n in (LIMIT + 1, 161):
        with pytest.raises(YamlTooDeep):
            _call_with_frames_left(frames_left, bounded_load, _nest(kind, n))


@pytest.mark.parametrize("text", [":".join(["59"] * 2500), "0x" + "f" * 3700, "0" + "7" * 4800, "0b" + "1" * 15000, "9" * 5000])
def test_an_over_long_int_is_refused_before_it_is_built(text: str, monkeypatch: pytest.MonkeyPatch) -> None:
    built = []
    monkeypatch.setattr(yaml.SafeLoader, "construct_yaml_int", lambda self, node: built.append(node.value))
    with pytest.raises(IntTooLong):
        bounded_load(f"magnitude: {text}\n")
    with pytest.raises(IntTooLong):
        bounded_load(f"qualifiers: {{note: [{text}]}}\n")
    with pytest.raises(IntTooLong):
        bounded_load(f"magnitude: !!int {text}\n")
    assert built == []


def test_ints_at_the_limit_load_and_strings_of_the_same_length_are_untouched() -> None:
    at = "1" * yaml_bounds.MAX_INT_TEXT
    assert bounded_load(f"v: {at}\n") == {"v": int(at)}
    assert bounded_load(f"v: '{'9' * 5000}'\n") == {"v": "9" * 5000}
    assert bounded_load(f"v: {'a' * 5000}\n") == {"v": "a" * 5000}
    with pytest.raises(IntTooLong):
        bounded_load(f"v: {at}1\n")


def test_aliases_are_still_refused() -> None:
    with pytest.raises(yaml_bounds.AliasUsed, match="aliases are forbidden"):
        bounded_load("a: &x [1]\nb: *x\n")


def test_every_no_alias_loader_is_the_bounded_one() -> None:
    assert paper_check_v02._NoAliasLoader is yaml_bounds.BoundedSafeLoader
    assert data_tables._NoAliasSafeLoader is yaml_bounds.BoundedSafeLoader
    assert paper_check_v02._AliasUsed is yaml_bounds.AliasUsed


def test_the_gate_and_the_loader_share_one_depth_limit() -> None:
    assert gate.MAX_YAML_DEPTH == yaml_bounds.MAX_YAML_DEPTH


def test_the_gate_depth_count_descends_into_tuples_and_sets() -> None:
    assert gate.yaml_max_depth(("a", ("b", ("c",)))) == 3
    assert gate.yaml_max_depth([{"k": ({1, (2, (3,))})}]) == 5
    assert gate.yaml_max_depth(yaml.safe_load("!!pairs [{k: !!pairs [{k: 1}]}]")) == 4
    assert gate.yaml_max_depth(yaml.safe_load("!!set {k: null}")) == 1
    assert gate.yaml_max_depth(()) == 1


def test_the_review_tally_loader_reads_deep_input_as_a_clean_refusal(tmp_path: Path) -> None:
    (tmp_path / "claims.yaml").write_text("x: " + "!!pairs [{k: " * 161 + "1" + "}]" * 161 + "\n", encoding="utf-8")
    with pytest.raises(reviews.ReviewError, match=f"exceeds {LIMIT}"):
        _call_with_frames_left(900, reviews._load_yaml, tmp_path / "claims.yaml", reviews.MAX_CLAIMS_YAML_BYTES)
    (tmp_path / "claims.yaml").write_text("x: " + ":".join(["59"] * 2500) + "\n", encoding="utf-8")
    with pytest.raises(reviews.ReviewError, match="integer longer"):
        reviews._load_yaml(tmp_path / "claims.yaml", reviews.MAX_CLAIMS_YAML_BYTES)


@pytest.mark.slow
def test_every_yaml_file_in_the_history_still_loads() -> None:
    out = subprocess.run(["git", "rev-list", "--objects", "HEAD"], cwd=REPO_ROOT, capture_output=True, text=True, check=True).stdout
    blobs = {}
    for line in out.splitlines():
        sha, _, path = line.partition(" ")
        if path.endswith((".yaml", ".yml")):
            blobs[sha] = path
    assert len(blobs) > 100, "history has too few yaml blobs: is the checkout shallow?"
    failures = []
    for sha, path in sorted(blobs.items(), key=lambda kv: kv[1]):
        raw = subprocess.run(["git", "cat-file", "blob", sha], cwd=REPO_ROOT, capture_output=True, check=True).stdout
        try:
            bounded_load(raw.decode("utf-8"))
        except Exception as exc:  # the test names every file that no longer loads
            failures.append(f"{path} {sha[:10]}: {type(exc).__name__}: {exc}")
    assert failures == []


# ------------------------------------------------------------------ end to end with the real stage


def _call_at_ci_frame(shift: int, fn: Any, *a: Any, **kw: Any) -> Any:
    """Run fn with the recursion limit set so a gate call sits `shift` frames above where run_check sits in CI."""
    old = sys.getrecursionlimit()
    sys.setrecursionlimit(1000 + _stack_depth() + 1 - GATE_CI_FRAME - shift)
    try:
        return fn(*a, **kw)
    finally:
        sys.setrecursionlimit(old)


PAYLOADS = {
    "pairs161": lambda cdoc: _set_note(cdoc, "!!pairs [{k: " * 161 + "1" + "}]" * 161),
    "pairs_at_limit": lambda cdoc: _set_note(cdoc, "!!pairs [{k: " * ((LIMIT - 4) // 2) + "1" + "}]" * ((LIMIT - 4) // 2)),
    "pairs_over_limit": lambda cdoc: _set_note(cdoc, "!!pairs [{k: " * ((LIMIT - 4) // 2) + "[1]" + "}]" * ((LIMIT - 4) // 2)),
    "hex": lambda cdoc: _set_magnitude(cdoc, "0x" + "f" * 3700),
    "base60": lambda cdoc: _set_magnitude(cdoc, ":".join(["59"] * 2500)),
}
REFUSED = {"pairs161": "nested too deeply", "pairs_over_limit": "nested too deeply", "hex": "integer longer", "base60": "integer longer"}


def _set_note(cdoc: dict[str, Any], deep: str) -> str:
    cdoc["claims"][0]["qualifiers"] = {"note": "__DEEP__"}
    return yaml.safe_dump(cdoc, sort_keys=False).replace("__DEEP__", deep)


def _set_magnitude(cdoc: dict[str, Any], big: str) -> str:
    cdoc["claims"][0]["magnitude"] = "__BIG__"
    return yaml.safe_dump(cdoc, sort_keys=False).replace("__BIG__", big)


@pytest.mark.parametrize("payload", sorted(PAYLOADS))
def test_an_own_edit_is_refused_at_check_or_leaves_the_paper_open_to_review(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reg: Any, views: Path, payload: str
) -> None:
    import a4b.normaliser as norm_mod
    from a4b.registry import Registry
    import a4b.site as live_site

    repo = gt._init_repo_with_main(tmp_path / "repo")
    shutil.copytree(REPO_ROOT / "schema", repo / "schema")
    paper = _write_v03_entry(repo / "papers", gt.PMCID, 4, contributor=gt.ALICE["login"], reg=reg)
    cdoc = yaml.safe_load((paper / "claims.yaml").read_bytes())
    for c in cdoc["claims"]:
        c["locator"]["quote"] = "FAKE quoted sentence from paper."
    (paper / "claims.yaml").write_text(yaml.safe_dump(cdoc, sort_keys=False), encoding="utf-8")
    gt._git(repo, "add", "-A")
    gt._git(repo, "commit", "-qm", "Add paper")
    sha = gt._git(repo, "rev-parse", "HEAD")
    pulls = {sha: [{"number": 1, "merged_at": "2026-12-04T00:00:00Z", "merge_commit_sha": sha, "user": gt.ALICE}]}
    path = paper / "claims.yaml"
    edited = PAYLOADS[payload](cdoc).encode()

    text = tmp_path / "paper.txt"
    text.write_text("Results. FAKE quoted sentence from paper.\n", encoding="utf-8")
    clean = path.read_bytes()
    path.write_bytes(edited)
    cp = REAL_RUN([sys.executable, "-m", "a4b.cli", "check-paper", str(paper), "--text", str(text), "--json"], cwd=REPO_ROOT,
                  env={**os.environ, "PYTHONPATH": str(REPO_ROOT / "src")}, capture_output=True, text=True, timeout=300)
    out_cp = json.loads(cp.stdout)
    path.write_bytes(clean)

    real_view_entry = norm_mod.view_entry
    gt._stub_real_stage(monkeypatch, repo)
    monkeypatch.setattr(Registry, "load", classmethod(lambda cls_, *a_, **kw: reg))
    monkeypatch.setattr(norm_mod, "view_entry", real_view_entry)
    monkeypatch.setattr(live_site, "claims_map", REAL_CLAIMS_MAP)
    monkeypatch.setattr(live_site, "claims_map_input", REAL_CLAIMS_MAP_INPUT)

    def export(disease_ids: Any, papers_root: Path, views_dir: Any, out_dir: Path, *,
               only_dirs: set[Path] | None = None, **kw: Any) -> dict[str, Any]:
        return REAL_EXPORT([DISEASE], papers_root, views, out_dir, reg=reg, only_dirs=only_dirs)

    monkeypatch.setattr(live_site, "export_site_data", export)
    stubbed_run = gate.subprocess.run

    def run(cmd: list[str], **kwargs: Any) -> Any:
        if "check-paper" in cmd:
            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps({
                "result": "passed", "errors": [], "text_source": "fetched",
                "identity": "checked against the article's own identifiers", "licence": "checked against Europe PMC"}), stderr="")
        return stubbed_run(cmd, **kwargs)

    monkeypatch.setattr(gate.subprocess, "run", run)

    def review_verdict(number: int, shift: int = 0) -> dict[str, Any]:
        raw = gt._review_bytes(paper, gt.BOB)
        api2, remote2, head2 = gt._open_review_pr(tmp_path / f"bob{number}", repo, pulls, gt.BOB, number=number, raw=raw)
        out2 = _call_at_ci_frame(shift, gate.run_check, api2, repo, number, "pull_request_target", expected_sha=head2,
                                 remote_url=remote2, allow_local_remote=True)
        return gt._summary(out2)

    assert review_verdict(41)["verdict"] == "merge"
    rel = f"{gt.FOLDER}/claims.yaml"
    remote, head, shas = gt._make_bare_pr_remote(tmp_path / "pr", repo, 40, {rel: edited})
    pr = {"number": 40, "state": "open", "draft": False, "base": {"ref": "main"}, "head": {"sha": head},
          "user": gt.ALICE, "changed_files": 1, "body": f"Paper: {gt.PMCID}\nBlocked: none\n"}
    api = gt.FakeGitHubAPI(pr=pr, files=[{"filename": rel, "status": "modified", "sha": shas[rel]}], commit_pulls=pulls)
    verdict = gt._summary(_call_at_ci_frame(0, gate.run_check, api, repo, 40, "pull_request_target", expected_sha=head,
                                            remote_url=remote, allow_local_remote=True))

    if payload in REFUSED:
        assert cp.returncode == 1 and out_cp["result"] == "refused", out_cp
        assert any(REFUSED[payload] in e["message"] for e in out_cp["errors"]), out_cp["errors"]
        underlying = {"nested too deeply": "nesting depth exceeds", "integer longer": "integer longer"}[REFUSED[payload]]
        assert verdict["verdict"] == "fail" and any(underlying in r for r in verdict["reasons"]), verdict
        return

    assert cp.returncode == 0 and out_cp["result"] == "passed", out_cp
    assert verdict["verdict"] == "merge", verdict
    merged = _call_at_ci_frame(0, gate.run_merge, api, repo, 40, head, "pull_request_target", remote_url=remote, allow_local_remote=True)
    assert merged["merged"] == "true"
    path.write_bytes(edited)
    gt._git(repo, "commit", "-aqm", "Own edit (as merged)")
    for number, shift in ((42, 0), (43, -12), (44, 12)):
        after = review_verdict(number, shift)
        assert after["verdict"] == "merge", (shift, after)

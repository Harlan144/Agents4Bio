"""KAN-95 remainder: playbook/skill provenance across a4b playbook, prep-paper, next, and submit."""

from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import shutil
import socket
import stat
import subprocess
import sys
import threading
import time
from types import SimpleNamespace

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))
sys.path.insert(0, str(REPO_ROOT / "scripts"))

import a4b  # noqa: E402
from a4b import cli, desk_client, paper_search, playbooks, prep_paper, submit  # noqa: E402
import ci_paper_gate  # noqa: E402

PMCID = "PMC9100001"
LEASE = "ab" * 16
KEY = "cd" * 32
FAR = 4_000_000_000

MINIMAL_XML = (
    b"<article><front><journal-meta><journal-title-group>"
    b"<journal-title>Example Journal</journal-title>"
    b"</journal-title-group></journal-meta>"
    b"<article-meta>"
    b'<article-id pub-id-type="pmcid">PMC9100001</article-id>'
    b'<article-id pub-id-type="pmid">12345678</article-id>'
    b'<article-id pub-id-type="doi">10.1234/example.1</article-id>'
    b"<title-group><article-title>Synthetic Example Study</article-title></title-group>"
    b'<pub-date pub-type="epub"><year>2025</year></pub-date>'
    b"<permissions><license>"
    b'<ext-link ext-link-type="uri" xmlns:xlink="http://www.w3.org/1999/xlink" '
    b'xlink:href="https://creativecommons.org/licenses/by/4.0/">CC BY</ext-link>'
    b"</license></permissions>"
    b"</article-meta></front><body><sec><title>Results</title>"
    b"<p>Synthetic perturbation increased reporter signal twofold.</p>"
    b"</sec></body></article>"
)


@pytest.fixture(autouse=True)
def block_external_network(monkeypatch: pytest.MonkeyPatch) -> None:
    real_connect = socket.socket.connect

    def guarded_connect(sock: socket.socket, address: object) -> None:
        host = address[0] if isinstance(address, tuple) and address else None
        if host in ("127.0.0.1", "::1", "localhost"):
            return real_connect(sock, address)
        raise RuntimeError(f"tests must not touch external network: {address!r}")

    monkeypatch.setattr(socket.socket, "connect", guarded_connect)


class _LocalDesk:
    def __init__(self, routes: dict[str, tuple[int, dict]]) -> None:
        self.routes = routes
        self.requests: list[dict] = []
        desk = self

        class _Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                raw = self.rfile.read(int(self.headers.get("Content-Length", 0)))
                desk.requests.append({"path": self.path, "body": json.loads(raw or b"{}")})
                status, body = desk.routes.get(self.path, (404, {"error": "queue_empty"}))
                data = json.dumps(body).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *args: object) -> None:
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self.origin = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


def _stage_temp_repo(dest: Path, *, with_registry: bool = False) -> str:
    shutil.copytree(REPO_ROOT / "docs" / "playbooks", dest / "docs" / "playbooks")
    shutil.copy2(REPO_ROOT / "docs" / "FORMAT_0_4_QUICKREF.md", dest / "docs" / "FORMAT_0_4_QUICKREF.md")
    shutil.copytree(REPO_ROOT / ".agents" / "skills", dest / ".agents" / "skills")
    if (REPO_ROOT / ".github" / "pull_request_template.md").is_file():
        (dest / ".github").mkdir(parents=True, exist_ok=True)
        shutil.copy2(REPO_ROOT / ".github" / "pull_request_template.md", dest / ".github" / "pull_request_template.md")
    if with_registry:
        (dest / "registry").mkdir(parents=True, exist_ok=True)
        shutil.copy2(REPO_ROOT / "registry" / "seed_terms.yaml", dest / "registry" / "seed_terms.yaml")
    subprocess.run(["git", "-C", str(dest), "init", "-q"], check=True)
    subprocess.run(["git", "-C", str(dest), "config", "user.name", "Test"], check=True)
    subprocess.run(["git", "-C", str(dest), "config", "user.email", "test.invalid"], check=True)
    subprocess.run(["git", "-C", str(dest), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(dest), "commit", "-q", "-m", "init"], check=True)
    return subprocess.check_output(["git", "-C", str(dest), "rev-parse", "HEAD"], text=True).strip()


def _install_fake_git(bin_dir: Path, script_body: str) -> None:
    bin_dir.mkdir(parents=True, exist_ok=True)
    git_path = bin_dir / "git"
    git_path.write_text(script_body, encoding="utf-8")
    git_path.chmod(git_path.stat().st_mode | stat.S_IXUSR)


def test_playbook_provenance_helper_dirty_dev_versions_and_safe_fallback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    temp_repo = tmp_path / "repo"
    sha = _stage_temp_repo(temp_repo)

    for mode, expected_skill in (
        ("curate", "agents4bio-curate"),
        ("review", "agents4bio-review"),
        ("rerun", "agents4bio-rerun"),
        ("format-0.4-quickref", "agents4bio-curate"),
    ):
        prov = playbooks.playbook_provenance(mode, repo_root=temp_repo)
        assert set(prov) == {"playbook", "commit", "skill", "min_sdk_version", "a4b_version", "formatted"}
        assert prov["playbook"] == mode
        assert prov["commit"] == sha
        assert prov["skill"] == expected_skill
        assert prov["min_sdk_version"] == a4b.__version__
        assert prov["a4b_version"] == a4b.__version__
        assert f"{mode} @ {sha}" in prov["formatted"]
        assert f"skill={expected_skill}" in prov["formatted"]
        assert f"min_sdk_version={a4b.__version__}" in prov["formatted"]
        assert f"a4b={a4b.__version__}" in prov["formatted"]
        json.dumps(prov)

    # Dirty tracked file stamps <sha>-dirty
    curate_doc = temp_repo / "docs" / "playbooks" / "curate.md"
    curate_doc.write_text(curate_doc.read_text(encoding="utf-8") + "\n# local edit\n", encoding="utf-8")
    dirty_prov = playbooks.playbook_provenance("curate", repo_root=temp_repo)
    assert dirty_prov["commit"] == f"{sha}-dirty"

    # Dev/local PEP 440 versions must never crash safe_playbook_provenance (F5)
    for dev_ver in ("0.2.0.dev0", "0.2.0+g1a2b"):
        dev_prov = playbooks.safe_playbook_provenance("curate", repo_root=temp_repo, sdk_version=dev_ver)
        assert dev_prov["commit"] == f"{sha}-dirty"
        assert dev_prov["a4b_version"] == dev_ver
        assert f"a4b={dev_ver}" in dev_prov["formatted"]

    with pytest.raises(playbooks.UnknownPlaybookError):
        playbooks.playbook_provenance("nonexistent", repo_root=temp_repo)

    with pytest.raises(playbooks.PlaybookVersionError):
        playbooks.playbook_provenance("curate", repo_root=temp_repo, sdk_version="0.0.1")

    # Outside a repo checkout, safe_playbook_provenance degrades gracefully with commit='unknown'
    empty_dir = tmp_path / "no_repo"
    empty_dir.mkdir()
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))
    fallback_prov = playbooks.safe_playbook_provenance("review", repo_root=empty_dir, sdk_version="0.2.0.dev0")
    assert capsys.readouterr().err == ""
    assert fallback_prov["playbook"] == "review"
    assert fallback_prov["commit"] == "unknown"
    assert fallback_prov["skill"] == "agents4bio-review"
    assert fallback_prov["min_sdk_version"] is None
    assert fallback_prov["a4b_version"] == "0.2.0.dev0"
    assert "review @ unknown" in fallback_prov["formatted"]

    with pytest.raises(playbooks.UnknownPlaybookError):
        playbooks.safe_playbook_provenance("nonexistent", repo_root=empty_dir)


def test_cli_playbook_json_and_list_json_in_temp_repo(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    temp_repo = tmp_path / "cli_repo"
    sha = _stage_temp_repo(temp_repo)
    monkeypatch.chdir(temp_repo)

    assert cli.main(["playbook", "--list", "--json"]) == 0
    list_payload = json.loads(capsys.readouterr().out)
    assert list_payload["commit"] == sha
    assert list_payload["a4b_version"] == a4b.__version__
    by_name = {row["name"]: row for row in list_payload["playbooks"]}
    assert set(by_name) == {"curate", "review", "rerun", "format-0.4-quickref"}
    assert by_name["curate"]["skill"] == "agents4bio-curate"
    assert f"curate @ {sha}" in by_name["curate"]["formatted"]

    assert cli.main(["playbook", "review", "--json"]) == 0
    item_payload = json.loads(capsys.readouterr().out)
    assert item_payload["playbook"] == "review"
    assert item_payload["commit"] == sha
    assert item_payload["skill"] == "agents4bio-review"
    assert item_payload["min_sdk_version"] == a4b.__version__
    assert item_payload["a4b_version"] == a4b.__version__
    assert item_payload["licence"] == "MIT"
    assert item_payload["source"] == "docs/playbooks/review.md"
    assert (temp_repo / "docs" / "playbooks" / "review.md").read_text(encoding="utf-8") == item_payload["content"]

    monkeypatch.setattr(a4b, "__version__", "0.0.1")
    assert cli.main(["playbook", "curate", "--json"]) == 1
    assert "requires a4b >=" in capsys.readouterr().err


def test_git_timeout_pipe_child_unverified_status_flags_and_non_utf8_output(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = tmp_path / "fake_git_repo"
    repo.mkdir()
    bin_dir = tmp_path / "bin"
    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ.get('PATH', '')}")
    monkeypatch.setattr(playbooks, "_GIT_TIMEOUT_S", 0.2)

    # 1) B1 + F7: stand-in git spawns a sleeping child holding stdout/stderr open; must return quickly
    _install_fake_git(
        bin_dir,
        "#!/bin/sh\nsleep 30 >&1 2>&2 &\nwait\n",
    )
    started = time.monotonic()
    assert playbooks.repo_commit_sha(repo) == "unknown"
    elapsed = time.monotonic() - started
    assert elapsed < 2.0, f"repo_commit_sha hung waiting on child holding pipes ({elapsed:.2f}s)"

    # 2) F1 + F10: git status timeout or failure stamps <sha>-unverified (not -dirty) and disables optional locks/fsmonitor
    fake_sha = "a" * 40
    argv_log = tmp_path / "status_argv.txt"
    _install_fake_git(
        bin_dir,
        f"#!/usr/bin/env python3\n"
        f"import sys, time\n"
        f"if '--show-toplevel' in sys.argv:\n"
        f"    print({str(repo.resolve())!r})\n"
        f"elif 'HEAD' in sys.argv:\n"
        f"    print({fake_sha!r})\n"
        f"elif 'status' in sys.argv:\n"
        f"    open({str(argv_log)!r}, 'w').write(' '.join(sys.argv[1:]))\n"
        f"    time.sleep(5)\n",
    )
    assert playbooks.repo_commit_sha(repo) == f"{fake_sha}-unverified"
    recorded_argv = argv_log.read_text(encoding="utf-8")
    assert "--no-optional-locks" in recorded_argv
    assert "core.fsmonitor=" in recorded_argv

    _install_fake_git(
        bin_dir,
        f"#!/usr/bin/env python3\n"
        f"import sys\n"
        f"if '--show-toplevel' in sys.argv:\n"
        f"    print({str(repo.resolve())!r})\n"
        f"elif 'HEAD' in sys.argv:\n"
        f"    print({fake_sha!r})\n"
        f"elif 'status' in sys.argv:\n"
        f"    sys.exit(2)\n",
    )
    assert playbooks.repo_commit_sha(repo) == f"{fake_sha}-unverified"

    # 3) B3: non-UTF-8 bytes from git never raise UnicodeDecodeError
    _install_fake_git(
        bin_dir,
        "#!/usr/bin/env python3\nimport sys\nsys.stdout.buffer.write(b'\\xff\\xfe\\n')\n",
    )
    assert playbooks.repo_commit_sha(repo) == "unknown"


def test_prep_paper_uses_cwd_checkout_not_package_root_and_survives_non_utf8_git(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # B2: editable install lives in checkout A, agent runs prep-paper from checkout B
    clone_a = tmp_path / "clone_a"
    clone_b = tmp_path / "clone_b"
    sha_a = _stage_temp_repo(clone_a, with_registry=True)
    _stage_temp_repo(clone_b, with_registry=True)
    curate_b = clone_b / "docs" / "playbooks" / "curate.md"
    curate_b.write_text(curate_b.read_text(encoding="utf-8") + "\n# clone B extra rule\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(clone_b), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(clone_b), "commit", "-q", "-m", "clone b rule"], check=True)
    sha_b = subprocess.check_output(["git", "-C", str(clone_b), "rev-parse", "HEAD"], text=True).strip()
    assert sha_a != sha_b

    # Simulate editable install anchored at clone_a while cwd is clone_b
    monkeypatch.setattr(prep_paper, "__file__", str(clone_a / "src" / "a4b" / "prep_paper.py"))
    monkeypatch.setattr(playbooks, "__file__", str(clone_a / "src" / "a4b" / "playbooks.py"))
    monkeypatch.setattr("a4b.registry.__file__", str(clone_a / "src" / "a4b" / "registry.py"))
    monkeypatch.chdir(clone_b)

    article = prep_paper.XmlArticle(
        xml=MINIMAL_XML,
        text="Synthetic perturbation increased reporter signal twofold.\n",
        ids={"pmcid": PMCID, "pmid": "12345678", "doi": "10.1234/example.1"},
        source=f"pmc-mirror:{PMCID}.1",
        cc_urls=["https://creativecommons.org/licenses/by/4.0/"],
        licence_code="CC BY",
        mirror_version=1,
        mirror_meta=None,
    )
    scratch = tmp_path / "scratch"
    papers_root = tmp_path / "papers"
    papers_root.mkdir()

    summary = prep_paper.prep_paper(
        PMCID,
        scratch,
        papers_root=papers_root,
        skip_pr_check=True,
        fetch_xml_fn=lambda pid: article,
        fetch_figures_fn=lambda pid, fig_dir: {
            "figures": [],
            "licence": "CC BY",
            "licence_permits_reuse": True,
        },
        fetch_supplement_zip_fn=lambda pid: (_ for _ in ()).throw(
            prep_paper.data_tables.DataTableError("HTTP 404")
        ),
    )

    assert summary["playbook_provenance"]["commit"] == sha_b
    assert cli.main(["playbook", "curate", "--json"]) == 0
    pb_json = json.loads(capsys.readouterr().out)
    assert pb_json["commit"] == sha_b
    assert summary["playbook_provenance"]["formatted"] == pb_json["formatted"]

    stage = scratch / PMCID
    on_disk = json.loads((stage / "prep_summary.json").read_text(encoding="utf-8"))
    assert on_disk["playbook_provenance"] == summary["playbook_provenance"]

    pr_body = (stage / "pr_body.md").read_text(encoding="utf-8")
    expected_line = f"Playbook: {pb_json['formatted']}"
    assert expected_line in pr_body.splitlines()
    assert pr_body.startswith(f"Paper: {PMCID}\n")
    assert ci_paper_gate.check_body_rules(pr_body, PMCID) == []

    draft = yaml.safe_load((stage / "paper_draft.yaml").read_text(encoding="utf-8"))
    assert draft["provenance"] == {"contributor": None, "agent": None, "model": None}
    assert f"playbook={pb_json['formatted']}" in prep_paper.format_cli_summary(summary)

    # B3: a4b prep-paper --json emits valid JSON even when git outputs non-UTF-8 bytes
    bin_dir = tmp_path / "nonutf8_bin"
    _install_fake_git(bin_dir, "#!/usr/bin/env python3\nimport sys\nsys.stdout.buffer.write(b'\\xff\\xfe\\n')\n")
    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ.get('PATH', '')}")
    monkeypatch.setattr(prep_paper, "fetch_article_xml", lambda pid: article)
    monkeypatch.setattr(
        prep_paper.figures,
        "fetch_figures",
        lambda pid, fig_dir: {"figures": [], "licence": "CC BY", "licence_permits_reuse": True},
    )
    monkeypatch.setattr(
        prep_paper.data_tables,
        "fetch_epmc_supplement_zip",
        lambda pid: (_ for _ in ()).throw(prep_paper.data_tables.DataTableError("HTTP 404")),
    )
    scratch2 = tmp_path / "scratch_nonutf8"
    rc = cli.main(["prep-paper", PMCID, "--out", str(scratch2), "--papers-root", str(papers_root), "--skip-pr-check", "--json"])
    assert rc in (0, 5)
    cap_nonutf8 = capsys.readouterr()
    parsed = json.loads(cap_nonutf8.out)
    assert parsed["playbook_provenance"]["commit"] == "unknown"


def test_desk_next_attaches_playbook_provenance_and_protects_leases(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    temp_repo = tmp_path / "desk_repo"
    _stage_temp_repo(temp_repo)
    monkeypatch.chdir(temp_repo)

    key_file = tmp_path / "desk_key"
    key_file.write_text(f"{KEY} {FAR}\n", encoding="utf-8")
    key_file.chmod(0o600)
    monkeypatch.setattr(desk_client, "KEY_FILE", key_file)
    monkeypatch.setattr(desk_client, "STATE_FILE", tmp_path / "desk_state.json")
    monkeypatch.setattr(desk_client, "_ALLOWED_SCHEMES", ("https", "http"))
    for name in ("http_proxy", "https_proxy", "all_proxy", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("no_proxy", "*")

    papers_root = tmp_path / "papers"
    papers_root.mkdir()

    monkeypatch.setattr(
        paper_search,
        "_page",
        lambda *a, **k: {"resultList": {"result": [{"pmcid": PMCID, "license": "cc by", "title": "EPMC Paper"}]}},
    )

    class _Upstream:
        state = {
            "repo": "x",
            "status": "checked",
            "reason": None,
            "entered": 0,
            "claimed": 0,
            "unchecked": 0,
            "pulls_cut": False,
            "expired_drafts": 0,
            "unreadable_draft_timestamps": 0,
            "stale_draft_hours": 6.0,
        }
        status = staticmethod(lambda pmcid: "open")

    monkeypatch.setattr(paper_search, "_Upstream", _Upstream)

    routes: dict[str, tuple[int, dict]] = {
        "/v1/next": (
            200,
            {
                "paper": PMCID,
                "title": "Desk title",
                "set": "starter",
                "lease_id": LEASE,
                "expires_at": FAR,
                "max_until": FAR + 10,
                "beat_every": 1800,
            },
        ),
        "/v1/release": (200, {"ok": True}),
    }
    desk = _LocalDesk(routes)
    monkeypatch.setattr(desk_client, "DESK_ORIGIN", desk.origin)
    try:
        # 1) Curate human (capital Playbook:) & JSON (includes lease_id + provenance)
        expected_curate = playbooks.safe_playbook_provenance("curate", repo_root=temp_repo)
        assert cli.main(["next", "--no-auto-review", "--papers-root", str(papers_root)]) == 0
        out = capsys.readouterr().out
        assert f"Playbook: {expected_curate['formatted']}" in out.splitlines()

        assert cli.main(["next", "--no-auto-review", "--papers-root", str(papers_root), "--json"]) == 0
        curate_json = json.loads(capsys.readouterr().out)
        assert curate_json["mode"] == "curate"
        assert curate_json["paper"] == PMCID
        assert curate_json["lease_id"] == LEASE
        assert curate_json["playbook_provenance"] == expected_curate

        # Create local paper.yaml for review and rerun checks (merged paper in checkout)
        local_dir = papers_root / PMCID[:7] / PMCID
        local_dir.mkdir(parents=True)
        (local_dir / "paper.yaml").write_text(yaml.safe_dump({"paper_id": PMCID, "title": "Local Paper"}))

        # 2) Review human & JSON
        routes["/v1/next"] = (
            200,
            {
                "kind": "review",
                "paper": PMCID,
                "title": "Desk title",
                "lease_id": LEASE,
                "expires_at": FAR,
                "max_until": FAR + 10,
                "beat_every": 1800,
            },
        )
        expected_review = playbooks.safe_playbook_provenance("review", repo_root=temp_repo)
        assert cli.main(["next", "--review", "--papers-root", str(papers_root)]) == 0
        rev_out = capsys.readouterr().out
        assert f"Playbook: {expected_review['formatted']}" in rev_out.splitlines()

        assert cli.main(["next", "--review", "--papers-root", str(papers_root), "--json"]) == 0
        rev_json = json.loads(capsys.readouterr().out)
        assert rev_json["mode"] == "review"
        assert rev_json["lease_id"] == LEASE
        assert rev_json["playbook_provenance"] == expected_review

        # 3) Rerun human & JSON
        routes["/v1/next"] = (
            200,
            {
                "kind": "rerun",
                "paper": PMCID,
                "title": "Desk title",
                "lease_id": LEASE,
                "expires_at": FAR,
                "max_until": FAR + 10,
                "beat_every": 1800,
            },
        )
        expected_rerun = playbooks.safe_playbook_provenance("rerun", repo_root=temp_repo)
        assert cli.main(["next", "--rerun", "--papers-root", str(papers_root)]) == 0
        rerun_out = capsys.readouterr().out
        assert f"Playbook: {expected_rerun['formatted']}" in rerun_out.splitlines()

        assert cli.main(["next", "--rerun", "--papers-root", str(papers_root), "--json"]) == 0
        rerun_json = json.loads(capsys.readouterr().out)
        assert rerun_json["mode"] == "rerun"
        assert rerun_json["lease_id"] == LEASE
        assert rerun_json["playbook_provenance"] == expected_rerun

        # 4) Queue empty on --review --json still emits valid JSON with review provenance
        routes["/v1/next"] = (404, {"error": "queue_empty"})
        assert cli.main(["next", "--review", "--papers-root", str(papers_root), "--json"]) == 1
        err_json = json.loads(capsys.readouterr().out)
        assert err_json["mode"] == "review"
        assert err_json["playbook_provenance"] == expected_review

        # 5) B3: non-UTF-8 git output must NOT crash next or lose a granted lease
        bin_dir = tmp_path / "next_nonutf8_bin"
        _install_fake_git(bin_dir, "#!/usr/bin/env python3\nimport sys\nsys.stdout.buffer.write(b'\\xff\\xfe\\n')\n")
        monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ.get('PATH', '')}")
        routes["/v1/next"] = (
            200,
            {
                "kind": "rerun",
                "paper": PMCID,
                "title": "Desk title",
                "lease_id": LEASE,
                "expires_at": FAR,
                "max_until": FAR + 10,
                "beat_every": 1800,
            },
        )
        assert cli.main(["next", "--rerun", "--papers-root", str(papers_root), "--json"]) == 0
        nonutf8_json = json.loads(capsys.readouterr().out)
        assert nonutf8_json["lease_id"] == LEASE
        assert nonutf8_json["playbook_provenance"]["commit"] == "unknown"

        # 6) Unexpected exception after acquiring a lease releases it cleanly
        monkeypatch.setattr(
            desk_client,
            "_local_check",
            lambda *a, **k: (_ for _ in ()).throw(RuntimeError("unexpected failure")),
        )
        routes["/v1/next"] = (
            200,
            {
                "paper": PMCID,
                "title": "Desk title",
                "set": "starter",
                "lease_id": LEASE,
                "expires_at": FAR,
                "max_until": FAR + 10,
                "beat_every": 1800,
            },
        )
        before_reqs = len(desk.requests)
        with pytest.raises(RuntimeError, match="unexpected failure"):
            cli.main(["next", "--no-auto-review", "--papers-root", str(papers_root), "--json"])
        assert [r["path"] for r in desk.requests[before_reqs:]] == ["/v1/next", "/v1/release"]

        # 7) Both --json fallback paths (desk unavailable & local check blocked) write notices to stderr, leaving stdout pure JSON
        monkeypatch.setattr(cli, "search", lambda *a, **k: {"upstream": {}, "papers": []})
        monkeypatch.setattr(cli, "upstream_notes", lambda state: [])
        monkeypatch.setattr(cli, "published_preprints_note", lambda result: None)
        monkeypatch.setattr(cli, "render", lambda result: "")

        # 7a) local_check blocked
        monkeypatch.setattr(desk_client, "_local_check", lambda *a, **k: ("it is already entered here", "EPMC Paper"))
        assert cli.main(["next", "--no-auto-review", "--papers-root", str(papers_root), "--json"]) == 0
        blocked_cap = capsys.readouterr()
        assert "already entered here" in blocked_cap.err
        assert json.loads(blocked_cap.out)["papers"] == []

        # 7b) desk unavailable (500)
        routes["/v1/next"] = (500, {"error": "boom"})
        assert cli.main(["next", "--no-auto-review", "--papers-root", str(papers_root), "--json"]) == 0
        unavail_cap = capsys.readouterr()
        assert "desk unavailable" in unavail_cap.err
        assert json.loads(unavail_cap.out)["papers"] == []

        # 7c) desk not configured
        monkeypatch.setattr(desk_client, "DESK_ORIGIN", "")
        assert cli.main(["next", "--no-auto-review", "--papers-root", str(papers_root), "--json"]) == 0
        fb_cap = capsys.readouterr()
        assert "desk not configured, using find-papers" in fb_cap.err
        assert json.loads(fb_cap.out)["papers"] == []

        # 8) Outside a repo checkout (find_playbooks_root fails), desk_client degrades gracefully
        monkeypatch.setattr(desk_client, "DESK_ORIGIN", desk.origin)
        routes["/v1/next"] = (
            200,
            {
                "kind": "rerun",
                "paper": PMCID,
                "title": "Desk title",
                "lease_id": LEASE,
                "expires_at": FAR,
                "max_until": FAR + 10,
                "beat_every": 1800,
            },
        )
        monkeypatch.setattr(
            playbooks,
            "find_playbooks_root",
            lambda repo_root=None: (_ for _ in ()).throw(playbooks.PlaybookError("no checkout")),
        )
        args = SimpleNamespace(
            set="starter",
            paper=None,
            review=False,
            rerun=True,
            login=None,
            papers_root=str(papers_root),
            json=True,
        )
        assert desk_client.next_paper(args, lambda: 0) == 0
        outside_cap = capsys.readouterr()
        assert json.loads(outside_cap.out)["playbook_provenance"]["commit"] == "unknown"
    finally:
        desk.close()


def test_submit_preserves_existing_playbook_line_and_docs_mention_stamp(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    folder = tmp_path / "papers" / "PMC0000" / "PMC0000001"
    folder.mkdir(parents=True)
    (folder / "paper.yaml").write_text(
        yaml.safe_dump(
            {
                "schema_version": "0.4",
                "registry_version": "2026-01-01",
                "paper_id": "PMC0000001",
                "kind": "research",
                "title": "Test Paper",
                "year": 2025,
                "access_status": "open_access_reuse",
                "retracted": False,
                "provenance": {"contributor": "alice", "agent": "agy", "model": "gemini-2.5-pro"},
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )

    stamp = "curate @ " + ("a" * 40) + " (skill=agents4bio-curate, min_sdk_version=0.1.0, a4b=0.1.0)"
    existing_body = f"Paper: PMC0000001\nAgent: agy\nModel: gemini-2.5-pro\nPlaybook: {stamp}\n\n- [x] checked\n"
    edited_bodies: list[str] = []

    def fake_run(cmd: list[str], **kw: object) -> subprocess.CompletedProcess[str]:
        if cmd[:3] == ["git", "rev-parse", "--abbrev-ref"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="PMC0000001\n", stderr="")
        if cmd[:2] == ["git", "push"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if cmd[:3] == ["gh", "pr", "view"]:
            return subprocess.CompletedProcess(
                cmd,
                0,
                stdout=json.dumps(
                    {
                        "number": 77,
                        "url": "https://github.com/Harlan144/Agents4Bio/pull/77",
                        "state": "OPEN",
                        "isDraft": True,
                        "title": "PMC0000001: Test Paper",
                        "body": existing_body,
                        "mergeStateStatus": "CLEAN",
                        "comments": [],
                    }
                ),
                stderr="",
            )
        if cmd[:3] == ["gh", "pr", "edit"]:
            edited_bodies.append(str(cmd[cmd.index("--body") + 1]))
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        raise AssertionError(f"unexpected command: {cmd}")

    monkeypatch.setattr(subprocess, "run", fake_run)
    res = submit.submit_pr(str(folder), skip_check=True, cwd=tmp_path)
    assert res["status"] == "updated"
    assert len(edited_bodies) == 1
    assert f"Playbook: {stamp}" in edited_bodies[0].splitlines()
    assert ci_paper_gate.check_body_rules(edited_bodies[0], "PMC0000001") == []

    for mode in ("curate", "review", "rerun"):
        pb_text = (REPO_ROOT / "docs" / "playbooks" / f"{mode}.md").read_text(encoding="utf-8")
        skill_text = (REPO_ROOT / ".agents" / "skills" / f"agents4bio-{mode}" / "SKILL.md").read_text(encoding="utf-8")
        assert "Playbook:" in pb_text, f"missing Playbook: guidance in docs/playbooks/{mode}.md"
        assert "Playbook:" in skill_text, f"missing Playbook: guidance in agents4bio-{mode}/SKILL.md"

"""KAN-384: local site builder, atomic release activator, and systemd units."""

from __future__ import annotations

import ast
import fcntl
import json
import os
from pathlib import Path
import re
import shutil
import signal
import socket
import sqlite3
import stat
import subprocess
import sys
import textwrap
import time
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "server"))

import build_local_site  # noqa: E402

pytestmark = pytest.mark.usefixtures("no_network")


def _git(repo: Path, *args: str) -> str:
    env = {
        "PATH": os.environ.get("PATH", ""),
        "HOME": os.environ.get("HOME", ""),
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
        "GIT_AUTHOR_NAME": "Synth Tester",
        "GIT_AUTHOR_EMAIL": "tester.invalid",
        "GIT_COMMITTER_NAME": "Synth Tester",
        "GIT_COMMITTER_EMAIL": "tester.invalid",
    }
    proc = subprocess.run(["git", "-C", str(repo), *args], env=env, capture_output=True, text=True, check=True)
    return proc.stdout.strip()


def _init_fake_repo(tmp_path: Path, name: str = "repo") -> tuple[Path, str]:
    repo = tmp_path / name
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "--initial-branch=main")
    (repo / "papers").mkdir()
    (repo / "papers" / "README.md").write_text("synth papers\n", encoding="utf-8")
    (repo / "imports" / "open_targets_open_core" / "MONDO_0000001").mkdir(parents=True)
    (repo / "imports" / "open_targets_open_core" / "MONDO_0000001" / "meta.json").write_text("{}\n", encoding="utf-8")
    (repo / "web").mkdir()
    (repo / "web" / "build.py").write_text("# stub web builder\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "initial synth commit")
    return repo, _git(repo, "rev-parse", "HEAD")


def _add_commit(repo: Path, rel_path: str, content: str, msg: str) -> str:
    target = repo / rel_path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
    _git(repo, "add", rel_path)
    _git(repo, "commit", "-m", msg)
    return _git(repo, "rev-parse", "HEAD")


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _write_stub_python(path: Path, config_path: Path, log_path: Path) -> Path:
    script = textwrap.dedent(
        f"""\
        #!{sys.executable}
        import hashlib, http.server, json, os, pathlib, sqlite3, sys, time

        CFG = json.loads(pathlib.Path({str(config_path)!r}).read_text(encoding="utf-8"))
        LOG = pathlib.Path({str(log_path)!r})
        args = sys.argv[1:]
        with LOG.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({{
                "args": args,
                "A4B_REGISTRY_INDEX": os.environ.get("A4B_REGISTRY_INDEX"),
                "GITHUB_SHA": os.environ.get("GITHUB_SHA"),
                "PYTHONPATH": os.environ.get("PYTHONPATH"),
            }}) + "\\n")

        def arg_val(flag):
            idx = args.index(flag)
            return args[idx + 1]

        def fail_if(step):
            if CFG.get("fail_step") == step:
                print(f"stub failure at {{step}}", file=sys.stderr)
                raise SystemExit(2)
            if CFG.get("sleep_step") == step:
                marker = CFG.get("sleep_marker")
                if marker:
                    pathlib.Path(marker).write_text("sleeping", encoding="utf-8")
                time.sleep(float(CFG.get("sleep_secs", 5.0)))

        if "-c" in args:
            c_idx = args.index("-c")
            code = args[c_idx + 1]
            if "a4b.server.fts" in code:
                fail_if("build-fts")
                out_path = pathlib.Path(args[args.index("--out") + 1])
                fts_mode = CFG.get("fts_mode", "ok")
                if fts_mode == "missing":
                    raise SystemExit(0)
                if fts_mode == "symlink":
                    real_target = out_path.parent / "real_fts.sqlite"
                    real_target.write_bytes(b"sym")
                    out_path.symlink_to(real_target)
                    raise SystemExit(0)
                if fts_mode == "empty":
                    out_path.write_bytes(b"")
                    raise SystemExit(0)
                fconn = sqlite3.connect(out_path)
                try:
                    ver = "99" if fts_mode == "bad_meta" else "1"
                    fconn.execute("CREATE TABLE fts_meta (schema_version TEXT, build_commit TEXT)")
                    commit_val = CFG.get("db_commit") or os.environ.get("GITHUB_SHA", "")[:7]
                    fconn.execute("INSERT INTO fts_meta VALUES (?, ?)", (ver, commit_val))
                    fconn.execute("CREATE TABLE search_docs (doc_id INTEGER PRIMARY KEY, title TEXT)")
                    fconn.execute("INSERT INTO search_docs VALUES (1, 'a4b_smoke_probe')")
                    fconn.execute("CREATE VIRTUAL TABLE search_fts USING fts5(title)")
                    fconn.execute("INSERT INTO search_fts (rowid, title) VALUES (1, 'a4b_smoke_probe')")
                    fconn.commit()
                finally:
                    fconn.close()
                raise SystemExit(0)

        if "-m" in args:
            m_idx = args.index("-m")
            mod = args[m_idx + 1]
            rest = args[m_idx + 2:]
            if mod == "a4b.cli":
                cmd = rest[0]
                if cmd == "diseases":
                    fail_if("diseases")
                    print(CFG.get("disease_output", "MONDO:0000001" if "--curie" in rest else "MONDO_0000001"))
                    raise SystemExit(0)
                if cmd == "ot-materialize-views":
                    fail_if("ot-materialize-views")
                    out_dir = pathlib.Path(rest[rest.index("--out-dir") + 1])
                    out_dir.mkdir(parents=True, exist_ok=True)
                    (out_dir / "edges_open_core.sqlite").write_bytes(b"views")
                    raise SystemExit(0)
                if cmd == "export-site-data":
                    fail_if("export-site-data")
                    out_dir = pathlib.Path(rest[rest.index("--out-dir") + 1])
                    rel_dir = pathlib.Path(rest[rest.index("--release-dir") + 1])
                    out_dir.mkdir(parents=True, exist_ok=True)
                    rel_dir.mkdir(parents=True, exist_ok=True)
                    (out_dir / "data.json").write_text("{{}}", encoding="utf-8")
                    db_path = rel_dir / "a4b_map.sqlite"
                    conn = sqlite3.connect(db_path)
                    try:
                        conn.execute("CREATE TABLE meta (build_commit TEXT, built_at TEXT, paper_count INT, claim_count INT, node_count INT, link_count INT)")
                        commit_val = CFG.get("db_commit") or os.environ.get("GITHUB_SHA", "")[:7]
                        conn.execute("INSERT INTO meta VALUES (?, '2026-12-20T00:00:00Z', 1, 1, 1, 1)", (commit_val,))
                        if not CFG.get("omit_nodes"):
                            conn.execute("CREATE TABLE nodes (id TEXT PRIMARY KEY)")
                        conn.execute("CREATE TABLE links (id TEXT PRIMARY KEY)")
                        papers_cols = "id TEXT PRIMARY KEY, quote TEXT" if CFG.get("papers_quote_col") else "id TEXT PRIMARY KEY"
                        conn.execute(f"CREATE TABLE papers ({{papers_cols}})")
                        claims_cols = ["id TEXT PRIMARY KEY", "evidence_summary TEXT"]
                        if CFG.get("claims_quote_col"):
                            claims_cols.append("quote TEXT")
                        conn.execute(f"CREATE TABLE claims ({{', '.join(claims_cols)}})")
                        ev_val = CFG.get("evidence_summary")
                        if ev_val is not None:
                            conn.execute("INSERT INTO claims (id, evidence_summary) VALUES ('c1', ?)", (ev_val,))
                        conn.commit()
                    finally:
                        conn.close()
                    digest = hashlib.sha256(db_path.read_bytes()).hexdigest()
                    if CFG.get("bad_sha"):
                        digest = "0" * 64
                    (rel_dir / "a4b_map.sqlite.sha256").write_text(f"{{digest}}  a4b_map.sqlite\\n", encoding="utf-8")
                    (rel_dir / "map_release_meta.json").write_text(
                        json.dumps({{"build_commit": commit_val, "sha256": digest}}), encoding="utf-8"
                    )
                    raise SystemExit(0)
            if mod == "a4b.server":
                port = int(rest[rest.index("--port") + 1])
                health_commit = CFG.get("smoke_commit") or os.environ.get("GITHUB_SHA", "")[:7]

                class Handler(http.server.BaseHTTPRequestHandler):
                    def do_GET(self):
                        if self.path == "/health":
                            body = json.dumps({{"status": "ok", "build_commit": health_commit}}).encode("utf-8")
                            self.send_response(200)
                            self.send_header("Content-Type", "application/json")
                            self.send_header("Content-Length", str(len(body)))
                            self.end_headers()
                            self.wfile.write(body)
                        else:
                            self.send_response(404)
                            self.end_headers()
                    def log_message(self, fmt, *a):
                        pass

                srv = http.server.HTTPServer(("127.0.0.1", port), Handler)
                srv.serve_forever()

        if any(str(a).endswith("web/build.py") for a in args):
            fail_if("web/build.py")
            site_dir = pathlib.Path(arg_val("--out-dir"))
            site_dir.mkdir(parents=True, exist_ok=True)
            idx = site_dir / "index.html"
            mode = CFG.get("index_mode", "ok")
            if mode == "ok":
                idx.write_text("<html><body>synth site</body></html>\\n", encoding="utf-8")
            elif mode == "empty":
                idx.write_text("", encoding="utf-8")
            elif mode == "symlink":
                target = site_dir / "real.html"
                target.write_text("<html></html>\\n", encoding="utf-8")
                idx.symlink_to(target)
            elif mode == "missing":
                pass
            raise SystemExit(0)

        print(f"unexpected stub args: {{args}}", file=sys.stderr)
        raise SystemExit(3)
        """
    )
    path.write_text(script, encoding="utf-8")
    os.chmod(path, 0o755)
    return path


def _make_stub_env(tmp_path: Path, cfg: dict[str, Any] | None = None) -> tuple[Path, Path, Path]:
    tmp_path.mkdir(parents=True, exist_ok=True)
    cfg_path = tmp_path / "stub_cfg.json"
    log_path = tmp_path / "stub_log.jsonl"
    cfg_path.write_text(json.dumps(cfg or {}), encoding="utf-8")
    stub_py = _write_stub_python(tmp_path / "stub_python.py", cfg_path, log_path)
    return stub_py, cfg_path, log_path


def _seed_prior_release(deploy_root: Path, name: str, commit: str, *, with_venv_py: Path | None = None) -> Path:
    rel_dir = deploy_root / "releases" / name
    (rel_dir / "site").mkdir(parents=True, exist_ok=True)
    (rel_dir / "site" / "index.html").write_text("<html>old</html>\n", encoding="utf-8")
    (rel_dir / "map").mkdir(parents=True, exist_ok=True)
    (rel_dir / "release_meta.json").write_text(
        json.dumps({"schema_version": 1, "build_commit": commit, "source": "local"}), encoding="utf-8"
    )
    if with_venv_py is not None:
        vbin = rel_dir / "venv" / "bin"
        vbin.mkdir(parents=True, exist_ok=True)
        os.symlink(str(with_venv_py), vbin / "python")
    cur = deploy_root / "current"
    if cur.is_symlink():
        cur.unlink()
    os.symlink(f"releases/{name}", cur)
    (deploy_root / "status.json").write_text(
        json.dumps({"last_deploy_result": "deployed", "build_commit": commit, "deployed_at": "2026-12-20T00:00:00Z"}),
        encoding="utf-8",
    )
    return rel_dir


def test_full_build_validates_flips_writes_status_and_prunes(tmp_path: Path) -> None:
    repo, sha1 = _init_fake_repo(tmp_path)
    deploy_root = tmp_path / "a4b-site"
    reg_idx = tmp_path / "registry_v1.sqlite"
    reg_idx.write_bytes(b"reg")
    in_prog = tmp_path / "in_progress.json"
    in_prog.write_text('{"in_progress_prs": 2}\n', encoding="utf-8")
    restart_marker = tmp_path / "restarted.txt"

    stub_py, _, log_path = _make_stub_env(tmp_path)
    rc, res = build_local_site.build_local_site(
        repo,
        deploy_root,
        python_bin=stub_py,
        site_url="https://example.invalid",
        github_repo="test-owner/synth-repo",
        registry_index=reg_idx,
        in_progress_json=in_prog,
        keep_releases=2,
        restart_cmd=[sys.executable, "-c", f"from pathlib import Path; Path({str(restart_marker)!r}).write_text('ok')"],
        skip_venv_link=True,
        skip_fts=True,
    )
    assert rc == 0
    assert res["status"] == "deployed"
    assert res["build_commit"] == sha1
    assert restart_marker.read_text(encoding="utf-8") == "ok"

    cur = deploy_root / "current"
    assert cur.is_symlink()
    rel1 = cur.resolve(strict=True)
    assert rel1.parent == (deploy_root / "releases").resolve()
    assert not (rel1 / "work").exists()
    assert (rel1 / "site" / "index.html").is_file()
    assert (rel1 / "map" / "a4b_map.sqlite").is_file()
    meta = json.loads((rel1 / "release_meta.json").read_text(encoding="utf-8"))
    assert meta["build_commit"] == sha1
    assert meta["source"] == "local"

    status = json.loads((deploy_root / "status.json").read_text(encoding="utf-8"))
    assert status["last_deploy_result"] == "deployed"
    assert status["build_commit"] == sha1
    assert status["release_dir"] == rel1.name

    calls = [json.loads(ln) for ln in log_path.read_text(encoding="utf-8").splitlines()]
    assert any("export-site-data" in c["args"] and c["A4B_REGISTRY_INDEX"] == str(reg_idx) for c in calls)
    assert all(c["GITHUB_SHA"] == sha1 for c in calls)
    assert all(c["PYTHONPATH"] == str(repo / "src") for c in calls)
    assert any("--in-progress-json" in c["args"] and str(in_prog) in c["args"] for c in calls)

    sha2 = _add_commit(repo, "papers/p2.txt", "two\n", "commit 2")
    time.sleep(0.02)
    rc2, res2 = build_local_site.build_local_site(
        repo, deploy_root, python_bin=stub_py, keep_releases=2, no_restart=True, skip_venv_link=True, skip_fts=True
    )
    assert rc2 == 0 and res2["status"] == "deployed" and res2["build_commit"] == sha2

    sha3 = _add_commit(repo, "papers/p3.txt", "three\n", "commit 3")
    time.sleep(0.02)
    rc3, res3 = build_local_site.build_local_site(
        repo, deploy_root, python_bin=stub_py, keep_releases=2, no_restart=True, skip_venv_link=True, skip_fts=True
    )
    assert rc3 == 0 and res3["status"] == "deployed" and res3["build_commit"] == sha3
    assert rel1.name in res3["pruned"]
    assert not rel1.exists()
    assert cur.resolve(strict=True) == Path(res3["release_dir"]).resolve()


def test_noop_when_commit_matches_head_and_force_rebuilds(tmp_path: Path) -> None:
    repo, sha = _init_fake_repo(tmp_path)
    deploy_root = tmp_path / "a4b-site"
    stub_py, _, log_path = _make_stub_env(tmp_path)

    rc1, res1 = build_local_site.build_local_site(
        repo, deploy_root, python_bin=stub_py, no_restart=True, skip_venv_link=True, skip_fts=True
    )
    assert rc1 == 0 and res1["status"] == "deployed"
    log_path.unlink()

    rc2, res2 = build_local_site.build_local_site(
        repo, deploy_root, python_bin=stub_py, no_restart=True, skip_venv_link=True, skip_fts=True
    )
    assert rc2 == 0 and res2["status"] == "noop" and res2["build_commit"] == sha
    assert not log_path.exists()

    cur_dir = (deploy_root / "current").resolve()
    (cur_dir / "release_meta.json").unlink()
    rc3, res3 = build_local_site.build_local_site(
        repo, deploy_root, python_bin=stub_py, no_restart=True, skip_venv_link=True, skip_fts=True
    )
    assert rc3 == 0 and res3["status"] == "noop"

    status_path = deploy_root / "status.json"
    st = json.loads(status_path.read_text(encoding="utf-8"))
    st["last_deploy_result"] = "failed"
    status_path.write_text(json.dumps(st), encoding="utf-8")
    rc4, res4 = build_local_site.build_local_site(
        repo, deploy_root, python_bin=stub_py, no_restart=True, skip_venv_link=True, skip_fts=True
    )
    assert rc4 == 0 and res4["status"] == "deployed"
    log_path.unlink()

    rc5, res5 = build_local_site.build_local_site(
        repo, deploy_root, python_bin=stub_py, no_restart=True, skip_venv_link=True, skip_fts=True, force=True
    )
    assert rc5 == 0 and res5["status"] == "deployed"
    assert log_path.exists()


def test_lock_contention_uses_shared_deploy_lock(tmp_path: Path) -> None:
    repo, _ = _init_fake_repo(tmp_path)
    deploy_root = tmp_path / "a4b-site"
    prior = _seed_prior_release(deploy_root, "prev-rel", "a" * 40)
    stub_py, _, log_path = _make_stub_env(tmp_path)

    lock_path = deploy_root / ".deploy.lock"
    with lock_path.open("w+", encoding="utf-8") as fh:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            rc, res = build_local_site.build_local_site(
                repo, deploy_root, python_bin=stub_py, no_restart=True, skip_venv_link=True, skip_fts=True
            )
        finally:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)

    assert rc == 0
    assert res["status"] == "locked"
    assert Path(res["lock_file"]) == lock_path
    assert (deploy_root / "current").resolve() == prior.resolve()
    assert not log_path.exists()


@pytest.mark.parametrize(
    ("cfg", "err_match"),
    [
        ({"claims_quote_col": True}, "quote"),
        ({"papers_quote_col": True}, "quote"),
        ({"evidence_summary": "verbatim sentence"}, "evidence_summary"),
        ({"bad_sha": True}, "SHA-256"),
        ({"index_mode": "missing"}, "index.html"),
        ({"index_mode": "empty"}, "index.html"),
        ({"index_mode": "symlink"}, "index.html"),
        ({"omit_nodes": True}, "nodes"),
        ({"db_commit": "deadbeef"}, "build_commit"),
    ],
)
def test_validation_and_privacy_failures_preserve_current_and_clean_staging(
    tmp_path: Path, cfg: dict[str, Any], err_match: str, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, _ = _init_fake_repo(tmp_path)
    deploy_root = tmp_path / "a4b-site"
    prior = _seed_prior_release(deploy_root, "prev-rel", "b" * 40)
    stub_py, _, _ = _make_stub_env(tmp_path, cfg)

    rc = build_local_site.main(
        [
            "--repo-root",
            str(repo),
            "--deploy-root",
            str(deploy_root),
            "--python",
            str(stub_py),
            "--no-restart",
            "--skip-venv-link",
            "--skip-fts",
        ]
    )
    assert rc == 1
    out = json.loads(capsys.readouterr().out)
    assert out["status"] == "failed"
    assert err_match.lower() in out["error"].lower()
    assert (deploy_root / "current").resolve() == prior.resolve()
    assert list((deploy_root / "releases").glob(".staging-*")) == []
    status = json.loads((deploy_root / "status.json").read_text(encoding="utf-8"))
    assert status["last_deploy_result"] == "failed"
    assert status["build_commit"] == "b" * 40


def test_symlink_refusals(tmp_path: Path) -> None:
    repo, _ = _init_fake_repo(tmp_path)
    stub_py, _, _ = _make_stub_env(tmp_path)

    sym_repo = tmp_path / "sym-repo"
    sym_repo.symlink_to(repo)
    with pytest.raises(build_local_site.LocalBuildError, match="symlinked repo root"):
        build_local_site.build_local_site(sym_repo, tmp_path / "d1", python_bin=stub_py, skip_venv_link=True)

    real_deploy = tmp_path / "real-deploy"
    real_deploy.mkdir()
    sym_deploy = tmp_path / "sym-deploy"
    sym_deploy.symlink_to(real_deploy)
    with pytest.raises(build_local_site.LocalBuildError, match="symlinked deploy root"):
        build_local_site.build_local_site(repo, sym_deploy, python_bin=stub_py, skip_venv_link=True)

    d_status = tmp_path / "d-status"
    d_status.mkdir()
    (d_status / "status.json").symlink_to(tmp_path / "target.json")
    with pytest.raises(build_local_site.LocalBuildError, match="symlinked status.json"):
        build_local_site.build_local_site(repo, d_status, python_bin=stub_py, skip_venv_link=True)

    d_lock = tmp_path / "d-lock"
    d_lock.mkdir()
    (d_lock / ".deploy.lock").symlink_to(tmp_path / "target.lock")
    with pytest.raises(build_local_site.LocalBuildError, match="symlinked lock file"):
        build_local_site.build_local_site(repo, d_lock, python_bin=stub_py, skip_venv_link=True)

    d_cur = tmp_path / "d-cur"
    (d_cur / "current").mkdir(parents=True)
    with pytest.raises(build_local_site.LocalBuildError, match="non-symlink"):
        build_local_site.build_local_site(repo, d_cur, python_bin=stub_py, skip_venv_link=True)

    sym_reg = tmp_path / "sym-reg.sqlite"
    sym_reg.symlink_to(tmp_path / "missing.sqlite")
    with pytest.raises(build_local_site.LocalBuildError, match="symlinked registry index"):
        build_local_site.build_local_site(
            repo, tmp_path / "d-reg", python_bin=stub_py, registry_index=sym_reg, skip_venv_link=True
        )

    sym_ip = tmp_path / "sym-ip.json"
    sym_ip.symlink_to(tmp_path / "missing.json")
    with pytest.raises(build_local_site.LocalBuildError, match="in-progress-json"):
        build_local_site.build_local_site(
            repo, tmp_path / "d-ip", python_bin=stub_py, in_progress_json=sym_ip, skip_venv_link=True, skip_fts=True
        )

    real_cache = tmp_path / "real-cache"
    real_cache.mkdir()
    sym_cache = tmp_path / "sym-cache"
    sym_cache.symlink_to(real_cache)
    with pytest.raises(build_local_site.LocalBuildError, match="symlinked cache dir"):
        build_local_site.build_local_site(
            repo, tmp_path / "d-cache", python_bin=stub_py, cache_dir=sym_cache, skip_venv_link=True, skip_fts=True
        )


def test_venv_reuse_avoids_chains_and_protects_owner_during_prune(tmp_path: Path) -> None:
    repo, _ = _init_fake_repo(tmp_path)
    deploy_root = tmp_path / "a4b-site"
    stub_py, _, _ = _make_stub_env(tmp_path)
    base_rel = _seed_prior_release(deploy_root, "base-venv-rel", "c" * 40, with_venv_py=stub_py)
    real_venv = (base_rel / "venv").resolve()

    for i in range(1, 5):
        _add_commit(repo, f"papers/v{i}.txt", f"{i}\n", f"v{i}")
        time.sleep(0.02)
        rc, res = build_local_site.build_local_site(
            repo, deploy_root, python_bin=stub_py, keep_releases=2, no_restart=True, skip_fts=True
        )
        assert rc == 0 and res["status"] == "deployed"
        rel_dir = Path(res["release_dir"])
        venv_link = rel_dir / "venv"
        assert venv_link.is_symlink()
        assert Path(os.readlink(venv_link)) == real_venv

    assert base_rel.exists()
    assert (deploy_root / "current" / "venv" / "bin" / "python").is_file()


def test_step_failure_and_timeout_and_restart_rollback(tmp_path: Path) -> None:
    repo, _ = _init_fake_repo(tmp_path)
    deploy_root = tmp_path / "a4b-site"
    prior = _seed_prior_release(deploy_root, "prev-rel", "d" * 40)

    fail_py, _, _ = _make_stub_env(tmp_path / "f", {"fail_step": "export-site-data"})
    with pytest.raises(build_local_site.LocalBuildError, match="export-site-data failed"):
        build_local_site.build_local_site(
            repo, deploy_root, python_bin=fail_py, no_restart=True, skip_venv_link=True, skip_fts=True
        )
    assert (deploy_root / "current").resolve() == prior.resolve()
    assert list((deploy_root / "releases").glob(".staging-*")) == []
    st = json.loads((deploy_root / "status.json").read_text(encoding="utf-8"))
    assert st["last_deploy_result"] == "failed"
    assert st["build_commit"] == "d" * 40

    slow_py, _, _ = _make_stub_env(tmp_path / "t", {"sleep_step": "ot-materialize-views", "sleep_secs": 5})
    with pytest.raises(build_local_site.LocalBuildError, match="timed out"):
        build_local_site.build_local_site(
            repo, deploy_root, python_bin=slow_py, step_timeout=1, no_restart=True, skip_venv_link=True, skip_fts=True
        )
    assert (deploy_root / "current").resolve() == prior.resolve()
    assert list((deploy_root / "releases").glob(".staging-*")) == []

    ok_py, _, _ = _make_stub_env(tmp_path / "r")
    with pytest.raises(build_local_site.LocalBuildError, match="activation failed"):
        build_local_site.build_local_site(
            repo,
            deploy_root,
            python_bin=ok_py,
            restart_cmd=[sys.executable, "-c", "raise SystemExit(1)"],
            skip_venv_link=True,
            skip_fts=True,
        )
    assert (deploy_root / "current").resolve() == prior.resolve()
    status = json.loads((deploy_root / "status.json").read_text(encoding="utf-8"))
    assert status["last_deploy_result"] == "failed"
    assert sorted(p.name for p in (deploy_root / "releases").iterdir()) == ["prev-rel"]


def test_rollback_after_restart_restarts_server_or_keeps_running_release(tmp_path: Path) -> None:
    repo, _ = _init_fake_repo(tmp_path)
    deploy_root = tmp_path / "a4b-site"
    prior = _seed_prior_release(deploy_root, "prev-rel", "e" * 40)
    (deploy_root / "status.json").unlink()
    (deploy_root / "status.json").mkdir()
    ok_py, _, _ = _make_stub_env(tmp_path / "rb")

    # Case 1: rollback restart succeeds -> server restarted back onto prior, then new release removed.
    log_ok = tmp_path / "restarts_ok.txt"
    restart_ok = [
        sys.executable,
        "-c",
        f"import os; open({str(log_ok)!r}, 'a').write(os.path.realpath({str(deploy_root / 'current')!r}) + '\\n')",
    ]
    with pytest.raises(build_local_site.LocalBuildError, match="activation failed"):
        build_local_site.build_local_site(
            repo, deploy_root, python_bin=ok_py, restart_cmd=restart_ok, skip_venv_link=True, skip_fts=True
        )
    lines = log_ok.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 2
    assert Path(lines[-1]).resolve() == prior.resolve()
    assert (deploy_root / "current").resolve() == prior.resolve()
    assert sorted(p.name for p in (deploy_root / "releases").iterdir()) == ["prev-rel"]

    # Case 2: rollback restart fails -> keep the release the running server is still using.
    log_fail = tmp_path / "restarts_fail.txt"
    restart_fail = [
        sys.executable,
        "-c",
        (
            f"import os, pathlib, sys; p = pathlib.Path({str(log_fail)!r}); "
            f"n = len(p.read_text().splitlines()) if p.exists() else 0; "
            f"p.open('a').write(os.path.realpath({str(deploy_root / 'current')!r}) + '\\n'); "
            f"sys.exit(0 if n == 0 else 1)"
        ),
    ]
    with pytest.raises(build_local_site.LocalBuildError, match="rollback restart failed"):
        build_local_site.build_local_site(
            repo, deploy_root, python_bin=ok_py, restart_cmd=restart_fail, skip_venv_link=True, skip_fts=True
        )
    served = Path(log_fail.read_text(encoding="utf-8").splitlines()[0])
    assert served.exists()
    assert (deploy_root / "current").resolve() == prior.resolve()


def test_sigterm_cleans_staging_and_next_run_sweeps_stale_staging(tmp_path: Path) -> None:
    repo, _ = _init_fake_repo(tmp_path)
    deploy_root = tmp_path / "a4b-site"
    stale = deploy_root / "releases" / ".staging-orphan-1"
    stale.mkdir(parents=True)
    (stale / "leftover.bin").write_bytes(b"stale")
    marker = tmp_path / "sleeping.txt"
    slow_py, _, _ = _make_stub_env(
        tmp_path / "slow", {"sleep_step": "ot-materialize-views", "sleep_secs": 30, "sleep_marker": str(marker)}
    )
    script = str(REPO_ROOT / "server" / "build_local_site.py")
    cmd = [
        sys.executable,
        "-I",
        script,
        "--repo-root",
        str(repo),
        "--deploy-root",
        str(deploy_root),
        "--python",
        str(slow_py),
        "--no-restart",
        "--skip-venv-link",
        "--skip-fts",
    ]
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True)
    deadline = time.monotonic() + 20
    while not marker.exists() and time.monotonic() < deadline:
        time.sleep(0.05)
    assert marker.exists()
    assert not stale.exists()
    os.killpg(proc.pid, signal.SIGTERM)
    proc.wait(timeout=15)
    assert list((deploy_root / "releases").glob(".staging-*")) == []


def test_checkout_src_takes_precedence_over_installed_a4b(tmp_path: Path) -> None:
    cli_tmpl = textwrap.dedent(
        """\
        import hashlib, os, pathlib, sqlite3, sys
        VARIANT = "@V@"
        args = sys.argv[1:]
        def val(f):
            return args[args.index(f) + 1]
        cmd = args[0]
        if cmd == "diseases":
            print("MONDO:0000001" if "--curie" in args else "MONDO_0000001")
            raise SystemExit(0)
        if cmd == "ot-materialize-views":
            pathlib.Path(val("--out-dir")).mkdir(parents=True, exist_ok=True)
            raise SystemExit(0)
        if cmd == "export-site-data":
            rel = pathlib.Path(val("--release-dir"))
            rel.mkdir(parents=True, exist_ok=True)
            pathlib.Path(val("--out-dir")).mkdir(parents=True, exist_ok=True)
            db = rel / "a4b_map.sqlite"
            conn = sqlite3.connect(db)
            conn.execute("CREATE TABLE meta (build_commit TEXT)")
            conn.execute("INSERT INTO meta VALUES (?)", (os.environ["GITHUB_SHA"][:7],))
            for t in ("papers", "nodes", "links", "claims"):
                conn.execute(f"CREATE TABLE {t} (id TEXT)")
            conn.commit()
            conn.close()
            (rel / "a4b_map.sqlite.sha256").write_text(hashlib.sha256(db.read_bytes()).hexdigest() + "  a4b_map.sqlite\\n")
            (rel / "map_release_meta.json").write_text("{}")
            (rel / "variant.txt").write_text(VARIANT)
            raise SystemExit(0)
        raise SystemExit(3)
        """
    )
    web_build = (
        "import pathlib, sys\n"
        "a = sys.argv[1:]\n"
        "o = pathlib.Path(a[a.index('--out-dir') + 1]); o.mkdir(parents=True, exist_ok=True)\n"
        "(o / 'index.html').write_text('<html>ok</html>')\n"
    )
    repo, _ = _init_fake_repo(tmp_path)
    (repo / "src" / "a4b").mkdir(parents=True)
    (repo / "src" / "a4b" / "__init__.py").write_text("", encoding="utf-8")
    (repo / "src" / "a4b" / "cli.py").write_text(cli_tmpl.replace("@V@", "checkout"), encoding="utf-8")
    (repo / "web" / "build.py").write_text(web_build, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "add checkout a4b")

    venv = tmp_path / "buildvenv"
    subprocess.run([sys.executable, "-m", "venv", "--without-pip", str(venv)], check=True)
    vpy = venv / "bin" / "python"
    purelib = subprocess.run(
        [str(vpy), "-c", "import sysconfig; print(sysconfig.get_paths()['purelib'])"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    pkg = Path(purelib) / "a4b"
    pkg.mkdir(parents=True)
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "cli.py").write_text(cli_tmpl.replace("@V@", "installed"), encoding="utf-8")

    deploy_root = tmp_path / "site"
    rc, res = build_local_site.build_local_site(
        repo, deploy_root, python_bin=vpy, no_restart=True, skip_venv_link=True, skip_fts=True
    )
    assert rc == 0 and res["status"] == "deployed"
    assert (deploy_root / "current" / "map" / "variant.txt").read_text(encoding="utf-8") == "checkout"


def test_preflight_refuses_missing_build_deps_and_default_python(tmp_path: Path) -> None:
    repo, _ = _init_fake_repo(tmp_path)
    deploy_root = tmp_path / "site"
    # Even if current/venv exists, omitting --python must fail loudly.
    stub_py, _, _ = _make_stub_env(tmp_path)
    _seed_prior_release(deploy_root, "prev", "1" * 40, with_venv_py=stub_py)
    with pytest.raises(build_local_site.LocalBuildError, match="explicit --python"):
        build_local_site.build_local_site(repo, deploy_root, no_restart=True, skip_venv_link=True)

    # Bare venv against a checkout declaring compiler.py / site_common.py fails preflight before staging.
    (repo / "src" / "a4b").mkdir(parents=True)
    (repo / "src" / "a4b" / "compiler.py").write_text("# marker\n", encoding="utf-8")
    (repo / "web" / "site_common.py").write_text("# marker\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "add dep markers")

    venv = tmp_path / "barevenv"
    subprocess.run([sys.executable, "-m", "venv", "--without-pip", str(venv)], check=True)
    vpy = venv / "bin" / "python"
    with pytest.raises(build_local_site.LocalBuildError, match="preflight imports failed"):
        build_local_site.build_local_site(repo, deploy_root, python_bin=vpy, no_restart=True, skip_venv_link=True)
    assert list((deploy_root / "releases").glob(".staging-*")) == []


def test_current_outside_releases_bad_disease_folder_and_git_hooks_disabled(tmp_path: Path) -> None:
    repo, sha = _init_fake_repo(tmp_path)
    hooks_dir = tmp_path / "hooks"
    hooks_dir.mkdir()
    hook = hooks_dir / "post-checkout"
    hook.write_text("#!/bin/sh\nexit 99\n", encoding="utf-8")
    hook.chmod(0o755)
    _git(repo, "config", "core.hooksPath", str(hooks_dir))
    assert build_local_site._git_head_commit(repo) == sha

    deploy_root = tmp_path / "site"
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "release_meta.json").write_text(json.dumps({"build_commit": sha}), encoding="utf-8")
    (deploy_root / "releases").mkdir(parents=True)
    os.symlink(str(outside), deploy_root / "current")
    assert build_local_site._read_current_build_commit(deploy_root, deploy_root / "releases") is None

    bad_py, _, _ = _make_stub_env(tmp_path / "bad_disease", {"disease_output": "../escape"})
    with pytest.raises(build_local_site.LocalBuildError, match="invalid disease folder"):
        build_local_site.build_local_site(
            repo, tmp_path / "d_bad", python_bin=bad_py, no_restart=True, skip_venv_link=True, skip_fts=True
        )


def test_smoke_check_live_health_probe(tmp_path: Path) -> None:
    repo, sha = _init_fake_repo(tmp_path)
    deploy_root = tmp_path / "a4b-site"
    prior = _seed_prior_release(deploy_root, "prev-rel", "e" * 40)
    script = str(REPO_ROOT / "server" / "build_local_site.py")
    sub_env = {**os.environ, "GITHUB_SHA": "a" * 40}

    bad_py, _, _ = _make_stub_env(tmp_path / "bad_smoke", {"smoke_commit": "0000000"})
    bad_proc = subprocess.run(
        [
            sys.executable,
            "-I",
            script,
            "--repo-root",
            str(repo),
            "--deploy-root",
            str(deploy_root),
            "--python",
            str(bad_py),
            "--smoke-port",
            str(_free_port()),
            "--smoke-timeout",
            "5",
            "--no-restart",
            "--skip-venv-link",
            "--skip-fts",
        ],
        env=sub_env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert bad_proc.returncode == 1
    bad_res = json.loads(bad_proc.stdout)
    assert bad_res["status"] == "failed"
    assert "smoke check failed" in bad_res["error"]
    assert (deploy_root / "current").resolve() == prior.resolve()
    assert list((deploy_root / "releases").glob(".staging-*")) == []

    ok_py, _, _ = _make_stub_env(tmp_path / "ok_smoke")
    ok_proc = subprocess.run(
        [
            sys.executable,
            "-I",
            script,
            "--repo-root",
            str(repo),
            "--deploy-root",
            str(deploy_root),
            "--python",
            str(ok_py),
            "--smoke-port",
            str(_free_port()),
            "--smoke-timeout",
            "5",
            "--no-restart",
            "--skip-venv-link",
            "--skip-fts",
        ],
        env=sub_env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert ok_proc.returncode == 0, ok_proc.stdout + ok_proc.stderr
    ok_res = json.loads(ok_proc.stdout)
    assert ok_res["status"] == "deployed" and ok_res["build_commit"] == sha


def test_real_checkout_end_to_end_local_build(tmp_path: Path) -> None:
    reg_idx_env = os.environ.get("A4B_REGISTRY_INDEX", "").strip()
    if not reg_idx_env or not Path(reg_idx_env).is_file():
        pytest.skip("A4B_REGISTRY_INDEX not pre-warmed in this environment")

    real_repo = tmp_path / "real_repo"
    real_repo.mkdir()
    for name in ("src", "web", "schema", "scripts", "docs"):
        shutil.copytree(REPO_ROOT / name, real_repo / name)
    shutil.copytree(REPO_ROOT / "tests" / "fixtures", real_repo / "tests" / "fixtures")
    shutil.copy2(REPO_ROOT / "LICENSE-DATA.md", real_repo / "LICENSE-DATA.md")
    shutil.copy2(REPO_ROOT / "pyproject.toml", real_repo / "pyproject.toml")
    os.symlink(str(REPO_ROOT / "registry"), real_repo / "registry")

    ot_root = real_repo / "imports" / "open_targets_open_core"
    ot_root.mkdir(parents=True)
    shutil.copytree(REPO_ROOT / "imports" / "open_targets_open_core" / "MONDO_0005312", ot_root / "MONDO_0005312")
    (ot_root / "diseases.txt").write_text("MONDO_0005312\n", encoding="utf-8")
    (real_repo / "papers").mkdir()
    sample_src = None
    for pyaml in sorted((REPO_ROOT / "papers").glob("PMC*/PMC*/paper.yaml")):
        pdir = pyaml.parent
        txt = pyaml.read_text(encoding="utf-8")
        if "CC-BY" in txt and not (pdir / "data.yaml").exists() and (pdir / "claims.yaml").is_file():
            sample_src = pdir
            break
    if sample_src is None:
        pytest.skip("no CC-BY paper without data.yaml found in checkout")
    rel_paper = sample_src.relative_to(REPO_ROOT)
    dst_paper = real_repo / rel_paper
    dst_paper.mkdir(parents=True)
    for fname in ("paper.yaml", "experiments.yaml", "claims.yaml"):
        src_f = sample_src / fname
        if src_f.is_file():
            shutil.copy2(src_f, dst_paper / fname)

    _git(real_repo, "init", "--initial-branch=main")
    _git(real_repo, "add", "-A")
    _git(real_repo, "commit", "-qm", "real e2e synth checkout")
    sha = _git(real_repo, "rev-parse", "HEAD")

    deploy_root = tmp_path / "real_deploy"
    rc, res = build_local_site.build_local_site(
        real_repo,
        deploy_root,
        python_bin=sys.executable,
        registry_index=reg_idx_env,
        site_url="https://example.invalid",
        github_repo="test-owner/synth-repo",
        no_restart=True,
        skip_venv_link=True,
        step_timeout=300,
    )
    assert rc == 0, res
    assert res["status"] == "deployed"
    assert res["build_commit"] == sha
    cur = (deploy_root / "current").resolve(strict=True)
    assert (cur / "site" / "index.html").is_file()
    assert (cur / "site" / "index.html").stat().st_size > 0
    assert (cur / "map" / "a4b_map.sqlite").is_file()
    assert (cur / "map" / "a4b_map.sqlite.sha256").is_file()


def test_missing_python_refused(tmp_path: Path) -> None:
    repo, _ = _init_fake_repo(tmp_path)
    with pytest.raises(build_local_site.LocalBuildError, match="not found or not executable"):
        build_local_site.build_local_site(
            repo, tmp_path / "d", python_bin=tmp_path / "no-such-python", skip_venv_link=True
        )


def test_systemd_units_and_script_hygiene() -> None:
    script_path = REPO_ROOT / "server" / "build_local_site.py"
    mode = script_path.stat().st_mode
    assert mode & stat.S_IXUSR

    tree = ast.parse(script_path.read_text(encoding="utf-8"))
    for node in tree.body:
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert alias.name.split(".")[0] in sys.stdlib_module_names
        elif isinstance(node, ast.ImportFrom) and node.module:
            assert node.module.split(".")[0] in sys.stdlib_module_names

    svc = (REPO_ROOT / "server" / "systemd" / "a4b-local-build.service").read_text(encoding="utf-8")
    tmr = (REPO_ROOT / "server" / "systemd" / "a4b-local-build.timer").read_text(encoding="utf-8")

    for directive in (
        "Type=oneshot",
        "UMask=0077",
        "NoNewPrivileges=yes",
        "PrivateTmp=yes",
        "ProtectHome=read-only",
        "ReadWritePaths=%h/a4b-site",
        "Conflicts=a4b-deploy.service a4b-deploy.timer",
        "MemoryMax=24G",
        "TimeoutStartSec=7200",
        "InaccessiblePaths=",
        "submit-flush.env",
        "a4b-submit/repo",
        ".git-credentials",
        ".ssh",
        "Environment=A4B_BUILD_PYTHON=",
        "Environment=A4B_BUILD_CACHE_DIR=%h/a4b-site/build-cache",
        "EnvironmentFile=-%h/.config/a4b/local-build.env",
        "ExecStart=/usr/bin/python3 -I",
        "build_local_site.py",
        "--python",
        "--repo-root",
        "--deploy-root",
        "--cache-dir",
    ):
        assert directive in svc, f"a4b-local-build.service missing {directive!r}"

    assert build_local_site.DEFAULT_STEP_TIMEOUT == 5400
    assert build_local_site.DEFAULT_FTS_TIMEOUT == 1200

    assert re.findall(r"^ProtectHome=(.*)$", svc, flags=re.M) == ["read-only"]
    assert "Conflicts=a4b-deploy.timer" in tmr
    assert "OnUnitActiveSec=15min" in tmr
    assert "RandomizedDelaySec=60s" in tmr
    assert "Persistent=true" in tmr
    assert "Unit=a4b-local-build.service" in tmr


def test_n1_failure_status_and_rollback_on_sigterm_and_oserror(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Probe 10: SIGTERM mid-build records failed status.json and preserves prior commit.
    repo1, _ = _init_fake_repo(tmp_path / "p10")
    deploy1 = tmp_path / "site1"
    prior1 = _seed_prior_release(deploy1, "prev-rel", "1" * 40)
    marker1 = tmp_path / "sleeping1.txt"
    slow_py, _, _ = _make_stub_env(
        tmp_path / "slow1", {"sleep_step": "ot-materialize-views", "sleep_secs": 30, "sleep_marker": str(marker1)}
    )
    script = str(REPO_ROOT / "server" / "build_local_site.py")
    proc1 = subprocess.Popen(
        [
            sys.executable,
            "-I",
            script,
            "--repo-root",
            str(repo1),
            "--deploy-root",
            str(deploy1),
            "--python",
            str(slow_py),
            "--no-restart",
            "--skip-venv-link",
            "--skip-fts",
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
    )
    deadline = time.monotonic() + 20
    while not marker1.exists() and time.monotonic() < deadline:
        time.sleep(0.05)
    assert marker1.exists()
    os.killpg(proc1.pid, signal.SIGTERM)
    proc1.wait(timeout=15)
    st1 = json.loads((deploy1 / "status.json").read_text(encoding="utf-8"))
    assert st1["last_deploy_result"] == "failed"
    assert st1["build_commit"] == "1" * 40
    assert (deploy1 / "current").resolve() == prior1.resolve()
    assert list((deploy1 / "releases").glob(".staging-*")) == []

    # Probe 12: OSError (ENOSPC) during mkdtemp records failed status.json and propagates OSError.
    repo2, _ = _init_fake_repo(tmp_path / "p12")
    deploy2 = tmp_path / "site2"
    _seed_prior_release(deploy2, "prev-rel", "2" * 40)
    ok_py, _, _ = _make_stub_env(tmp_path / "ok2")

    def _enospc(*_args: Any, **_kwargs: Any) -> str:
        raise OSError(28, "No space left on device")

    with monkeypatch.context() as mp:
        mp.setattr(build_local_site.tempfile, "mkdtemp", _enospc)
        with pytest.raises(OSError, match="No space left on device"):
            build_local_site.build_local_site(
                repo2, deploy2, python_bin=ok_py, no_restart=True, skip_venv_link=True, skip_fts=True
            )
    st2 = json.loads((deploy2 / "status.json").read_text(encoding="utf-8"))
    assert st2["last_deploy_result"] == "failed"
    assert st2["build_commit"] == "2" * 40

    # Probe 13: SIGTERM during activation restart rolls back current, deletes new release, and records failed status.
    repo3, _ = _init_fake_repo(tmp_path / "p13")
    deploy3 = tmp_path / "site3"
    prior3 = _seed_prior_release(deploy3, "prev-rel", "3" * 40)
    marker3 = tmp_path / "restarting3.txt"
    slow_restart = f"{sys.executable} -c \"import pathlib,time; pathlib.Path('{marker3}').write_text('x'); time.sleep(30)\""
    proc3 = subprocess.Popen(
        [
            sys.executable,
            "-I",
            script,
            "--repo-root",
            str(repo3),
            "--deploy-root",
            str(deploy3),
            "--python",
            str(ok_py),
            "--restart-cmd",
            slow_restart,
            "--skip-venv-link",
            "--skip-fts",
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
    )
    deadline = time.monotonic() + 20
    while not marker3.exists() and time.monotonic() < deadline:
        time.sleep(0.05)
    assert marker3.exists()
    os.killpg(proc3.pid, signal.SIGTERM)
    proc3.wait(timeout=15)
    assert (deploy3 / "current").resolve() == prior3.resolve()
    assert sorted(p.name for p in (deploy3 / "releases").iterdir()) == ["prev-rel"]
    st3 = json.loads((deploy3 / "status.json").read_text(encoding="utf-8"))
    assert st3["last_deploy_result"] == "failed"
    assert st3["build_commit"] == "3" * 40


def test_cache_dir_creation_forwarding_and_symlink_refusal(tmp_path: Path) -> None:
    repo, _ = _init_fake_repo(tmp_path)
    deploy_root = tmp_path / "a4b-site"
    cache_dir = tmp_path / "build-cache"
    assert not cache_dir.exists()
    stub_py, _, log_path = _make_stub_env(tmp_path)

    rc, res = build_local_site.build_local_site(
        repo,
        deploy_root,
        python_bin=stub_py,
        cache_dir=cache_dir,
        no_restart=True,
        skip_venv_link=True,
        skip_fts=True,
    )
    assert rc == 0 and res["status"] == "deployed"
    assert cache_dir.is_dir() and not cache_dir.is_symlink()
    assert stat.S_IMODE(cache_dir.stat().st_mode) == 0o700

    calls = [json.loads(ln) for ln in log_path.read_text(encoding="utf-8").splitlines()]
    export_calls = [c for c in calls if "export-site-data" in c["args"]]
    assert len(export_calls) == 1
    assert "--cache-dir" in export_calls[0]["args"]
    idx = export_calls[0]["args"].index("--cache-dir")
    assert export_calls[0]["args"][idx + 1] == str(cache_dir)

    bad_cache = tmp_path / "cache-as-file"
    bad_cache.write_text("not a dir\n", encoding="utf-8")
    with pytest.raises(build_local_site.LocalBuildError, match="must be a directory"):
        build_local_site.build_local_site(
            repo, tmp_path / "d-bad-cache", python_bin=stub_py, cache_dir=bad_cache, skip_venv_link=True, skip_fts=True
        )


def test_prebuilt_fts_index_uses_reusable_venv_and_validates(tmp_path: Path) -> None:
    repo, _ = _init_fake_repo(tmp_path)
    deploy_root = tmp_path / "a4b-site"
    build_py, _, build_log = _make_stub_env(tmp_path / "build_env")
    server_py, _, server_log = _make_stub_env(tmp_path / "server_env")
    _seed_prior_release(deploy_root, "base-rel", "a" * 40, with_venv_py=server_py)

    rc, res = build_local_site.build_local_site(
        repo,
        deploy_root,
        python_bin=build_py,
        no_restart=True,
    )
    assert rc == 0 and res["status"] == "deployed"
    rel_dir = Path(res["release_dir"])
    fts_path = rel_dir / "map" / "a4b_map_fts.sqlite"
    assert fts_path.is_file() and not fts_path.is_symlink()
    assert fts_path.stat().st_size > 0
    assert stat.S_IMODE(fts_path.stat().st_mode) == 0o644

    build_calls = [json.loads(ln) for ln in build_log.read_text(encoding="utf-8").splitlines()]
    server_calls = [json.loads(ln) for ln in server_log.read_text(encoding="utf-8").splitlines()]
    assert not any(any("a4b.server.fts" in str(a) for a in c["args"]) for c in build_calls)
    fts_calls = [c for c in server_calls if any("a4b.server.fts" in str(a) for a in c["args"])]
    assert len(fts_calls) == 1
    assert fts_calls[0]["PYTHONPATH"] == str(repo / "src")
    assert "--map-db" in fts_calls[0]["args"] and "--out" in fts_calls[0]["args"]
    out_arg = Path(fts_calls[0]["args"][fts_calls[0]["args"].index("--out") + 1])
    assert out_arg.name == "a4b_map_fts.sqlite"


@pytest.mark.parametrize(
    ("cfg", "err_match"),
    [
        ({"fail_step": "build-fts"}, "build-fts failed"),
        ({"fts_mode": "missing"}, "missing, symlinked, or empty"),
        ({"fts_mode": "empty"}, "missing, symlinked, or empty"),
        ({"fts_mode": "symlink"}, "missing, symlinked, or empty"),
        ({"fts_mode": "bad_meta"}, "malformed fts_meta"),
    ],
)
def test_fts_build_failures_fail_closed_and_preserve_current(
    tmp_path: Path, cfg: dict[str, Any], err_match: str
) -> None:
    repo, _ = _init_fake_repo(tmp_path)
    deploy_root = tmp_path / "a4b-site"
    prior = _seed_prior_release(deploy_root, "prev-rel", "f" * 40)
    stub_py, _, _ = _make_stub_env(tmp_path, cfg)

    with pytest.raises(build_local_site.LocalBuildError, match=err_match):
        build_local_site.build_local_site(
            repo,
            deploy_root,
            python_bin=stub_py,
            no_restart=True,
            skip_venv_link=True,
        )
    assert (deploy_root / "current").resolve() == prior.resolve()
    assert list((deploy_root / "releases").glob(".staging-*")) == []
    st = json.loads((deploy_root / "status.json").read_text(encoding="utf-8"))
    assert st["last_deploy_result"] == "failed"
    assert st["build_commit"] == "f" * 40


def test_fts_timeout_fails_closed(tmp_path: Path) -> None:
    repo, _ = _init_fake_repo(tmp_path)
    deploy_root = tmp_path / "a4b-site"
    prior = _seed_prior_release(deploy_root, "prev-rel", "9" * 40)
    slow_py, _, _ = _make_stub_env(tmp_path / "slow_fts", {"sleep_step": "build-fts", "sleep_secs": 5})

    with pytest.raises(build_local_site.LocalBuildError, match="build-fts timed out"):
        build_local_site.build_local_site(
            repo,
            deploy_root,
            python_bin=slow_py,
            fts_timeout=1,
            no_restart=True,
            skip_venv_link=True,
        )
    assert (deploy_root / "current").resolve() == prior.resolve()
    assert list((deploy_root / "releases").glob(".staging-*")) == []

"""Unit tests for sanitized `last_deploy_error` reporting on `/health`."""

from __future__ import annotations

import json
from pathlib import Path

from fastapi.testclient import TestClient
import pytest

from a4b._sqlite import sqlite3
from a4b.server import _sanitize_deploy_error, create_app, read_deploy_status


def _make_minimal_bundle(tmp_path: Path) -> Path:
    bundle = tmp_path / "bundle"
    site = bundle / "site"
    map_dir = bundle / "map"
    site.mkdir(parents=True)
    map_dir.mkdir(parents=True)
    (site / "index.html").write_text("<html><body>ok</body></html>", encoding="utf-8")
    db = map_dir / "a4b_map.sqlite"
    conn = sqlite3.connect(db)
    try:
        conn.executescript(
            """
            CREATE TABLE meta (
                schema_version TEXT, built_at TEXT, build_commit TEXT,
                paper_count INTEGER, claim_count INTEGER, node_count INTEGER,
                link_count INTEGER, edge_count INTEGER, single_claim_link_count INTEGER,
                method_performance_claim_count INTEGER, open_targets_row_count INTEGER,
                license TEXT
            );
            INSERT INTO meta VALUES ('0.3','2026-12-31T00:00:00Z','abc1234',1,1,1,1,0,1,0,0,'CC-BY-4.0');
            CREATE TABLE claims (evidence_summary TEXT);
            INSERT INTO claims VALUES (NULL);
            """
        )
        conn.commit()
    finally:
        conn.close()
    return bundle


def test_read_deploy_status_omits_error_when_healthy_or_missing(tmp_path: Path) -> None:
    assert read_deploy_status(None) == {
        "deployed_at": None,
        "last_deploy_result": None,
        "last_deploy_at": None,
    }
    assert read_deploy_status(tmp_path / "missing.json") == {
        "deployed_at": None,
        "last_deploy_result": None,
        "last_deploy_at": None,
    }
    for ok_state in ("ok", "deployed", "noop"):
        st = tmp_path / f"status_{ok_state}.json"
        st.write_text(
            json.dumps(
                {
                    "deployed_at": "2026-12-31T00:00:00Z",
                    "last_deploy_result": ok_state,
                    "last_deploy_at": "2026-12-31T00:01:00Z",
                    "detail": "should not be exposed on healthy state",
                }
            ),
            encoding="utf-8",
        )
        out = read_deploy_status(st)
        assert "last_deploy_error" not in out
        assert set(out.keys()) == {"deployed_at", "last_deploy_result", "last_deploy_at"}


def test_sanitize_deploy_error_strips_paths_ips_users_and_caps() -> None:
    p_home = "/" + "home" + "/acct/site/foo.sqlite"
    p_var = "/" + "var" + "/lib/submit/bar.db"
    p_win = "C:\\" + "Users" + "\\demo\\x.txt"
    p_tilde = "~" + "acct/secret.env"
    u_host = "user" + "@" + "host.example"
    ip_addr = "203.0.113.42"
    raw = (
        f"ValueError: failed on {p_home}\n"
        f"and {p_var} from {ip_addr} via {u_host}\t"
        f"plus {p_win} and {p_tilde} "
        + ("detail " * 60)
    )
    sanitized = _sanitize_deploy_error(raw)
    assert len(sanitized) <= 240
    assert sanitized.endswith("...")
    assert "\n" not in sanitized and "\t" not in sanitized
    assert "ValueError: failed on <path>" in sanitized
    assert p_home not in sanitized
    assert p_var not in sanitized
    assert ip_addr not in sanitized
    assert u_host not in sanitized
    assert p_win not in sanitized
    assert p_tilde not in sanitized


def test_health_endpoint_exposes_sanitized_last_deploy_error_on_failure(tmp_path: Path) -> None:
    bundle = _make_minimal_bundle(tmp_path)
    p_home = "/" + "home" + "/acct/a4b-site/map.sqlite"
    u_host = "acct" + "@" + "server"
    st = tmp_path / "status.json"
    st.write_text(
        json.dumps(
            {
                "deployed_at": "2026-12-31T00:00:00Z",
                "last_deploy_result": "failed",
                "last_deploy_at": "2026-12-31T00:05:00Z",
                "detail": f"RuntimeError: cannot open {p_home} on 198.51.100.7 ({u_host})",
            }
        ),
        encoding="utf-8",
    )
    client = TestClient(create_app(bundle, status_file=st))
    resp = client.get("/health")
    assert resp.status_code == 200
    body = resp.json()
    assert body["last_deploy_result"] == "failed"
    assert body["last_deploy_error"] == "RuntimeError: cannot open <path> on <ip> (<user>)"


def test_read_deploy_status_rejects_non_string_detail(tmp_path: Path) -> None:
    st = tmp_path / "status.json"
    st.write_text(
        json.dumps({"last_deploy_result": "failed", "detail": ["bad"]}),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="detail"):
        read_deploy_status(st)

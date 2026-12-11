"""KAN-281/KAN-282: enforce generic outbound User-Agent headers across src/, scripts/, server/, web/, and desk/."""

from __future__ import annotations

import ast
import email.message
import importlib.util
import io
import json
from pathlib import Path
import re
import sys
import urllib.request
import urllib.response

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))

SCAN_DIRS = ("src", "scripts", "server", "web", "desk")
SKIP_DIR_NAMES = {"__pycache__", ".pytest_cache", "node_modules", ".wrangler"}
BINARY_SUFFIXES = {".png", ".jpg", ".jpeg", ".gif", ".ico", ".woff", ".woff2", ".sqlite", ".db", ".gz", ".zip"}
FORBIDDEN_UA_RE = re.compile(r"(a4b|agents4bio)", re.IGNORECASE)
UA_HEADER_LINE_RE = re.compile(
    r"""(?:["']user[-_ ]?agent["']\s*[:=,]|user[-_ ]?agent\s*[:=]|(?:-A|--user-agent)\s+)""",
    re.IGNORECASE,
)
CURL_UA_RE = re.compile(r"""curl\b[^\n]*(?:-A|--user-agent)\s+(['"]?)([^\s'"]+)\1""", re.IGNORECASE)
GENERIC_UA = "Python-urllib/3"


def _iter_source_files() -> list[Path]:
    files: list[Path] = []
    for rel in SCAN_DIRS:
        root = REPO_ROOT / rel
        if not root.exists():
            continue
        for path in sorted(root.rglob("*")):
            if not path.is_file():
                continue
            if any(part in SKIP_DIR_NAMES for part in path.parts):
                continue
            if path.suffix.lower() in BINARY_SUFFIXES:
                continue
            files.append(path)
    return files


def _const_strings(node: ast.AST, env: dict[str, str]) -> list[str]:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return [node.value]
    if isinstance(node, ast.Name) and node.id in env:
        return [env[node.id]]
    if isinstance(node, ast.Attribute) and node.attr in env:
        return [env[node.attr]]
    if isinstance(node, ast.JoinedStr):
        parts: list[str] = []
        for value in node.values:
            if isinstance(value, ast.Constant) and isinstance(value.value, str):
                parts.append(value.value)
            elif isinstance(value, ast.FormattedValue):
                inner = _const_strings(value.value, env)
                parts.append("".join(inner) if inner else "{expr}")
        return ["".join(parts)]
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left = _const_strings(node.left, env)
        right = _const_strings(node.right, env)
        if left and right:
            return [left[0] + right[0]]
    return []


def _collect_string_consts(tree: ast.AST) -> dict[str, str]:
    env: dict[str, str] = {"USER_AGENT": GENERIC_UA}
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
            target = node.targets[0].id
            if isinstance(node.value, ast.Constant) and isinstance(node.value.value, str):
                env[target] = node.value.value
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.value is not None:
            if isinstance(node.value, ast.Constant) and isinstance(node.value.value, str):
                env[node.target.id] = node.value.value
    return env


def _is_ua_key(key: str) -> bool:
    return key.strip().lower().replace("_", "-") == "user-agent"


def _scan_python_ast(path: Path, text: str) -> list[str]:
    hits: list[str] = []
    tree = ast.parse(text, filename=str(path))
    env = _collect_string_consts(tree)

    for var_name in ("UA", "USER_AGENT"):
        if var_name in env and FORBIDDEN_UA_RE.search(env[var_name]):
            hits.append(f"{path.relative_to(REPO_ROOT)}: {var_name}={env[var_name]!r}")

    for node in ast.walk(tree):
        if isinstance(node, ast.Dict):
            for k_node, v_node in zip(node.keys, node.values):
                if isinstance(k_node, ast.Constant) and isinstance(k_node.value, str) and _is_ua_key(k_node.value):
                    vals = _const_strings(v_node, env)
                    raw_repr = vals[0] if vals else ast.dump(v_node)
                    if FORBIDDEN_UA_RE.search(raw_repr):
                        hits.append(f"{path.relative_to(REPO_ROOT)}:{node.lineno}: header {k_node.value!r}={raw_repr!r}")
        elif isinstance(node, ast.Subscript):
            sl = node.slice
            if isinstance(sl, ast.Constant) and isinstance(sl.value, str) and _is_ua_key(sl.value):
                for parent in ast.walk(tree):
                    if isinstance(parent, ast.Assign) and node in parent.targets:
                        vals = _const_strings(parent.value, env)
                        raw_repr = vals[0] if vals else ast.dump(parent.value)
                        if FORBIDDEN_UA_RE.search(raw_repr):
                            hits.append(f"{path.relative_to(REPO_ROOT)}:{parent.lineno}: {sl.value!r}={raw_repr!r}")
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            if node.func.attr in ("add_header", "add_unredirected_header", "putheader") and len(node.args) >= 2:
                h_node, v_node = node.args[0], node.args[1]
                if isinstance(h_node, ast.Constant) and isinstance(h_node.value, str) and _is_ua_key(h_node.value):
                    vals = _const_strings(v_node, env)
                    raw_repr = vals[0] if vals else ast.dump(v_node)
                    if FORBIDDEN_UA_RE.search(raw_repr):
                        hits.append(f"{path.relative_to(REPO_ROOT)}:{node.lineno}: {node.func.attr}={raw_repr!r}")
    return hits


def test_no_project_named_outbound_user_agents_in_source_trees() -> None:
    files = _iter_source_files()
    assert files, "expected source files under src/, scripts/, server/, web/"

    violations: list[str] = []
    for path in files:
        text = path.read_text(encoding="utf-8")
        rel = path.relative_to(REPO_ROOT)

        if path.suffix == ".py":
            violations.extend(_scan_python_ast(path, text))

        lines = text.splitlines()
        for idx, line in enumerate(lines, start=1):
            if UA_HEADER_LINE_RE.search(line):
                window = " ".join(lines[max(0, idx - 1) : min(len(lines), idx + 2)])
                if "robots.txt" in window.lower() or "user-agent: *" in line.lower():
                    continue
                if "navigator.useragent" in line.lower():
                    continue
                if FORBIDDEN_UA_RE.search(line):
                    violations.append(f"{rel}:{idx}: {line.strip()}")
            curl_match = CURL_UA_RE.search(line)
            if curl_match and FORBIDDEN_UA_RE.search(curl_match.group(2)):
                violations.append(f"{rel}:{idx}: curl UA {curl_match.group(2)!r}")

    assert not violations, f"project-named User-Agent headers found:\n" + "\n".join(violations)


def test_legacy_project_user_agent_strings_removed() -> None:
    legacy_tokens = (
        "a4b-desk-feed",
        "a4b-desk-client",
        "a4b-registry-fetch",
        "a4b-taxonomy-fetch",
        "a4b-taxonomy-lookup",
        "a4b-registry-builder/0.1",
        "Agents4Bio-SiteHealthCheck/1.0",
        "Agents4Bio-InProgressCounter/1.0",
        "a4b-paper-gate",
        "a4b-paper-gate-sweep",
        "a4b-site-deploy",
        "a4b-install",
        "a4b-trusted-verifications",
    )
    target_files = (
        "src/a4b/_release.py",
        "src/a4b/desk_feed.py",
        "src/a4b/desk_client.py",
        "src/a4b/data_tables.py",
        "src/a4b/registry_release.py",
        "src/a4b/taxonomy_release.py",
        "scripts/build_registry_v1.py",
        "scripts/build_seed_registry.py",
        "scripts/check_site_health.py",
        "scripts/count_in_progress_prs.py",
        "scripts/_paper_gate/common.py",
        "scripts/sweep_paper_gate.py",
        "scripts/publish_trusted_verifications.py",
        "server/deploy_site.py",
        "server/install.sh",
    )
    gate_pkg_files = sorted(
        p.relative_to(REPO_ROOT).as_posix() for p in (REPO_ROOT / "scripts" / "_paper_gate").rglob("*.py")
    )
    assert gate_pkg_files
    html_marker_files = {
        "scripts/_paper_gate/common.py",
        "scripts/_paper_gate/report.py",
        "scripts/sweep_paper_gate.py",
    }
    desk_cf_files = {"src/a4b/desk_feed.py", "src/a4b/desk_client.py"}
    for rel in target_files:
        text = (REPO_ROOT / rel).read_text(encoding="utf-8")
        expected = '"Mozilla/5.0"' if rel in desk_cf_files else GENERIC_UA
        assert expected in text, f"{rel} should send generic {expected!r}"

    scan_files = list(dict.fromkeys([*target_files, "scripts/ci_paper_gate.py", *gate_pkg_files]))
    for rel in scan_files:
        text = (REPO_ROOT / rel).read_text(encoding="utf-8")
        check_text = text
        if rel in html_marker_files:
            # HTML sticky/queued comment markers are not HTTP User-Agent headers.
            check_text = check_text.replace("<!-- a4b-paper-gate-queued -->", "").replace("<!-- a4b-paper-gate -->", "")
        for tok in legacy_tokens:
            assert tok not in check_text, f"legacy User-Agent token {tok!r} still present in {rel}"

    desk_worker = (REPO_ROOT / "desk/worker/src/index.js").read_text(encoding="utf-8")
    assert '"user-agent": "Mozilla/5.0"' in desk_worker
    assert '"user-agent": "a4b-desk"' not in desk_worker.lower()


def _load_module(name: str, rel_path: str):
    path = REPO_ROOT / rel_path
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


def _make_response(url: str, payload: bytes, code: int = 200) -> urllib.response.addinfourl:
    headers = email.message.Message()
    resp = urllib.response.addinfourl(io.BytesIO(payload), headers, url, code)
    resp.msg = "OK"  # type: ignore[attr-defined]
    return resp


def test_runtime_outbound_requests_send_generic_user_agent(monkeypatch: pytest.MonkeyPatch) -> None:
    seen_uas: list[tuple[str, str | None]] = []

    def capture_https(self, req: urllib.request.Request):
        seen_uas.append((req.full_url, req.get_header("User-agent")))
        if "lookup/symbol" in req.full_url:
            return _make_response(req.full_url, b"{}")
        if "api.github.com" in req.full_url:
            return _make_response(req.full_url, b"[]")
        if "eutils.ncbi.nlm.nih.gov" in req.full_url:
            return _make_response(req.full_url, json.dumps({"esearchresult": {"idlist": []}}).encode("utf-8"))
        if "agents4bio.workers.dev/v1/" in req.full_url or "desk.example/v1/" in req.full_url:
            return _make_response(req.full_url, b'{"ok": true}')
        return _make_response(req.full_url, b"payload")

    monkeypatch.setattr(urllib.request.HTTPSHandler, "https_open", capture_https)

    from a4b import data_tables, desk_client, desk_feed, registry_release, taxonomy_release

    # 1. data_tables (all 3 outbound request paths)
    assert (
        data_tables.fetch_allowlisted_source(
            "https://www.ebi.ac.uk/europepmc/webservices/rest/PMC12345/supplementaryFiles",
            "pmc_supplement",
            paper_id="PMC12345",
        )
        == b"payload"
    )
    assert data_tables.fetch_epmc_fulltext_xml("PMC12345") == b"payload"
    assert data_tables.fetch_epmc_supplement_zip("PMC12345") == b"payload"

    # 2. desk_client & desk_feed
    assert desk_client._call("status", {}) == {"ok": True}
    assert desk_feed.Desk("https://desk.example", "tok").post({"op": "ping"}) == {"ok": True}

    # 3. registry_release & taxonomy_release
    with registry_release._urlopen_release(
        "https://github.com/Harlan144/Agents4Bio/releases/download/v1/manifest.json", timeout=5
    ) as resp:
        assert resp.read() == b"payload"
    with taxonomy_release._urlopen_release(
        "https://github.com/Harlan144/Agents4Bio/releases/download/v1/tax.sha256", timeout=5
    ) as resp:
        assert resp.read() == b"payload"
    assert taxonomy_release.lookup_taxon_online("axolotl") == []

    # 4. scripts & server deploy_site
    build_registry = _load_module("kan281_build_registry_v1", "scripts/build_registry_v1.py")
    assert build_registry._get("https://ftp.ensembl.org/pub/CHECKSUMS") == b"payload"

    build_seed = _load_module("kan281_build_seed_registry", "scripts/build_seed_registry.py")
    assert build_seed.ensembl_batch_lookup("homo_sapiens", ["TP53"]) == {}
    assert build_seed.ensembl_single_lookup("homo_sapiens", "TP53") == {}

    health_check = _load_module("kan281_check_site_health", "scripts/check_site_health.py")
    status, body = health_check._default_fetch_url("https://agents4bio.com/", 5.0)
    assert status == 200 and body == "payload"
    assert health_check._github_headers("tok")["User-Agent"] == GENERIC_UA

    in_progress = _load_module("kan281_count_in_progress", "scripts/count_in_progress_prs.py")
    captured_dict_headers: list[str] = []
    in_progress.fetch_open_pulls(
        "Harlan144/Agents4Bio",
        fetcher=lambda _u, headers, _t: (captured_dict_headers.append(headers["User-Agent"]) or [], None),
    )
    assert captured_dict_headers == [GENERIC_UA]

    ci_gate = _load_module("kan281_ci_paper_gate", "scripts/ci_paper_gate.py")
    st, parsed = ci_gate.GitHubAPI("Harlan144/Agents4Bio", token="tok").request("GET", "/repos/Harlan144/Agents4Bio/pulls")
    assert st == 200 and parsed == []

    sweep_gate = _load_module("kan281_sweep_paper_gate", "scripts/sweep_paper_gate.py")
    st, parsed, _ = sweep_gate.SweepGitHubAPI("Harlan144/Agents4Bio", token="tok")._request_with_headers(
        "GET", "/repos/Harlan144/Agents4Bio/pulls"
    )
    assert st == 200 and parsed == []

    publish_trusted = _load_module("kan281_publish_trusted_verifications", "scripts/publish_trusted_verifications.py")
    st, parsed = publish_trusted.GitHubAPI("Harlan144/Agents4Bio", token="tok").request(
        "GET", "/repos/Harlan144/Agents4Bio/pulls"
    )
    assert st == 200 and parsed == []

    deploy_site = _load_module("kan281_deploy_site", "server/deploy_site.py")
    with deploy_site._urlopen_release(
        "https://github.com/Harlan144/Agents4Bio/releases/download/site-latest/manifest.json", timeout=5
    ) as resp:
        assert resp.read() == b"payload"

    assert len(seen_uas) == 16
    for url, ua in seen_uas:
        expected = "Mozilla/5.0" if ("agents4bio.workers.dev/v1/" in url or "desk.example/v1/" in url) else GENERIC_UA
        assert ua == expected, f"expected {expected!r} for {url}, got {ua!r}"

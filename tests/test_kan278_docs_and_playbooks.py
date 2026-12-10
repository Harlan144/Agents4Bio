"""KAN-278 & KAN-95 Phase 0: Format 0.4 quick-reference drift guard, mode-split playbooks, .agents/skills/, a4b playbook CLI, and site .txt endpoints."""

from __future__ import annotations

import json
from pathlib import Path
import re
import shutil
import socket
import subprocess
import sys
import tomllib

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))
sys.path.insert(0, str(REPO_ROOT))

import a4b  # noqa: E402
from a4b import cli, playbooks  # noqa: E402
from a4b.compiler import compile_edge_views  # noqa: E402
from a4b.imports import build_open_targets_tables  # noqa: E402
from a4b.registry import Registry  # noqa: E402
from a4b.site import export_site_data  # noqa: E402
import web.build as web_build  # noqa: E402
from ot_synth_fixture import SYNTH_DISEASE, stage_synth_kan129_papers, with_synth_ot_registry  # noqa: E402

QUICKREF_PATH = REPO_ROOT / "docs" / "FORMAT_0_4_QUICKREF.md"
SCHEMA_DOC_PATH = REPO_ROOT / "docs" / "SCHEMA_V0_4.md"
PROCEDURE_PATH = REPO_ROOT / "docs" / "PROCEDURE.md"
JOIN_PATH = REPO_ROOT / "docs" / "JOIN.md"
CLAIMS_SCHEMA_PATH = REPO_ROOT / "schema" / "v0.4" / "claims.schema.json"
PAPER_SCHEMA_PATH = REPO_ROOT / "schema" / "v0.4" / "paper.schema.json"
EXPERIMENTS_SCHEMA_PATH = REPO_ROOT / "schema" / "v0.4" / "experiments.schema.json"
PYPROJECT_PATH = REPO_ROOT / "pyproject.toml"
OT_FIXTURE = REPO_ROOT / "tests" / "fixtures" / "kan123_open_targets_raw"


@pytest.fixture(autouse=True)
def no_network(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(*args: object, **kwargs: object) -> None:
        raise RuntimeError("tests must not touch the network")

    monkeypatch.setattr(socket.socket, "connect", refuse)


def _has_token(text: str, token: str) -> bool:
    return re.search(rf"(?<![A-Za-z0-9_]){re.escape(token)}(?![A-Za-z0-9_])", text) is not None


def _load_schema(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def _extract_code_fields(text: str, pattern: str) -> set[str]:
    match = re.search(pattern, text, flags=re.M)
    assert match is not None, f"quickref missing expected labeled line matching {pattern!r}"
    segment = match.group(1)
    tokens: set[str] = set()
    for span in re.findall(r"`([^`]+)`", segment):
        for raw in span.split(","):
            tok = raw.strip().strip('"').split(":", 1)[0].strip()
            if re.fullmatch(r"[A-Za-z][A-Za-z0-9_]*", tok):
                tokens.add(tok)
    return tokens


def _extract_labeled_enum(text: str, pattern: str) -> set[str]:
    match = re.search(pattern, text, flags=re.M)
    assert match is not None, f"quickref missing expected labeled enum matching {pattern!r}"
    return {tok.strip().strip('"') for tok in match.group(1).split(",") if tok.strip()}


def _collect_all_required_keys(schema_obj: object) -> set[str]:
    out: set[str] = set()
    if isinstance(schema_obj, dict):
        req = schema_obj.get("required")
        if isinstance(req, list):
            for item in req:
                if isinstance(item, str):
                    out.add(item)
        for val in schema_obj.values():
            out.update(_collect_all_required_keys(val))
    elif isinstance(schema_obj, list):
        for item in schema_obj:
            out.update(_collect_all_required_keys(item))
    return out


def test_format_0_4_quickref_matches_schema_v0_4_and_docs_enums() -> None:
    quickref = QUICKREF_PATH.read_text(encoding="utf-8")
    schema_doc = SCHEMA_DOC_PATH.read_text(encoding="utf-8")
    claims_schema = _load_schema(CLAIMS_SCHEMA_PATH)
    paper_schema = _load_schema(PAPER_SCHEMA_PATH)
    experiments_schema = _load_schema(EXPERIMENTS_SCHEMA_PATH)

    # schema_version: "0.4" must match every v0.4 JSON schema const and appear in both docs
    for schema_obj in (claims_schema, paper_schema, experiments_schema):
        assert schema_obj["properties"]["schema_version"]["const"] == "0.4"
    assert 'schema_version: "0.4"' in quickref
    assert 'schema_version: "0.4"' in schema_doc

    # Bidirectional required-field drift checks (catches additions/removals in schema or quickref)
    paper_sec = quickref.split("## 1. `paper.yaml`", 1)[1].split("## 2. `experiments.yaml`", 1)[0]
    exp_sec = quickref.split("## 2. `experiments.yaml`", 1)[1].split("## 3. `claims.yaml`", 1)[0]
    claims_sec = quickref.split("## 3. `claims.yaml`", 1)[1].split("## 4. `open_question`", 1)[0]
    special_sec = quickref.split("## 4. `open_question`", 1)[1].split("## 5. Lookups", 1)[0]

    paper_req_in_doc = _extract_code_fields(paper_sec, r"^Required:\s*(.+?)\.\s+Opt:")
    assert paper_req_in_doc == set(paper_schema["required"]), (paper_req_in_doc, paper_schema["required"])

    exp_top_req = _extract_code_fields(exp_sec, r"^Required:\s*(.+?)\.$")
    assert exp_top_req == set(experiments_schema["required"])
    models_req = _extract_code_fields(exp_sec, r"^\-\s+\*\*`models\[\]`\*\*\s*\(([^)]+)\):")
    assert models_req == set(experiments_schema["$defs"]["model"]["required"])
    contexts_req = _extract_code_fields(exp_sec, r"^\-\s+\*\*`contexts\[\]`\*\*\s*\(([^;]+);")
    assert contexts_req == set(experiments_schema["$defs"]["context"]["required"])
    exps_req = _extract_code_fields(exp_sec, r"^\-\s+\*\*`experiments\[\]`\*\*\s*\(([^;]+);")
    assert exps_req == set(experiments_schema["$defs"]["experiment"]["required"])

    claims_top_req = _extract_code_fields(claims_sec, r"^Required:\s*(.+?)\.\s+Opt:")
    assert claims_top_req == set(claims_schema["required"])
    bio_req = _extract_code_fields(claims_sec, r"^Required:\s*(.+?)\.\s+Opt/cond:")
    # Strip parenthetical note (`experiment_id[]`) inside Required line
    bio_req.discard("experiment_id")
    assert bio_req == set(claims_schema["$defs"]["claim"]["required"])
    mp_req = _extract_code_fields(special_sec, r"Req:\s*(`[^`]+`)\.")
    assert mp_req == set(claims_schema["$defs"]["method_performance_claim"]["required"])

    # Every required field across all three v0.4 schemas must be documented in the quick-reference
    all_required = (
        _collect_all_required_keys(paper_schema)
        | _collect_all_required_keys(experiments_schema)
        | _collect_all_required_keys(claims_schema)
    )
    missing_required = sorted(k for k in all_required if not _has_token(quickref, k))
    assert missing_required == [], f"FORMAT_0_4_QUICKREF.md missing required schema field(s): {missing_required}"

    # Bidirectional exact-set enum checks on labeled lines (catches schema removals, typos, stale values)
    labeled_enums: list[tuple[str, str, list[str]]] = [
        ("paper_kind", r"\*\*`paper_kind` \(`kind`\):\*\*\s*`([^`]+)`", paper_schema["$defs"]["paper_kind"]["enum"]),
        ("delivery_mode", r"\*\*`delivery`\*\* \([^)]+\):\s*`([^`]+)`", experiments_schema["$defs"]["delivery_mode"]["enum"]),
        ("model_system", r"\*\*`model_system`:\*\*\s*`([^`]+)`", experiments_schema["$defs"]["context"]["properties"]["model_system"]["enum"]),
        ("sex", r"\*\*`sex`:\*\*\s*`([^`]+)`", experiments_schema["$defs"]["context"]["properties"]["sex"]["enum"]),
        ("reported_unit", r"\*\*`reported_unit`:\*\*\s*`([^`]+)`", experiments_schema["$defs"]["experiment"]["properties"]["reported_unit"]["enum"]),
        ("claim_type", r"\*\*`claim_type`:\*\*\s*`([^`]+)`", claims_schema["$defs"]["claim_type"]["enum"]),
        ("asserted_strength", r"\*\*`asserted_strength`:\*\*\s*`([^`]+)`", claims_schema["$defs"]["claim"]["properties"]["asserted_strength"]["enum"]),
        ("author_certainty", r"\*\*`author_certainty`:\*\*\s*`([^`]+)`", claims_schema["$defs"]["claim"]["properties"]["author_certainty"]["enum"]),
        ("significance", r"\*\*`significance`:\*\*\s*`([^`]+)`", claims_schema["$defs"]["significance"]["enum"]),
        ("rests_on", r"\*\*`rests_on`:\*\*\s*`([^`]+)`", claims_schema["$defs"]["rests_on"]["enum"]),
        ("direction", r"\*\*`direction`:\*\*\s*`([^`]+)`", claims_schema["$defs"]["direction"]["enum"]),
        ("action", r"\*\*`action`:\*\*\s*`([^`]+)`", claims_schema["$defs"]["action"]["enum"]),
        ("evaluation_split", r"`evaluation_split`:\s*`([^`]+)`", claims_schema["$defs"]["evaluation_split"]["enum"]),
    ]
    for enum_name, pattern, schema_vals in labeled_enums:
        doc_vals = _extract_labeled_enum(quickref, pattern)
        assert doc_vals == set(schema_vals), f"{enum_name} mismatch: doc={sorted(doc_vals)} schema={sorted(schema_vals)}"

    # Core Format 0.4 enums checked strictly against JSON schemas and SCHEMA_V0_4.md
    schema_enums: dict[str, list[str]] = {
        "direction": claims_schema["$defs"]["direction"]["enum"],
        "claim_type": claims_schema["$defs"]["claim_type"]["enum"],
        "author_certainty": claims_schema["$defs"]["claim"]["properties"]["author_certainty"]["enum"],
        "asserted_strength": claims_schema["$defs"]["claim"]["properties"]["asserted_strength"]["enum"],
        "significance": claims_schema["$defs"]["significance"]["enum"],
        "rests_on": claims_schema["$defs"]["rests_on"]["enum"],
        "access_status": paper_schema["properties"]["access_status"]["enum"],
        "paper_kind": paper_schema["$defs"]["paper_kind"]["enum"],
        "kind": claims_schema["$defs"]["kind"]["enum"],
        "action": claims_schema["$defs"]["action"]["enum"],
        "condition_role": claims_schema["$defs"]["condition_role"]["enum"],
        "comparison_type": claims_schema["$defs"]["comparison_type"]["enum"],
        "modification_type": claims_schema["$defs"]["modification_type"]["enum"],
        "effect_predicates": claims_schema["$defs"]["effect_predicates"]["enum"],
        "descriptive_predicates": claims_schema["$defs"]["descriptive_predicates"]["enum"],
        "evaluation_split": claims_schema["$defs"]["evaluation_split"]["enum"],
        "comparison_outcome": claims_schema["$defs"]["comparison_outcome"]["enum"],
        "house_model_setting": claims_schema["$defs"]["house_model_setting"]["enum"],
        "delivery_mode": experiments_schema["$defs"]["delivery_mode"]["enum"],
        "model_system": experiments_schema["$defs"]["context"]["properties"]["model_system"]["enum"],
        "sex": experiments_schema["$defs"]["context"]["properties"]["sex"]["enum"],
        "design": experiments_schema["$defs"]["experiment"]["properties"]["design"]["enum"],
        "reported_unit": experiments_schema["$defs"]["experiment"]["properties"]["reported_unit"]["enum"],
        "data_availability.kind": experiments_schema["$defs"]["experiment"]["properties"]["data_availability"]["properties"]["kind"]["enum"],
        "dataset.use": experiments_schema["$defs"]["dataset"]["properties"]["use"]["enum"],
        "dataset.source_kind": experiments_schema["$defs"]["dataset"]["properties"]["source_kind"]["enum"],
    }

    missing_in_quickref: list[str] = []
    missing_in_schema_doc: list[str] = []
    for enum_name, values in schema_enums.items():
        assert values, f"empty schema enum {enum_name}"
        for val in values:
            if not _has_token(quickref, val):
                missing_in_quickref.append(f"{enum_name}:{val}")
            if not _has_token(schema_doc, val):
                missing_in_schema_doc.append(f"{enum_name}:{val}")

    assert missing_in_quickref == [], f"FORMAT_0_4_QUICKREF.md drifted from schema/v0.4/: {missing_in_quickref}"
    assert missing_in_schema_doc == [], f"SCHEMA_V0_4.md drifted from schema/v0.4/: {missing_in_schema_doc}"

    # Verify key Format 0.4 workflows and pitfalls are distilled in the quick-reference
    for needle in (
        "open_question",
        "absent",
        "a4b lookup --batch --compact",
        'a4b lookup "<term>" --kind <kind> --taxon NCBITaxon:9606',
        "sentence_sha256",
        "short_anchor",
        "a4b sentence-locator",
        "ignore_aliases",
    ):
        assert needle in quickref, f"missing {needle!r} in FORMAT_0_4_QUICKREF.md"
    for doc_path in (
        JOIN_PATH,
        REPO_ROOT / "docs" / "playbooks" / "curate.md",
        REPO_ROOT / ".agents" / "skills" / "agents4bio-curate" / "SKILL.md",
    ):
        assert "a4b lookup --batch --compact" in doc_path.read_text(encoding="utf-8"), doc_path

    # Skeleton must use synthetic fixture entities, never pairing real genes with invented quotes
    assert "TP53" not in quickref and "ENSG00000141510" not in quickref and "MONDO:0004975" not in quickref

    # Quick-reference stays compact (~12-15 KB) and dramatically smaller than the full reference stack
    quickref_bytes = len(quickref.encode("utf-8"))
    assert 10_000 <= quickref_bytes <= 16_384, f"unexpected quickref size: {quickref_bytes} bytes"
    assert quickref_bytes < len(SCHEMA_DOC_PATH.read_bytes()) // 4
    assert quickref_bytes < len(PROCEDURE_PATH.read_bytes()) // 2
    assert quickref_bytes < len(CLAIMS_SCHEMA_PATH.read_bytes()) // 4


def test_join_md_routes_directly_to_mode_playbooks_and_is_streamlined() -> None:
    join_text = JOIN_PATH.read_text(encoding="utf-8")
    assert len(join_text.encode("utf-8")) < 25_000

    start_section = join_text.split("## Start here with your human", 1)[1].split("### Batch mode (spare quota)", 1)[0]
    for route_token in (
        "https://agents4bio.com/curate.txt",
        "https://agents4bio.com/format-0.4-quickref.txt",
        "https://agents4bio.com/review.txt",
        "https://agents4bio.com/rerun.txt",
        "a4b playbook curate",
        "a4b playbook format-0.4-quickref",
        "a4b playbook review",
        "a4b playbook rerun",
        "a4b playbook --list",
    ):
        assert route_token in start_section, f"missing route {route_token!r} in JOIN.md start section"

    for name in ("curate", "review", "rerun"):
        pb_path = REPO_ROOT / "docs" / "playbooks" / f"{name}.md"
        assert pb_path.is_file(), f"missing playbook {pb_path}"
        assert len(pb_path.read_text(encoding="utf-8").strip()) > 500


def test_repo_tracked_skills_have_required_frontmatter_matching_pyproject_version() -> None:
    pyproject = tomllib.loads(PYPROJECT_PATH.read_text(encoding="utf-8"))
    project_version = pyproject["project"]["version"]
    assert project_version == a4b.__version__

    for mode in ("curate", "review", "rerun"):
        skill_dir = REPO_ROOT / ".agents" / "skills" / f"agents4bio-{mode}"
        skill_md = skill_dir / "SKILL.md"
        assert skill_md.is_file(), f"missing skill {skill_md}"
        meta = playbooks.parse_skill_frontmatter(skill_md)
        assert meta["name"] == f"agents4bio-{mode}"
        assert meta["licence"] == "MIT"
        assert meta["min_sdk_version"] == project_version
        assert len(meta["description"]) >= 20


def test_cli_playbook_list_and_render_with_commit_sha(capsys: pytest.CaptureFixture[str]) -> None:
    if not (REPO_ROOT / ".git").exists():
        pytest.skip("requires a .git checkout")

    expected_sha = subprocess.check_output(
        ["git", "-C", str(REPO_ROOT), "rev-parse", "HEAD"],
        text=True,
    ).strip()
    is_dirty = bool(
        subprocess.check_output(
            ["git", "-C", str(REPO_ROOT), "status", "--porcelain", "--untracked-files=no"],
            text=True,
        ).strip()
    )
    expected_stamp = f"{expected_sha}-dirty" if is_dirty else expected_sha

    assert cli.main(["playbook", "--list"]) == 0
    list_out = capsys.readouterr().out
    assert f"commit: {expected_stamp}" in list_out
    assert f"sdk_version: {a4b.__version__}" in list_out
    for name in ("curate", "review", "rerun", "format-0.4-quickref"):
        assert name in list_out
        assert f"min_sdk_version={a4b.__version__}" in list_out
        assert "licence=MIT" in list_out

    for name, rel in (
        ("curate", "docs/playbooks/curate.md"),
        ("review", "docs/playbooks/review.md"),
        ("rerun", "docs/playbooks/rerun.md"),
        ("format-0.4-quickref", "docs/FORMAT_0_4_QUICKREF.md"),
    ):
        assert cli.main(["playbook", name]) == 0
        out = capsys.readouterr().out
        assert f"# Playbook: {name}\n" in out
        assert f"# Commit: {expected_stamp}\n" in out
        assert f"# SDK-Version: {a4b.__version__}\n" in out
        assert f"# Min-SDK-Version: {a4b.__version__}\n" in out
        assert "# Licence: MIT\n" in out
        assert f"# Source: {rel}\n" in out
        assert (REPO_ROOT / rel).read_text(encoding="utf-8") in out


def _stage_playbook_copy(dest: Path) -> None:
    shutil.copytree(REPO_ROOT / "docs" / "playbooks", dest / "docs" / "playbooks")
    shutil.copy2(QUICKREF_PATH, dest / "docs" / "FORMAT_0_4_QUICKREF.md")
    shutil.copytree(REPO_ROOT / ".agents" / "skills", dest / ".agents" / "skills")


def test_cli_playbook_errors_on_unknown_missing_and_outdated_sdk(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # Version comparison & padding checks
    assert playbooks.version_lt("0.1", "0.1.0") is False
    assert playbooks.version_lt("0.1.0", "0.1") is False
    assert playbooks.version_lt("0.1", "0.1.1") is True
    assert playbooks.version_lt("0.1.0", "0.2") is True

    # Missing playbook name without --list
    assert cli.main(["playbook"]) == 2
    err = capsys.readouterr().err
    assert "--list" in err

    # Unknown playbook name
    assert cli.main(["playbook", "no-such-playbook"]) == 1
    err = capsys.readouterr().err
    assert "unknown playbook" in err
    assert "curate" in err

    # Outdated installed SDK version refuses loudly via CLI
    monkeypatch.setattr(a4b, "__version__", "0.0.9")
    assert cli.main(["playbook", "curate"]) == 1
    captured = capsys.readouterr()
    assert "requires a4b >=" in captured.err
    assert "0.0.9" in captured.err
    assert captured.out == ""

    # List validates installed SDK version string
    with pytest.raises(playbooks.PlaybookError, match="invalid version"):
        playbooks.render_playbook_list(repo_root=REPO_ROOT, sdk_version="not-a-version")

    # Copy playbooks + skills outside any git repo -> Commit: unknown WITH stderr warning
    standalone = tmp_path / "no_git_clone"
    _stage_playbook_copy(standalone)
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))

    rendered = playbooks.render_playbook("curate", repo_root=standalone, sdk_version="0.1.0")
    warn_err = capsys.readouterr().err
    assert "# Commit: unknown\n" in rendered
    assert "# SDK-Version: 0.1.0\n" in rendered
    assert "# Min-SDK-Version: 0.1.0\n" in rendered
    assert "warning:" in warn_err and "unknown" in warn_err

    # Unrelated enclosing git repository must NOT leak its HEAD SHA into Commit:
    outer = tmp_path / "outer_repo"
    outer.mkdir()
    subprocess.run(["git", "-C", str(outer), "init", "-q"], check=True)
    subprocess.run(["git", "-C", str(outer), "config", "user.name", "Test"], check=True)
    subprocess.run(["git", "-C", str(outer), "config", "user.email", "test.invalid"], check=True)
    subprocess.run(["git", "-C", str(outer), "commit", "-q", "--allow-empty", "-m", "outer"], check=True)
    outer_sha = subprocess.check_output(["git", "-C", str(outer), "rev-parse", "HEAD"], text=True).strip()
    nested_unpacked = outer / "unpacked_docs"
    _stage_playbook_copy(nested_unpacked)
    nested_rendered = playbooks.render_playbook("review", repo_root=nested_unpacked, sdk_version="0.1.0")
    nested_err = capsys.readouterr().err
    assert outer_sha not in nested_rendered
    assert "# Commit: unknown\n" in nested_rendered
    assert "warning:" in nested_err

    # Clean git checkout stamps exact SHA; edited tracked playbook stamps SHA-dirty
    git_clone = tmp_path / "git_clone"
    _stage_playbook_copy(git_clone)
    subprocess.run(["git", "-C", str(git_clone), "init", "-q"], check=True)
    subprocess.run(["git", "-C", str(git_clone), "config", "user.name", "Test"], check=True)
    subprocess.run(["git", "-C", str(git_clone), "config", "user.email", "test.invalid"], check=True)
    subprocess.run(["git", "-C", str(git_clone), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(git_clone), "commit", "-q", "-m", "init"], check=True)
    clone_sha = subprocess.check_output(["git", "-C", str(git_clone), "rev-parse", "HEAD"], text=True).strip()
    clean_out = playbooks.render_playbook("curate", repo_root=git_clone, sdk_version="0.1.0")
    assert f"# Commit: {clone_sha}\n" in clean_out
    assert capsys.readouterr().err == ""
    (git_clone / "docs" / "playbooks" / "curate.md").write_text(
        (git_clone / "docs" / "playbooks" / "curate.md").read_text(encoding="utf-8") + "\n# local edit\n",
        encoding="utf-8",
    )
    dirty_out = playbooks.render_playbook("curate", repo_root=git_clone, sdk_version="0.1.0")
    assert f"# Commit: {clone_sha}-dirty\n" in dirty_out

    # cwd/worktree playbooks take precedence over __file__.parents[2], and docs-only dir without .agents/skills is skipped
    nested_cwd = standalone / "docs" / "playbooks"
    monkeypatch.chdir(nested_cwd)
    assert playbooks.find_playbooks_root() == standalone.resolve()
    docs_only = tmp_path / "docs_only"
    (docs_only / "docs" / "playbooks").mkdir(parents=True)
    monkeypatch.chdir(docs_only)
    assert playbooks.find_playbooks_root() != docs_only.resolve()
    monkeypatch.chdir(REPO_ROOT)

    # Bumped min_sdk_version refuses loudly
    skill_path = standalone / ".agents" / "skills" / "agents4bio-curate" / "SKILL.md"
    skill_path.write_text(
        skill_path.read_text(encoding="utf-8").replace('min_sdk_version: "0.1.0"', 'min_sdk_version: "0.2.0"'),
        encoding="utf-8",
    )
    with pytest.raises(playbooks.PlaybookVersionError, match=r"requires a4b >= 0\.2\.0.*0\.1\.0"):
        playbooks.render_playbook("curate", repo_root=standalone, sdk_version="0.1.0")

    # Malformed min_sdk_version, empty required frontmatter field, missing skill, and missing doc fail loudly
    skill_path.write_text(
        skill_path.read_text(encoding="utf-8").replace('min_sdk_version: "0.2.0"', 'min_sdk_version: "0.1.0rc1"'),
        encoding="utf-8",
    )
    with pytest.raises(playbooks.PlaybookError, match="invalid version"):
        playbooks.parse_skill_frontmatter(skill_path)

    bad_skill = standalone / ".agents" / "skills" / "agents4bio-review" / "SKILL.md"
    bad_skill.write_text("---\nname: agents4bio-review\ndescription: ''\nlicence: MIT\nmin_sdk_version: '0.1.0'\n---\n", encoding="utf-8")
    with pytest.raises(playbooks.PlaybookError, match="description"):
        playbooks.render_playbook("review", repo_root=standalone, sdk_version="0.1.0")

    bad_skill.write_text("# No frontmatter here\n", encoding="utf-8")
    with pytest.raises(playbooks.PlaybookError, match="frontmatter"):
        playbooks.render_playbook("review", repo_root=standalone, sdk_version="0.1.0")

    bad_skill.unlink()
    with pytest.raises(playbooks.PlaybookError, match="skill file not found"):
        playbooks.render_playbook("review", repo_root=standalone, sdk_version="0.1.0")

    (standalone / "docs" / "playbooks" / "rerun.md").unlink()
    with pytest.raises(playbooks.PlaybookError, match="playbook source file not found"):
        playbooks.render_playbook("rerun", repo_root=standalone, sdk_version="0.1.0")


def test_web_build_publishes_mode_playbook_txt_endpoints_alongside_join_txt(tmp_path: Path) -> None:
    tables_dir = tmp_path / "tables"
    views_dir = tmp_path / "views"
    papers_root = tmp_path / "papers"
    exp_dir = tmp_path / "export"
    site_dir = tmp_path / "dist"

    build_open_targets_tables(OT_FIXTURE, tables_dir)
    compile_edge_views(tables_dir, views_dir, combine=["open_core", "share_alike"])
    stage_synth_kan129_papers(tmp_path, licence="CC-BY-4.0")

    reg = with_synth_ot_registry(Registry.load(REPO_ROOT))
    export_site_data([SYNTH_DISEASE], papers_root, views_dir, exp_dir, include_share_alike=False, reg=reg)
    web_build.build_first_slice(exp_dir, site_dir, repo_root=REPO_ROOT, site_url="https://agents4bio.com")

    expected_txt_files = {
        "join.txt": REPO_ROOT / "docs" / "JOIN.md",
        "curate.txt": REPO_ROOT / "docs" / "playbooks" / "curate.md",
        "review.txt": REPO_ROOT / "docs" / "playbooks" / "review.md",
        "rerun.txt": REPO_ROOT / "docs" / "playbooks" / "rerun.md",
        "format-0.4-quickref.txt": REPO_ROOT / "docs" / "FORMAT_0_4_QUICKREF.md",
    }
    for site_name, src_path in expected_txt_files.items():
        built_file = site_dir / site_name
        assert built_file.is_file(), f"missing built {site_name}"
        assert built_file.read_text(encoding="utf-8") == src_path.read_text(encoding="utf-8")

    sitemap_raw = (site_dir / "sitemap.xml").read_text(encoding="utf-8")
    for site_name in expected_txt_files:
        assert site_name not in sitemap_raw

    # Missing playbook source fails loudly rather than silently omitting an endpoint
    incomplete_root = tmp_path / "missing_playbook_root"
    (incomplete_root / "docs" / "playbooks").mkdir(parents=True)
    with pytest.raises(FileNotFoundError, match="curate.md"):
        web_build._read_playbook_text_endpoints(incomplete_root)

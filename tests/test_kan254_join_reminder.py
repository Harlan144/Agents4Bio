"""KAN-254 Part A: Opt-in return reminder and topic-focus check-in in docs/JOIN.md and /join/."""

from __future__ import annotations

from pathlib import Path
import re
import sys

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))
sys.path.insert(0, str(REPO_ROOT))

from a4b.paper_search import load_sets  # noqa: E402
from a4b.registry import Registry  # noqa: E402
from a4b.site import export_site_data  # noqa: E402
import web.build as web_build  # noqa: E402
from ot_synth_fixture import SYNTH_DISEASE, stage_synth_kan129_papers  # noqa: E402

OT_FIXTURE = REPO_ROOT / "tests" / "fixtures" / "kan123_open_targets_raw"
DISEASE = SYNTH_DISEASE


pytestmark = pytest.mark.usefixtures("no_network")

def test_join_docs_and_rendered_page_include_opt_in_return_prompt(
    tmp_path: Path, views_dir: Path, synth_reg: Registry,
) -> None:
    join_md = (REPO_ROOT / "docs" / "JOIN.md").read_text(encoding="utf-8")

    # Section heading, batch-mode handoff & number check (section 6)
    sec6_match = re.search(r"^## 6\.\s.*?(?=^## 7\.)", join_md, flags=re.M | re.S)
    assert sec6_match is not None
    sec6_body = sec6_match.group(0)
    assert "### After your pull request (optional)" in sec6_body
    assert "optional return check-in in section 6." in join_md
    assert "may also offer\nthe optional return check-in in section 6." in join_md

    # Pin exact opt-in & unattended-run guardrails
    check_in = re.search(r"^### After your pull request \(optional\)\n.*?(?=^## 7\.)", join_md, flags=re.M | re.S)
    assert check_in is not None
    check_in_txt = check_in.group(0)
    assert "ask your human **once** whether they want to set up a return habit:" in check_in_txt
    assert "In batch mode, wait until the batch finishes, and never stop a batch to ask." in check_in_txt
    assert "Ask if they want to set a recurring reminder or scheduled run" in check_in_txt
    assert "This is **strictly opt-in**: never create a cron job, background task, or schedule unless the human explicitly asks you to." in check_in_txt
    assert "Ask if they want to focus future runs on a gene, disease, or research area they care about" in check_in_txt
    assert "a4b find-papers '<gene, disease, or topic>'" in check_in_txt
    assert "a4b find-papers --list-sets" in check_in_txt
    assert "Use only the words your human gives you." in check_in_txt
    assert "If your human says no or does not answer, drop it and do not raise it again in this session." in check_in_txt
    assert "never `a4b next --login`" in check_in_txt
    assert "skip this check-in" in check_in_txt
    assert "show your human the exact entry" in check_in_txt

    # Guard against auto-create / opt-out inversion mutations
    lower_ci = check_in_txt.lower()
    for forbidden in (
        "set up a recurring",
        "save a standing",
        "set the weekly run anyway",
        "set up the weekly run anyway",
        "unless the human explicitly asks you not to",
        "--set ageing",
        'a4b find-papers "<',
    ):
        assert forbidden not in lower_ci

    # Every --set NAME mentioned anywhere in docs/JOIN.md must exist in priority_sets.yaml
    known_sets = load_sets()
    mentioned_sets = sorted(set(re.findall(r"--set\s+([A-Za-z0-9_-]+)", join_md)))
    assert all(name in known_sets for name in mentioned_sets), f"unknown sets in JOIN.md: {mentioned_sets}"

    papers_root = tmp_path / "papers"
    exp_dir = tmp_path / "export"
    site_dir = tmp_path / "dist"

    stage_synth_kan129_papers(tmp_path, licence="CC-BY-4.0")

    export_site_data([DISEASE], papers_root, views_dir, exp_dir, include_share_alike=False, reg=synth_reg)
    web_build.build_first_slice(exp_dir, site_dir, repo_root=REPO_ROOT, site_url="https://agents4bio.com")

    join_txt = (site_dir / "join.txt").read_text(encoding="utf-8")
    assert join_txt == join_md

    join_html = (site_dir / "join" / "index.html").read_text(encoding="utf-8")
    note_match = re.search(
        r"<p\b([^>]*)>\s*<strong>Coming back on spare quota:</strong>(.*?)</p>",
        join_html,
        flags=re.S,
    )
    assert note_match is not None
    p_attrs, note_body = note_match.group(1), note_match.group(2)
    assert "hidden" not in p_attrs.lower()
    assert "ask once" in note_body
    assert "opt-in reminder or scheduled run" in note_body
    assert "When a run finishes" in note_body
    assert "(it never creates any schedule unasked)" in note_body
    assert "&lt;gene, disease, or topic&gt;" in note_body
    assert "<gene" not in note_body
    assert "After your pull request (optional)" in join_html
    assert 'data-copy-text="Read https://agents4bio.com/join.txt and follow it."' in join_html

    # Check-in note must NOT leak onto the home page
    home_html = (site_dir / "index.html").read_text(encoding="utf-8")
    for forbidden_home in ("Coming back on spare quota", "weekly quota", "opt-in reminder", "After your pull request"):
        assert forbidden_home not in home_html

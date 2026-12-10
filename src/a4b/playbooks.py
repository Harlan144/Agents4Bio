"""Mode-split playbook loader with repository commit stamping and SDK version guard."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import re
import subprocess
import sys
from typing import Any

import yaml

import a4b

_VERSION_RE = re.compile(r"^\d+(?:\.\d+)*$")
_GIT_SHA_RE = re.compile(r"^[0-9a-f]{7,40}$")
_REQUIRED_FRONTMATTER_KEYS = ("name", "description", "licence", "min_sdk_version")


class PlaybookError(RuntimeError):
    """Base error raised when loading or verifying a contributor playbook fails."""


class UnknownPlaybookError(PlaybookError):
    """Raised when the requested playbook name is not registered."""


class PlaybookVersionError(PlaybookError):
    """Raised when the installed a4b SDK version is older than min_sdk_version."""


@dataclass(frozen=True)
class PlaybookSpec:
    name: str
    doc_rel: str
    skill_rel: str
    description_override: str | None = None


PLAYBOOK_SPECS: tuple[PlaybookSpec, ...] = (
    PlaybookSpec(
        name="curate",
        doc_rel="docs/playbooks/curate.md",
        skill_rel=".agents/skills/agents4bio-curate/SKILL.md",
    ),
    PlaybookSpec(
        name="review",
        doc_rel="docs/playbooks/review.md",
        skill_rel=".agents/skills/agents4bio-review/SKILL.md",
    ),
    PlaybookSpec(
        name="rerun",
        doc_rel="docs/playbooks/rerun.md",
        skill_rel=".agents/skills/agents4bio-rerun/SKILL.md",
    ),
    PlaybookSpec(
        name="format-0.4-quickref",
        doc_rel="docs/FORMAT_0_4_QUICKREF.md",
        skill_rel=".agents/skills/agents4bio-curate/SKILL.md",
        description_override="Compact Format 0.4 schema, writing rules, lookups, non-reuse rules, and pitfalls.",
    ),
)

_SPEC_BY_NAME: dict[str, PlaybookSpec] = {spec.name: spec for spec in PLAYBOOK_SPECS}


def parse_version(raw: str) -> tuple[int, ...]:
    """Parse a dotted numeric version string into a comparable integer tuple."""
    if not isinstance(raw, str) or not _VERSION_RE.fullmatch(raw.strip()):
        raise PlaybookError(f"invalid version string {raw!r}; expected dotted integers like '0.1.0'")
    return tuple(int(part) for part in raw.strip().split("."))


def version_lt(installed: str, minimum: str) -> bool:
    """Return True if installed version is strictly less than minimum version."""
    a = parse_version(installed)
    b = parse_version(minimum)
    width = max(len(a), len(b))
    a_pad = a + (0,) * (width - len(a))
    b_pad = b + (0,) * (width - len(b))
    return a_pad < b_pad


def find_playbooks_root(repo_root: str | Path | None = None) -> Path:
    """Locate the repository root holding docs/playbooks/ and .agents/skills/."""
    if repo_root is not None:
        return Path(repo_root).resolve()
    cwd = Path.cwd().resolve()
    ordered = [cwd, *cwd.parents, Path(__file__).resolve().parents[2]]
    seen: set[Path] = set()
    for base in ordered:
        if base in seen:
            continue
        seen.add(base)
        if (base / "docs" / "playbooks").is_dir() and (base / ".agents" / "skills").is_dir():
            return base
    raise PlaybookError("could not locate docs/playbooks/ and .agents/skills/; run from an Agents4Bio clone root")


def parse_skill_frontmatter(skill_path: Path) -> dict[str, str]:
    """Read and validate YAML frontmatter from a SKILL.md file."""
    if not skill_path.is_file():
        raise PlaybookError(f"required skill file not found: {skill_path}")
    raw = skill_path.read_text(encoding="utf-8")
    lines = raw.splitlines()
    if not lines or lines[0].strip() != "---":
        raise PlaybookError(f"skill file missing opening '---' YAML frontmatter: {skill_path}")
    end_idx = None
    for idx in range(1, len(lines)):
        if lines[idx].strip() == "---":
            end_idx = idx
            break
    if end_idx is None:
        raise PlaybookError(f"skill file missing closing '---' YAML frontmatter: {skill_path}")
    front_raw = "\n".join(lines[1:end_idx])
    try:
        parsed = yaml.safe_load(front_raw)
    except yaml.YAMLError as exc:
        raise PlaybookError(f"invalid YAML frontmatter in {skill_path}: {exc}") from exc
    if not isinstance(parsed, dict):
        raise PlaybookError(f"YAML frontmatter must be a mapping in {skill_path}")
    out: dict[str, str] = {}
    for key in _REQUIRED_FRONTMATTER_KEYS:
        val = parsed.get(key)
        if not isinstance(val, str) or not val.strip():
            raise PlaybookError(f"missing or empty frontmatter field {key!r} in {skill_path}")
        out[key] = val.strip()
    parse_version(out["min_sdk_version"])
    return out


def repo_commit_sha(repo_root: Path) -> str:
    """Return HEAD commit SHA (with '-dirty' if tracked files differ), or 'unknown' outside a matching git root."""
    resolved_root = repo_root.resolve()
    try:
        top = subprocess.run(
            ["git", "-C", str(resolved_root), "rev-parse", "--show-toplevel"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        if top.returncode != 0 or Path(top.stdout.strip()).resolve() != resolved_root:
            return "unknown"
        proc = subprocess.run(
            ["git", "-C", str(resolved_root), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return "unknown"
    if proc.returncode != 0:
        return "unknown"
    sha = proc.stdout.strip()
    if not _GIT_SHA_RE.fullmatch(sha):
        return "unknown"
    try:
        dirty = subprocess.run(
            ["git", "-C", str(resolved_root), "status", "--porcelain", "--untracked-files=no"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        if dirty.returncode != 0 or dirty.stdout.strip():
            return f"{sha}-dirty"
    except (OSError, subprocess.SubprocessError):
        return f"{sha}-dirty"
    return sha


def _warn_if_unknown_commit(commit: str, root: Path) -> None:
    if commit == "unknown":
        print(
            f"a4b playbook: warning: could not verify git commit SHA for {root} (not a git checkout root); "
            "stamping Commit: unknown",
            file=sys.stderr,
        )


def list_playbooks(*, repo_root: str | Path | None = None) -> list[dict[str, Any]]:
    """Return metadata records for all registered playbooks."""
    root = find_playbooks_root(repo_root)
    rows: list[dict[str, Any]] = []
    for spec in PLAYBOOK_SPECS:
        meta = parse_skill_frontmatter(root / spec.skill_rel)
        doc_path = root / spec.doc_rel
        if not doc_path.is_file():
            raise PlaybookError(f"playbook source file not found: {doc_path}")
        rows.append(
            {
                "name": spec.name,
                "skill": meta["name"],
                "min_sdk_version": meta["min_sdk_version"],
                "licence": meta["licence"],
                "source": spec.doc_rel,
                "description": spec.description_override or meta["description"],
            }
        )
    return rows


def render_playbook_list(*, repo_root: str | Path | None = None, sdk_version: str | None = None) -> str:
    """Render a concise plain-text listing of available playbooks."""
    root = find_playbooks_root(repo_root)
    installed = sdk_version if sdk_version is not None else a4b.__version__
    parse_version(installed)
    commit = repo_commit_sha(root)
    _warn_if_unknown_commit(commit, root)
    rows = list_playbooks(repo_root=root)
    lines = [
        f"# Available playbooks (commit: {commit}, sdk_version: {installed})",
        "",
    ]
    for row in rows:
        lines.append(
            f"{row['name']}\tmin_sdk_version={row['min_sdk_version']}\tlicence={row['licence']}\t{row['description']}"
        )
    return "\n".join(lines) + "\n"


def render_playbook(
    name: str,
    *,
    repo_root: str | Path | None = None,
    sdk_version: str | None = None,
) -> str:
    """Load, version-check, and render a playbook with commit and version header."""
    spec = _SPEC_BY_NAME.get(name)
    if spec is None:
        known = ", ".join(s.name for s in PLAYBOOK_SPECS)
        raise UnknownPlaybookError(f"unknown playbook {name!r}; available playbooks: {known}")
    root = find_playbooks_root(repo_root)
    meta = parse_skill_frontmatter(root / spec.skill_rel)
    installed = sdk_version if sdk_version is not None else a4b.__version__
    required = meta["min_sdk_version"]
    if version_lt(installed, required):
        raise PlaybookVersionError(
            f"playbook {name!r} requires a4b >= {required}, but installed a4b is {installed}; "
            "upgrade a4b (git pull && pip install -e .) before running this playbook"
        )
    doc_path = root / spec.doc_rel
    if not doc_path.is_file():
        raise PlaybookError(f"playbook source file not found: {doc_path}")
    body = doc_path.read_text(encoding="utf-8")
    commit = repo_commit_sha(root)
    _warn_if_unknown_commit(commit, root)
    header = (
        f"# Playbook: {spec.name}\n"
        f"# Commit: {commit}\n"
        f"# SDK-Version: {installed}\n"
        f"# Min-SDK-Version: {required}\n"
        f"# Licence: {meta['licence']}\n"
        f"# Source: {spec.doc_rel}\n\n"
    )
    return header + body

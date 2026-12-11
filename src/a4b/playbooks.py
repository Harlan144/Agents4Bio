"""Mode-split playbook loader with repository commit stamping and SDK version guard."""

from __future__ import annotations

from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import threading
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


_GIT_TIMEOUT_S = 5.0


def _run_git(args: list[str], timeout_s: float | None = None) -> subprocess.CompletedProcess[str]:
    """Run git in its own session with a bounded wall-clock wait and replacement UTF-8 decoding."""
    limit = _GIT_TIMEOUT_S if timeout_s is None else timeout_s
    proc = subprocess.Popen(
        args,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=False,
        start_new_session=True,
    )
    outcome: dict[str, bytes] = {}

    def _communicate() -> None:
        try:
            out, err = proc.communicate()
            outcome["stdout"] = out
            outcome["stderr"] = err
        except (OSError, ValueError):
            pass

    worker = threading.Thread(target=_communicate, daemon=True)
    worker.start()
    worker.join(limit)
    if worker.is_alive():
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        try:
            proc.kill()
        except ProcessLookupError:
            pass
        try:
            proc.wait()
        except OSError:
            pass
        worker.join(0.1)
        raise subprocess.TimeoutExpired(args, limit)
    stdout = outcome.get("stdout", b"").decode("utf-8", errors="replace")
    stderr = outcome.get("stderr", b"").decode("utf-8", errors="replace")
    return subprocess.CompletedProcess(args, proc.returncode, stdout, stderr)


def repo_commit_sha(repo_root: Path) -> str:
    """Return HEAD commit SHA (with '-dirty' or '-unverified' when applicable), or 'unknown'."""
    resolved_root = repo_root.resolve()
    try:
        top = _run_git(["git", "-C", str(resolved_root), "rev-parse", "--show-toplevel"])
        if top.returncode != 0 or Path(top.stdout.strip()).resolve() != resolved_root:
            return "unknown"
        proc = _run_git(["git", "-C", str(resolved_root), "rev-parse", "HEAD"])
    except (OSError, ValueError, subprocess.SubprocessError):
        return "unknown"
    if proc.returncode != 0:
        return "unknown"
    sha = proc.stdout.strip()
    if not _GIT_SHA_RE.fullmatch(sha):
        return "unknown"
    try:
        dirty = _run_git(
            [
                "git",
                "--no-optional-locks",
                "-c",
                "core.fsmonitor=",
                "-C",
                str(resolved_root),
                "status",
                "--porcelain",
                "--untracked-files=no",
            ]
        )
        if dirty.returncode != 0:
            return f"{sha}-unverified"
        if dirty.stdout.strip():
            return f"{sha}-dirty"
    except (OSError, ValueError, subprocess.SubprocessError):
        return f"{sha}-unverified"
    return sha


def _warn_if_unknown_commit(commit: str, root: Path) -> None:
    if commit == "unknown":
        print(
            f"a4b playbook: warning: could not verify git commit SHA for {root} (not a git checkout root); "
            "stamping Commit: unknown",
            file=sys.stderr,
        )


def _resolve_playbook(
    name: str,
    *,
    repo_root: str | Path | None = None,
    sdk_version: str | None = None,
    check_sdk_version: bool = True,
) -> tuple[PlaybookSpec, Path, dict[str, str], str, Path]:
    """Validate playbook name, skill frontmatter, SDK version, and source document."""
    spec = _SPEC_BY_NAME.get(name)
    if spec is None:
        known = ", ".join(s.name for s in PLAYBOOK_SPECS)
        raise UnknownPlaybookError(f"unknown playbook {name!r}; available playbooks: {known}")
    root = find_playbooks_root(repo_root)
    meta = parse_skill_frontmatter(root / spec.skill_rel)
    installed_raw = sdk_version if sdk_version is not None else a4b.__version__
    installed = installed_raw.strip() if isinstance(installed_raw, str) and installed_raw.strip() else "unknown"
    required = meta["min_sdk_version"]
    if check_sdk_version:
        parse_version(installed)
        if version_lt(installed, required):
            raise PlaybookVersionError(
                f"playbook {name!r} requires a4b >= {required}, but installed a4b is {installed}; "
                "upgrade a4b (git pull && pip install -e .) before running this playbook"
            )
    doc_path = root / spec.doc_rel
    if not doc_path.is_file():
        raise PlaybookError(f"playbook source file not found: {doc_path}")
    return spec, root, meta, installed, doc_path


def _format_provenance_stamp(
    playbook: str,
    commit: str,
    skill: str,
    min_sdk_version: str | None,
    a4b_version: str,
) -> str:
    parts = [f"skill={skill}"]
    if min_sdk_version is not None:
        parts.append(f"min_sdk_version={min_sdk_version}")
    parts.append(f"a4b={a4b_version}")
    return f"{playbook} @ {commit} ({', '.join(parts)})"


def playbook_provenance(
    name: str,
    repo_root: str | Path | None = None,
    *,
    sdk_version: str | None = None,
    warn_unknown: bool = True,
    check_sdk_version: bool = True,
) -> dict[str, Any]:
    """Return structured JSON-safe provenance metadata and formatted stamp for a playbook."""
    spec, root, meta, installed, _ = _resolve_playbook(
        name,
        repo_root=repo_root,
        sdk_version=sdk_version,
        check_sdk_version=check_sdk_version,
    )
    commit = repo_commit_sha(root)
    if warn_unknown:
        _warn_if_unknown_commit(commit, root)
    required = meta["min_sdk_version"]
    return {
        "playbook": spec.name,
        "commit": commit,
        "skill": meta["name"],
        "min_sdk_version": required,
        "a4b_version": installed,
        "formatted": _format_provenance_stamp(spec.name, commit, meta["name"], required, installed),
    }


def safe_playbook_provenance(
    name: str,
    repo_root: str | Path | None = None,
    *,
    sdk_version: str | None = None,
) -> dict[str, Any]:
    """Return playbook provenance, falling back to commit='unknown' outside a repository checkout."""
    try:
        return playbook_provenance(
            name,
            repo_root=repo_root,
            sdk_version=sdk_version,
            warn_unknown=False,
            check_sdk_version=False,
        )
    except UnknownPlaybookError:
        raise
    except (PlaybookError, UnicodeError, ValueError):
        spec = _SPEC_BY_NAME[name]
        installed_raw = sdk_version if sdk_version is not None else a4b.__version__
        installed = installed_raw.strip() if isinstance(installed_raw, str) and installed_raw.strip() else "unknown"
        skill_name = Path(spec.skill_rel).parent.name
        return {
            "playbook": spec.name,
            "commit": "unknown",
            "skill": skill_name,
            "min_sdk_version": None,
            "a4b_version": installed,
            "formatted": _format_provenance_stamp(spec.name, "unknown", skill_name, None, installed),
        }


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
    spec, root, meta, installed, doc_path = _resolve_playbook(
        name, repo_root=repo_root, sdk_version=sdk_version, check_sdk_version=True
    )
    body = doc_path.read_text(encoding="utf-8")
    commit = repo_commit_sha(root)
    _warn_if_unknown_commit(commit, root)
    header = (
        f"# Playbook: {spec.name}\n"
        f"# Commit: {commit}\n"
        f"# SDK-Version: {installed}\n"
        f"# Min-SDK-Version: {meta['min_sdk_version']}\n"
        f"# Licence: {meta['licence']}\n"
        f"# Source: {spec.doc_rel}\n\n"
    )
    return header + body


def format_playbook_output(
    name: str | None = None,
    *,
    list_playbooks_flag: bool = False,
    as_json: bool = False,
    repo_root: str | Path | None = None,
    sdk_version: str | None = None,
) -> str:
    """Render playbook or playbook list output in plain text or JSON."""
    if list_playbooks_flag:
        if not as_json:
            return render_playbook_list(repo_root=repo_root, sdk_version=sdk_version)
        root = find_playbooks_root(repo_root)
        installed = sdk_version if sdk_version is not None else a4b.__version__
        parse_version(installed)
        commit = repo_commit_sha(root)
        _warn_if_unknown_commit(commit, root)
        rows = [
            {
                **row,
                "playbook": row["name"],
                "commit": commit,
                "a4b_version": installed,
                "formatted": _format_provenance_stamp(
                    row["name"], commit, row["skill"], row["min_sdk_version"], installed
                ),
            }
            for row in list_playbooks(repo_root=root)
        ]
        return json.dumps({"commit": commit, "a4b_version": installed, "playbooks": rows}, indent=2) + "\n"

    if not name:
        raise PlaybookError("specify a playbook name or pass --list")
    if not as_json:
        return render_playbook(name, repo_root=repo_root, sdk_version=sdk_version)
    spec, root, meta, installed, doc_path = _resolve_playbook(
        name, repo_root=repo_root, sdk_version=sdk_version, check_sdk_version=True
    )
    commit = repo_commit_sha(root)
    _warn_if_unknown_commit(commit, root)
    required = meta["min_sdk_version"]
    payload = {
        "playbook": spec.name,
        "commit": commit,
        "skill": meta["name"],
        "min_sdk_version": required,
        "a4b_version": installed,
        "formatted": _format_provenance_stamp(spec.name, commit, meta["name"], required, installed),
        "licence": meta["licence"],
        "source": spec.doc_rel,
        "content": doc_path.read_text(encoding="utf-8"),
    }
    return json.dumps(payload, indent=2) + "\n"

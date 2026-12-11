"""KAN-234: hash-pinned CI dependency lockfiles, fail-closed verifier, and workflow checks."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys
from typing import Any
import zipfile

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS_DIR = REPO_ROOT / ".github" / "workflows"
REQ_DIR = REPO_ROOT / "requirements"
VERIFIER = REPO_ROOT / "scripts" / "verify_ci_lockfile.py"
PYPROJECT = REPO_ROOT / "pyproject.toml"

sys.path.insert(0, str(REPO_ROOT / "scripts"))
import verify_ci_lockfile as vcl  # noqa: E402

SAMPLE_HASH = "a" * 64
SAMPLE_HASH_2 = "b" * 64

_SHELL_KEYWORDS = frozenset({"if", "then", "elif", "else", "fi", "do", "done", "!", "{", "}"})
_ENV_ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=.*$")
_PIP_BIN_RE = re.compile(r"^pip(?:\d+(?:\.\d+)*)?$")
_PY_BIN_RE = re.compile(r"^python(?:\d+(?:\.\d+)*)?$")

_EXPECTED_LOCK_SCOPES: dict[str, tuple[tuple[str, ...], bool]] = {
    "ci-core-lock.txt": ((), True),
    "ci-datasets-lock.txt": (("datasets",), True),
    "ci-dev-lock.txt": (("dev",), True),
    "server-lock.txt": (("server",), False),
}


def _run_verifier(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-I", str(VERIFIER), *args],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
    )


def _iter_logical_segments(script: str) -> list[tuple[int, str, list[str]]]:
    """Return (offset, raw_segment, stripped_tokens) for active shell segments (comments ignored)."""
    joined = script.replace("\\\n", " ")
    # Blank out full-line and inline # comments while preserving offsets
    lines_clean: list[str] = []
    for raw_ln in joined.split("\n"):
        stripped = raw_ln.lstrip()
        if stripped.startswith("#"):
            lines_clean.append("")
            continue
        lines_clean.append(raw_ln)
    cleaned = "\n".join(lines_clean)

    segments: list[tuple[int, str, list[str]]] = []
    pos = 0
    for part in re.split(r"([\n;]|&&|\|\|)", cleaned):
        seg_len = len(part)
        if part not in ("\n", ";", "&&", "||"):
            seg_text = part.strip()
            if seg_text:
                seg_clean = seg_text.lstrip("(").rstrip(")").strip()
                try:
                    tokens = shlex.split(seg_clean, comments=True)
                except ValueError:
                    tokens = seg_clean.split()
                while tokens and (tokens[0] in _SHELL_KEYWORDS or _ENV_ASSIGN_RE.fullmatch(tokens[0])):
                    tokens = tokens[1:]
                if tokens and tokens[0] == "env":
                    idx = 1
                    while idx < len(tokens) and (_ENV_ASSIGN_RE.fullmatch(tokens[idx]) or tokens[idx].startswith("-")):
                        idx += 1
                    tokens = tokens[idx:]
                if tokens:
                    segments.append((pos, part, tokens))
        pos += seg_len
    return segments


def _extract_pip_command(tokens: list[str]) -> list[str] | None:
    if not tokens:
        return None
    cmd_name = Path(tokens[0]).name
    if _PIP_BIN_RE.fullmatch(cmd_name):
        return ["pip", *tokens[1:]]
    if _PY_BIN_RE.fullmatch(cmd_name):
        for i in range(1, len(tokens) - 1):
            if tokens[i] == "-m" and tokens[i + 1] == "pip":
                return ["pip", *tokens[i + 2 :]]
            if not tokens[i].startswith("-"):
                break
    return None


def _parse_verifier_call(tokens: list[str]) -> dict[str, Any] | None:
    """Return parsed verifier call info if tokens invoke verify_ci_lockfile.py."""
    if not tokens:
        return None
    cmd_name = Path(tokens[0]).name
    if not _PY_BIN_RE.fullmatch(cmd_name):
        return None
    script_idx = next((i for i, t in enumerate(tokens[1:], start=1) if t.endswith("verify_ci_lockfile.py")), None)
    if script_idx is None:
        return None
    args = tokens[script_idx + 1 :]
    lockfile = ""
    pyproject = "pyproject.toml"
    extras: list[str] = []
    include_bs = False
    verify_wheels_dir: str | None = None
    i = 0
    while i < len(args):
        tok = args[i]
        if tok == "--lockfile" and i + 1 < len(args):
            lockfile = args[i + 1]
            i += 2
        elif tok == "--pyproject" and i + 1 < len(args):
            pyproject = args[i + 1]
            i += 2
        elif tok == "--extras" and i + 1 < len(args):
            extras.extend(p.strip() for p in args[i + 1].split(",") if p.strip())
            i += 2
        elif tok == "--verify-wheels-dir" and i + 1 < len(args):
            verify_wheels_dir = args[i + 1]
            i += 2
        elif tok == "--include-build-system":
            include_bs = True
            i += 1
        else:
            i += 1
    return {
        "script": tokens[script_idx],
        "lockfile": lockfile,
        "pyproject": pyproject,
        "extras": tuple(extras),
        "include_build_system": include_bs,
        "verify_wheels_dir": verify_wheels_dir,
    }


def _local_install_targets(args: list[str]) -> list[str]:
    """Extract non-flag positional/editable targets from a local pip install invocation."""
    targets: list[str] = []
    skip_next = False
    value_flags = {"-r", "--requirement", "-c", "--constraint", "-t", "--target", "-w", "--wheel-dir", "--prefix", "--root"}
    for tok in args:
        if skip_next:
            skip_next = False
            continue
        if tok in ("-e", "--editable"):
            continue
        if tok in value_flags:
            skip_next = True
            continue
        if tok.startswith("-"):
            continue
        targets.append(tok)
    return targets


def validate_workflow_lockfile_enforcement(wf: dict[str, Any], wf_name: str) -> None:
    """Assert every pip command in a parsed workflow enforces lockfile verification, hashes, and binary-only."""
    for jname, job in (wf.get("jobs") or {}).items():
        for step in job.get("steps") or []:
            run_script = step.get("run")
            if not run_script:
                continue
            segments = _iter_logical_segments(run_script)
            pip_entries = [(pos, raw, _extract_pip_command(toks)) for pos, raw, toks in segments]
            pip_entries = [(pos, raw, cmd) for pos, raw, cmd in pip_entries if cmd is not None]
            if not pip_entries:
                continue

            # Reject `|| true` or `set +e` bypassing a verifier check in the same step
            joined_lines = [ln for ln in run_script.replace("\\\n", " ").splitlines() if not ln.lstrip().startswith("#")]
            for ln in joined_lines:
                if "verify_ci_lockfile.py" in ln and ("||" in ln or "; true" in ln):
                    raise AssertionError(f"{wf_name}:{jname}: verify_ci_lockfile.py failure must not be masked: {ln!r}")
                if ln.strip() == "set +e":
                    raise AssertionError(f"{wf_name}:{jname}: set +e not allowed in pip install step")

            verified: dict[str, tuple[int, dict[str, Any]]] = {}
            for pos, _raw, toks in segments:
                vinfo = _parse_verifier_call(toks)
                if vinfo is not None:
                    lock_arg = vinfo["lockfile"]
                    lock_base = Path(lock_arg).name
                    if lock_base not in _EXPECTED_LOCK_SCOPES:
                        raise AssertionError(f"{wf_name}:{jname}: unexpected lockfile {lock_arg!r}")
                    exp_extras, exp_bs = _EXPECTED_LOCK_SCOPES[lock_base]
                    if vinfo["extras"] != exp_extras or vinfo["include_build_system"] != exp_bs:
                        raise AssertionError(
                            f"{wf_name}:{jname}: verifier scope mismatch for {lock_arg!r}: "
                            f"got extras={vinfo['extras']} bs={vinfo['include_build_system']}"
                        )
                    verified[lock_arg] = (pos, vinfo)

            if not verified:
                raise AssertionError(
                    f"{wf_name}:{jname}: pip step must verify lockfile via active verify_ci_lockfile.py call"
                )

            for pos, _raw, cmd in pip_entries:
                subcmd = cmd[1] if len(cmd) > 1 else ""
                if subcmd in ("install", "download"):
                    if "-r" in cmd:
                        if "--require-hashes" not in cmd:
                            raise AssertionError(f"{wf_name}:{jname}: missing --require-hashes in {cmd}")
                        if "--only-binary=:all:" not in cmd:
                            raise AssertionError(f"{wf_name}:{jname}: missing --only-binary=:all: in {cmd}")
                        req_file = cmd[cmd.index("-r") + 1]
                        rel_req = req_file.removeprefix("trusted/")
                        if not (REPO_ROOT / rel_req).is_file():
                            raise AssertionError(f"{wf_name}:{jname}: missing lockfile {req_file}")
                        if req_file not in verified or verified[req_file][0] >= pos:
                            raise AssertionError(
                                f"{wf_name}:{jname}: verify_ci_lockfile.py must verify {req_file} before pip {subcmd}"
                            )
                    else:
                        if "--no-deps" not in cmd:
                            raise AssertionError(
                                f"{wf_name}:{jname}: unhashed pip {subcmd} without --no-deps: {cmd}"
                            )
                        if "--no-build-isolation" not in cmd:
                            raise AssertionError(
                                f"{wf_name}:{jname}: local install must pass --no-build-isolation: {cmd}"
                            )
                        targets = _local_install_targets(cmd[2:])
                        if len(targets) != 1 or targets[0] not in (".", "trusted"):
                            raise AssertionError(
                                f"{wf_name}:{jname}: unexpected local install targets {targets!r} in {cmd}"
                            )
                elif subcmd == "wheel":
                    if "--no-deps" not in cmd or "--no-build-isolation" not in cmd:
                        raise AssertionError(
                            f"{wf_name}:{jname}: pip wheel must pass --no-deps --no-build-isolation: {cmd}"
                        )
                    targets = _local_install_targets(cmd[2:])
                    if len(targets) != 1 or targets[0] != ".":
                        raise AssertionError(f"{wf_name}:{jname}: unexpected wheel targets {targets!r}")
                else:
                    raise AssertionError(f"{wf_name}:{jname}: unexpected pip subcommand {cmd}")


def test_committed_lockfiles_pass_verifier_and_preserve_scopes() -> None:
    for filename, (extras, include_bs) in _EXPECTED_LOCK_SCOPES.items():
        lock_path = REQ_DIR / filename
        assert lock_path.is_file() and not lock_path.is_symlink()
        summary = vcl.verify_lockfile(
            lock_path,
            PYPROJECT,
            extras=extras,
            include_build_system=include_bs,
        )
        assert summary["pinned_count"] >= summary["required_count"] > 0

        cli_args = ["--lockfile", str(lock_path), "--pyproject", str(PYPROJECT), "--json"]
        if extras:
            cli_args.extend(["--extras", ",".join(extras)])
        if include_bs:
            cli_args.append("--include-build-system")
        proc = _run_verifier(*cli_args)
        assert proc.returncode == 0, proc.stderr
        parsed = json.loads(proc.stdout)
        assert parsed["pinned_count"] == summary["pinned_count"]

    core_pkgs = set(vcl.parse_lockfile_text((REQ_DIR / "ci-core-lock.txt").read_text(encoding="utf-8")))
    for heavy in ("numpy", "scipy", "pandas", "pyarrow", "statsmodels", "openpyxl", "pytest", "fastapi"):
        assert heavy not in core_pkgs

    server_pkgs = set(vcl.parse_lockfile_text((REQ_DIR / "server-lock.txt").read_text(encoding="utf-8")))
    assert {"fastapi", "uvicorn", "pyyaml", "jsonschema"} <= server_pkgs
    assert "setuptools" not in server_pkgs
    assert "numpy" not in server_pkgs


def test_all_workflows_enforce_hash_pinned_pip_and_verifier() -> None:
    expected_python_workflows = {
        "ci.yml",
        "paper_gate.yml",
        "pages.yml",
        "refresh_ot_slice.yml",
        "health_check.yml",
        "desk_feed.yml",
        "registry_index.yml",
        "taxonomy_release.yml",
        "trusted_verifications.yml",
    }
    found_workflows = {p.name for p in WORKFLOWS_DIR.glob("*.yml")}
    assert expected_python_workflows <= found_workflows

    for wf_path in sorted(WORKFLOWS_DIR.glob("*.yml")):
        wf = yaml.safe_load(wf_path.read_text(encoding="utf-8"))
        validate_workflow_lockfile_enforcement(wf, wf_path.name)


@pytest.mark.parametrize(
    "bad_run",
    [
        'pip install -e ".[datasets]"',
        "python -I -m pip install -e .",
        "env PIP_NO_CACHE_DIR=1 pip install -e .",
        "A4B_X=1 pip install --no-deps --no-build-isolation fastapi",
        "if true; then pip install fastapi; fi",
        "pip3.13 install fastapi",
        "(pip install -e .)",
        "pip install -r requirements/ci-core-lock.txt",
        "pip install --require-hashes -r requirements/ci-core-lock.txt",
        "python -I scripts/verify_ci_lockfile.py --lockfile requirements/ci-core-lock.txt --include-build-system\npip install --require-hashes -r requirements/ci-core-lock.txt\npip install --no-deps --no-build-isolation -e .",
        "python -I scripts/verify_ci_lockfile.py --lockfile requirements/ci-core-lock.txt --include-build-system || true\npip install --only-binary=:all: --require-hashes -r requirements/ci-core-lock.txt\npip install --no-deps --no-build-isolation -e .",
        "# python -I scripts/verify_ci_lockfile.py --lockfile requirements/ci-core-lock.txt --include-build-system\npip install --only-binary=:all: --require-hashes -r requirements/ci-core-lock.txt\npip install --no-deps --no-build-isolation -e .",
        "python -I scripts/verify_ci_lockfile.py --lockfile requirements/ci-dev-lock.txt --include-build-system\npip install --only-binary=:all: --require-hashes -r requirements/ci-dev-lock.txt\npip install --no-deps --no-build-isolation -e .",
        "python -I scripts/verify_ci_lockfile.py --lockfile requirements/ci-core-lock.txt --include-build-system\npip install --only-binary=:all: --require-hashes -r requirements/ci-core-lock.txt\npip install --no-deps --no-build-isolation fastapi -e .",
        "python -I scripts/verify_ci_lockfile.py --lockfile requirements/ci-core-lock.txt --include-build-system\npip install --only-binary=:all: --require-hashes -r requirements/ci-core-lock.txt\npip install -e .",
        "python -I scripts/verify_ci_lockfile.py --lockfile requirements/ci-core-lock.txt --include-build-system\npip install --only-binary=:all: --require-hashes -r requirements/ci-core-lock.txt\npip install --no-deps -e .",
        "python -I scripts/verify_ci_lockfile.py --lockfile requirements/server-lock.txt --extras server\npip wheel --no-deps . -w _site_work/wheels",
        "python -I scripts/verify_ci_lockfile.py --lockfile requirements/server-lock.txt --extras server\npip download fastapi==0.165.2 -d wheels",
    ],
)
def test_workflow_guard_fails_on_unpinned_or_unhashed_installs(bad_run: str) -> None:
    bad_wf = {"jobs": {"build": {"steps": [{"run": bad_run}]}}}
    with pytest.raises(AssertionError):
        validate_workflow_lockfile_enforcement(bad_wf, "synthetic.yml")


def test_ci_stage2_uses_trusted_lockfile_and_verifier() -> None:
    ci = yaml.safe_load((WORKFLOWS_DIR / "ci.yml").read_text(encoding="utf-8"))
    stage2_runs = "\n".join(s.get("run", "") for s in ci["jobs"]["stage2"]["steps"])
    assert "python -I trusted/scripts/verify_ci_lockfile.py" in stage2_runs
    assert "trusted/requirements/ci-datasets-lock.txt" in stage2_runs
    assert "trusted/requirements/ci-core-lock.txt" in stage2_runs
    assert "trusted/pyproject.toml" in stage2_runs
    assert "pip install --no-deps --no-build-isolation -e trusted" in stage2_runs


def test_pages_server_wheelhouse_is_isolated_verified_and_hash_pinned() -> None:
    pages = yaml.safe_load((WORKFLOWS_DIR / "pages.yml").read_text(encoding="utf-8"))
    wh_job = pages["jobs"]["build-wheelhouse"]
    build_job = pages["jobs"]["build"]
    assert wh_job["permissions"] == {"contents": "read"}
    assert build_job["needs"] == "build-wheelhouse"

    wh_runs = "\n".join(s.get("run", "") for s in wh_job["steps"])
    assert "--lockfile requirements/ci-core-lock.txt --pyproject pyproject.toml --include-build-system" in wh_runs
    assert "requirements/ci-datasets-lock.txt" not in wh_runs
    assert "requirements/server-lock.txt" in wh_runs
    assert "pip wheel --no-deps --no-build-isolation . -w _site_work/wheels" in wh_runs
    assert "-d _site_work/wheels" in wh_runs
    assert "--require-hashes" in wh_runs
    assert "--only-binary=:all:" in wh_runs
    assert "${A4B_WHL[0]}" not in wh_runs

    wh_upload = next(
        s for s in wh_job["steps"]
        if str(s.get("uses", "")).startswith("actions/upload-artifact@")
        and (s.get("with") or {}).get("name") == "server-wheelhouse"
    )
    assert wh_upload["with"]["path"].rstrip("/") == "_site_work/wheels"

    pack_job = pages["jobs"]["pack-site-bundle"]
    assert pack_job["permissions"] == {"contents": "read"}
    assert pack_job["needs"] == "build"
    pack_steps = pack_job["steps"]
    dl_idx = next(
        i for i, s in enumerate(pack_steps)
        if str(s.get("uses", "")).startswith("actions/download-artifact@")
        and (s.get("with") or {}).get("name") == "server-wheelhouse"
    )
    assert pack_steps[dl_idx]["with"]["path"].rstrip("/") == "_site_work/wheels"
    pack_idx = next(i for i, s in enumerate(pack_steps) if "pack_site_bundle.py" in (s.get("run") or ""))
    assert dl_idx < pack_idx

    verify_wh_idx = next(
        i for i, s in enumerate(pack_steps)
        if "verify_ci_lockfile.py" in (s.get("run") or "") and "--verify-wheels-dir _site_work/wheels" in (s.get("run") or "")
    )
    assert dl_idx < verify_wh_idx < pack_idx
    assert "--lockfile requirements/server-lock.txt" in pack_steps[verify_wh_idx]["run"]
    assert "--extras server" in pack_steps[verify_wh_idx]["run"]

    # Ensure build never touches _site_work/wheels and pack-site-bundle only accesses it via download, verify, and pack
    for i, s in enumerate(pack_steps):
        if i in (dl_idx, verify_wh_idx, pack_idx):
            continue
        assert "_site_work/wheels" not in (s.get("run") or ""), f"unexpected step {i} referencing _site_work/wheels"
        assert "_site_work/wheels" not in json.dumps(s.get("with") or {})

    build_runs = "\n".join(s.get("run", "") for s in build_job["steps"])
    assert "_site_work/wheels" not in build_runs
    assert "pip wheel" not in build_runs
    assert "pip download" not in build_runs
    assert "pack_site_bundle.py" not in build_runs
    pack_runs = "\n".join(s.get("run", "") for s in pack_steps)
    assert "pip install" not in pack_runs
    assert "pip wheel" not in pack_runs
    assert "pip download" not in pack_runs


def _make_dummy_wheel(dest: Path, name: str, version: str) -> tuple[Path, str]:
    mod = re.sub(r"[-.]+", "_", name).lower()
    whl_path = dest / f"{mod}-{version}-py3-none-any.whl"
    with zipfile.ZipFile(whl_path, "w") as zf:
        zf.writestr(f"{mod}/__init__.py", b"")
    sha = hashlib.sha256(whl_path.read_bytes()).hexdigest()
    return whl_path, sha


def test_verify_wheelhouse_accepts_valid_and_rejects_extra_missing_or_tampered_wheels(tmp_path: Path) -> None:
    wh = tmp_path / "wheels"
    wh.mkdir()
    _make_dummy_wheel(wh, "a4b", "0.1.0")
    lock_lines: list[str] = []
    for ln in (REQ_DIR / "server-lock.txt").read_text(encoding="utf-8").splitlines():
        pkg, ver = ln.split(" ", 1)[0].split("==")
        _, sha = _make_dummy_wheel(wh, pkg, ver)
        lock_lines.append(f"{pkg}=={ver} --hash=sha256:{sha}")
    lock_file = tmp_path / "server-lock.txt"
    lock_file.write_text("\n".join(lock_lines) + "\n", encoding="utf-8")

    summary = vcl.verify_wheelhouse(wh, lock_file, PYPROJECT, extras=("server",))
    assert summary["verified_wheels"] == len(lock_lines)
    assert summary["self_wheel"] == "a4b-0.1.0-py3-none-any.whl"

    # Extra unlisted wheel must fail closed
    extra_whl, _ = _make_dummy_wheel(wh, "starlette", "99.0")
    with pytest.raises(vcl.LockfileError, match=r"^duplicate wheel for 'starlette'"):
        vcl.verify_wheelhouse(wh, lock_file, PYPROJECT, extras=("server",))
    extra_whl.unlink()

    alien_whl, _ = _make_dummy_wheel(wh, "evilpkg", "1.0.0")
    with pytest.raises(vcl.LockfileError, match=r"^unexpected wheel 'evilpkg-1\.0\.0-py3-none-any\.whl'"):
        vcl.verify_wheelhouse(wh, lock_file, PYPROJECT, extras=("server",))
    alien_whl.unlink()

    # Tampered wheel hash must fail closed
    uvicorn_whl = wh / "uvicorn-0.56.0-py3-none-any.whl"
    orig_bytes = uvicorn_whl.read_bytes()
    uvicorn_whl.write_bytes(orig_bytes + b"tamper")
    with pytest.raises(vcl.LockfileError, match=r"sha256 .* does not match"):
        vcl.verify_wheelhouse(wh, lock_file, PYPROJECT, extras=("server",))
    uvicorn_whl.write_bytes(orig_bytes)

    # Missing locked wheel must fail closed
    uvicorn_whl.unlink()
    with pytest.raises(vcl.LockfileError, match=r"^wheels_dir missing locked wheel\(s\): uvicorn$"):
        vcl.verify_wheelhouse(wh, lock_file, PYPROJECT, extras=("server",))


@pytest.mark.parametrize(
    "bad_content,err_match",
    [
        ("", r"is empty$"),
        (f"PyYAML==6.0.4 --hash=sha256:{SAMPLE_HASH}", r"must end with a newline$"),
        (f"PyYAML==6.0.4 --hash=sha256:{SAMPLE_HASH}\r\n", r"contains NUL or CR bytes:"),
        (f"PyYAML==6.0.4 --hash=sha256:{SAMPLE_HASH}\n\rPyYAML==6.0.4 --hash=sha256:{SAMPLE_HASH}\n", r"contains NUL or CR bytes:"),
        (f"PyYAML==6.0.4 --hash=sha256:{SAMPLE_HASH}\n\n", r":2: blank lines are not allowed$"),
        (f"# comment\nPyYAML==6.0.4 --hash=sha256:{SAMPLE_HASH}\n", r":1: comments are not allowed$"),
        (f"PyYAML==6.0.4 --hash=sha256:{SAMPLE_HASH} # inline\n", r":1: comments are not allowed$"),
        (f"PyYAML==6.0.4 \\\n --hash=sha256:{SAMPLE_HASH}\n", r":1: line continuations are not allowed$"),
        ("PyYAML==6.0.4\n", r":1: invalid lockfile entry "),
        (f"PyYAML>=6.0 --hash=sha256:{SAMPLE_HASH}\n", r":1: invalid lockfile entry "),
        (f"-e .\nPyYAML==6.0.4 --hash=sha256:{SAMPLE_HASH}\n", r":1: pip option flags are not allowed$"),
        (f"--extra-index-url https://evil.example/simple\nPyYAML==6.0.4 --hash=sha256:{SAMPLE_HASH}\n", r":1: pip option flags are not allowed$"),
        (f"PyYAML @ https://evil.example/p.whl --hash=sha256:{SAMPLE_HASH}\n", r":1: URL, path, VCS, or extra syntax is not allowed$"),
        (f"PyYAML==6.0.4; python_version>='3.10' --hash=sha256:{SAMPLE_HASH}\n", r":1: environment markers are not allowed$"),
        (f"PyYAML[extra]==6.0.4 --hash=sha256:{SAMPLE_HASH}\n", r":1: URL, path, VCS, or extra syntax is not allowed$"),
        (f"PyYAML==6.0.4 --hash=sha256:{'A' * 64}\n", r":1: invalid lockfile entry "),
        (f"PyYAML==6.0.4 --hash=sha256:{SAMPLE_HASH} --hash=sha256:{SAMPLE_HASH}\n", r":1: duplicate sha256 hash "),
        (f"PyYAML==6.0.4 --hash=sha256:{SAMPLE_HASH}\npyyaml==6.0.4 --hash=sha256:{SAMPLE_HASH_2}\n", r":2: duplicate package "),
        (f"wrapt==2.6.0.dev1 --hash=sha256:{SAMPLE_HASH}\n", r"^unsupported or non-final version "),
        (f"\ufeffPyYAML==6.0.4 --hash=sha256:{SAMPLE_HASH}\n", r": disallowed character U\+FEFF at offset 0$"),
        (f"PyYAML==6.0.4 --hash=sha256:{SAMPLE_HASH}\t\n", r": disallowed character U\+0009 at offset "),
        (f"PyYAML==6.0.4 --hash=sha256:{SAMPLE_HASH}\x00\n", r"contains NUL or CR bytes:"),
    ],
)
def test_verifier_rejects_malformed_or_unhashed_lockfiles(tmp_path: Path, bad_content: str, err_match: str) -> None:
    bad_lock = tmp_path / "bad-lock.txt"
    bad_lock.write_bytes(bad_content.encode("utf-8"))
    with pytest.raises(vcl.LockfileError, match=err_match):
        vcl.verify_lockfile(bad_lock, PYPROJECT)


@pytest.mark.parametrize("sep", ["\x0b", "\x0c", "\x1c", "\x1d", "\x1e", "\x85", "\u2028", "\u2029", "\r"])
def test_parse_lockfile_text_rejects_exotic_line_separators_directly(sep: str) -> None:
    line_a = f"PyYAML==6.0.4 --hash=sha256:{SAMPLE_HASH}"
    line_b = f"jsonschema==4.26.0 --hash=sha256:{SAMPLE_HASH_2}"
    with pytest.raises(vcl.LockfileError, match=r": disallowed character U\+"):
        vcl.parse_lockfile_text(f"{line_a}{sep}{line_b}\n")


def test_verifier_rejects_self_package_pin_and_self_spec_in_pyproject(tmp_path: Path) -> None:
    core_lines = (REQ_DIR / "ci-core-lock.txt").read_text(encoding="utf-8").splitlines()
    self_lock = tmp_path / "self-pin.txt"
    self_lock.write_text(
        "\n".join([*core_lines, f"a4b==0.1.0 --hash=sha256:{SAMPLE_HASH}"]) + "\n",
        encoding="utf-8",
    )
    with pytest.raises(vcl.LockfileError, match=r"must not pin self-package 'a4b'$"):
        vcl.verify_lockfile(self_lock, PYPROJECT, include_build_system=True)

    proc = _run_verifier("--lockfile", str(self_lock), "--pyproject", str(PYPROJECT), "--include-build-system")
    assert proc.returncode == 1
    assert "must not pin self-package 'a4b'" in proc.stderr

    # Self-package reference with version or URL in pyproject.toml must also fail loudly
    py_src = PYPROJECT.read_text(encoding="utf-8")
    for bad_self in ('"a4b[datasets]>=1.0"', '"a4b[datasets] @ https://evil.example/a4b.whl"'):
        bad_py = tmp_path / "pyproject.toml"
        bad_py.write_text(py_src.replace('"a4b[datasets,server]"', bad_self), encoding="utf-8")
        with pytest.raises(vcl.LockfileError, match=r"^self-package requirement must not specify version/URL:"):
            vcl.verify_lockfile(REQ_DIR / "ci-dev-lock.txt", bad_py, extras=("dev",), include_build_system=True)


def test_verifier_enforces_pep440_edge_cases_and_malformed_build_system(tmp_path: Path) -> None:
    core_text = (REQ_DIR / "ci-core-lock.txt").read_text(encoding="utf-8")
    py_src = PYPROJECT.read_text(encoding="utf-8")

    cases = [
        ('"jsonschema>=4.18"', '"jsonschema>4.26.0"', "jsonschema==4.26.0 ", "jsonschema==4.26.0.post1 "),
        ('"PyYAML>=6.0,<7"', '"PyYAML===6.0"', "PyYAML==6.0.4 ", "PyYAML==6.0.0 "),
        ('"PyYAML>=6.0,<7"', '"PyYAML!=6.0.4.0.0"', "PyYAML==6.0.4 ", "PyYAML==6.0.4 "),
    ]
    for old_py, new_py, old_lock, new_lock in cases:
        py_f = tmp_path / "pyproject.toml"
        py_f.write_text(py_src.replace(old_py, new_py), encoding="utf-8")
        lk_f = tmp_path / "lock.txt"
        lk_f.write_text(core_text.replace(old_lock, new_lock), encoding="utf-8")
        with pytest.raises(vcl.LockfileError):
            vcl.verify_lockfile(lk_f, py_f, include_build_system=True)

    # Malformed non-table [build-system] must exit 1 with LockfileError, never an uncaught traceback
    bad_bs_py = tmp_path / "bad_bs.toml"
    bad_bs_py.write_text(
        py_src.replace('[build-system]\nrequires = ["setuptools>=68.0"]\nbuild-backend = "setuptools.build_meta"\n', 'build-system = "setuptools"\n'),
        encoding="utf-8",
    )
    proc = _run_verifier(
        "--lockfile", str(REQ_DIR / "ci-core-lock.txt"),
        "--pyproject", str(bad_bs_py),
        "--include-build-system",
    )
    assert proc.returncode == 1
    assert "Traceback" not in proc.stderr
    assert "[build-system] must be a table" in proc.stderr


def test_verifier_size_cap_extras_forwarding_symlinks_and_fifos(tmp_path: Path) -> None:
    assert vcl.MAX_FILE_BYTES == 1024 * 1024
    core_lines = (REQ_DIR / "ci-core-lock.txt").read_text(encoding="utf-8").splitlines()

    # Extras must be enforced (core lock lacks datasets packages)
    with pytest.raises(vcl.LockfileError, match=r"missing required pyproject\.toml dependencies: .*numpy"):
        vcl.verify_lockfile(REQ_DIR / "ci-core-lock.txt", PYPROJECT, extras=("datasets",), include_build_system=True)
    proc_extras = _run_verifier(
        "--lockfile", str(REQ_DIR / "ci-core-lock.txt"),
        "--pyproject", str(PYPROJECT),
        "--extras", "datasets",
        "--include-build-system",
    )
    assert proc_extras.returncode == 1
    assert "numpy" in proc_extras.stderr

    # 1 MiB file size cap
    oversize = tmp_path / "oversize.txt"
    line = f"pkg000==1.0.0 --hash=sha256:{SAMPLE_HASH}\n"
    count = (vcl.MAX_FILE_BYTES // len(line)) + 2
    oversize.write_text("".join(f"pkg{i:06d}==1.0.0 --hash=sha256:{SAMPLE_HASH}\n" for i in range(count)), encoding="utf-8")
    assert oversize.stat().st_size > vcl.MAX_FILE_BYTES
    with pytest.raises(vcl.LockfileError, match=rf"exceeds {vcl.MAX_FILE_BYTES} bytes:"):
        vcl.verify_lockfile(oversize, PYPROJECT)

    # Missing required dependency, missing build-system dep, and version constraint mismatch
    missing_lock = tmp_path / "missing.txt"
    missing_lock.write_text(
        "\n".join(ln for ln in core_lines if not ln.lower().startswith("jsonschema==")) + "\n",
        encoding="utf-8",
    )
    with pytest.raises(vcl.LockfileError, match=r"missing required pyproject\.toml dependencies: jsonschema$"):
        vcl.verify_lockfile(missing_lock, PYPROJECT, include_build_system=True)

    no_bs_lock = tmp_path / "no_bs.txt"
    no_bs_lock.write_text(
        "\n".join(ln for ln in core_lines if not ln.lower().startswith("setuptools==")) + "\n",
        encoding="utf-8",
    )
    with pytest.raises(vcl.LockfileError, match=r"missing required pyproject\.toml dependencies: setuptools$"):
        vcl.verify_lockfile(no_bs_lock, PYPROJECT, include_build_system=True)

    bad_ver_lock = tmp_path / "bad_ver.txt"
    bad_ver_lock.write_text(
        "\n".join(
            f"PyYAML==7.0.0 --hash=sha256:{SAMPLE_HASH}" if ln.lower().startswith("pyyaml==") else ln
            for ln in core_lines
        )
        + "\n",
        encoding="utf-8",
    )
    with pytest.raises(vcl.LockfileError, match=r"version mismatch: pyyaml==7\.0\.0 does not satisfy"):
        vcl.verify_lockfile(bad_ver_lock, PYPROJECT, include_build_system=True)

    # Direct symlink refusal
    sym_lock = tmp_path / "sym-lock.txt"
    sym_lock.symlink_to(REQ_DIR / "ci-core-lock.txt")
    proc = _run_verifier("--lockfile", str(sym_lock), "--pyproject", str(PYPROJECT))
    assert proc.returncode == 1
    assert "refusing symlink" in proc.stderr

    # Symlinked parent directory refusal
    sym_dir = tmp_path / "sym_dir"
    sym_dir.symlink_to(REQ_DIR)
    proc_dir = _run_verifier("--lockfile", str(sym_dir / "ci-core-lock.txt"), "--pyproject", str(PYPROJECT))
    assert proc_dir.returncode == 1
    assert "refusing symlink" in proc_dir.stderr

    # FIFO refusal (non-blocking open + fstat)
    fifo_path = tmp_path / "pipe.txt"
    os.mkfifo(fifo_path)
    with pytest.raises(vcl.LockfileError, match=r"must be a regular file:"):
        vcl.verify_lockfile(fifo_path, PYPROJECT)

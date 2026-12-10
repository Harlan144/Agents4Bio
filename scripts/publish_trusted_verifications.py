#!/usr/bin/env python3
"""Stdlib-only publisher for validated `trusted_verifications/<paper_id>.claims.json` bundles (KAN-269)."""

from __future__ import annotations

import argparse
import base64
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time
from typing import Any
import urllib.error
import urllib.parse
import urllib.request

REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
BRANCH_RE = re.compile(r"^[A-Za-z0-9._/-]+$")
PAPER_ID_RE = re.compile(r"^[A-Za-z0-9._-]+$")
HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
SHA_RE = re.compile(r"^[0-9a-f]{40}$")
STAGED_PATH_RE = re.compile(r"^trusted_verifications/[A-Za-z0-9._-]+\.claims\.json$")
VERIFICATION_SCHEMA_VERSION = "claim-verification-0.1"
VERIFICATION_STATUSES = ("unverified", "machine_verified", "reader_verified", "disputed")
VALID_ARTIFACT_ACCESS_STATUSES = ("open_access_reuse", "free_to_read_no_reuse")
MAX_ARTIFACT_BYTES = 1_000_000
API_TIMEOUT_S = 30
MERGE_ATTEMPTS = 3
PR_SYNC_ATTEMPTS = 3
BOT_LOGIN = "github-actions[bot]"
BOT_EMAIL = "41898282+github-actions[bot]@users.noreply.github.com"


class PublishError(RuntimeError):
    """Unrecoverable operational or validation failure while publishing trusted verifications."""


class GitHubAPI:
    def __init__(self, repo: str, token: str, base_url: str = "https://api.github.com") -> None:
        if not REPO_RE.fullmatch(repo):
            raise PublishError(f"invalid repository: {repo!r}")
        if not token:
            raise PublishError("missing GitHub token")
        self.repo = repo
        self.token = token
        self.base_url = base_url.rstrip("/")

    def request(self, method: str, path: str, body: dict[str, Any] | None = None) -> tuple[int, Any]:
        url = f"{self.base_url}{path}"
        headers = {
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "a4b-trusted-verifications",
            "Authorization": f"Bearer {self.token}",
        }
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=API_TIMEOUT_S) as resp:
                raw = resp.read()
                return resp.status, (json.loads(raw.decode("utf-8")) if raw else None)
        except urllib.error.HTTPError as exc:
            err_body = exc.read().decode("utf-8", errors="replace")
            raise PublishError(f"GitHub API {method} {path} failed with HTTP {exc.code}: {err_body[:400]}") from exc
        except OSError as exc:
            raise PublishError(f"GitHub API {method} {path} network error: {exc}") from exc

    def find_open_pr(self, branch: str) -> dict[str, Any] | None:
        owner = self.repo.split("/", 1)[0]
        q = urllib.parse.urlencode({"state": "open", "head": f"{owner}:{branch}", "base": "main", "per_page": "10"})
        _, data = self.request("GET", f"/repos/{self.repo}/pulls?{q}")
        if not isinstance(data, list):
            raise PublishError("unexpected pulls list response")
        for pr in data:
            if isinstance(pr, dict):
                return pr
        return None

    def get_pr(self, pr_number: int) -> dict[str, Any]:
        _, data = self.request("GET", f"/repos/{self.repo}/pulls/{pr_number}")
        if not isinstance(data, dict):
            raise PublishError(f"unexpected pull request response for #{pr_number}")
        return data

    def create_pr(self, branch: str, title: str, body: str) -> dict[str, Any]:
        _, data = self.request(
            "POST",
            f"/repos/{self.repo}/pulls",
            {"title": title, "head": branch, "base": "main", "body": body},
        )
        if not isinstance(data, dict) or not isinstance(data.get("number"), int):
            raise PublishError(f"create PR returned unexpected response: {data!r}")
        return data

    def list_pr_files(self, pr_number: int) -> list[dict[str, Any]]:
        files: list[dict[str, Any]] = []
        page = 1
        while True:
            _, batch = self.request("GET", f"/repos/{self.repo}/pulls/{pr_number}/files?per_page=100&page={page}")
            if not isinstance(batch, list):
                raise PublishError("unexpected PR files response")
            if not batch:
                break
            files.extend(batch)
            if len(batch) < 100:
                break
            page += 1
        return files

    def merge_pr(self, pr_number: int, sha: str, title: str, message: str) -> dict[str, Any]:
        _, data = self.request(
            "PUT",
            f"/repos/{self.repo}/pulls/{pr_number}/merge",
            {"merge_method": "squash", "sha": sha, "commit_title": title, "commit_message": message},
        )
        if not isinstance(data, dict) or not data.get("merged"):
            raise PublishError(f"PR #{pr_number} merge was not confirmed: {data!r}")
        return data

    def delete_branch(self, branch: str) -> None:
        encoded = urllib.parse.quote(branch, safe="/")
        try:
            self.request("DELETE", f"/repos/{self.repo}/git/refs/heads/{encoded}")
        except PublishError as exc:
            if "HTTP 404" not in str(exc) and "HTTP 422" not in str(exc):
                raise

    def close_pr(self, pr_number: int) -> None:
        self.request("PATCH", f"/repos/{self.repo}/pulls/{pr_number}", {"state": "closed"})

    def dispatch_pages(self, ref: str = "main") -> None:
        self.request("POST", f"/repos/{self.repo}/actions/workflows/pages.yml/dispatches", {"ref": ref})


def _validate_paper_id(pid: Any) -> str:
    if not isinstance(pid, str) or pid in (".", "..") or not PAPER_ID_RE.fullmatch(pid):
        raise PublishError(f"unsafe or invalid paper_id in bundle: {pid!r}")
    return pid


def load_and_validate_stage_bundle(stage_dir: Path) -> tuple[dict[str, bytes], list[str]]:
    """Read and strictly validate `<stage_dir>/manifest.json` and `<stage_dir>/files/*.claims.json`."""
    sdir = Path(stage_dir)
    if sdir.is_symlink() or not sdir.is_dir():
        raise PublishError(f"stage_dir must be a regular directory: {sdir}")
    manifest_path = sdir / "manifest.json"
    if manifest_path.is_symlink() or not manifest_path.is_file():
        raise PublishError(f"missing manifest.json in {sdir}")
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise PublishError(f"invalid manifest.json in {sdir}: {exc}") from exc
    if not isinstance(manifest, dict) or manifest.get("schema_version") != 1:
        raise PublishError("manifest.json must have schema_version == 1")
    raw_updated = manifest.get("updated")
    raw_removed = manifest.get("removed")
    if not isinstance(raw_updated, list) or not isinstance(raw_removed, list):
        raise PublishError("manifest.json updated and removed must be lists")

    updated_ids = [_validate_paper_id(p) for p in raw_updated]
    removed_ids = [_validate_paper_id(p) for p in raw_removed]
    overlap = set(updated_ids) & set(removed_ids)
    if overlap:
        raise PublishError(f"manifest.json lists paper_id in both updated and removed: {sorted(overlap)}")

    files_dir = sdir / "files"
    if updated_ids and (files_dir.is_symlink() or not files_dir.is_dir()):
        raise PublishError(f"missing files directory in {sdir}")

    payloads: dict[str, bytes] = {}
    for pid in updated_ids:
        fpath = files_dir / f"{pid}.claims.json"
        if fpath.is_symlink() or not fpath.is_file():
            raise PublishError(f"staged artifact missing or symlinked: {fpath}")
        raw = fpath.read_bytes()
        if len(raw) > MAX_ARTIFACT_BYTES:
            raise PublishError(f"staged artifact exceeds {MAX_ARTIFACT_BYTES} bytes: {fpath}")
        try:
            doc = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise PublishError(f"{fpath}: invalid UTF-8 JSON: {exc}") from exc
        if not isinstance(doc, dict):
            raise PublishError(f"{fpath}: artifact must be a JSON object")
        if doc.get("schema_version") != VERIFICATION_SCHEMA_VERSION:
            raise PublishError(f"{fpath}: unexpected schema_version {doc.get('schema_version')!r}")
        if doc.get("paper_id") != pid:
            raise PublishError(f"{fpath}: paper_id {doc.get('paper_id')!r} != {pid!r}")
        sha = doc.get("claims_content_sha256")
        if not isinstance(sha, str) or not HEX64_RE.fullmatch(sha):
            raise PublishError(f"{fpath}: missing or invalid claims_content_sha256")
        if "access_status" in doc and doc.get("access_status") not in VALID_ARTIFACT_ACCESS_STATUSES:
            raise PublishError(f"{fpath}: invalid access_status {doc.get('access_status')!r}")
        claims_map = doc.get("claims")
        if not isinstance(claims_map, dict):
            raise PublishError(f"{fpath}: claims must be a JSON object")
        for cid, rec in claims_map.items():
            if not isinstance(cid, str) or not cid:
                raise PublishError(f"{fpath}: invalid claim key {cid!r}")
            if isinstance(rec, str):
                st = rec
            elif isinstance(rec, dict):
                st = rec.get("status")
            else:
                raise PublishError(f"{fpath}: invalid claim record for {cid!r}")
            if not isinstance(st, str) or st not in VERIFICATION_STATUSES:
                raise PublishError(f"{fpath}: invalid status {st!r} for {cid!r}")
        payloads[pid] = raw

    return payloads, removed_ids


def apply_stage_bundle(repo_root: Path, payloads: dict[str, bytes], removed_ids: list[str]) -> None:
    """Apply validated artifact additions/updates and deletions under `<repo_root>/trusted_verifications`."""
    vdir = Path(repo_root) / "trusted_verifications"
    if vdir.is_symlink():
        raise PublishError(f"trusted_verifications must not be a symbolic link: {vdir}")
    if payloads:
        vdir.mkdir(parents=True, exist_ok=True)
    for pid, raw in sorted(payloads.items()):
        dest = vdir / f"{pid}.claims.json"
        if dest.is_symlink():
            raise PublishError(f"refusing symbolic link verification artifact: {dest}")
        fd, tmp_name = tempfile.mkstemp(prefix=f".{pid}.", suffix=".tmp", dir=vdir)
        tmp_path = Path(tmp_name)
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(raw)
            os.replace(tmp_path, dest)
        except Exception:
            tmp_path.unlink(missing_ok=True)
            raise
    for pid in removed_ids:
        if not vdir.exists():
            continue
        dest = vdir / f"{pid}.claims.json"
        if dest.is_symlink():
            raise PublishError(f"refusing symbolic link verification artifact: {dest}")
        dest.unlink(missing_ok=True)


def _git(repo_root: Path, *args: str, extra_header: str | None = None) -> str:
    cmd = ["git", "-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false", "-C", str(repo_root), *args]
    env: dict[str, str] | None = None
    if extra_header:
        env = dict(os.environ)
        env["GIT_CONFIG_COUNT"] = "1"
        env["GIT_CONFIG_KEY_0"] = "http.https://github.com/.extraheader"
        env["GIT_CONFIG_VALUE_0"] = extra_header
    proc = subprocess.run(cmd, capture_output=True, check=False, env=env)
    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", errors="replace").strip()
        raise PublishError(f"git {' '.join(args)} failed ({proc.returncode}): {err}")
    return proc.stdout.decode("utf-8", errors="replace")


def _verify_pr_for_merge(api: GitHubAPI, pr: dict[str, Any], branch: str, commit_sha: str) -> int:
    pr_num = pr.get("number")
    if not isinstance(pr_num, int) or isinstance(pr_num, bool):
        raise PublishError(f"invalid PR number: {pr_num!r}")
    if (pr.get("base") or {}).get("ref") != "main":
        raise PublishError(f"PR #{pr_num} base is not main")
    head = pr.get("head") or {}
    if head.get("ref") != branch or (head.get("repo") or {}).get("full_name") != api.repo:
        raise PublishError(f"PR #{pr_num} head does not match {api.repo}:{branch}")
    if head.get("sha") != commit_sha:
        raise PublishError(f"PR #{pr_num} head SHA {head.get('sha')!r} != {commit_sha!r}")
    if (pr.get("user") or {}).get("login") != BOT_LOGIN:
        raise PublishError(f"PR #{pr_num} author is not {BOT_LOGIN}")
    files = api.list_pr_files(pr_num)
    changed_count = pr.get("changed_files")
    if isinstance(changed_count, int) and len(files) != changed_count:
        raise PublishError(f"PR #{pr_num} changed_files={changed_count} != {len(files)}")
    if not files:
        raise PublishError(f"PR #{pr_num} has no changed files")
    for f in files:
        for key in ("filename", "previous_filename"):
            val = f.get(key)
            if val and (not isinstance(val, str) or not STAGED_PATH_RE.fullmatch(val)):
                raise PublishError(f"PR #{pr_num} touches disallowed path: {val!r}")
    return pr_num


def publish_bundle(
    *,
    repo: str,
    stage_dir: Path,
    repo_root: Path,
    branch: str = "trusted-verifications/update",
    token: str | None = None,
    api: GitHubAPI | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Validate stage bundle, open/update bot PR, verify PR paths, squash-merge, and dispatch Pages."""
    if not BRANCH_RE.fullmatch(branch) or branch in ("main", "master") or branch.startswith("-"):
        raise PublishError(f"invalid bot branch name: {branch!r}")

    payloads, removed_ids = load_and_validate_stage_bundle(stage_dir)
    if not payloads and not removed_ids:
        return {"published": False, "reason": "no_changes", "updated": 0, "removed": 0}

    if dry_run:
        apply_stage_bundle(repo_root, payloads, removed_ids)
        return {"published": False, "dry_run": True, "updated": len(payloads), "removed": len(removed_ids)}

    gh = api or GitHubAPI(repo, token or os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN") or "")
    auth_b64 = base64.b64encode(f"x-access-token:{gh.token}".encode("ascii")).decode("ascii")
    extra_header = f"AUTHORIZATION: basic {auth_b64}"

    for attempt in range(1, MERGE_ATTEMPTS + 1):
        if attempt > 1:
            _git(repo_root, "fetch", "--no-tags", "origin", "refs/heads/main", extra_header=extra_header)
            _git(repo_root, "checkout", "--detach", "-q", "FETCH_HEAD")
            time.sleep(1.5 * attempt)

        apply_stage_bundle(repo_root, payloads, removed_ids)
        _git(repo_root, "add", "-A", "--", "trusted_verifications")
        staged = [
            ln.strip()
            for ln in _git(repo_root, "diff", "--cached", "--name-only").splitlines()
            if ln.strip()
        ]
        if not staged:
            stale_pr = gh.find_open_pr(branch)
            if stale_pr is not None:
                head = stale_pr.get("head") or {}
                if (
                    (stale_pr.get("user") or {}).get("login") == BOT_LOGIN
                    and head.get("ref") == branch
                    and (head.get("repo") or {}).get("full_name") == gh.repo
                ):
                    stale_num = stale_pr.get("number")
                    if isinstance(stale_num, int) and hasattr(gh, "close_pr"):
                        gh.close_pr(stale_num)
                    gh.delete_branch(branch)
            elif attempt > 1:
                gh.delete_branch(branch)
            return {"published": False, "reason": "already_up_to_date", "updated": 0, "removed": 0}
        bad = [p for p in staged if not STAGED_PATH_RE.fullmatch(p)]
        if bad:
            raise PublishError(f"refusing unexpected staged paths: {bad[:5]}")

        _git(
            repo_root,
            "-c",
            f"user.name={BOT_LOGIN}",
            "-c",
            f"user.email={BOT_EMAIL}",
            "commit",
            "--no-verify",
            "-m",
            "Update trusted claim verifications",
        )
        commit_sha = _git(repo_root, "rev-parse", "HEAD").strip()
        if not SHA_RE.fullmatch(commit_sha):
            raise PublishError(f"invalid commit SHA: {commit_sha!r}")

        _git(
            repo_root,
            "push",
            "--force",
            "origin",
            f"HEAD:refs/heads/{branch}",
            extra_header=extra_header,
        )

        title = "Update trusted claim verifications"
        body = (
            "Automated post-merge update of `trusted_verifications/*.claims.json` "
            f"({len(payloads)} updated/added, {len(removed_ids)} removed)."
        )
        pr = gh.find_open_pr(branch)
        from_existing_pr = pr is not None
        if pr is None:
            pr = gh.create_pr(branch, title, body)
        else:
            # Poll briefly for GitHub to update head.sha on an existing PR after force-push.
            pr_num_existing = pr.get("number")
            if isinstance(pr_num_existing, int):
                for sync_try in range(PR_SYNC_ATTEMPTS):
                    pr = gh.get_pr(pr_num_existing)
                    head = pr.get("head") or {}
                    same_bot_head = (
                        (pr.get("base") or {}).get("ref") == "main"
                        and head.get("ref") == branch
                        and (head.get("repo") or {}).get("full_name") == gh.repo
                        and (pr.get("user") or {}).get("login") == BOT_LOGIN
                    )
                    if not same_bot_head or head.get("sha") == commit_sha:
                        break
                    if sync_try + 1 < PR_SYNC_ATTEMPTS:
                        time.sleep(1.0)

        for sync_try in range(PR_SYNC_ATTEMPTS):
            try:
                pr_num = _verify_pr_for_merge(gh, pr, branch, commit_sha)
                break
            except PublishError as exc:
                msg = str(exc)
                sync_lag = "changed_files=" in msg or (from_existing_pr and "head SHA" in msg)
                pr_num_cur = pr.get("number")
                if sync_lag and isinstance(pr_num_cur, int) and sync_try + 1 < PR_SYNC_ATTEMPTS:
                    time.sleep(1.0)
                    pr = gh.get_pr(pr_num_cur)
                    continue
                raise
        try:
            gh.merge_pr(
                pr_num,
                commit_sha,
                f"Update trusted claim verifications (#{pr_num})",
                f"Automated trusted verification update ({len(payloads)} updated, {len(removed_ids)} removed).",
            )
            break
        except PublishError as exc:
            msg = str(exc)
            retryable = (
                "HTTP 405" in msg and ("Base branch was modified" in msg or "not mergeable" in msg)
            ) or "HTTP 409" in msg
            if retryable and attempt < MERGE_ATTEMPTS:
                print(f"::warning::PR #{pr_num} merge raced with main (attempt {attempt}); retrying", file=sys.stderr)
                continue
            raise

    gh.delete_branch(branch)

    pages_dispatched = False
    try:
        gh.dispatch_pages("main")
        pages_dispatched = True
    except PublishError as exc:
        print(
            f"::warning::Pages workflow dispatch failed after merge (scheduled rebuild will recover): {exc}",
            file=sys.stderr,
        )

    return {
        "published": True,
        "pr_number": pr_num,
        "commit_sha": commit_sha,
        "updated": len(payloads),
        "removed": len(removed_ids),
        "pages_dispatched": pages_dispatched,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", required=True, help="GitHub OWNER/REPO")
    parser.add_argument("--stage-dir", required=True, help="Validated staging bundle directory")
    parser.add_argument("--repo-root", default=".", help="Repository checkout root (default: .)")
    parser.add_argument("--branch", default="trusted-verifications/update", help="Bot PR head branch")
    parser.add_argument("--dry-run", action="store_true", help="Validate and apply locally without GitHub API")
    args = parser.parse_args(argv)

    res = publish_bundle(
        repo=args.repo,
        stage_dir=Path(args.stage_dir),
        repo_root=Path(args.repo_root),
        branch=args.branch,
        dry_run=args.dry_run,
    )
    print(json.dumps(res, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())

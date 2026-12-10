"""KAN-165 part 3: the feed. It builds the desk's paper queue and sends the differences.

The queue is the project's own sets (`priority_sets.yaml`) plus the owner-curated sponsor topics
(`desk/sponsor_topics.yaml`), each searched through `paper_search.search`, which keeps the licence filter and the query
builder. Papers already in `papers/`, and papers an open pull request claims, are left out. The feed then reads what the
desk holds, and sends only what differs: new or changed rows, papers that were merged, papers no longer wanted, and the
pull requests that closed. It also picks the merged papers that get a review task (10%, or 30% of a contributor's first
five merged papers, chosen from sha256 of the merge commit and the paper id) and sends them with the merge time, the
contributor's login and the numeric id of the author of the pull request that merged the file (a task without one is not
queued); a task whose `reviews/` folder holds two reviewer files by two accounts is marked done, and a queued task that
is no longer wanted is removed. Papers with a `data.yaml` get a rerun task at the same rates, drawn separately and
counted per data contributor, done at two receipts in `reproductions/`. Network calls go to Europe PMC, api.github.com
and the desk origin only.

    python -I -m a4b.desk_feed [--dry-run]

Environment: DESK_ORIGIN and DESK_FEED_SECRET (not needed with --dry-run), GH_TOKEN or GITHUB_TOKEN (read access)."""

from __future__ import annotations

import argparse
from datetime import date, datetime, timedelta, timezone
import hashlib
import http.client
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import unicodedata
from typing import NamedTuple
import urllib.error
import urllib.parse
import urllib.request

import yaml

from a4b import paper_search
from a4b._common import read_regular_file
from a4b.desk_client import PAPER, REVIEW_ELIGIBLE_ACCESS_STATUSES, TOPIC_LABEL, _printable
from a4b.paper_search import PULL_TITLE, SearchError, _RefuseRedirect
from a4b.claims_hash import ClaimsHashError, claims_content_sha256

TOPICS_FILE = Path("desk/sponsor_topics.yaml")
PAPERS_ROOT = Path("papers")
NAME = re.compile(r"[A-Za-z0-9_-]{1,40}")
ORIGIN = re.compile(r"https://[A-Za-z0-9.-]+(?::[0-9]{1,5})?")
ERROR_CODE = re.compile(r"[a-z_]{1,40}")
PER_SOURCE = 200
MAX_TOPICS = 5
TOPIC_DAYS = 30
BATCH_ITEMS = 480
BATCH_BYTES = 200_000
PULL_PAGES = 10
PULL_PAGE_SIZE = 100
MAX_PR_CHECKS = 100
MAX_RANK = 2**53 - 1
REMOVE_SHARE = 0.1
REMOVE_FLOOR = 10
DESK_TIMEOUT = 60
DESK_MAX_RESPONSE = 4 * 1024 * 1024
TOPIC_KEYS = {"id", "label", "query", "expires"}
LOWER_LOGIN = re.compile(r"[a-z0-9-]{1,39}")
REVIEW_SLOTS = 2
REVIEW_RATE = 0.1
FIRST_PAPERS_RATE = 0.3
FIRST_PAPERS = 5
MAX_ID_LOOKUPS = 40
GHOST_USER_ID = 10137
MAINTAINER_ASSOCIATIONS = ("OWNER", "MEMBER", "COLLABORATOR")
ASSOCIATIONS = MAINTAINER_ASSOCIATIONS + ("CONTRIBUTOR", "FIRST_TIME_CONTRIBUTOR", "FIRST_TIMER", "MANNEQUIN", "NONE")
FILED_MAX = 20
REVIEW_MAX_FILES = 20
SHA = re.compile(r"[0-9a-f]{40}")
APPLY_KEYS = ("done", "return_prs", "remove", "upsert", "review_upsert", "review_done", "review_remove")


class FeedError(RuntimeError):
    """The feed stopped. The message never holds text from the desk beyond a fixed error code."""


def _today() -> date:
    return datetime.now(timezone.utc).date()


def _now() -> datetime:
    return datetime.now(timezone.utc)


def load_topics(path: Path, today: date) -> tuple[list[dict], int]:
    """The sponsor topics that have not expired, and how many had. An empty or missing `topics` list is zero topics;
    a missing file, a malformed entry, more than MAX_TOPICS active topics, or an expiry more than TOPIC_DAYS ahead
    is an error."""
    if not path.is_file():
        raise FeedError(f"sponsor topic file not found: {path}")
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (UnicodeDecodeError, yaml.YAMLError) as e:
        raise FeedError(f"{path.name} is not valid UTF-8 YAML: {e}") from e
    if not isinstance(data, dict) or set(data) != {"topics"} or not isinstance(data["topics"], (list, type(None))):
        raise FeedError(f"{path.name} must hold one key, `topics`, a list of topics")
    active, expired, seen = [], 0, set()
    for entry in data["topics"] or []:
        if not isinstance(entry, dict) or set(entry) != TOPIC_KEYS:
            raise FeedError(f"{path.name}: each topic needs exactly {sorted(TOPIC_KEYS)}")
        topic_id, label, query, expires = (entry[k] for k in ("id", "label", "query", "expires"))
        if not isinstance(topic_id, str) or not NAME.fullmatch(topic_id) or topic_id in seen:
            raise FeedError(f"{path.name}: topic id {topic_id!r} must be unique letters, digits, '_' or '-' (40 at most)")
        seen.add(topic_id)
        if not isinstance(label, str) or not TOPIC_LABEL.fullmatch(label):
            raise FeedError(f"{path.name}: the label of topic {topic_id!r} does not match {TOPIC_LABEL.pattern}")
        if not isinstance(query, str) or not query.strip():
            raise FeedError(f"{path.name}: topic {topic_id!r} needs a non-empty query")
        if problem := paper_search.syntax_problem(query):
            raise FeedError(f"{path.name}: the query of topic {topic_id!r} {problem}")
        if type(expires) is not date:
            raise FeedError(f"{path.name}: topic {topic_id!r} needs `expires` as a date, YYYY-MM-DD")
        if expires > today + timedelta(days=TOPIC_DAYS):
            raise FeedError(f"{path.name}: topic {topic_id!r} expires more than {TOPIC_DAYS} days from today")
        if expires < today:
            expired += 1
        else:
            active.append({"id": topic_id, "query": query})
    if len(active) > MAX_TOPICS:
        raise FeedError(f"{path.name}: {len(active)} active topics, at most {MAX_TOPICS} allowed")
    return active, expired


def _github(path: str) -> object:
    try:
        return paper_search._github(path)
    except paper_search._UpstreamUnavailable as e:
        raise FeedError(f"GitHub: {e}") from e


def open_pulls() -> list[dict]:
    """Every open pull request of the repository, read PULL_PAGE_SIZE at a time. More than PULL_PAGES full pages is an
    error, because a partial snapshot would return papers whose pull request is still open."""
    pulls: list[dict] = []
    for page in range(1, PULL_PAGES + 1):
        batch = _github(f"pulls?state=open&per_page={PULL_PAGE_SIZE}&page={page}")
        if not isinstance(batch, list) or not all(isinstance(p, dict) and type(p.get("number")) is int for p in batch):
            raise FeedError("GitHub's list of open pull requests was not a list of pull requests")
        pulls.extend(batch)
        if len(batch) < PULL_PAGE_SIZE:
            return pulls
    raise FeedError(f"more than {PULL_PAGES * PULL_PAGE_SIZE} open pull requests; the snapshot would be partial")


def _named_by_both(pull: dict) -> str | None:
    """The paper a pull request's branch and title both name, as the Worker's `namesPaper` reads it."""
    head, title = pull.get("head"), pull.get("title")
    branch = head.get("ref") if isinstance(head, dict) else None
    named = PULL_TITLE.match(title) if isinstance(title, str) else None
    if isinstance(branch, str) and named and branch == named.group(1) and PAPER.fullmatch(branch):
        return branch
    return None


def claimed_papers(pulls: list[dict], now: datetime) -> set[str]:
    """The papers an open pull request claims (branch and title both name it), with the stale-draft rule of
    `a4b find-papers`."""
    cutoff = timedelta(hours=paper_search.DEFAULT_STALE_DRAFT_HOURS)
    claimed: set[str] = set()
    for pull in pulls:
        if pull.get("draft") is True:
            updated = paper_search._parse_utc_timestamp(pull.get("updated_at"))
            if updated is not None and now - updated > cutoff:
                continue
        if (paper := _named_by_both(pull)) is not None:
            claimed.add(paper)
    return claimed


def merged_papers(papers_root: Path) -> set[str]:
    return {value for kind, value in paper_search.entered_ids(papers_root) if kind == "pmcid"}


def _git_log(args: list[str]) -> str:
    """stdout of a first-parent `git log` as text. A failure, or a path that is not UTF-8, is a FeedError."""
    done = subprocess.run(["git", "-c", "core.quotepath=off", "log", "--first-parent", "--diff-merges=first-parent", *args],
                          capture_output=True, text=True, errors="surrogateescape")
    if done.returncode != 0:
        raise FeedError(f"git log failed: {done.stderr.strip()[:200]}")
    try:
        done.stdout.encode("utf-8")
    except UnicodeEncodeError as e:
        raise FeedError("git log listed a path under papers/ whose name is not UTF-8; rename it") from e
    return done.stdout


def _adds(papers_root: Path, renames: bool) -> list[tuple[str, int, str]]:
    """(path, time, commit) of every add of an existing file under `papers_root` on the first-parent line of the current
    branch, newest first. An add is a file's merge into main. With `renames` a moved file is a rename, not an add. The
    merge gate's `lookup_original_contributor_id` reads a move as an add, so the feed's lookup differs from the gate's:
    a moved file has no bound add here and its task is excluded. The history must be complete: a shallow clone stops the feed."""
    shallow = subprocess.run(["git", "rev-parse", "--show-toplevel", "--is-shallow-repository"], capture_output=True, text=True)
    if shallow.returncode != 0:
        raise FeedError(f"git rev-parse failed: {shallow.stderr.strip()[:200]}")
    top, _, state = shallow.stdout.strip().partition("\n")
    if state != "false":
        raise FeedError("the repository is a shallow clone; the feed needs the full history")
    stdout = _git_log(["-M" if renames else "--no-renames", "--diff-filter=A", "--name-only", "--format=@%ct %H", "--", str(papers_root)])
    out: list[tuple[str, int, str]] = []
    stamp, commit = 0, ""
    for line in stdout.splitlines():
        if line.startswith("@"):
            when, commit = line[1:].split()
            stamp = int(when)
        elif line and (Path(top) / line).exists():
            out.append((line, stamp, commit))
    return out


_FIRST_ADDS_MEMO: dict[Path, dict[str, tuple[int, str]]] | None = None


def _first_adds(papers_root: Path) -> dict[str, tuple[int, str]]:
    """Each existing file mapped to the time and commit of its oldest add, a moved folder counting as an add. During
    `review_tasks` the one read is shared by `merge_times`, `merge_commits` and `review_times`."""
    if _FIRST_ADDS_MEMO is not None and papers_root in _FIRST_ADDS_MEMO:
        return _FIRST_ADDS_MEMO[papers_root]
    found = {path: (stamp, commit) for path, stamp, commit in _adds(papers_root, renames=False)}
    if _FIRST_ADDS_MEMO is not None:
        _FIRST_ADDS_MEMO[papers_root] = found
    return found


def _bound_adds(papers_root: Path) -> dict[str, str]:
    """Each existing file mapped to the commit of its newest add, with rename detection on. A file that only arrived by
    a move has no add, so it has no entry."""
    out: dict[str, str] = {}
    for path, _, commit in _adds(papers_root, renames=True):
        out.setdefault(path, commit)
    return out


def merge_times(papers_root: Path, name: str = "paper.yaml") -> dict[str, int]:
    """The time each paper's file `name` was first added on main (its merge)."""
    return {Path(path).parent.name: when for path, (when, _) in _first_adds(papers_root).items() if path.endswith(f"/{name}")}


def merge_commits(papers_root: Path, name: str = "paper.yaml") -> dict[str, str]:
    """The commit on main that first added each paper's file `name`. It dates and salts the draw, so a later re-add
    cannot re-roll it."""
    return {Path(path).parent.name: commit for path, (_, commit) in _first_adds(papers_root).items() if path.endswith(f"/{name}")}


def bound_commits(papers_root: Path, name: str = "paper.yaml") -> dict[str, str]:
    """The commit on main that last added each paper's file `name`, the one the merge gate reads the author from. A
    paper whose file arrived by a move is missing."""
    return {Path(path).parent.name: commit for path, commit in _bound_adds(papers_root).items() if path.endswith(f"/{name}")}


def filed_commits(papers_root: Path) -> dict[tuple[str, str, str], str]:
    """The commit on main that last added each file `reviews/<stem>.yaml` or `reproductions/<stem>.yaml`, keyed by
    (paper folder, "reviews" or "reproductions", lower-cased stem)."""
    out = {}
    for path, commit in _bound_adds(papers_root).items():
        parts = Path(path).parts
        if len(parts) >= 3 and parts[-2] in ("reviews", "reproductions") and parts[-1].endswith(".yaml"):
            out[(parts[-3], parts[-2], parts[-1][:-len(".yaml")].lower())] = commit
    return out


class AssociationError(FeedError):
    """A pull request's author_association was missing or not one of ASSOCIATIONS. It does not clear on a retry."""


class PrAuthor(NamedTuple):
    id: int
    login: str | None
    association: str | None


def merged_pr_author(commit: str) -> PrAuthor | None:
    """The author of the merged pull request whose merge commit is `commit`, found as the merge gate does (the commit's
    pull requests, the merged one with that merge_commit_sha), or None when there is none, the author is the
    deleted-account placeholder, or the answer has no integer id. Raises AssociationError when the pull request's
    author_association is missing or is not one of the documented values, and FeedError on a malformed answer."""
    if not SHA.fullmatch(commit):
        raise FeedError("a commit id was not 40 lowercase hex characters")
    pulls = _github(f"commits/{commit}/pulls")
    if not isinstance(pulls, list):
        raise FeedError("GitHub's list of pull requests for a commit was not a list")
    merged = [p for p in pulls if isinstance(p, dict) and p.get("merged_at") and p.get("merge_commit_sha") == commit]
    user = merged[0].get("user") if merged else None
    if not isinstance(user, dict):
        return None
    uid, login = user.get("id"), user.get("login")
    if uid == GHOST_USER_ID or (isinstance(login, str) and login.lower() == "ghost"):
        return None
    if type(uid) is not int or uid <= 0:
        return None
    association = merged[0].get("author_association")
    if association not in ASSOCIATIONS:
        raise AssociationError(f"GitHub's pull request for commit {commit[:12]} had a missing or unknown author_association")
    return PrAuthor(uid, login.lower() if isinstance(login, str) else None, association)


def merged_pr_author_id(commit: str) -> int | None:
    """The numeric id of `merged_pr_author`, or None."""
    author = merged_pr_author(commit)
    return author.id if author else None


def _sampled(key: str, position: int) -> bool:
    if position == 0:
        return True
    draw = int.from_bytes(hashlib.sha256(key.encode()).digest()[:8], "big") / 2**64
    return draw < (FIRST_PAPERS_RATE if position < FIRST_PAPERS else REVIEW_RATE)


def review_sampled(paper: str, position: int, commit: str) -> bool:
    """Whether a paper gets a review task: always for a contributor's first merged paper, otherwise a fixed draw from
    sha256 of the merge commit of its paper.yaml and its id, against 30% for the rest of their first FIRST_PAPERS merged
    papers and 10% after. The commit is not known before the merge, so nobody can choose a paper that is never drawn."""
    return _sampled(f"{commit}:{paper}", position)


def rerun_sampled(paper: str, position: int, commit: str) -> bool:
    """Whether a paper's data gets a rerun task: the review rule, with position counted over the data contributor's
    merged data files and the draw taken from "rerun:", the merge commit of the data.yaml and the paper id, so it is
    independent of the review draw."""
    return _sampled(f"rerun:{commit}:{paper}", position)


def _contributor(doc: dict) -> tuple[int | None, str | None]:
    """The numeric id and the lower-cased login of `provenance.contributor_id` and `provenance.contributor`, each None
    when absent or malformed. The id only numbers a contributor's papers; the desk gets the pull request author's id."""
    prov = doc.get("provenance")
    prov = prov if isinstance(prov, dict) else {}
    uid, login = prov.get("contributor_id"), prov.get("contributor")
    login = login.lower() if isinstance(login, str) else None
    return (uid if type(uid) is int and uid > 0 else None), (login if login and LOWER_LOGIN.fullmatch(login) else None)


def _filed(folder: Path) -> tuple[list[str], list[str]]:
    """The distinct lower-cased stems of `folder/*.yaml` that are valid logins, and the ones that are not."""
    stems = sorted({f.stem.lower() for f in folder.glob("*.yaml")}) if folder.is_dir() else []
    return [s for s in stems if LOWER_LOGIN.fullmatch(s)], [s for s in stems if not LOWER_LOGIN.fullmatch(s)]


def _review_doc_is_fresh(doc: object, raw_sha: str, content_sha: str) -> bool:
    """The gate's rule (`_review_text_is_fresh`) on a parsed review: with a `claims_content_sha256` key, stale only when
    it is a 64-hex string that differs from the content hash of the current claims.yaml; without the key, stale only
    when a 64-hex `claims_sha256` differs from the sha256 of its bytes. Anything unreadable or not a hex hash is fresh."""
    if not isinstance(doc, dict):
        return True
    if "claims_content_sha256" in doc:
        got = doc["claims_content_sha256"]
        return not (isinstance(got, str) and re.fullmatch(r"[0-9a-f]{64}", got) and got != content_sha)
    got = doc.get("claims_sha256")
    return not (isinstance(got, str) and re.fullmatch(r"[0-9a-f]{64}", got)) or got == raw_sha


def _fresh_names(folder: Path, names: list[str], claims: bytes | None) -> list[str]:
    """The `names` that count toward the review slots, by the merge gate's rule (`_fresh_review_count`): a review is
    fresh unless its `claims_content_sha256` differs from the content hash of the current claims.yaml, so comment,
    whitespace, quoting and key-order edits never free a slot. A review without that key is compared on `claims_sha256`
    against the sha256 of the claims.yaml bytes. A review file that cannot be read counts as fresh, so a bad file never
    frees a slot, and with no readable claims.yaml (`claims` None) every review is fresh. A claims.yaml that cannot be
    hashed raises ClaimsHashError; `review_tasks` then offers the paper no slots. This matches the
    gate for every file a gate pull request can land (lower-case names, a hex hash, under the size cap); it differs
    only for files that only the owner can put on main, such as case-variant names, an oversized file or a quote inside
    the hash."""
    if claims is None:
        return list(names)
    content_sha = claims_content_sha256(claims)
    raw_sha = hashlib.sha256(claims).hexdigest()
    fresh = []
    for name in names:
        for f in sorted((folder / "reviews").glob("*.yaml")):
            if f.stem.lower() != name:
                continue
            try:
                doc = yaml.safe_load(read_regular_file(f).decode("utf-8"))
            except (OSError, ValueError, yaml.YAMLError):
                doc = None
            if _review_doc_is_fresh(doc, raw_sha, content_sha) and name not in fresh:
                fresh.append(name)
    return fresh


def _read_blobs(ids: list[str]) -> dict[str, bytes]:
    """The content of each blob id, from one `git cat-file --batch`."""
    if not ids:
        return {}
    done = subprocess.run(["git", "cat-file", "--batch"], input="".join(f"{i}\n" for i in ids).encode(), capture_output=True)
    if done.returncode != 0:
        raise FeedError(f"git cat-file failed: {done.stderr.decode(errors='replace').strip()[:200]}")
    out: dict[str, bytes] = {}
    data, pos = done.stdout, 0
    for blob in ids:
        end = data.find(b"\n", pos)
        head = data[pos:end].split() if end >= 0 else []
        if len(head) != 3 or head[1] != b"blob":
            raise FeedError(f"git cat-file gave no blob for {blob[:12]}")
        size = int(head[2])
        out[blob] = data[end + 1:end + 1 + size]
        pos = end + 1 + size + 1
    return out


def claims_times(papers_root: Path, papers: set[str] | None = None) -> dict[str, list[int]]:
    """For each paper folder, the times (oldest first) of the first-parent commits on main that added claims.yaml or
    changed its parsed content. A comment, whitespace, quoting or key-order edit is left out, as the gate does not count
    it as a change. A version that cannot be parsed counts by its bytes. With `papers`, only those paper folders are read,
    so the cost does not grow with the claims history of other papers."""
    stdout = _git_log(["--no-renames", "--diff-filter=AM", "--raw", "--no-abbrev", "--format=@%ct", "--", str(papers_root)])
    commits: list[tuple[str, int, str]] = []
    stamp = 0
    for line in stdout.splitlines():
        if line.startswith("@"):
            try:
                stamp = int(line[1:])
            except ValueError as e:
                raise FeedError(f"git log gave an unreadable time: {line[:60]!r}") from e
        elif line.startswith(":"):
            meta, _, path = line.partition("\t")
            fields = meta.split()
            if path.endswith("/claims.yaml") and len(fields) >= 5 and (papers is None or Path(path).parent.name in papers):
                commits.append((path, stamp, fields[3]))
    blobs = _read_blobs(sorted({blob for _, _, blob in commits}))
    hashes: dict[str, str] = {}

    def content(blob: str) -> str:
        if blob not in hashes:
            try:
                hashes[blob] = claims_content_sha256(blobs[blob])
            except ClaimsHashError:
                hashes[blob] = "raw:" + hashlib.sha256(blobs[blob]).hexdigest()
        return hashes[blob]

    out: dict[str, list[int]] = {}
    last: dict[str, str] = {}
    for path, when, blob in reversed(commits):
        folder = str(Path(path).parent)
        digest = content(blob)
        if last.get(folder) != digest:
            out.setdefault(Path(folder).name, []).append(when)
            last[folder] = digest
    return {paper: sorted(times) for paper, times in out.items()}


def review_times(papers_root: Path) -> dict[tuple[str, str], int]:
    """The time each review file `reviews/<stem>.yaml` was first added on main, keyed by (paper folder, lower-cased stem)."""
    out = {}
    for path, (stamp, _) in _first_adds(papers_root).items():
        parts = Path(path).parts
        if len(parts) >= 3 and parts[-2] == "reviews" and parts[-1].endswith(".yaml"):
            out[(parts[-3], parts[-1][:-len(".yaml")].lower())] = stamp
    return out


def _read_yaml(path: Path) -> dict:
    try:
        doc = yaml.safe_load(read_regular_file(path).decode("utf-8"))
    except (OSError, ValueError, yaml.YAMLError) as e:
        raise FeedError(f"cannot read {path}: {e}") from e
    if not isinstance(doc, dict):
        raise FeedError(f"{path} is not a YAML mapping")
    return doc


def _task_row(c: dict, owner_id: int | None, filed: list[str], filed_ids: list[int], slots: int) -> dict:
    return {"paper": c["paper"], "task": c["task"], "title": c["paper"], "contributor": owner_id, "login": c["login"],
            "merged_at": c["when"], "slots": slots, "filed": filed, "filed_ids": filed_ids, "bound": c["bound"]}


def review_tasks(papers_root: Path, held: dict[tuple[str, str], dict] | None = None, resolve=None) -> tuple[dict[tuple[str, str], dict], dict]:
    """The review and rerun tasks as {(paper, task): row}, with counts.

    Review: papers are put in merge order (git merge time of `paper.yaml`, then paper id) and numbered per contributor,
    by the lower-cased `provenance.contributor` or, when a paper has none, the numeric `contributor_id`. A paper is
    sampled by `review_sampled`, salted with the commit that first added the file, so a re-add cannot re-roll the draw.
    Filed reviews are the distinct lower-cased stems of `reviews/*.yaml`. Only a fresh review counts toward the slots:
    one whose `claims_content_sha256` equals the content hash of the paper's current claims.yaml (see `_fresh_names`; a comment,
    whitespace or key-order edit does not change it). A stale review frees its slot, so
    a corrected paper is offered again, but its filer stays in `filed` and `filed_ids` and is never offered the paper.

    Rerun: papers with a `data.yaml` are put in the merge order of that file and numbered per data contributor, the
    same way, and sampled by `rerun_sampled`. The id in data.yaml is not sent, but the merge gate checks it against the
    pull request author at every change of provenance, so a task is excluded when it differs from the bound id (data
    that was replaced in place by another contributor keeps its first add). A task is dated by that merge time. Filed
    receipts are the stems of `reproductions/*.yaml` other than the data contributor's own login.

    `resolve(commit)` gives the pull request author of a commit as a `PrAuthor` or a bare numeric id, or None when there
    is none. It binds
    the contributor and each filer to an account, reading the commit that last added the file, as the merge gate does.
    A row's `contributor` is that id and `bound` that commit; the id written in the yaml is not sent. The commit is read
    with rename detection on, as the gate does, so a paper folder that was moved has no add and is excluded; and a
    paper.yaml added by a pull request whose author is a maintainer (OWNER, MEMBER or COLLABORATOR) who is not the
    login in the yaml (a restore) is excluded, and so is any later add (the bound commit is not the first add of the file)
    by an author whose login differs from the yaml's, unless the author's id is the held row's contributor. A first add
    is never compared for other authors. The desk's `held`
    rows supply an id already found while their `bound` commit is unchanged, so only a new task, a task whose file was
    added again, or one whose filed files changed costs lookups. At most MAX_ID_LOOKUPS are made a run, in this order:
    held tasks that changed, new tasks, and last tasks already complete by file names that the desk never held. A lookup
    result, found or not, is kept for the run per commit. A task whose lookup fails with a GitHub error, or that is
    over the limit, keeps its held row when that row's bound commit is unchanged (its id is still right), and otherwise
    is left out so that the held row is removed or withheld; it is named and counted in `id_deferred`. A filed file
    counts toward the slots once per distinct author id, and not at all when its author is the contributor or it is
    stale; a fresh file whose author cannot be found counts as one filer and is counted in `filed_unbound`. A pull
    request whose author_association is missing or unknown defers its task like a GitHub error and is counted in
    `association_deferred`, which makes the run a refusal. With `resolve` None nothing is bound
    (a dry run): rows carry no ids.

    A task is excluded, named on stderr and counted when its contributor has neither a login nor a numeric id, its folder
    holds a file whose name is not a login, its data.yaml cannot be read, names no contributor or names an id other than
    the pull request author's, or no pull request author can be found for its file. The desk's title is the PMC id, because the client never shows it. `slots` is what
    REVIEW_SLOTS leaves after the filed files; 0 means the task is done."""
    global _FIRST_ADDS_MEMO
    if _FIRST_ADDS_MEMO is not None:
        return _review_tasks(papers_root, held, resolve)
    _FIRST_ADDS_MEMO = {}
    try:
        return _review_tasks(papers_root, held, resolve)
    finally:
        _FIRST_ADDS_MEMO = None


def _review_tasks(papers_root: Path, held, resolve):
    held = held or {}
    found = []
    for path in sorted(papers_root.rglob("paper.yaml")):
        if PAPER.fullmatch(path.parent.name):
            found.append((path, _read_yaml(path)))
    counts = {"merged": len(found), "sampled": 0, "excluded": 0, "reruns": 0, "reruns_sampled": 0, "reruns_excluded": 0,
              "claims_unreadable": 0, "id_lookups": 0, "id_deferred": 0, "association_deferred": 0, "filed_unbound": 0}
    if not found:
        return {}, counts
    times = merge_times(papers_root)
    commits = merge_commits(papers_root)
    bound = bound_commits(papers_root)
    missing = sorted(path.parent.name for path, _ in found if not all(path.parent.name in d for d in (times, commits)))
    if missing:
        raise FeedError(f"no git history for {', '.join(missing[:5])}; the feed needs a full clone")
    found.sort(key=lambda item: (times[item[0].parent.name], item[0].parent.name))
    candidates = []

    def exclude(paper: str, task: str, key: str, problem: str) -> None:
        counts[key] += 1
        print(f"no {task} task for {paper}: {problem}", file=sys.stderr)

    def usable(paper, task, key, owner, folder, bad):
        if owner == (None, None):
            exclude(paper, task, key, "no provenance.contributor or provenance.contributor_id" + (" in data.yaml" if task == "rerun" else ""))
        elif bad:
            exclude(paper, task, key, f"{folder.name}/ holds files whose names are not logins: {', '.join(bad[:3])}")
        else:
            return True
        return False

    seen: dict[object, int] = {}
    for path, doc in found:
        paper = path.parent.name
        if doc.get("retracted") is True:
            exclude(paper, "review", "excluded", "paper is retracted")
            continue
        if doc.get("access_status") not in REVIEW_ELIGIBLE_ACCESS_STATUSES:
            exclude(paper, "review", "excluded", f"access_status {doc.get('access_status')!r} is not review-eligible")
            continue
        owner = _contributor(doc)
        who = owner[1] or owner[0]
        position = seen[who] = seen.get(who, -1) + 1
        if not review_sampled(paper, position, commits[paper]):
            continue
        counts["sampled"] += 1
        names, bad = _filed(path.parent / "reviews")
        if paper not in bound:
            exclude(paper, "review", "excluded", "paper.yaml arrived by a move, so no pull request added it")
        elif usable(paper, "review", "excluded", owner, path.parent / "reviews", bad):
            if len(names) > FILED_MAX:
                exclude(paper, "review", "excluded", f"reviews/ holds {len(names)} reviewers, more than the desk can list ({FILED_MAX})")
                continue
            claims = None
            if names:
                try:
                    claims = read_regular_file(path.parent / "claims.yaml")
                except ValueError as e:
                    exclude(paper, "review", "claims_unreadable", f"claims.yaml cannot be read ({e})")
                    continue
                except OSError:
                    claims = None
            try:
                fresh = _fresh_names(path.parent, names, claims)
            except ClaimsHashError as e:
                exclude(paper, "review", "claims_unreadable", f"claims.yaml cannot be hashed ({e})")
                continue
            candidates.append({"paper": paper, "task": "review", "login": owner[1], "when": times[paper], "bound": bound[paper], "commit": commits[paper],
                               "names": names, "dir": "reviews", "count": "excluded", "fresh": fresh,
                               "stale": [n for n in names if n not in fresh]})
    with_data = []
    for path, doc in found:
        if (path.parent / "data.yaml").is_file():
            if doc.get("retracted") is True:
                counts["reruns"] += 1
                exclude(path.parent.name, "rerun", "reruns_excluded", "paper is retracted")
            else:
                with_data.append((path, doc))
    data_times = merge_times(papers_root, "data.yaml") if with_data else {}
    data_commits = merge_commits(papers_root, "data.yaml") if with_data else {}
    data_bound = bound_commits(papers_root, "data.yaml") if with_data else {}
    missing = sorted(path.parent.name for path, _ in with_data if not all(path.parent.name in d for d in (data_times, data_commits)))
    if missing:
        raise FeedError(f"no git history for the data.yaml of {', '.join(missing[:5])}; the feed needs a full clone")
    with_data.sort(key=lambda item: (data_times[item[0].parent.name], item[0].parent.name))
    seen = {}
    for path, doc in with_data:
        paper = path.parent.name
        counts["reruns"] += 1
        try:
            owner = _contributor(_read_yaml(path.parent / "data.yaml"))
        except FeedError as e:
            exclude(paper, "rerun", "reruns_excluded", f"data.yaml is unreadable ({e})")
            continue
        login, who = owner[1], owner[1] or owner[0]
        position = seen[who] = seen.get(who, -1) + 1
        if not rerun_sampled(paper, position, data_commits[paper]):
            continue
        counts["reruns_sampled"] += 1
        names, bad = _filed(path.parent / "reproductions")
        if paper not in data_bound:
            exclude(paper, "rerun", "reruns_excluded", "data.yaml arrived by a move, so no pull request added it")
        elif usable(paper, "rerun", "reruns_excluded", owner, path.parent / "reproductions", bad):
            receipts = [n for n in names if n != login]
            candidates.append({"paper": paper, "task": "rerun", "login": login, "yaml_id": owner[0], "when": data_times[paper], "bound": data_bound[paper], "commit": data_commits[paper],
                               "names": receipts, "fresh": receipts, "dir": "reproductions", "count": "reruns_excluded"})

    reopened = [c for c in candidates if c.get("stale")]
    if reopened:
        edits, added = claims_times(papers_root, {c["paper"] for c in reopened}), review_times(papers_root)
        for c in reopened:
            unknown = [n for n in c["stale"] if (c["paper"], n) not in added]
            if unknown:
                raise FeedError(f"{c['paper']}: no add time in git for the stale review(s) {', '.join(unknown[:3])}; the feed needs a full clone")
            newest = max(added[(c["paper"], n)] for n in c["stale"])
            edited = edits.get(c["paper"], [])
            later = [t for t in edited if t > newest]
            c["when"] = max(c["when"], later[0] if later else edited[-1] if edited else 0)

    def open_slots(c, otherwise):
        if c["task"] != "review":
            return otherwise
        return 0 if len(c["names"]) >= REVIEW_MAX_FILES else max(0, REVIEW_SLOTS - len(c["fresh"]))

    rows: dict[tuple[str, str], dict] = {}
    if resolve is None:
        for c in candidates:
            rows[(c["paper"], c["task"])] = _task_row(c, None, c["names"], [], open_slots(c, max(0, REVIEW_SLOTS - len(c["fresh"]))))
        return rows, counts
    filer_commits = filed_commits(papers_root) if any(c["names"] for c in candidates) else {}
    cache: dict[str, PrAuthor | None] = {}

    def author(commit: str) -> PrAuthor | None:
        if commit not in cache:
            counts["id_lookups"] += 1
            found = resolve(commit)
            cache[commit] = PrAuthor(found, None, None) if type(found) is int else found
        return cache[commit]

    def same_account(c, found, old):
        if old and old.get("contributor") == found.id:
            return True
        first = author(c["commit"])
        return first is not None and first.id == found.id

    def kept(old, c):
        """A held row kept for this run. Its filers are refreshed only together with every filer's id, as found by lookups
        already made this run; otherwise `filed` and `filed_ids` stay as held, so the next run does not take a list
        without ids for a complete one."""
        if old.get("filed") != c["names"]:
            commits = [filer_commits.get((c["paper"], c["dir"], stem)) for stem in c["names"]]
            if all(commit in cache for commit in commits):
                ids = {cache[commit].id for commit in commits if cache[commit] is not None} - {old["contributor"]}
                return {**old, "filed": c["names"], "filed_ids": sorted(ids), "slots": open_slots(c, old["slots"])}
        return {**old, "slots": open_slots(c, old["slots"])}

    def plan(c):
        old = held.get((c["paper"], c["task"]))
        reuse_owner = bool(old and old.get("contributor") and old.get("bound") == c["bound"])
        reuse_filed = reuse_owner and old.get("filed") == c["names"]
        if old is not None:
            priority = 2 if reuse_filed else 0
        else:
            priority = 3 if len(c["fresh"]) >= REVIEW_SLOTS else 1
        return old, reuse_owner, reuse_filed, priority

    planned = sorted(((plan(c), c) for c in candidates), key=lambda item: (item[0][3], -item[1]["when"], item[1]["paper"], item[1]["task"]))
    for (old, reuse_owner, reuse_filed, _), c in planned:
        key = (c["paper"], c["task"])
        recheck = not reuse_owner and c["bound"] != c["commit"]
        owed = (0 if reuse_owner else 1) + int(recheck) + (0 if reuse_filed else len(c["names"]))
        if counts["id_lookups"] + owed > MAX_ID_LOOKUPS:
            if reuse_owner:
                rows[key] = kept(old, c)
            else:
                counts["id_deferred"] += 1
                print(f"no {c['task']} task for {c['paper']} yet: this run's {MAX_ID_LOOKUPS} id lookups are used up", file=sys.stderr)
            continue
        try:
            found = None if reuse_owner else author(c["bound"])
            owner_id = old["contributor"] if reuse_owner else found and found.id
            if owner_id is None:
                counts[c["count"]] += 1
                print(f"no {c['task']} task for {c['paper']}: no merged pull request author found for commit {c['bound'][:12]}", file=sys.stderr)
                continue
            if found is not None:
                maintainer = found.association in MAINTAINER_ASSOCIATIONS
                if c["task"] == "review":
                    missing = "login" if c["login"] is None else None
                else:
                    missing = "contributor_id" if c["yaml_id"] is None else None
                problem = None
                if maintainer and missing:
                    problem = f"its {c['task']} yaml was added by a maintainer ({found.login}) but names no {missing}"
                elif c["login"] is not None and found.login is not None and found.login != c["login"] and (
                        maintainer or (c["bound"] != c["commit"] and not same_account(c, found, old))):
                    problem = (f"its yaml was {'added by a maintainer' if maintainer else 'added again'} ({found.login}) "
                               f"but names contributor {c['login']}")
                if problem:
                    counts[c["count"]] += 1
                    print(f"no {c['task']} task for {c['paper']}: {problem}", file=sys.stderr)
                    continue
            if c.get("yaml_id") is not None and c["yaml_id"] != owner_id:
                counts[c["count"]] += 1
                print(f"no rerun task for {c['paper']}: data.yaml names contributor id {c['yaml_id']}, but its pull request author is {owner_id}", file=sys.stderr)
                continue
            if reuse_filed:
                ids, slots = list(old["filed_ids"]), old["slots"]
            else:
                ids, counted, unbound = [], [], 0
                for stem in c["names"]:
                    commit = filer_commits.get((c["paper"], c["dir"], stem))
                    filer = author(commit) if commit else None
                    filer = filer and filer.id
                    if filer is None:
                        if stem in c["fresh"]:
                            unbound += 1
                            counts["filed_unbound"] += 1
                            print(f"{c['paper']}: no merged pull request author found for {c['dir']}/{stem}.yaml; it counts as one filer", file=sys.stderr)
                    elif filer == owner_id:
                        print(f"{c['paper']}: {c['dir']}/{stem}.yaml was merged by the contributor and does not count", file=sys.stderr)
                    else:
                        if filer not in ids:
                            ids.append(filer)
                        if stem in c["fresh"] and filer not in counted:
                            counted.append(filer)
                slots = max(0, REVIEW_SLOTS - len(counted) - unbound)
            slots = open_slots(c, slots)
        except FeedError as e:
            counts["id_deferred"] += 1
            if isinstance(e, AssociationError):
                counts["association_deferred"] += 1
            print(f"no {c['task']} task for {c['paper']} this run: {e}", file=sys.stderr)
            if reuse_owner:
                rows[key] = kept(old, c)
            continue
        rows[key] = _task_row(c, owner_id, c["names"], sorted(ids), slots)
    return rows, counts


def review_items(rows: dict[tuple[str, str], dict], held: dict[tuple[str, str], dict]) -> list[tuple[str, object]]:
    """Done markers for held tasks that have all their files, upserts for open ones that are new or differ, and a
    removal for every held task that is no longer wanted (its paper is gone, it is no longer sampled or it was excluded)."""
    items: list[tuple[str, object]] = []
    for key, row in sorted(rows.items()):
        if row["slots"] == 0:
            if key in held:
                items.append(("review_done", {"paper": row["paper"], "task": row["task"]}))
        elif held.get(key) != row:
            items.append(("review_upsert", row))
    items += [("review_remove", {"paper": paper, "task": task}) for paper, task in sorted(held) if (paper, task) not in rows]
    return items


def title_problem(title: object) -> str | None:
    """Why a Europe PMC title cannot be queued. A long title is shortened by `_printable`, so length is not a reason."""
    if not isinstance(title, str) or not title.strip():
        return "empty title"
    if any(unicodedata.category(c) in ("Cc", "Cf", "Zl", "Zp", "Cs") for c in title):
        return "title has a control or surrogate character"
    if _printable(title) is None:
        return "title has no printable ASCII"
    return None


def build_queue(sets: dict, topics: list[dict], papers_root: Path, skip: set[str]) -> tuple[dict[str, dict], dict]:
    """The wanted queue as {paper: row without rank}, in rank order, with counts. A paper found by several sources
    keeps the first: the project's sets before sponsor topics. Titles are sent as printable ASCII, the client's rule;
    rows that fail the desk's field rules are named on stderr and counted. A source that returns fewer rows than
    min(PER_SOURCE, its hit count) is listed in counts["short"] as (rows, expected)."""
    sources = [(name, {"lane": "general", "set": name}, entry["query"]) for name, entry in sets.items()]
    sources += [(t["id"], {"lane": "sponsor", "topic": t["id"]}, t["query"]) for t in topics]
    for name, _, _ in sources:
        if not NAME.fullmatch(name):
            raise FeedError(f"source name {name!r} does not match the desk's pattern")
    found: list[list[dict]] = []
    taken: set[str] = set()
    counts = {"skipped": 0, "invalid": 0, "by_source": {}, "returned": {}, "short": {}}
    for name, fields, query in sources:
        rows = []
        result = paper_search.search(query, PER_SOURCE, papers_root, order="relevance", upstream=False)
        wanted = min(PER_SOURCE, result["hit_count"])
        if len(result["papers"]) < wanted:
            counts["short"][name] = (len(result["papers"]), wanted)
        counts["returned"][name] = len(result["papers"])
        for r in result["papers"]:
            pmcid = r.get("pmcid")
            if r["status"] != "open" or not isinstance(pmcid, str) or not PAPER.fullmatch(pmcid):
                continue
            if pmcid in skip or pmcid in taken:
                counts["skipped"] += 1
                continue
            if problem := title_problem(r["title"]):
                counts["invalid"] += 1
                print(f"excluded {pmcid}: {problem}", file=sys.stderr)
                continue
            taken.add(pmcid)
            rows.append({"paper": pmcid, "title": _printable(r["title"]), **fields})
        counts["by_source"][name] = len(rows)
        found.append(rows)
    queue = {}
    for position in range(max((len(rows) for rows in found), default=0)):
        for rows in found:
            if position < len(rows):
                queue[rows[position]["paper"]] = rows[position]
    return queue, counts


class Desk:
    def __init__(self, origin: str, secret: str):
        if not ORIGIN.fullmatch(origin):
            raise FeedError("DESK_ORIGIN must be an https origin with no path")
        if not secret:
            raise FeedError("DESK_FEED_SECRET is not set")
        self.url, self.secret = f"{origin}/v1/feed", secret

    def post(self, body: dict) -> dict:
        request = urllib.request.Request(
            self.url, data=json.dumps(body, ensure_ascii=False).encode(), method="POST",
            headers={"Content-Type": "application/json", "Authorization": f"Bearer {self.secret}",
                     "User-Agent": "Python-urllib/3"})
        try:
            with urllib.request.build_opener(_RefuseRedirect).open(request, timeout=DESK_TIMEOUT) as response:
                raw = response.read(DESK_MAX_RESPONSE + 1)
        except urllib.error.HTTPError as e:
            code = None
            try:
                code = json.loads(e.read(1024)).get("error")
            except (ValueError, AttributeError, OSError):
                pass
            raise FeedError(f"the desk answered {e.code} {code if isinstance(code, str) and ERROR_CODE.fullmatch(code) else ''}".strip()) from None
        except (OSError, http.client.HTTPException) as e:
            raise FeedError(f"the desk could not be reached, {type(e).__name__}") from None
        try:
            data = json.loads(raw) if len(raw) <= DESK_MAX_RESPONSE else None
        except ValueError:
            data = None
        if not isinstance(data, dict):
            raise FeedError("the desk's answer was not a JSON object")
        return data

    def pages(self, op: str, key: str, cursor: str) -> list[dict]:
        """All rows of a list op, a page at a time, by keyset on `cursor`."""
        rows: list[dict] = []
        after: object = "" if op in ("papers", "reviews") else 0
        while True:
            data = self.post({"op": op, "after": after})
            page = data.get(key)
            if not isinstance(page, list) or not all(isinstance(r, dict) for r in page) or not isinstance(data.get("more"), bool):
                raise FeedError(f"the desk's {op} page was malformed")
            rows.extend(page)
            if not data["more"]:
                return rows
            if not page:
                raise FeedError(f"the desk's {op} page was empty but not the last")
            after = cursor(page[-1]) if callable(cursor) else page[-1][cursor]


def plan_changes(desk_rows: list[dict], desk_leases: list[dict], merged: set[str], open_numbers: set[int]) -> dict:
    """The papers the desk holds, those to mark done, and the leases whose pull request is not open and whose paper is
    not known to be merged (they need a look at the pull request), newest pull request first."""
    held = {r["paper"]: r for r in desk_rows}
    done = {p for p in held if p in merged}
    check = []
    for lease in desk_leases:
        if lease["pr"] in open_numbers:
            continue
        if lease["paper"] in merged:
            done.add(lease["paper"])
        else:
            check.append(lease)
    check.sort(key=lambda lease: lease["pr"], reverse=True)
    return {"held": held, "done": done, "check": check, "merged": merged, "leased": {lease["paper"] for lease in desk_leases}}


def settle_closed(plan: dict, pull_state) -> tuple[list[int], int]:
    """Settle the leases whose pull request is not in the open list. `pull_state(pr)` is the pull request as GitHub
    gives it. Only a pull request with the lease's number that says `state == "closed"` settles its lease: unmerged, the lease is returned;
    merged into main with the paper under `papers/`, the paper goes done. Any other lease is left for a later run.
    At most MAX_PR_CHECKS are read a run. The second number counts the leases left for a later run."""
    returned, left = [], max(0, len(plan["check"]) - MAX_PR_CHECKS)
    for lease in plan["check"][:MAX_PR_CHECKS]:
        pull = pull_state(lease["pr"])
        if not isinstance(pull, dict):
            raise FeedError("GitHub's pull request was not an object")
        if pull.get("number") != lease["pr"] or pull.get("state") != "closed":
            left += 1
        elif pull.get("merged") is not True:
            returned.append(lease["pr"])
        elif _base_ref(pull) == "main" and lease["paper"] in plan["merged"]:
            plan["done"].add(lease["paper"])
        else:
            left += 1
    return returned, left


def _base_ref(pull: dict) -> object:
    base = pull.get("base")
    return base.get("ref") if isinstance(base, dict) else None


def build_items(plan: dict, queue: dict[str, dict] | None, returned: list[int], returned_rows: dict[str, int],
                claimed: set[str]) -> tuple[list[tuple[str, object]], list[str]]:
    """The changes to send and the reasons to withhold removals. A paper the desk holds keeps its rank; a new paper
    gets the next rank after the highest. Papers marked done are not upserted. `queue` is None when the search failed:
    only done and returned items are built. `returned_rows` is the row count each source returned.

    A removal counts toward the cap only when the paper would really be deleted: not claimed by an open pull request,
    not leased, and from a source that is still configured. Papers of a source no longer configured are removed
    without counting and named per source on stderr. The reasons are a source that held papers and returned no rows,
    and more counted removals than the larger of REMOVE_FLOOR papers and REMOVE_SHARE of the papers held."""
    held, done = plan["held"], plan["done"]
    top = max((r["rank"] for r in held.values()), default=0)
    items: list[tuple[str, object]] = [("done", p) for p in sorted(done)]
    items += [("return_prs", pr) for pr in sorted(returned)]
    if queue is None:
        return items, []
    refusals = []
    removals = sorted(p for p in held if p not in queue and p not in done)
    counted, unconfigured = 0, {}
    for p in removals:
        source = held[p].get("set") or held[p].get("topic")
        if p in claimed or p in plan["leased"]:
            continue
        if source in returned_rows:
            counted += 1
        else:
            unconfigured[source] = unconfigured.get(source, 0) + 1
    for source, n in sorted(unconfigured.items()):
        print(f"removing {n} papers of source {source!r}, which is no longer configured", file=sys.stderr)
    for source, n in returned_rows.items():
        if n == 0 and any(source in (r.get("set"), r.get("topic")) for r in held.values()):
            refusals.append(f"source {source!r} returned no rows but held papers last run")
    limit = max(REMOVE_FLOOR, int(REMOVE_SHARE * len(held)))
    if counted > limit:
        refusals.append(f"{counted} papers to delete of {len(held)} held exceed the limit of {limit}")
    items += [("remove", p) for p in removals]
    for paper, row in queue.items():
        if paper in done:
            continue
        old = held.get(paper)
        if old is not None and all(old.get(k) == row.get(k) for k in ("title", "lane", "topic", "set")):
            continue
        rank = old["rank"] if old is not None else top + 1
        top += old is None
        if rank > MAX_RANK:
            raise FeedError("rank outside the safe integer range")
        items.append(("upsert", {**row, "rank": rank}))
    return items, refusals


def batches(items: list[tuple[str, object]]):
    """Request bodies of at most BATCH_ITEMS items and BATCH_BYTES of JSON, in the order of `items`."""
    body: dict[str, list] = {}
    count = size = 0
    for kind, item in items:
        n = len(json.dumps(item, ensure_ascii=False).encode()) + 2
        if count and (count == BATCH_ITEMS or size + n > BATCH_BYTES):
            yield body
            body, count, size = {}, 0, 0
        body.setdefault(kind, []).append(item)
        count += 1
        size += n
    if body:
        yield body


def run(topics_file: Path, papers_root: Path, dry_run: bool, env: dict) -> dict:
    """Builds the changes and sends them. When a rule trips (a short or empty source, too many removals, a failed
    Europe PMC search) the removals, and after a failed search the upserts too, are withheld and named in
    summary["refusals"]; done, returned and safe upserts are still sent. GitHub and desk errors raise before
    anything is sent."""
    sets = paper_search.load_sets()
    topics, expired = load_topics(topics_file, _today())
    merged = merged_papers(papers_root)
    desk = None
    if dry_run:
        reviews, review_counts = review_tasks(papers_root)
    else:
        desk = Desk(env.get("DESK_ORIGIN", ""), env.get("DESK_FEED_SECRET", ""))
        desk_leases = desk.pages("leases", "leases", "pr")
        held_reviews = {(r["paper"], r["task"]): r for r in desk.pages("reviews", "reviews", lambda r: f"{r['paper']}:{r['task']}")}
        reviews, review_counts = review_tasks(papers_root, held_reviews, merged_pr_author)
    pulls = open_pulls()
    claimed = claimed_papers(pulls, _now())
    refusals = []
    if review_counts["claims_unreadable"]:
        refusals.append(f"{review_counts['claims_unreadable']} review tasks were left out because their claims.yaml is a symlink or not a regular file, or its claims cannot be hashed")
    if review_counts["association_deferred"]:
        refusals.append(f"{review_counts['association_deferred']} review tasks were deferred because GitHub gave no known author_association")
    try:
        queue, counts = build_queue(sets, topics, papers_root, merged | claimed)
    except SearchError as e:
        if dry_run:
            raise
        queue, counts = None, {"skipped": 0, "invalid": 0, "by_source": {}, "returned": {}, "short": {}}
        refusals.append(f"the Europe PMC search failed ({e}); removals and upserts were not sent")
    refusals += [f"source {name!r} returned {got} rows, fewer than the {wanted} expected"
                 for name, (got, wanted) in counts["short"].items()]
    summary = {"sets": len(sets), "topics": len(topics), "topics_expired": expired, "merged_papers": len(merged),
               "open_pulls": len(pulls), "claimed_papers": len(claimed), "wanted": len(queue or ()),
               "skipped": counts["skipped"], "invalid": counts["invalid"], "by_source": counts["by_source"],
               "reviews": review_counts}
    if dry_run:
        summary["refusals"] = refusals
        return summary
    plan = plan_changes(desk.pages("papers", "papers", "paper"), desk_leases, merged, {p["number"] for p in pulls})
    returned, deferred = settle_closed(plan, lambda pr: _github(f"pulls/{pr}"))
    items, more = build_items(plan, queue, returned, counts["returned"], claimed)
    refusals += more
    review_work = review_items(reviews, held_reviews)
    removals = sum(1 for kind, _ in review_work if kind == "review_remove")
    review_limit = max(REMOVE_FLOOR, int(REMOVE_SHARE * len(held_reviews)))
    if removals > review_limit:
        review_work = [item for item in review_work if item[0] != "review_remove"]
        refusals.append(f"{removals} review tasks to remove of {len(held_reviews)} held exceed the limit of {review_limit}; none were removed")
    items += review_work
    if more or counts["short"]:
        withheld = sum(1 for kind, _ in items if kind == "remove")
        items = [item for item in items if item[0] != "remove"]
        refusals.append(f"{withheld} remove items withheld")
    changed = {"upserted": 0, "done": 0, "removed": 0, "returned": 0, "review_upserted": 0, "review_done": 0, "review_removed": 0}
    sent = 0
    for body in batches(items):
        data = desk.post({"op": "apply", **body})
        got = data.get("changed")
        if data.get("ok") is not True or not isinstance(got, dict) or set(got) != set(changed) \
                or not all(type(v) is int for v in got.values()):
            raise FeedError("the desk's answer to a feed request was malformed")
        for k in changed:
            changed[k] += got[k]
        sent += 1
    summary.update(sent={k: sum(1 for kind, _ in items if kind == k) for k in APPLY_KEYS}, requests=sent,
                   changed=changed, closed_checks_deferred=deferred, refusals=refusals)
    return summary


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="a4b.desk_feed", description=__doc__.split("\n\n")[0])
    parser.add_argument("--dry-run", action="store_true", help="read and count, send nothing to the desk")
    parser.add_argument("--topics", type=Path, default=TOPICS_FILE)
    parser.add_argument("--papers-root", type=Path, default=PAPERS_ROOT)
    args = parser.parse_args(argv)
    try:
        summary = run(args.topics, args.papers_root, args.dry_run, dict(os.environ))
    except (FeedError, SearchError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    print(json.dumps(summary, indent=2, sort_keys=True))
    for reason in summary["refusals"]:
        print(f"error: {reason}", file=sys.stderr)
    return 1 if summary["refusals"] else 0


if __name__ == "__main__":
    sys.exit(main())

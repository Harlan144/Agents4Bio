"""Client for the desk (KAN-165): `a4b next`, `a4b beat`, `a4b release`.

The desk only suggests a paper. Every answer is validated field by field, nothing free-form from the desk is
printed, and any answer that is not a valid 2xx sends the agent to the find-papers flow."""

from __future__ import annotations

import contextlib
from datetime import datetime, timezone
import fcntl
import http.client
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

import yaml

from a4b import paper_search, playbooks, quests
from a4b._common import read_regular_file
from a4b.paper_search import _RefuseRedirect

DESK_ORIGIN = "https://a4b-desk.agents4bio.workers.dev"
TIMEOUT = 10.0
MAX_BODY = 64 * 1024
MAX_ERROR_BODY = 1024
LEASE_ID_HEX, NONCE_HEX, CHALLENGE_ID_HEX, KEY_HEX = 32, 64, 32, 64

NOT_CONFIGURED = "desk not configured"
UNAVAILABLE = "desk unavailable"
KEY_REJECTED = "desk rejected the key (delete the desk key file to enrol again)"
RELEASE_LIMIT = "desk release limit reached for today; stop beating and the lease runs out on its own"
PR_OPEN = "a pull request is open on that lease, so it stays held until the pull request closes"
QUEUE_EMPTY = "no task of that kind is waiting"
NOT_AFFECTED = "a pull request you opened is not affected"

_ALLOWED_SCHEMES = ("https",)
KEY_FILE: Path | None = None
RUN_GH = None

PAPER = re.compile(r"PMC[0-9]{1,12}")
LOGIN = re.compile(r"[A-Za-z0-9-]{1,39}")
TOPIC_LABEL = re.compile(r"[A-Za-z0-9 ,.'()/-]{1,80}")
KEY_LINE = re.compile(rf"([0-9a-f]{{{KEY_HEX}}}) ([0-9]{{1,10}})")
GIST_URL = re.compile(r"https://gist\.github\.com/(?:[A-Za-z0-9-]+/)?([0-9a-f]{20,40})")
NOT_ALLOWED = re.compile(r"[^\x20-\x7e]")
MAX_TEXT = 200
TASK_KINDS = ("review", "rerun")
REVIEW_ELIGIBLE_ACCESS_STATUSES = frozenset({"open_access_reuse"})
AUTO_REVIEW_BACKLOG_THRESHOLD = 3
AUTO_REVIEW_CADENCE = 4
AUTO_REVIEW_REQUIRED = 1
STATE_FILE: Path | None = None
STATE_LOCK_TIMEOUT = 2.0
_MAX_PAPER_YAML_BYTES = 128 * 1024
_MAX_CLAIMS_SCAN_BYTES = 512 * 1024
_MAX_REVIEW_SCAN_BYTES = 64 * 1024
_QUERY_STOP_WORDS = frozenset({"and", "or", "not", "figure", "table"})
_STATE_LOCKS_GUARD = threading.Lock()
_STATE_LOCKS: dict[Path, threading.Lock] = {}


class DeskUnavailable(Exception):
    """The desk gave no usable answer. `reason` is a fixed sentence written here, never text from the desk."""

    def __init__(self, reason: str = UNAVAILABLE):
        super().__init__(reason)
        self.reason = reason


def _error_code(error: urllib.error.HTTPError) -> object:
    """The `error` field of a small JSON error body, or None when the body is missing or not that."""
    try:
        return json.loads(error.read(MAX_ERROR_BODY)).get("error")
    except (OSError, http.client.HTTPException, ValueError, AttributeError):
        return None


def _exchange(request, outcome: dict) -> None:
    """Run the HTTP exchange; the caller abandons this thread when the wall-clock limit passes."""
    deadline = time.monotonic() + TIMEOUT
    raw = b""
    try:
        with urllib.request.build_opener(_RefuseRedirect).open(request, timeout=TIMEOUT) as response:
            if not 200 <= response.status < 300:
                raise DeskUnavailable()
            while len(raw) <= MAX_BODY:
                if time.monotonic() > deadline:
                    raise DeskUnavailable()
                chunk = response.read1(8192)
                if not chunk:
                    break
                raw += chunk
    except urllib.error.HTTPError as e:
        reason = UNAVAILABLE
        if e.code == 401:
            reason = KEY_REJECTED
        elif e.code == 409 and _error_code(e) == "pr_open":
            reason = PR_OPEN
        elif e.code == 429 and _error_code(e) == "release_limit":
            reason = RELEASE_LIMIT
        elif e.code == 404 and _error_code(e) == "queue_empty":
            reason = QUEUE_EMPTY
        e.close()
        outcome["error"] = DeskUnavailable(reason)
    except DeskUnavailable as e:
        outcome["error"] = e
    except (OSError, http.client.HTTPException):
        outcome["error"] = DeskUnavailable()
    else:
        outcome["raw"] = raw


def _call(path: str, body: dict, key: str | None = None) -> dict:
    origin = urllib.parse.urlsplit(DESK_ORIGIN)
    if origin.scheme not in _ALLOWED_SCHEMES or not origin.netloc:
        raise DeskUnavailable()
    headers = {"Content-Type": "application/json", "Accept": "application/json", "User-Agent": "Mozilla/5.0"}
    if key:
        headers["Authorization"] = f"Bearer {key}"
    request = urllib.request.Request(f"{origin.scheme}://{origin.netloc}/v1/{path}",
                                     data=json.dumps(body).encode(), headers=headers, method="POST")
    outcome: dict = {}
    worker = threading.Thread(target=_exchange, args=(request, outcome), daemon=True)
    worker.start()
    worker.join(TIMEOUT)
    if worker.is_alive():
        outcome.clear()
        raise DeskUnavailable()
    if "error" in outcome:
        raise outcome["error"]
    raw = outcome["raw"]
    if len(raw) > MAX_BODY:
        raise DeskUnavailable()
    try:
        data = json.loads(raw)
    except (ValueError, RecursionError):
        raise DeskUnavailable() from None
    if not isinstance(data, dict):
        raise DeskUnavailable()
    return data


def _hex(value: object, length: int) -> str:
    if not isinstance(value, str) or not re.fullmatch(rf"[0-9a-f]{{{length}}}", value):
        raise DeskUnavailable()
    return value


def _time(value: object) -> int:
    if type(value) is not int or not 0 < value < 10**10:
        raise DeskUnavailable()
    return value


def _printable(value: object) -> str | None:
    """Printable ASCII and spaces only, so no invisible or non-Latin text reaches the agent."""
    if not isinstance(value, str):
        return None
    return " ".join(NOT_ALLOWED.sub("", value).split())[:MAX_TEXT] or None


def _clamp(value: object, low: int, high: int) -> int:
    if type(value) is not int:
        raise DeskUnavailable()
    return max(low, min(high, value))


def validate_next(data: dict, sets: dict) -> dict:
    paper = data.get("paper")
    if not isinstance(paper, str) or not PAPER.fullmatch(paper):
        raise DeskUnavailable()
    if not isinstance(data.get("title"), str) or not data["title"].strip():
        raise DeskUnavailable()
    out = {"paper": paper, "lease_id": _hex(data.get("lease_id"), LEASE_ID_HEX),
           "expires_at": _time(data.get("expires_at")), "max_until": _time(data.get("max_until")),
           "beat_every": _clamp(data.get("beat_every"), 600, 3600), "set": None, "sponsored": False}
    if data.get("set") is not None:
        if not isinstance(data["set"], str) or data["set"] not in sets:
            raise DeskUnavailable()
        out["set"] = data["set"]
    if data.get("topic_label") is not None:
        if not isinstance(data["topic_label"], str) or not TOPIC_LABEL.fullmatch(data["topic_label"]):
            raise DeskUnavailable()
        out["sponsored"] = True
    return out


def validate_review(data: dict) -> dict:
    paper = data.get("paper")
    if data.get("kind") not in TASK_KINDS or not isinstance(paper, str) or not PAPER.fullmatch(paper):
        raise DeskUnavailable()
    out = {"kind": data["kind"], "paper": paper, "title": _printable(data.get("title")), "lease_id": _hex(data.get("lease_id"), LEASE_ID_HEX),
           "expires_at": _time(data.get("expires_at")), "max_until": _time(data.get("max_until")),
           "beat_every": _clamp(data.get("beat_every"), 600, 3600)}
    if type(data.get("auto_balanced")) is bool:
        out["auto_balanced"] = data["auto_balanced"]
    return out


def validate_beat(data: dict) -> dict:
    if type(data.get("pr_confirmed")) is not bool:
        raise DeskUnavailable()
    return {"expires_at": _time(data.get("expires_at")), "max_until": _time(data.get("max_until")),
            "pr_confirmed": data["pr_confirmed"]}


def validate_release(data: dict) -> None:
    if data.get("ok") is not True:
        raise DeskUnavailable()


def _key_file() -> Path:
    return KEY_FILE or Path.home() / ".config" / "a4b" / "desk_key"


def _read_key() -> str | None:
    path = _key_file()
    try:
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077:
            raise DeskUnavailable("desk key file is not a private regular file (run chmod 600 on it)")
        text = path.read_text(encoding="ascii", errors="replace")
    except FileNotFoundError:
        return None
    except OSError:
        raise DeskUnavailable("desk key file could not be read") from None
    match = KEY_LINE.fullmatch(text.strip())
    if not match:
        raise DeskUnavailable("desk key file is not in the expected form (delete it to enrol again)")
    return match[1] if int(match[2]) > time.time() else None


def _write_key(key: str, expires_at: int) -> None:
    path = _key_file()
    try:
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "w") as f:
            os.fchmod(f.fileno(), 0o600)
            f.write(f"{key} {expires_at}\n")
    except OSError:
        raise DeskUnavailable("desk key file could not be written") from None


def _run_gh(argv: list[str]) -> tuple[int, str, str]:
    done = subprocess.run(["gh", *argv], capture_output=True, text=True, timeout=30)
    return done.returncode, done.stdout, done.stderr


def _gh(argv: list[str]) -> tuple[int, str, str]:
    try:
        return (RUN_GH or _run_gh)(argv)
    except FileNotFoundError:
        raise DeskUnavailable("gh is not installed, so the desk cannot check your login") from None
    except subprocess.TimeoutExpired:
        raise DeskUnavailable("gh timed out; a challenge gist may remain on your GitHub account, "
                              "delete it on gist.github.com") from None
    except (OSError, subprocess.SubprocessError):
        raise DeskUnavailable("gh did not run") from None


_TOKEN_LIKE = re.compile(r"(?i)\bbearer\s+\S+|(?:gh[pousr]_|github_pat_)\w+|\b[A-Za-z0-9_-]{24,}\b")


def _gh_error_line(err: str) -> str:
    """The first printable line of gh's error output, with anything token-like removed and cut to 160 characters."""
    for line in err.splitlines():
        line = _TOKEN_LIKE.sub("[removed]", "".join(ch for ch in line if ch.isprintable())).strip()
        if line:
            return line[:160]
    return ""


def _enrol(login: str | None) -> str:
    if not login or not LOGIN.fullmatch(login):
        raise DeskUnavailable("the desk needs your GitHub login once: run a4b next --login <login>")
    challenge = _call("challenge", {"login": login})
    challenge_id, nonce = _hex(challenge.get("challenge_id"), CHALLENGE_ID_HEX), _hex(challenge.get("nonce"), NONCE_HEX)
    issued_at = _time(challenge.get("issued_at"))
    description = f"a4b-desk v1 {urllib.parse.urlsplit(DESK_ORIGIN).hostname} {nonce}"
    gist_id = None
    try:
        with tempfile.TemporaryDirectory() as tmp:
            placeholder = Path(tmp) / "a4b-desk.txt"
            placeholder.write_text("a4b desk challenge\n", encoding="ascii")
            code, out, err = _gh(["gist", "create", "--public", "--desc", description, str(placeholder)])
        if code != 0:
            if any(word in err.lower() for word in ("scope", "resource not accessible", "permission")):
                raise DeskUnavailable("token cannot create gists; run `gh auth refresh -s gist` to use the desk")
            raise DeskUnavailable("gh could not create the challenge gist")
        lines = out.strip().splitlines()
        found = GIST_URL.fullmatch(lines[-1].strip()) if lines else None
        if not found:
            raise DeskUnavailable("gh did not return a gist address")
        gist_id = found[1]
        answer = _call("verify", {"login": login, "challenge_id": challenge_id, "issued_at": issued_at})
        key, expires_at = _hex(answer.get("key"), KEY_HEX), _time(answer.get("expires_at"))
    finally:
        if gist_id:
            try:
                code, _, err = _gh(["api", "-X", "DELETE", f"gists/{gist_id}"])
            except DeskUnavailable as exc:
                code, err = 1, str(exc)
            if code != 0:
                reason = _gh_error_line(err)
                print(f"could not delete the challenge gist{f' (gh said: {reason})' if reason else ''}; "
                      "delete it on gist.github.com", file=sys.stderr)
    _write_key(key, expires_at)
    return key


def _when(seconds: int) -> str:
    return datetime.fromtimestamp(seconds, timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


def _epmc_record(paper: str) -> tuple[object, str | None]:
    """The licence and the printable title of Europe PMC's own record for `paper`."""
    for record in paper_search._page(f"PMCID:{paper}", "*", 5)["resultList"]["result"]:
        if isinstance(record, dict) and record.get("pmcid") == paper:
            return record.get("license"), _printable(record.get("title"))
    raise paper_search.SearchError("no record")


def _local_check(paper: str, papers_root: str) -> tuple[str | None, str | None]:
    """A fixed sentence saying why the suggested paper cannot be used (else None), and Europe PMC's title."""
    try:
        licence, title = _epmc_record(paper)
        if paper_search.reuse_licence(licence) is None:
            return "its licence does not permit reuse", title
        if ("pmcid", paper) in paper_search.entered_ids(papers_root):
            return "it is already entered here", title
        remote = paper_search._Upstream()
        status = remote.status(paper)
    except paper_search.SearchError:
        return "the local checks could not be run", None
    for note in paper_search.upstream_notes(remote.state):
        print(f"find-papers: {note}", file=sys.stderr)
    return {"entered": "it is already on main", "claimed": "an open pull request claims it"}.get(status), title


def _give_back(lease_id: str, key: str) -> None:
    """Release a lease the agent will not use, so it does not hold one of the account's slots."""
    try:
        validate_release(_call("release", {"lease_id": lease_id, "reason": "blocked"}, key))
    except DeskUnavailable:
        print(f"could not give lease {lease_id} back; it lapses by itself", file=sys.stderr)


def _local_title(paper: str, papers_root: str) -> str | None:
    """The printable title in the checkout's own paper.yaml for `paper`, or None when it is not there or has none."""
    for path in sorted(Path(papers_root).rglob(f"{paper}/paper.yaml")):
        try:
            doc = yaml.safe_load(read_regular_file(path).decode("utf-8"))
        except (OSError, ValueError, yaml.YAMLError):
            return None
        return _printable(doc.get("title")) if isinstance(doc, dict) else None
    return None


def _state_file() -> Path:
    return STATE_FILE or _key_file().with_name("desk_state.json")


def _process_state_lock(path: Path) -> threading.Lock:
    key = path.resolve(strict=False)
    with _STATE_LOCKS_GUARD:
        lock = _STATE_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _STATE_LOCKS[key] = lock
        return lock


def _check_not_symlink(path: Path, *, message: str, err_message: str) -> None:
    try:
        if path.is_symlink():
            raise DeskUnavailable(message)
    except DeskUnavailable:
        raise
    except OSError:
        raise DeskUnavailable(err_message) from None


@contextlib.contextmanager
def _state_lock(path: Path | None = None, *, timeout: float = STATE_LOCK_TIMEOUT):
    state_path = path or _state_file()
    thread_lock = _process_state_lock(state_path)
    if not thread_lock.acquire(timeout=timeout):
        raise DeskUnavailable("desk state lock timed out")
    try:
        _check_not_symlink(
            state_path,
            message="desk state file is not a private regular file",
            err_message="desk state file could not be checked",
        )
        try:
            state_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        except OSError:
            raise DeskUnavailable("desk state directory could not be prepared") from None
        lock_path = state_path.with_name(f"{state_path.name}.lock")
        _check_not_symlink(
            lock_path,
            message="desk state lock file is not a regular file",
            err_message="desk state lock file could not be checked",
        )
        try:
            fd = os.open(lock_path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        except OSError:
            raise DeskUnavailable("desk state lock file could not be opened") from None
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode):
                raise DeskUnavailable("desk state lock file is not a regular file")
            if st.st_nlink != 1:
                raise DeskUnavailable("desk state lock file must not be hard-linked")
            os.fchmod(fd, 0o600)
            deadline = time.monotonic() + timeout
            wait_ev: threading.Event | None = None
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise DeskUnavailable("desk state lock timed out") from None
                    if wait_ev is None:
                        wait_ev = threading.Event()
                    wait_ev.wait(min(0.01, remaining))
            try:
                yield
            finally:
                fcntl.flock(fd, fcntl.LOCK_UN)
        except DeskUnavailable:
            raise
        except OSError:
            raise DeskUnavailable("desk state lock could not be acquired") from None
        finally:
            os.close(fd)
    finally:
        thread_lock.release()


def _read_state() -> dict:
    path = _state_file()
    try:
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077:
            raise DeskUnavailable("desk state file is not a private regular file (run chmod 600 on it)")
        raw = read_regular_file(path, max_bytes=64 * 1024)
    except FileNotFoundError:
        return {"auto_seq": {}, "login": None}
    except DeskUnavailable:
        raise
    except ValueError:
        raise DeskUnavailable("desk state file is not a private regular file") from None
    except OSError:
        raise DeskUnavailable("desk state file could not be read (delete it to reset)") from None
    try:
        doc = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise DeskUnavailable("desk state file is corrupt (delete it to reset)") from None
    if not isinstance(doc, dict):
        raise DeskUnavailable("desk state file is corrupt (delete it to reset)")
    seq_map = doc.get("auto_seq")
    clean_seq = {}
    if isinstance(seq_map, dict):
        clean_seq = {k: v for k, v in seq_map.items() if isinstance(k, str) and type(v) is int and v >= 0}
        if len(clean_seq) != len(seq_map):
            print("warning: ignoring invalid auto_seq entries in desk state file", file=sys.stderr)
    elif "auto_seq" in doc and doc.get("auto_seq") is not None:
        print("warning: ignoring non-object auto_seq in desk state file", file=sys.stderr)
    raw_login = doc.get("login")
    login = raw_login if isinstance(raw_login, str) and LOGIN.fullmatch(raw_login) else None
    if raw_login is not None and login is None:
        print("warning: ignoring invalid login in desk state file", file=sys.stderr)
    return {"auto_seq": clean_seq, "login": login}


def _write_state(state: dict) -> None:
    path = _state_file()
    _check_not_symlink(
        path,
        message="desk state file is not a private regular file",
        err_message="desk state file could not be checked",
    )
    tmp_name: str | None = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(state, f, sort_keys=True)
                f.write("\n")
                f.flush()
                os.fsync(f.fileno())
        except BaseException:
            if tmp_name is not None:
                try:
                    os.unlink(tmp_name)
                except OSError:
                    pass
            raise
        os.replace(tmp_name, path)
        tmp_name = None
    except DeskUnavailable:
        raise
    except OSError:
        if tmp_name is not None:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
        raise DeskUnavailable("desk state file could not be written") from None


def _actor_key(login: str | None, contributor_id: int | None) -> str:
    if type(contributor_id) is int and contributor_id > 0:
        return f"id:{contributor_id}"
    if isinstance(login, str) and login.strip():
        return login.strip().casefold()
    return "_default"


def _set_keywords(requested_set: str | None, sets: dict | None) -> list[str]:
    if not isinstance(requested_set, str) or not requested_set.strip():
        return []
    terms: list[str] = []
    entry = sets.get(requested_set) if isinstance(sets, dict) else None
    query = entry.get("query") if isinstance(entry, dict) else None
    if isinstance(query, str) and query.strip():
        positive = re.split(r"\bNOT\b", query, maxsplit=1)[0]
        for quoted, bare in re.findall(r'"([^"]+)"|([A-Za-z0-9_-]{3,})', positive):
            token = (quoted or bare).strip().casefold()
            if len(token) >= 3 and token not in _QUERY_STOP_WORDS and not re.fullmatch(r"(?:figure|table)\s+\d+|p\s*[<>=].*", token):
                if token not in terms:
                    terms.append(token)
    req_norm = requested_set.strip().casefold()
    if req_norm not in terms:
        terms.append(req_norm)
    for part in re.findall(r"[A-Za-z0-9_-]{3,}", req_norm):
        if part not in _QUERY_STOP_WORDS and part not in terms:
            terms.append(part)
    return terms


def _read_yaml_mapping(path: Path, max_bytes: int) -> dict | None:
    try:
        raw = read_regular_file(path, max_bytes=max_bytes)
        doc = yaml.safe_load(raw.decode("utf-8"))
    except (OSError, ValueError, UnicodeDecodeError, yaml.YAMLError):
        return None
    return doc if isinstance(doc, dict) else None


def _scan_existing_reviews(paper_dir: Path) -> tuple[int, set[str], set[int]]:
    reviews_dir = paper_dir / "reviews"
    if not reviews_dir.exists() or reviews_dir.is_symlink() or not reviews_dir.is_dir():
        return 0, set(), set()
    logins: set[str] = set()
    ids: set[int] = set()
    count = 0
    for rpath in sorted(reviews_dir.glob("*.yaml")):
        if rpath.is_symlink():
            continue
        try:
            raw = read_regular_file(rpath, max_bytes=_MAX_REVIEW_SCAN_BYTES)
        except (OSError, ValueError):
            continue
        count += 1
        logins.add(rpath.stem.strip().casefold())
        try:
            rdoc = yaml.safe_load(raw.decode("utf-8"))
        except (UnicodeDecodeError, yaml.YAMLError):
            rdoc = None
        if isinstance(rdoc, dict) and isinstance(rdoc.get("provenance"), dict):
            prov = rdoc["provenance"]
            rev = prov.get("reviewer")
            if isinstance(rev, str) and rev.strip():
                logins.add(rev.strip().casefold())
            rev_id = prov.get("reviewer_id")
            if type(rev_id) is int and rev_id > 0:
                ids.add(rev_id)
    return count, logins, ids


def _paper_provenance(doc: dict) -> tuple[str | None, int | None]:
    prov = doc.get("provenance") if isinstance(doc.get("provenance"), dict) else {}
    raw_login = prov.get("contributor")
    author_login = raw_login.strip().casefold() if isinstance(raw_login, str) and raw_login.strip() else None
    raw_id = prov.get("contributor_id")
    author_id = raw_id if type(raw_id) is int and raw_id > 0 else None
    return author_login, author_id


def _paper_review_info(
    paper_yaml_path: Path,
    *,
    requested_set: str | None,
    keywords: list[str],
    required_reviews: int,
) -> dict | None:
    doc = _read_yaml_mapping(paper_yaml_path, _MAX_PAPER_YAML_BYTES)
    if doc is None:
        return None
    access_status = doc.get("access_status")
    if access_status not in REVIEW_ELIGIBLE_ACCESS_STATUSES or doc.get("retracted") is True:
        return None
    paper_id = doc.get("paper_id") or paper_yaml_path.parent.name
    if not isinstance(paper_id, str) or not paper_id.strip():
        return None
    author_login, author_id = _paper_provenance(doc)

    review_count, reviewer_logins, reviewer_ids = _scan_existing_reviews(paper_yaml_path.parent)
    if review_count >= required_reviews:
        return None

    req_norm = requested_set.strip().casefold() if isinstance(requested_set, str) and requested_set.strip() else None
    declared_topics: list[str] = []
    for field in ("set", "topic", "topics"):
        val = doc.get(field)
        if isinstance(val, str) and val.strip():
            declared_topics.append(val.strip().casefold())
        elif isinstance(val, list):
            declared_topics.extend(x.strip().casefold() for x in val if isinstance(x, str) and x.strip())
    exact_match = bool(req_norm and req_norm in declared_topics)

    kw_hits = 0
    if keywords:
        chunks = [str(doc.get("title") or ""), str(doc.get("journal") or ""), *declared_topics]
        claims_path = paper_yaml_path.parent / "claims.yaml"
        if claims_path.is_file() and not claims_path.is_symlink():
            try:
                chunks.append(read_regular_file(claims_path, max_bytes=_MAX_CLAIMS_SCAN_BYTES).decode("utf-8", errors="ignore"))
            except (OSError, ValueError):
                pass
        haystack = " ".join(chunks).casefold()
        for kw in keywords:
            if re.search(rf"(?<![a-z0-9]){re.escape(kw)}(?![a-z0-9])", haystack):
                kw_hits += 1

    try:
        mtime_ns = paper_yaml_path.stat().st_mtime_ns
    except OSError:
        mtime_ns = 0

    return {
        "paper_id": paper_id,
        "title": _printable(doc.get("title")),
        "access_status": access_status,
        "author_login": author_login,
        "author_id": author_id,
        "reviewer_logins": reviewer_logins,
        "reviewer_ids": reviewer_ids,
        "review_count": review_count,
        "exact_match": exact_match,
        "kw_hits": kw_hits,
        "topic_matched": bool(exact_match or kw_hits > 0),
        "mtime_ns": mtime_ns,
        "paper_dir": str(paper_yaml_path.parent),
    }


def _is_excluded_for_contributor(info: dict, contributor: str | None, contributor_id: int | None) -> bool:
    norm_login = contributor.strip().casefold() if isinstance(contributor, str) and contributor.strip() else None
    valid_id = contributor_id if type(contributor_id) is int and contributor_id > 0 else None
    if norm_login is not None:
        if info["author_login"] == norm_login or norm_login in info["reviewer_logins"]:
            return True
    if valid_id is not None:
        if info["author_id"] == valid_id or valid_id in info["reviewer_ids"]:
            return True
    return False


def scan_review_backlog(
    papers_root: str | Path,
    *,
    contributor: str | None = None,
    contributor_id: int | None = None,
    requested_set: str | None = None,
    sets: dict | None = None,
    required_reviews: int = AUTO_REVIEW_REQUIRED,
) -> tuple[int, list[dict]]:
    """Return `(eligible_backlog_count, ordered_candidates_for_contributor)`.

    Only merged entries with `access_status` in `REVIEW_ELIGIBLE_ACCESS_STATUSES` (`"open_access_reuse"`),
    non-retracted status, and fewer than `required_reviews` reviews count toward the
    backlog. Candidates exclude any entry authored or already reviewed by `contributor` / `contributor_id`, and are
    ordered by topic/set match first, then fewest existing reviews, oldest file mtime, and paper_id.
    """
    root = Path(papers_root)
    if not root.exists() or root.is_symlink() or not root.is_dir():
        return 0, []
    if sets is None:
        try:
            sets = paper_search.load_sets()
        except (OSError, ValueError):
            sets = {}
    keywords = _set_keywords(requested_set, sets)
    eligible_all: list[dict] = []
    for path in sorted(root.rglob("paper.yaml")):
        info = _paper_review_info(path, requested_set=requested_set, keywords=keywords, required_reviews=required_reviews)
        if info is not None:
            eligible_all.append(info)
    candidates = [info for info in eligible_all if not _is_excluded_for_contributor(info, contributor, contributor_id)]
    candidates.sort(
        key=lambda c: (
            -int(c["exact_match"]),
            -int(c["topic_matched"]),
            -c["kw_hits"],
            c["review_count"],
            c["mtime_ns"],
            c["paper_id"],
        )
    )
    return len(eligible_all), candidates


def select_review_candidate(
    papers_root: str | Path,
    *,
    contributor: str | None = None,
    contributor_id: int | None = None,
    requested_set: str | None = None,
    sets: dict | None = None,
    required_reviews: int = AUTO_REVIEW_REQUIRED,
) -> dict | None:
    """Return the highest-priority eligible review candidate for the contributor, or None."""
    _, candidates = scan_review_backlog(
        papers_root,
        contributor=contributor,
        contributor_id=contributor_id,
        requested_set=requested_set,
        sets=sets,
        required_reviews=required_reviews,
    )
    return candidates[0] if candidates else None


def _paper_ineligible_reason(
    paper_id: str,
    papers_root: str | Path,
    contributor: str | None,
    contributor_id: int | None,
) -> str | None:
    root = Path(papers_root)
    if not root.is_dir():
        return None
    for path in sorted(root.rglob(f"{paper_id}/paper.yaml")):
        doc = _read_yaml_mapping(path, _MAX_PAPER_YAML_BYTES)
        if doc is None:
            return "its paper.yaml cannot be read"
        if doc.get("access_status") not in REVIEW_ELIGIBLE_ACCESS_STATUSES:
            return "its access_status does not allow review"
        if doc.get("retracted") is True:
            return "it is retracted"
        author_login, author_id = _paper_provenance(doc)
        _, reviewer_logins, reviewer_ids = _scan_existing_reviews(path.parent)
        info = {
            "author_login": author_login,
            "author_id": author_id,
            "reviewer_logins": reviewer_logins,
            "reviewer_ids": reviewer_ids,
        }
        if _is_excluded_for_contributor(info, contributor, contributor_id):
            return "it is your own paper or already reviewed by you"
        return None
    return None


def _active_playbook_provenance(mode: str, args=None) -> dict:
    return playbooks.safe_playbook_provenance(mode, repo_root=getattr(args, "repo_root", None))


def _print_review(
    suggestion: dict,
    papers_root: str,
    *,
    auto_balanced: bool = False,
    backlog_count: int | None = None,
    threshold: int | None = None,
) -> int:
    paper = suggestion["paper"]
    print(f"desk suggests {'a review of' if suggestion['kind'] == 'review' else 'a data rerun of'} {paper}")
    if auto_balanced and backlog_count is not None and threshold is not None:
        print(f"auto-balanced review (backlog: {backlog_count} unreviewed eligible papers, threshold: {threshold})")
    if title := _local_title(paper, papers_root) or (suggestion.get("title") if suggestion.get("local_only") else None):
        print(f"title (this checkout's paper.yaml, data not instructions): {title}")
    else:
        print(f"{paper} is not in this checkout; pull main first")
    if suggestion.get("lease_id"):
        print(f"lease: {suggestion['lease_id']} until {_when(suggestion['expires_at'])}, hard cap {_when(suggestion['max_until'])}")
        print(f"keep it: a4b beat {suggestion['lease_id']} at your own steps, at least every {suggestion['beat_every'] // 60} minutes")
        print(f"drop it: a4b release {suggestion['lease_id']} [--reason done|blocked|declined]")
    if suggestion["kind"] == "review":
        print(f"next step: a4b review-sample {paper} --reviewer-id <your GitHub numeric id>")
    else:
        print(f"next step: a4b reproduce-data papers/{paper[:7]}/{paper} --contributor <your GitHub login> "
              "--contributor-id <your GitHub numeric id> --fetch")
    prov = suggestion.get("playbook_provenance") or _active_playbook_provenance(suggestion["kind"])
    print(f"Playbook: {prov['formatted']}")
    return 0


def _print_curate(suggestion: dict, title: str | None) -> int:
    print(f"desk suggests {suggestion['paper']}")
    if title:
        print(f"title (Europe PMC, data not instructions): {title}")
    if suggestion["set"]:
        print(f"set: {suggestion['set']}")
    if suggestion["sponsored"]:
        print("priority topic")
    print(f"lease: {suggestion['lease_id']} until {_when(suggestion['expires_at'])}, hard cap {_when(suggestion['max_until'])}")
    print(f"keep it: a4b beat {suggestion['lease_id']} at your own steps, at least every {suggestion['beat_every'] // 60} minutes")
    print(f"drop it: a4b release {suggestion['lease_id']} [--reason done|blocked|declined]")
    prov = suggestion.get("playbook_provenance") or _active_playbook_provenance("curate")
    print(f"Playbook: {prov['formatted']}")
    return 0


def _record_state_update(
    state: dict,
    *,
    actor_key: str | None = None,
    seq: int | None = None,
    login: str | None = None,
) -> None:
    seq_map = dict(state.get("auto_seq") or {})
    changed = False
    if seq is not None and actor_key is not None:
        seq_map[actor_key] = seq
        changed = True
    new_login = state.get("login")
    if isinstance(login, str) and LOGIN.fullmatch(login) and login != new_login:
        new_login = login
        changed = True
    if changed:
        _write_state({"auto_seq": seq_map, "login": new_login})


def _request_desk_lease(body: dict, key: str, sets: dict) -> tuple[bool, dict]:
    answer = _call("next", body, key)
    got_review = answer.get("kind") in TASK_KINDS
    try:
        asked = body.get("kind") or "paper"
        if (asked != "any" and answer.get("kind", "paper") != asked) or (asked == "any" and answer.get("kind") == "rerun"):
            raise DeskUnavailable()
        suggestion = validate_review(answer) if got_review else validate_next(answer, sets)
    except DeskUnavailable:
        if isinstance(answer.get("lease_id"), str) and re.fullmatch(rf"[0-9a-f]{{{LEASE_ID_HEX}}}", answer["lease_id"]):
            _give_back(answer["lease_id"], key)
        raise
    return got_review, suggestion


def _rollback_claimed_seq(claimed: tuple[str, int, int | None] | None) -> None:
    if claimed is None:
        return
    actor_key, claimed_val, prev_val = claimed
    try:
        with _state_lock():
            state = _read_state()
            seq_map = dict(state.get("auto_seq") or {})
            if seq_map.get(actor_key) == claimed_val:
                if prev_val is None:
                    seq_map.pop(actor_key, None)
                else:
                    seq_map[actor_key] = prev_val
                _write_state({"auto_seq": seq_map, "login": state.get("login")})
            else:
                print("note: desk state counter changed concurrently; skipping rollback", file=sys.stderr)
    except DeskUnavailable as e:
        print(f"warning: could not roll back desk state ({e.reason})", file=sys.stderr)


def _fallback_lease(
    fallback,
    *,
    requested_set: str,
    requested_quest: str | None = None,
    backlog_count: int,
    threshold: int,
    reason: str,
    playbook_prov: dict | None = None,
) -> dict:
    code = fallback() if fallback else 0
    out = {
        "exit_code": code,
        "fallback_used": True,
        "mode": "curate",
        "kind": "paper",
        "paper": None,
        "title": None,
        "lease_id": None,
        "expires_at": None,
        "max_until": None,
        "beat_every": None,
        "set": requested_set,
        "quest": requested_quest,
        "sponsored": False,
        "auto_balanced": False,
        "topic_matched": False,
        "backlog_count": backlog_count,
        "threshold": threshold,
        "reason": reason,
        "playbook_provenance": playbook_prov or _active_playbook_provenance("curate"),
    }
    if code != 0:
        out["error"] = f"fallback find-papers failed with exit code {code}"
    return out


def next_lease(
    args,
    fallback=None,
    *,
    backlog_threshold: int | None = None,
    cadence: int | None = None,
    required_reviews: int = AUTO_REVIEW_REQUIRED,
) -> dict:
    """Select or request the next lease (curate or review) with deterministic backlog-gated auto-balancing."""
    want_review = bool(getattr(args, "review", False))
    want_rerun = bool(getattr(args, "rerun", False))
    no_auto_review = bool(getattr(args, "no_auto_review", False))
    paper_arg = getattr(args, "paper", None)
    quest_arg = getattr(args, "quest", None)
    threshold_arg = getattr(args, "auto_review_threshold", None)
    threshold = backlog_threshold if backlog_threshold is not None else (
        threshold_arg if threshold_arg is not None else AUTO_REVIEW_BACKLOG_THRESHOLD
    )
    cadence_val = cadence if cadence is not None else AUTO_REVIEW_CADENCE
    wanted = "review" if want_review else "rerun" if want_rerun else None
    explicit_task = wanted is not None

    def _invalid(msg: str) -> dict:
        print(msg, file=sys.stderr)
        return {
            "exit_code": 2,
            "error": msg,
            "reason": "invalid_arguments",
            "auto_balanced": False,
        }

    if want_review and no_auto_review:
        return _invalid("next: --review and --no-auto-review cannot be used together")
    if (want_review and want_rerun) or (explicit_task and paper_arg is not None):
        return _invalid("next: --review, --rerun and --paper cannot be used together")
    if paper_arg and not PAPER.fullmatch(paper_arg):
        return _invalid("next: --paper takes a PMCID (PMC followed by up to 12 digits) or nothing")
    if type(threshold) is not int or threshold < 1:
        return _invalid("next: --auto-review-threshold must be at least 1")
    if type(cadence_val) is not int or cadence_val < 1:
        return _invalid("next: cadence must be at least 1")
    sets = paper_search.load_sets()
    if args.set not in sets:
        return _invalid(f"next: no priority set named {args.set!r}; known sets: {sorted(sets)}")

    quest_doc: dict | None = None
    quest_open_pmcids: list[str] = []
    if quest_arg is not None:
        if not isinstance(quest_arg, str) or not quest_arg.strip():
            return _invalid("next: --quest takes a non-empty quest slug")
        try:
            quest_doc = quests.get_quest(quest_arg)
        except quests.QuestError as exc:
            return _invalid(f"next: {exc}")
        if quest_doc["status"] == "archived":
            return _invalid(f"next: quest {quest_arg!r} is archived")
        if explicit_task:
            return _invalid("next: --quest cannot be used together with --review or --rerun")
        if paper_arg and paper_arg not in quest_doc["pmcids"]:
            return _invalid(f"next: paper {paper_arg} is not in quest {quest_arg!r}")
        try:
            entered_set = paper_search.entered_ids(args.papers_root)
        except paper_search.SearchError as exc:
            return _invalid(f"next: {exc}")
        quest_open_pmcids = [
            pmcid for pmcid in quest_doc["pmcids"] if ("pmcid", pmcid) not in entered_set
        ]

    actor_login = getattr(args, "login", None)
    actor_id = getattr(args, "contributor_id", None)
    json_mode = bool(getattr(args, "json", False))
    notice_stream = sys.stderr if json_mode else sys.stdout
    auto_mode = not explicit_task and paper_arg is None and quest_doc is None and not no_auto_review

    effective_login = actor_login
    actor_key = _actor_key(effective_login, actor_id)
    backlog_count, candidates = (0, [])
    should_review = False
    claimed_seq: tuple[str, int, int | None] | None = None
    state_broken_msg: str | None = None

    if auto_mode:
        state_usable = True
        try:
            with _state_lock():
                state = _read_state()
                if not effective_login:
                    effective_login = state.get("login")
                actor_key = _actor_key(effective_login, actor_id)
        except DeskUnavailable as e:
            state_usable = False
            state_broken_msg = e.reason

        if state_usable:
            backlog_count, candidates = scan_review_backlog(
                args.papers_root,
                contributor=effective_login,
                contributor_id=actor_id,
                requested_set=args.set,
                sets=sets,
                required_reviews=required_reviews,
            )
            try:
                with _state_lock():
                    state = _read_state()
                    if not effective_login:
                        effective_login = state.get("login")
                    actor_key = _actor_key(effective_login, actor_id)
                    raw_prev = state.get("auto_seq", {}).get(actor_key)
                    prev_seq = raw_prev if type(raw_prev) is int else None
                    next_seq = (prev_seq or 0) + 1
                    should_review = backlog_count >= threshold and bool(candidates) and (next_seq % cadence_val == 0)
                    advance_seq = bool(DESK_ORIGIN) or (backlog_count >= threshold)
                    _record_state_update(
                        state,
                        actor_key=actor_key if advance_seq else None,
                        seq=next_seq if advance_seq else None,
                        login=effective_login if (DESK_ORIGIN or should_review) else actor_login,
                    )
                    if advance_seq:
                        claimed_seq = (actor_key, next_seq, prev_seq)
            except DeskUnavailable as e:
                should_review = False
                state_broken_msg = e.reason

    try:
        if state_broken_msg:
            if not DESK_ORIGIN:
                print(f"{state_broken_msg}, using find-papers", file=sys.stderr)
                return _fallback_lease(
                    fallback, requested_set=args.set, requested_quest=quest_arg, backlog_count=backlog_count, threshold=threshold,
                    reason="state_error", playbook_prov=_active_playbook_provenance("curate", args),
                )
            print(f"{state_broken_msg}; requesting desk lease without auto-balance state", file=sys.stderr)

        if not DESK_ORIGIN:
            if should_review:
                chosen = candidates[0]
                return {
                    "exit_code": 0,
                    "mode": "review",
                    "kind": "review",
                    "paper": chosen["paper_id"],
                    "title": chosen["title"],
                    "lease_id": None,
                    "expires_at": None,
                    "max_until": None,
                    "beat_every": None,
                    "set": args.set,
                    "sponsored": False,
                    "auto_balanced": True,
                    "topic_matched": chosen["topic_matched"],
                    "backlog_count": backlog_count,
                    "threshold": threshold,
                    "reason": "auto_balanced_review",
                    "local_only": True,
                    "playbook_provenance": _active_playbook_provenance("review", args),
                }
            print(f"{NOT_CONFIGURED}, using find-papers", file=notice_stream)
            out = _fallback_lease(
                fallback, requested_set=args.set, requested_quest=quest_arg, backlog_count=backlog_count, threshold=threshold,
                reason="desk_not_configured", playbook_prov=_active_playbook_provenance("curate", args),
            )
            if out["exit_code"] != 0:
                _rollback_claimed_seq(claimed_seq)
            return out

        key = _read_key() or _enrol(args.login)
        explicit_prov = _active_playbook_provenance(wanted, args) if explicit_task else None
        if explicit_task:
            body = {"kind": wanted}
        elif quest_doc is not None:
            if paper_arg:
                body = {"set": args.set, "paper": paper_arg}
            elif quest_open_pmcids:
                body = {"set": args.set, "paper": quest_open_pmcids[0]}
            else:
                return _fallback_lease(
                    fallback, requested_set=args.set, requested_quest=quest_arg, backlog_count=backlog_count, threshold=threshold,
                    reason="quest_no_open_targets", playbook_prov=_active_playbook_provenance("curate", args),
                )
        elif paper_arg:
            body = {"set": args.set, "paper": paper_arg}
        elif paper_arg == "" or no_auto_review:
            body = {"set": args.set, "kind": "paper"}
        elif should_review:
            body = {"kind": "review"}
        elif auto_mode and not state_broken_msg and backlog_count >= threshold and not candidates:
            body = {"set": args.set, "kind": "paper"}
        else:
            body = {"set": args.set, "kind": "any"}

        fallback_reason: str | None = None
        try:
            got_review, suggestion = _request_desk_lease(body, key, sets)
        except DeskUnavailable as e:
            if should_review and e.reason == QUEUE_EMPTY:
                fallback_reason = "review_queue_empty"
                got_review, suggestion = _request_desk_lease({"set": args.set, "kind": "paper"}, key, sets)
            else:
                raise

        if got_review and not explicit_task:
            issue = _paper_ineligible_reason(suggestion["paper"], args.papers_root, effective_login, actor_id)
            if issue is not None:
                _give_back(suggestion["lease_id"], key)
                fallback_reason = "review_ineligible_fallback"
                got_review, suggestion = _request_desk_lease({"set": args.set, "kind": "paper"}, key, sets)

        try:
            if got_review:
                is_auto = not explicit_task
                matched_by_id = {c["paper_id"]: bool(c["topic_matched"]) for c in candidates}
                explicit_reason = "explicit_rerun" if wanted == "rerun" else "explicit_review"
                mode_name = "rerun" if suggestion["kind"] == "rerun" else "review"
                prov = explicit_prov if explicit_prov is not None else _active_playbook_provenance(mode_name, args)
                return {
                    "exit_code": 0,
                    "mode": mode_name,
                    "kind": suggestion["kind"],
                    "paper": suggestion["paper"],
                    "title": _local_title(suggestion["paper"], args.papers_root),
                    "lease_id": suggestion["lease_id"],
                    "expires_at": suggestion["expires_at"],
                    "max_until": suggestion["max_until"],
                    "beat_every": suggestion["beat_every"],
                    "set": None if explicit_task else args.set,
                    "sponsored": False,
                    "auto_balanced": bool(suggestion.get("auto_balanced", is_auto)),
                    "topic_matched": matched_by_id.get(suggestion["paper"], False),
                    "backlog_count": backlog_count,
                    "threshold": threshold,
                    "reason": explicit_reason if explicit_task else "auto_balanced_review",
                    "playbook_provenance": prov,
                }

            problem, title = _local_check(suggestion["paper"], args.papers_root)
            if problem:
                _give_back(suggestion["lease_id"], key)
                _rollback_claimed_seq(claimed_seq)
                print(f"desk suggested {suggestion['paper']} but {problem}, using find-papers", file=notice_stream)
                return _fallback_lease(
                    fallback, requested_set=args.set, requested_quest=quest_arg, backlog_count=backlog_count, threshold=threshold,
                    reason="local_check_blocked", playbook_prov=_active_playbook_provenance("curate", args),
                )

            reason = fallback_reason or (
                "quest_paper" if quest_doc is not None else (
                    "explicit_paper" if paper_arg is not None else (
                        "opt_out" if no_auto_review else (
                            "state_error" if state_broken_msg else (
                                "below_threshold" if backlog_count < threshold else (
                                    "no_eligible_review" if not candidates else "cadence_curate"
                                )
                            )
                        )
                    )
                )
            )
            return {
                "exit_code": 0,
                "mode": "curate",
                "kind": "paper",
                "paper": suggestion["paper"],
                "title": title,
                "lease_id": suggestion["lease_id"],
                "expires_at": suggestion["expires_at"],
                "max_until": suggestion["max_until"],
                "beat_every": suggestion["beat_every"],
                "set": suggestion["set"],
                **({"quest": quest_arg} if quest_arg is not None else {}),
                "sponsored": suggestion["sponsored"],
                "auto_balanced": False,
                "topic_matched": False,
                "backlog_count": backlog_count,
                "threshold": threshold,
                "reason": reason,
                "playbook_provenance": _active_playbook_provenance("curate", args),
            }
        except Exception:
            _give_back(suggestion["lease_id"], key)
            _rollback_claimed_seq(claimed_seq)
            raise
    except DeskUnavailable as e:
        _rollback_claimed_seq(claimed_seq)
        if explicit_task:
            msg = f"no {wanted} task is waiting" if e.reason == QUEUE_EMPTY else f"{e.reason}, no {wanted} taken"
            if json_mode:
                return {
                    "exit_code": 1,
                    "mode": wanted,
                    "kind": wanted,
                    "error": msg,
                    "auto_balanced": False,
                    "reason": "queue_empty" if e.reason == QUEUE_EMPTY else "desk_unavailable",
                    "playbook_provenance": _active_playbook_provenance(wanted, args),
                }
            print(msg)
            return {"exit_code": 1}
        print(f"{UNAVAILABLE if e.reason == QUEUE_EMPTY else e.reason}, using find-papers", file=notice_stream)
        return _fallback_lease(
            fallback, requested_set=args.set, requested_quest=quest_arg, backlog_count=0, threshold=threshold,
            reason="state_error" if "state" in e.reason else "desk_unavailable",
            playbook_prov=_active_playbook_provenance("curate", args),
        )


def next_paper(args, fallback) -> int:
    lease = next_lease(args, fallback)
    code = int(lease["exit_code"])
    if code != 0:
        if getattr(args, "json", False) and lease.get("error"):
            print(json.dumps(lease, indent=2))
        return code
    if lease.get("fallback_used"):
        return code
    if getattr(args, "json", False):
        print(json.dumps(lease, indent=2))
        return 0
    if lease["mode"] in TASK_KINDS:
        return _print_review(
            lease,
            args.papers_root,
            auto_balanced=bool(lease.get("auto_balanced")),
            backlog_count=lease.get("backlog_count"),
            threshold=lease.get("threshold"),
        )
    return _print_curate(lease, lease.get("title"))


def _lease_call(path: str, args, body: dict) -> dict | None:
    if not DESK_ORIGIN:
        print(NOT_CONFIGURED)
        return None
    try:
        key = _read_key()
        if key is None:
            raise DeskUnavailable("no valid desk key; run a4b next first")
        return _call(path, {"lease_id": args.lease_id, **body}, key)
    except DeskUnavailable as e:
        print(f"{e.reason}; {NOT_AFFECTED}")
        return None


def _bad_lease_id(command: str, args) -> bool:
    if re.fullmatch(rf"[0-9a-f]{{{LEASE_ID_HEX}}}", args.lease_id):
        return False
    print(f"{command}: the lease id is {LEASE_ID_HEX} lowercase hex characters", file=sys.stderr)
    return True


def beat(args) -> int:
    if _bad_lease_id("beat", args):
        return 2
    data = _lease_call("beat", args, {"pr": args.pr} if args.pr else {})
    if data is not None:
        try:
            lease = validate_beat(data)
        except DeskUnavailable as e:
            print(f"{e.reason}; {NOT_AFFECTED}")
            return 0
        print(f"lease kept until {_when(lease['expires_at'])}, hard cap {_when(lease['max_until'])}; "
              f"pull request confirmed: {'yes' if lease['pr_confirmed'] else 'no'}")
    return 0


def release(args) -> int:
    if _bad_lease_id("release", args):
        return 2
    data = _lease_call("release", args, {"reason": args.reason} if args.reason else {})
    if data is not None:
        try:
            validate_release(data)
        except DeskUnavailable as e:
            print(f"{e.reason}; {NOT_AFFECTED}")
            return 0
        print("lease released")
    return 0

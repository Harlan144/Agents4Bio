#!/usr/bin/env bash
# One-shot installer for the Agents for Biology user-mode server and deploy timer.
# Reads settings exclusively from CLI flags; contains no hostnames or account names.
set -euo pipefail

unset A4B_REPO A4B_TAG A4B_COMMIT A4B_DEPLOY_ROOT A4B_SERVER_DIR A4B_PYTHON \
  A4B_DEPLOY_SCRIPT_SHA256 A4B_SERVER_SERVICE_SHA256 A4B_DEPLOY_SERVICE_SHA256 \
  A4B_DEPLOY_TIMER_SHA256 A4B_SERVER_LOCK_SHA256 || true
unset A4B_PORT || true

USER_HOME=~
A4B_REPO="Harlan144/Agents4Bio"
A4B_TAG="site-latest"
A4B_COMMIT=""
A4B_DEPLOY_ROOT="${USER_HOME}/a4b-site"
A4B_SERVER_DIR="${USER_HOME}/a4b-server"
A4B_PYTHON="/usr/bin/python3"
A4B_DEPLOY_SCRIPT_SHA256=""
A4B_SERVER_SERVICE_SHA256=""
A4B_DEPLOY_SERVICE_SHA256=""
A4B_DEPLOY_TIMER_SHA256=""
A4B_SERVER_LOCK_SHA256=""
A4B_PORT=8090
SMOKE_PORT=8091
SOURCE_DIR=""
SOURCE_DIR_GIVEN=0
COMMIT_GIVEN=0
SKIP_SYSTEMD=0
SKIP_INITIAL_DEPLOY=0

_INSTALL_TMP_FILES=()
cleanup_tmp_files() {
  local f
  for f in "${_INSTALL_TMP_FILES[@]:-}"; do
    [[ -n "$f" ]] && rm -f -- "$f"
  done
}
trap cleanup_tmp_files EXIT

usage() {
  cat <<'EOF'
Usage: install.sh [options]

Options:
  --repo OWNER/NAME             GitHub repository (default: Harlan144/Agents4Bio)
  --tag TAG                     GitHub release tag (default: site-latest)
  --commit SHA40                Pinned 40-char commit SHA to fetch server/ files from raw.githubusercontent.com
  --source-dir DIR              Local repo checkout holding server/ files (skips remote fetch)
  --local-src DIR               Alias for --source-dir
  --root DIR                    Deployment root directory (default: <service-home>/a4b-site)
  --server-dir DIR              Directory to install deploy_site.py and unit copies (default: <service-home>/a4b-server)
  --python PATH                 Python 3.13 executable on server (default: /usr/bin/python3)
  --port PORT                   Local serve port (1024-65535, not 8091; default: 8090)
  --deploy-sha256 SHA           Expected SHA-256 of server/deploy_site.py (required for remote install)
  --deploy-script-sha256 SHA    Alias for --deploy-sha256
  --server-service-sha256 SHA   Expected SHA-256 of server/systemd/a4b-server.service (required for remote install)
  --deploy-service-sha256 SHA   Expected SHA-256 of server/systemd/a4b-deploy.service (required for remote install)
  --deploy-timer-sha256 SHA     Expected SHA-256 of server/systemd/a4b-deploy.timer (required for remote install)
  --server-lock-sha256 SHA      Expected SHA-256 of requirements/server-lock.txt (required for remote install)
  --skip-systemd                Do not invoke systemctl --user
  --skip-initial-deploy         Enable timer/service without running deploy_site.py immediately
  -h, --help                    Show this help
EOF
}

require_arg() {
  if [[ $# -lt 2 ]]; then
    echo "Missing argument for $1" >&2
    exit 2
  fi
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --repo) require_arg "$@"; A4B_REPO="$2"; shift 2 ;;
    --tag) require_arg "$@"; A4B_TAG="$2"; shift 2 ;;
    --commit) require_arg "$@"; A4B_COMMIT="$2"; COMMIT_GIVEN=1; shift 2 ;;
    --source-dir|--local-src) require_arg "$@"; SOURCE_DIR="$2"; SOURCE_DIR_GIVEN=1; shift 2 ;;
    --root) require_arg "$@"; A4B_DEPLOY_ROOT="$2"; shift 2 ;;
    --server-dir) require_arg "$@"; A4B_SERVER_DIR="$2"; shift 2 ;;
    --python) require_arg "$@"; A4B_PYTHON="$2"; shift 2 ;;
    --port) require_arg "$@"; A4B_PORT="$2"; shift 2 ;;
    --deploy-sha256|--deploy-script-sha256) require_arg "$@"; A4B_DEPLOY_SCRIPT_SHA256="$2"; shift 2 ;;
    --server-service-sha256) require_arg "$@"; A4B_SERVER_SERVICE_SHA256="$2"; shift 2 ;;
    --deploy-service-sha256) require_arg "$@"; A4B_DEPLOY_SERVICE_SHA256="$2"; shift 2 ;;
    --deploy-timer-sha256) require_arg "$@"; A4B_DEPLOY_TIMER_SHA256="$2"; shift 2 ;;
    --server-lock-sha256) require_arg "$@"; A4B_SERVER_LOCK_SHA256="$2"; shift 2 ;;
    --skip-systemd) SKIP_SYSTEMD=1; shift ;;
    --skip-initial-deploy) SKIP_INITIAL_DEPLOY=1; shift ;;
    -h|--help) usage; exit 0 ;;
    *) echo "Unknown option: $1" >&2; usage >&2; exit 2 ;;
  esac
done

for path_val in "$A4B_DEPLOY_ROOT" "$A4B_SERVER_DIR" "$A4B_PYTHON" "$SOURCE_DIR"; do
  if [[ "$path_val" == *$'\n'* || "$path_val" == *$'\r'* ]]; then
    echo "Control character in path argument" >&2
    exit 1
  fi
done

if [[ ! "$A4B_REPO" =~ ^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$ ]] || [[ "$A4B_REPO" == *".."* ]]; then
  echo "Invalid --repo: $A4B_REPO" >&2
  exit 1
fi
if [[ ! "$A4B_TAG" =~ ^[A-Za-z0-9._-]+$ ]] || [[ "$A4B_TAG" == *".."* ]]; then
  echo "Invalid --tag: $A4B_TAG" >&2
  exit 1
fi
if [[ ! -x "$A4B_PYTHON" ]]; then
  echo "Python interpreter not executable: $A4B_PYTHON" >&2
  exit 1
fi
if [[ ! "$A4B_PORT" =~ ^[1-9][0-9]*$ ]] || (( A4B_PORT < 1024 || A4B_PORT > 65535 || A4B_PORT == SMOKE_PORT )); then
  echo "Invalid --port (must be integer 1024..65535, not ${SMOKE_PORT}): $A4B_PORT" >&2
  exit 1
fi

if [[ "$SOURCE_DIR_GIVEN" -eq 1 && "$COMMIT_GIVEN" -eq 1 ]]; then
  echo "Cannot combine --source-dir with --commit" >&2
  exit 1
fi
if [[ "$SOURCE_DIR_GIVEN" -eq 1 && -z "$SOURCE_DIR" ]]; then
  echo "Empty path for --source-dir" >&2
  exit 1
fi

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
if [[ -z "$SOURCE_DIR" && -z "$A4B_COMMIT" && -f "${SCRIPT_DIR}/deploy_site.py" ]]; then
  SOURCE_DIR="$(cd -- "${SCRIPT_DIR}/.." && pwd)"
fi

if [[ -z "$SOURCE_DIR" ]]; then
  if [[ ! "$A4B_COMMIT" =~ ^[0-9a-f]{40}$ ]]; then
    echo "Must provide --commit <40-hex-sha> or --source-dir when installing remotely" >&2
    exit 1
  fi
  for sha_pair in \
    "deploy_site.py:${A4B_DEPLOY_SCRIPT_SHA256}" \
    "a4b-server.service:${A4B_SERVER_SERVICE_SHA256}" \
    "a4b-deploy.service:${A4B_DEPLOY_SERVICE_SHA256}" \
    "a4b-deploy.timer:${A4B_DEPLOY_TIMER_SHA256}" \
    "server-lock.txt:${A4B_SERVER_LOCK_SHA256}"; do
    label="${sha_pair%%:*}"
    sha_val="${sha_pair#*:}"
    if [[ ! "$sha_val" =~ ^[0-9a-f]{64}$ ]]; then
      echo "Remote install requires 64-hex SHA-256 flag for ${label}" >&2
      exit 1
    fi
  done
else
  for sha_val in \
    "$A4B_DEPLOY_SCRIPT_SHA256" \
    "$A4B_SERVER_SERVICE_SHA256" \
    "$A4B_DEPLOY_SERVICE_SHA256" \
    "$A4B_DEPLOY_TIMER_SHA256" \
    "$A4B_SERVER_LOCK_SHA256"; do
    if [[ -n "$sha_val" && ! "$sha_val" =~ ^[0-9a-f]{64}$ ]]; then
      echo "Invalid expected SHA-256: $sha_val" >&2
      exit 1
    fi
  done
fi

if ! "$A4B_PYTHON" -I -c "import venv, ensurepip; assert ensurepip.version()" >/dev/null 2>&1; then
  echo "Python at ${A4B_PYTHON} lacks venv/ensurepip support (on Debian, install python3-venv / python3.13-venv)." >&2
  exit 1
fi

port_check_out="$("$A4B_PYTHON" -I -c '
import http.client, json, socket, sys
serve_port = int(sys.argv[1])
smoke_port = int(sys.argv[2])

def is_listening(port: int) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=1.0):
            return True
    except ConnectionRefusedError:
        pass
    except OSError:
        return True
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind(("127.0.0.1", port))
        return False
    except OSError:
        return True
    finally:
        sock.close()

if is_listening(smoke_port):
    print(f"smoke_busy:{smoke_port}")
    sys.exit(1)

if not is_listening(serve_port):
    print("free")
    sys.exit(0)

conn = None
try:
    conn = http.client.HTTPConnection("127.0.0.1", serve_port, timeout=2.0)
    conn.request("GET", "/health")
    resp = conn.getresponse()
    body = resp.read(65536)
    if resp.status != 200:
        print(f"serve_busy_http:{resp.status}")
        sys.exit(1)
    doc = json.loads(body.decode("utf-8"))
    req_keys = {"status", "build_commit", "built_at", "counts", "deployed_at", "last_deploy_result", "last_deploy_at"}
    if (
        not isinstance(doc, dict)
        or not req_keys.issubset(doc.keys())
        or doc.get("status") != "ok"
        or not isinstance(doc.get("build_commit"), str)
        or not doc["build_commit"]
        or not isinstance(doc.get("counts"), dict)
        or (doc.get("last_deploy_result") is not None and not isinstance(doc.get("last_deploy_result"), str))
    ):
        print("serve_busy_schema")
        sys.exit(1)
except Exception:
    print("serve_busy_health")
    sys.exit(1)
finally:
    if conn is not None:
        conn.close()

print("ours_health_ok")
' "$A4B_PORT" "$SMOKE_PORT" 2>&1)" || {
  echo "Port preflight failed (${port_check_out:-no output}): 127.0.0.1:${A4B_PORT} or 127.0.0.1:${SMOKE_PORT} is already in use." >&2
  exit 1
}

if [[ "$port_check_out" == "ours_health_ok" ]]; then
  export XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}"
  if ! systemctl --user is-active --quiet a4b-server.service >/dev/null 2>&1; then
    echo "Port 127.0.0.1:${A4B_PORT} is already in use and a4b-server.service is not active." >&2
    exit 1
  fi
elif [[ "$port_check_out" != "free" ]]; then
  echo "Unexpected port preflight output: ${port_check_out}" >&2
  exit 1
fi

verify_sha256() {
  local file_path="$1"
  local expected_sha="$2"
  if [[ ! "$expected_sha" =~ ^[0-9a-f]{64}$ ]]; then
    echo "Missing or invalid expected SHA-256: $expected_sha" >&2
    exit 1
  fi
  echo "${expected_sha}  ${file_path}" | sha256sum -c --status
}

fetch_pinned_file() {
  local rel_path="$1"
  local dest_path="$2"
  local expected_sha="$3"
  local tmp_file
  tmp_file="$(mktemp "${dest_path}.tmp.XXXXXX")"
  _INSTALL_TMP_FILES+=("$tmp_file")

  if [[ -n "$SOURCE_DIR" ]]; then
    local src_file="${SOURCE_DIR}/${rel_path}"
    if [[ ! -f "$src_file" || -L "$src_file" ]]; then
      echo "Missing or invalid source file: $src_file" >&2
      exit 1
    fi
    if [[ -z "$expected_sha" ]]; then
      expected_sha="$(sha256sum "$src_file" | awk '{print $1}')"
    fi
    cp -- "$src_file" "$tmp_file"
  else
    local url="https://raw.githubusercontent.com/${A4B_REPO}/${A4B_COMMIT}/${rel_path}"
    if command -v curl >/dev/null 2>&1; then
      curl --fail --silent --show-error --location --proto '=https' --tlsv1.2 "$url" -o "$tmp_file"
    else
      "$A4B_PYTHON" -I - "$url" "$tmp_file" <<'PYEOF'
import sys, urllib.request
url, dest = sys.argv[1], sys.argv[2]
if not url.startswith("https://raw.githubusercontent.com/"):
    raise SystemExit("Refusing unexpected URL")
with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "Python-urllib/3"}), timeout=30) as resp:
    data = resp.read(2 * 1024 * 1024)
with open(dest, "wb") as fh:
    fh.write(data)
PYEOF
    fi
  fi

  if [[ ! -s "$tmp_file" ]]; then
    echo "Empty file for ${rel_path}" >&2
    exit 1
  fi
  verify_sha256 "$tmp_file" "$expected_sha"
  mv -f -- "$tmp_file" "$dest_path"
}

CONFIG_BASE="${USER_HOME}/.config"
SYSTEMD_USER_DIR="${CONFIG_BASE}/systemd/user"
A4B_CONFIG_DIR="${CONFIG_BASE}/a4b"
ENV_FILE="${A4B_CONFIG_DIR}/deploy.env"
if [[ -L "$ENV_FILE" ]]; then
  echo "Refusing to overwrite symlink: $ENV_FILE" >&2
  exit 1
fi

umask 0077
mkdir -p -- "$A4B_DEPLOY_ROOT" "${A4B_DEPLOY_ROOT}/releases" \
  "${A4B_SERVER_DIR}/server/systemd" "$SYSTEMD_USER_DIR" "$A4B_CONFIG_DIR"

fetch_pinned_file "server/deploy_site.py" "${A4B_SERVER_DIR}/server/deploy_site.py" "$A4B_DEPLOY_SCRIPT_SHA256"
chmod 0755 "${A4B_SERVER_DIR}/server/deploy_site.py"

fetch_pinned_file "requirements/server-lock.txt" "${A4B_SERVER_DIR}/server-lock.txt" "$A4B_SERVER_LOCK_SHA256"
chmod 0644 "${A4B_SERVER_DIR}/server-lock.txt"

fetch_pinned_file "server/systemd/a4b-deploy.service" "${A4B_SERVER_DIR}/server/systemd/a4b-deploy.service" "$A4B_DEPLOY_SERVICE_SHA256"
fetch_pinned_file "server/systemd/a4b-deploy.timer" "${A4B_SERVER_DIR}/server/systemd/a4b-deploy.timer" "$A4B_DEPLOY_TIMER_SHA256"
fetch_pinned_file "server/systemd/a4b-server.service" "${A4B_SERVER_DIR}/server/systemd/a4b-server.service" "$A4B_SERVER_SERVICE_SHA256"
chmod 0644 "${A4B_SERVER_DIR}/server/systemd/a4b-deploy.service" \
  "${A4B_SERVER_DIR}/server/systemd/a4b-deploy.timer" \
  "${A4B_SERVER_DIR}/server/systemd/a4b-server.service"

install -m 0644 -- "${A4B_SERVER_DIR}/server/systemd/a4b-deploy.service" "${SYSTEMD_USER_DIR}/a4b-deploy.service"
install -m 0644 -- "${A4B_SERVER_DIR}/server/systemd/a4b-deploy.timer" "${SYSTEMD_USER_DIR}/a4b-deploy.timer"
install -m 0644 -- "${A4B_SERVER_DIR}/server/systemd/a4b-server.service" "${SYSTEMD_USER_DIR}/a4b-server.service"

ENV_TMP="$(mktemp "${ENV_FILE}.tmp.XXXXXX")"
_INSTALL_TMP_FILES+=("$ENV_TMP")
cat >"$ENV_TMP" <<EOF
A4B_REPO=${A4B_REPO}
A4B_TAG=${A4B_TAG}
A4B_DEPLOY_ROOT=${A4B_DEPLOY_ROOT}
A4B_DEPLOY_SCRIPT=${A4B_SERVER_DIR}/server/deploy_site.py
A4B_PINNED_LOCK=${A4B_SERVER_DIR}/server-lock.txt
A4B_PYTHON=${A4B_PYTHON}
A4B_HOST=127.0.0.1
A4B_PORT=${A4B_PORT}
A4B_LIMIT_CONCURRENCY=64
EOF
chmod 0600 "$ENV_TMP"
mv -f -- "$ENV_TMP" "$ENV_FILE"

if [[ "$SKIP_SYSTEMD" -eq 0 ]]; then
  # Under `sudo -iu`, XDG_RUNTIME_DIR may be unset; set it for the lingered user manager.
  export XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}"
  systemctl --user daemon-reload
  systemctl --user enable a4b-server.service
  if [[ "$SKIP_INITIAL_DEPLOY" -eq 0 ]]; then
    "$A4B_PYTHON" -I "${A4B_SERVER_DIR}/server/deploy_site.py" \
      --repo "$A4B_REPO" \
      --tag "$A4B_TAG" \
      --root "$A4B_DEPLOY_ROOT" \
      --python "$A4B_PYTHON" \
      --serve-port "$A4B_PORT" \
      --smoke-port "$SMOKE_PORT" \
      --pinned-lock "${A4B_SERVER_DIR}/server-lock.txt"
  fi
  systemctl --user enable --now a4b-deploy.timer
fi

if [[ "$A4B_PORT" -ne 8090 ]]; then
  echo "Reminder: --port ${A4B_PORT} differs from default 8090; update nginx proxy_pass to http://127.0.0.1:${A4B_PORT} in agents4bio-staging.conf / agents4bio-apex.conf."
fi

echo "Installed a4b-server and a4b-deploy into ${A4B_SERVER_DIR} (root=${A4B_DEPLOY_ROOT})."

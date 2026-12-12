# Helpers for the website add-on to the rebuilt Rocky API.
here=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)
src=$(cd "$here/../.." && pwd -P)
app=/opt/rocky-website
die() { echo "STOP: $*" >&2; exit 1; }

public_id() {
    local value
    value=$(sed -n "s/^$1=//p" "$here/microsoft.public")
    [[ $value =~ ^[[:xdigit:]]{8}-[[:xdigit:]]{4}-[[:xdigit:]]{4}-[[:xdigit:]]{4}-[[:xdigit:]]{12}$ ]] ||
        die "Missing or invalid $1."
    printf '%s\n' "$value"
}

frontend_config() {
    local backend=$1 existing=$2 session name value
    if [[ -f $existing ]]; then
        session=$(sed -n 's/^ROCKY_SESSION_SECRET=//p' "$existing")
    else
        session=$(openssl rand -hex 32)
    fi
    [[ $session =~ ^[a-f0-9]{64}$ ]] || die "Invalid session secret."
    printf 'ROCKY_SESSION_SECRET=%s\n' "$session"
    for name in ROCKY_HIDDEN_API_KEY_SECRET ROCKY_INTERNAL_PROXY_SECRET; do
        value=$(sed -n "s/^$name=//p" "$backend")
        [[ $value =~ ^[a-f0-9]{64}$ && $value != "$session" ]] || die "Invalid $name."
        printf '%s=%s\n' "$name" "$value"
    done
    for name in PUBLIC_MICROSOFT_CLIENT_ID PUBLIC_MICROSOFT_TENANT_ID; do
        value=$(public_id "$name")
        printf '%s=%s\n' "$name" "$value"
    done
    cat <<'ENV'
HOST=127.0.0.1
PORT=8000
ORIGIN=https://rocky.cs.kent.edu
BODY_SIZE_LIMIT=10M
PUBLIC_APP_ENV=production
PUBLIC_ENABLE_MICROSOFT_OAUTH=true
PUBLIC_API_BASE_URL=http://127.0.0.1:5001
ROCKY_CHAT_API_URL=http://127.0.0.1:5003/v1/responses
ROCKY_PUBLIC_MODEL=qwen4-35b-a3b
ROCKY_ENABLE_STREAMING=true
ROCKY_OLLAMA_HEALTH_URL=http://131.123.236.138:11434/api/tags
ENV
}

render_service() {
    local unit=$1 user=$2 work=$3
    sed -e "s|{{ROCKY_APP_DIR}}|$app|g" -e "s|{{ROCKY_USER}}|$user|g" \
        -e "s|{{ROCKY_GROUP}}|$user|g" \
        -e '/^\[Service\]/a DynamicUser=yes\nNoNewPrivileges=yes\nPrivateTmp=yes\nProtectHome=yes\nProtectSystem=strict\nUMask=0077\nRestartPreventExitStatus=200' \
        "$src/deploy/systemd/$unit.service.example" >"$work/$unit.service"
    if [[ $unit == rocky-frontend ]]; then
        # Node never receives the database URI or the bridge token.
        sed -i '\|^EnvironmentFile=/etc/rocky/backend.env$|d' "$work/$unit.service"
    else
        # Reuse the working, read-only API environment without pip installs.
        sed -i "s|^ExecStart=$app/.venv/bin/gunicorn |ExecStart=/opt/rocky-chat-api/.venv/bin/gunicorn --no-control-socket |" "$work/$unit.service"
    fi
    if grep -Fq '{{' "$work/$unit.service"; then die "Incomplete $unit unit."; fi
}

http() {
    curl --noproxy '*' --silent --connect-timeout 3 --max-time 10 "$@"
}

expect_status() {
    local code
    code=$(http -o /dev/null -w '%{http_code}' "$2") || return 1
    [[ $code == "$1" ]] || { echo "Expected $1 from $2; got $code." >&2; return 1; }
}

api_ready() {
    http -f http://127.0.0.1:5003/ready |
        python3 -c 'import json,sys
r=json.load(sys.stdin)
sys.exit(not (r["ok"] and r["models"]["public"]=="qwen4-35b-a3b" and r["capabilities"]["supports_streaming"]))'
}

check_health() {
    # A 503 contains the failing service names. curl -f would discard that JSON.
    http -S -w '\n%{http_code}' "$1/api/server-health?refresh=1" | python3 -c '
import json, sys
body, _, status = sys.stdin.read().rpartition("\n")
try:
    health = json.loads(body)
except ValueError:
    sys.exit(f"Website health returned empty or invalid JSON (HTTP {status}).")
if not isinstance(health, dict):
    sys.exit(f"Unexpected website health response (HTTP {status}).")
if status != "200" or health.get("ok") is not True:
    services = health.get("services")
    failed = [s.get("name") for s in services if isinstance(s, dict) and not s.get("ok")] if isinstance(services, list) else []
    names = ", ".join(n for n in failed if n in ("web", "backend", "granite", "chat-api", "ollama"))
    sys.exit(f"Website health failed (HTTP {status}): " + (names or "unknown service"))
'
}

check_site() {
    local url=$1
    expect_status 303 "$url/" &&
        http -f "$url/login" | grep -F 'Sign in to Rocky' >/dev/null &&
        expect_status 200 "$url/ksu_horizontal_blue.png" &&
        expect_status 303 "$url/login/preview" &&
        expect_status 401 "$url/api/backend/courses" &&
        expect_status 401 "$url/api/chat/capabilities" &&
        check_health "$url"
}

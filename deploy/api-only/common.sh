# Helpers for install-rocky.sh. Nothing here runs on Granite.
set -euo pipefail
umask 077
export PATH=/usr/sbin:/usr/bin:/sbin:/bin
unset PYTHONHOME PYTHONPATH
here=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)
src=$(cd "$here/../.." && pwd -P)
conf=/etc/rocky
model=qwen4:35b-a3b-q4_K_M
granite_ip=131.123.236.138
ollama=http://$granite_ip:11434
app=/opt/rocky-chat-api
envfile=$conf/backend.env
bridge_env=$conf/granite.env
die() { echo "STOP: $*" >&2; exit 1; }

mode=${1:-install}
[[ $# -eq 0 || ( $# -eq 1 && $mode == --check ) ]] || die "Usage: bash $0 [--check]"

preflight() {
    [[ $(hostname -s) == rocky ]] || die "This installer is for Rocky only."
    grep -Fq ' 131.123.236.137/' <<<"$(ip -o -4 addr show scope global)" || die "Check Rocky's IP before installing."
    [[ $(dpkg --print-architecture) == amd64 ]] || die "Expected Ubuntu amd64."
    # shellcheck disable=SC1091
    . /etc/os-release
    [[ $ID == ubuntu && $VERSION_CODENAME == resolute ]] || die "Expected Ubuntu 26.04."
    grep -qw avx /proc/cpuinfo || die "MongoDB requires AVX."
    local file service account dir
    for file in "$here"/{rocky-chat-api.txt,api_admin.py,api-site.awk} \
                "$src"/{api-rocky/api,rocky_common/reasoning,rocky-backend/backend/validation}.py \
                "$src"/{granite-llm-server/app/main,run-test/integration/deployment_smoke}.py \
                "$src/deploy/nginx/rocky.cs.kent.edu.conf"; do
        [[ -s $file ]] || die "Missing $file."
    done
    grep -Fxq "EnvironmentFile=$envfile" "$src/deploy/systemd/rocky-chat-api.service.example" || die "Check API template."
    grep -Fxq "EnvironmentFile=$bridge_env" "$src/deploy/systemd/rocky-granite.service.example" || die "Check bridge template."
    if [[ ! -f $app/.api-only-v1 ]]; then
        [[ -z $(ss -Hlnt '( sport = :5002 or sport = :5003 or sport = :27017 )') ]] || die "A required port is in use."
        for service in rocky-chat-api rocky-granite mongod; do
            [[ $(systemctl show -p LoadState --value "$service.service") == not-found ]] || die "Review existing $service service."
        done
        for account in rocky-api rocky-bridge; do
            if id "$account" &>/dev/null; then die "Account $account already exists; review it first."; fi
        done
    fi
    curl --noproxy '*' -fsS --max-time 10 "$ollama/api/tags" |
        python3 -c 'import json,sys
digest="2590105c1e3ff8b0af8a47323af2ad954b1d4d547ff93b56ec765f9967d397cd"
sys.exit(not any(m.get("name")==sys.argv[1] and m.get("digest")==digest for m in json.load(sys.stdin)["models"]))' "$model" ||
        die "Cannot verify the expected Qwen 4 model on Granite."
    curl --noproxy '*' -fsS --max-time 10 -H 'Content-Type: application/json' \
        -d "{\"model\":\"$model\"}" "$ollama/api/show" |
        python3 -c 'import json,sys; sys.exit(not {"completion","vision","thinking","tools"}.issubset(json.load(sys.stdin)["capabilities"]))' ||
        die "Cannot verify expected model capabilities."
    if [[ $mode == --check ]]; then
        for dir in "$app/granite-llm-server" "$app/rocky-backend"; do
            if [[ -d $dir && $(stat -c %a "$dir") == 700 ]]; then
                echo "Needs repair: $dir is root-only. The sudo install will restore service access."
            fi
        done
        echo "Preflight OK: Rocky, local bridge templates and Granite Qwen 4 (no changes)."
        exit 0
    fi
}

begin() {
    local account=rocky-api path
    [[ $EUID == 0 && -n ${SUDO_USER:-} && $SUDO_USER != root ]] || die "Run using sudo from your normal SSH account."
    exec 9>/run/rocky-chat-api-installer.lock
    flock -n 9 || die "Another installer is active."
    preflight
    work=$(mktemp -d)
    trap 'rm -r -- "$work"' EXIT
    if [[ ! -f $app/.api-only-v1 ]]; then
        for path in "$app" /etc/systemd/system/{rocky-chat-api,rocky-granite}.service "$envfile" "$bridge_env"; do
            [[ ! -e $path && ! -L $path ]] || die "Existing $path: refusing to replace an unmanaged install."
        done
        install -d -m 755 "$app"
        touch "$app/.api-only-v1"
    fi
    [[ ! -L $app && $(stat -c %u:%a "$app") == 0:755 && ! -L $app/.api-only-v1 ]] ||
        die "Check application directory ownership and permissions: $app."
    if ! id "$account" &>/dev/null; then
        useradd --system --user-group --no-create-home --home-dir "$app" --shell /usr/sbin/nologin "$account"
    fi
    [[ $(id -u "$account") != 0 && $(id -gn "$account") == "$account" ]] || die "Unexpected service identity."
    if [[ ! -d $conf ]]; then install -d -m 750 "$conf"; fi
    [[ $(stat -c %u "$conf") == 0 && ! -L $conf ]] || die "Check $conf ownership."
}

packages() (
    umask 022
    apt-get update
    DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
        ca-certificates openssl curl python3-venv "$@"
)

# With umask 077, implicitly created parents can be 0700. Name every level
# explicitly, including on retries. Never use this for secrets or data.
public_dirs() {
    local dir
    for dir in "$@"; do
        [[ ! -L $dir ]] || die "Unexpected directory symlink: $dir."
        if [[ -e $dir ]]; then
            [[ -d $dir && $(stat -c %u "$dir") == "$EUID" ]] || die "Check directory owner: $dir."
            chmod 0755 -- "$dir"
        else
            install -d -m 755 "$dir"
        fi
    done
}

install_sources() {
    local module
    public_dirs "$app/rocky-backend" "$app/granite-llm-server"
    for module in rocky_common api-rocky rocky-backend/backend granite-llm-server/app; do
        public_dirs "$app/$module"
        install -m 644 "$src/$module/"*.py "$app/$module/"
    done
}

prepare_webroot() {
    local webroot=$1
    public_dirs "$webroot" "$webroot/.well-known" "$webroot/.well-known/acme-challenge"
}

install_python() {
    install_sources
    # The bridge uses a dynamic identity. Test traversal as an unrelated,
    # unprivileged user before asking systemd to start it.
    runuser -u nobody -- test -r "$app/granite-llm-server/app/main.py" ||
        die "Bridge cannot access $app/granite-llm-server/app/main.py."
    runuser -u rocky-api -- test -r "$app/api-rocky/api.py" ||
        die "API cannot access $app/api-rocky/api.py."
    runuser -u rocky-api -- test -r "$app/rocky-backend/backend/storage.py" ||
        die "Cannot access $app/rocky-backend/backend/storage.py."
    (umask 022
     python3 -m venv "$app/.venv"
     "$app/.venv/bin/pip" --isolated install --disable-pip-version-check --no-cache-dir \
        -r "$here/rocky-chat-api.txt"
     "$app/.venv/bin/pip" check)
}

policy() {
    printf 'ROCKY_APP_ENV=production\nOLLAMA_MODEL=%s\n' "$model"
    cat <<'ENV'
ROCKY_DEFAULT_REASONING_EFFORT=medium
ROCKY_ENABLE_STREAMING=true
ROCKY_ENABLE_IMAGE_INPUT=true
ROCKY_MAX_CONTEXT_TOKENS=65536
ROCKY_MAX_OUTPUT_TOKENS=8192
ROCKY_MAX_IMAGE_OUTPUT_TOKENS=12288
ROCKY_GRANITE_MAX_CONCURRENT=1
ROCKY_GRANITE_QUEUE_CAPACITY=12
ROCKY_GRANITE_QUEUE_MAX_PER_OWNER=2
ROCKY_GRANITE_QUEUE_WAIT_SECONDS=120
ROCKY_OLLAMA_TIMEOUT_SECONDS=150
ENV
}

render_unit() {
    local svc=$1 account=rocky-api
    if [[ $svc == rocky-granite ]]; then account=rocky-bridge; fi
    sed -e "s|{{ROCKY_APP_DIR}}|$app|g" -e "s|{{ROCKY_USER}}|$account|g" \
        -e "s|{{ROCKY_GROUP}}|$account|g" -e "s|{{GRANITE_BIND_IP}}|127.0.0.1|g" \
        "$src/deploy/systemd/$svc.service.example" >"$work/service"
    if [[ $svc == rocky-granite ]]; then
        sed -i "/^\[Service\]/a DynamicUser=yes\nEnvironment=PYTHONPATH=$app\nIPAddressDeny=any\nIPAddressAllow=localhost $granite_ip" "$work/service"
        grep -Fq -- '--bind 127.0.0.1:5002 ' "$work/service" || die "Bridge must be local."
    else
        sed -i '/^\[Unit\]/a After=rocky-granite.service\nWants=rocky-granite.service' "$work/service"
        grep -Fq -- '--bind 127.0.0.1:5003 ' "$work/service" || die "API must be local."
    fi
    sed -i '/^ExecStart=/s|/gunicorn |/gunicorn --no-control-socket |
        /^\[Service\]/a NoNewPrivileges=yes\nPrivateTmp=yes\nProtectHome=yes\nProtectSystem=strict\nUMask=0077\nRestartPreventExitStatus=200' "$work/service"
    if grep -q '{{' "$work/service"; then die "Unresolved placeholder in $svc."; fi
}

install_unit() {
    local svc=$1
    render_unit "$svc"
    install -m 644 "$work/service" "/etc/systemd/system/$svc.service"
    systemctl daemon-reload
    systemctl enable "$svc"
    systemctl restart "$svc"
}

wait_ready() {
    local svc=$1 address=$2
    shift 2
    for _ in {1..20}; do
        if curl --noproxy '*' -fs --max-time 6 "$@" "$address/ready" -o "$work/ready" &&
           python3 -c 'import json,sys; r=json.load(sys.stdin); sys.exit(not (r.get("ok") and (r.get("model") or r.get("models",{}).get("inference")) == sys.argv[1]))' "$model" <"$work/ready"; then
            echo "$address/ready: Qwen 4 ready."
            return
        fi
        if [[ $(systemctl show --value -p ExecMainStatus "$svc.service") == 200 ]]; then
            die "$svc cannot enter its working directory (200/CHDIR). Check systemctl status $svc."
        fi
        sleep 2
    done
    die "$address/ready failed. Check journalctl -u rocky-granite -u rocky-chat-api on Rocky."
}

#!/usr/bin/env bash
# First install on the rebuilt Rocky host. No website and no production seed data.
set -euo pipefail
# shellcheck source=common.sh
source "$(dirname -- "$0")/common.sh"
if [[ $mode == --check ]]; then preflight; fi
begin
domain=rocky.cs.kent.edu
site=/etc/nginx/sites-enabled/rocky-api-only.conf
webroot=/var/www/rocky-acme
bridge=http://127.0.0.1:5002
py=$app/.venv/bin/python

prepare_bridge() {
    local token
    if [[ ! -f $bridge_env ]]; then
        [[ ! -e $envfile ]] || die "Restore the existing granite.env first."
        {
            policy
            printf 'OLLAMA_BASE_URL=%s\nROCKY_GRANITE_TOKEN=%s\n' "$ollama" "$(openssl rand -hex 32)"
        } >"$work/granite.env"
        install -m 600 "$work/granite.env" "$bridge_env"
    fi
    grep -Fxq "OLLAMA_BASE_URL=$ollama" "$bridge_env" || die "Unexpected Ollama endpoint."
    token=$(sed -n 's/^ROCKY_GRANITE_TOKEN=//p' "$bridge_env")
    [[ $token =~ ^[a-f0-9]{64}$ ]] || die "Invalid bridge token."
    if [[ ! -f $envfile ]]; then
        {
            policy
            printf 'ROCKY_GRANITE_TOKEN=%s\n' "$token"
            printf 'ROCKY_GRANITE_URL=%s/generate\nROCKY_GRANITE_READY_URL=%s/ready\n' "$bridge" "$bridge"
            printf 'ROCKY_INTERNAL_PROXY_SECRET=%s\n' "$(openssl rand -hex 32)"
            printf 'ROCKY_HIDDEN_API_KEY_SECRET=%s\n' "$(openssl rand -hex 32)"
            printf 'ROCKY_MONGODB_URI=mongodb://rocky_api:%s@127.0.0.1:27017/rocky_db?authSource=rocky_db\n' "$(openssl rand -hex 32)"
            cat <<'ENV'
ROCKY_DB_BACKEND=mongodb
ROCKY_DB_NAME=rocky_db
ROCKY_PUBLIC_MODEL=qwen4-35b-a3b
ROCKY_MAX_REQUEST_BYTES=10485760
ROCKY_REQUIRE_REQUEST_LOGGING=true
ROCKY_TELEMETRY_ENABLED=true
ROCKY_DEV_AUTH_BYPASS=false
ROCKY_ENABLE_DB_INSPECTOR=false
ENV
        } >"$work/backend.env"
        install -m 600 "$work/backend.env" "$envfile"
    fi
    [[ $(sed -n 's/^ROCKY_GRANITE_TOKEN=//p' "$envfile") == "$token" ]] || die "Bridge token mismatch."
    grep -Fxq "ROCKY_GRANITE_URL=$bridge/generate" "$envfile" || die "Expected the local bridge."
    grep -Fxq "ROCKY_GRANITE_READY_URL=$bridge/ready" "$envfile" || die "Expected local readiness checks."
    printf 'X-Rocky-Granite-Token: %s\n' "$token" >"$work/auth"
    install_unit rocky-granite
    wait_ready rocky-granite "$bridge" -H "@$work/auth"
    [[ $(ss -Hlnt 'sport = :5002' | awk '{print $4}') == 127.0.0.1:5002 ]] || die "Bridge must be loopback-only."
    [[ $(curl --noproxy '*' --max-time 10 -sS -o /dev/null -w '%{http_code}' "$bridge/ready") == 401 ]] ||
        die "Bridge did not reject unauthenticated access."
}

install_mongo() {
    # Preserve existing databases: only initialize a host explicitly marked by this installer.
    if [[ ! -e $app/.mongo-v1 ]]; then
        for path in /etc/mongod.conf /var/lib/mongodb /usr/bin/mongod "$conf/mongo-admin.secret" \
                    /etc/apt/sources.list.d/rocky-mongodb.list /etc/apt/keyrings/rocky-mongodb.asc; do
            [[ ! -e $path && ! -L $path ]] || die "Existing $path. Refusing to take over another MongoDB."
        done
        [[ -z $(ss -Hlnt 'sport = :27017') ]] || die "Port 27017 already in use."
        touch "$app/.mongo-v1"
    fi
    if [[ ! -f $conf/mongo-admin.secret ]]; then
        [[ ! -e $app/.mongo-configured ]] || die "Restore the original MongoDB administrator secret."
        openssl rand -hex 32 >"$work/admin"
        install -m 600 "$work/admin" "$conf/mongo-admin.secret"
    fi
    if [[ ! -f $app/.mongo-configured ]]; then
        curl -fsSL --proto '=https' --retry 2 https://pgp.mongodb.com/server-9.asc -o "$work/key.asc"
        local fpr
        fpr=$(gpg --homedir "$work" --batch --show-keys --with-colons "$work/key.asc" |
            awk -F: '$1=="pub" {primary=1} $1=="fpr" && primary {print $10; primary=0}')
        [[ $fpr == B3B42B6C39E5CDDEC0A27E3CF366D55B602E502D ]] || die "Unexpected MongoDB signing key."
        install -m 644 "$work/key.asc" /etc/apt/keyrings/rocky-mongodb.asc
        echo 'deb [arch=amd64 signed-by=/etc/apt/keyrings/rocky-mongodb.asc] https://repo.mongodb.org/apt/ubuntu resolute/mongodb-org/9.0 multiverse' >"$work/mongo.list"
        install -m 644 "$work/mongo.list" /etc/apt/sources.list.d/rocky-mongodb.list
        (umask 022; apt-get update)
        # Keep the package from starting with its unauthenticated defaults.
        systemctl mask --runtime mongod.service
        (umask 022; DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends mongodb-org-server mongodb-database-tools)
        cat >"$work/mongod.conf" <<'YAML'
storage:
  dbPath: /var/lib/mongodb
systemLog:
  destination: file
  logAppend: true
  path: /var/log/mongodb/mongod.log
net:
  bindIp: 127.0.0.1
  port: 27017
  unixDomainSocket:
    enabled: false
security:
  authorization: enabled
YAML
        install -m 644 "$work/mongod.conf" /etc/mongod.conf
        systemctl unmask --runtime mongod.service
        systemctl daemon-reload
        touch "$app/.mongo-configured"
    fi
    systemctl enable --now mongod.service
    "$py" -I "$app/api_admin.py" init-db
    [[ $(ss -Hlnt 'sport = :27017' | awk '{print $4}') == 127.0.0.1:27017 ]] ||
        die "MongoDB must listen only on 127.0.0.1:27017."
}

activate_site() {
    local file=$1
    if [[ -e $site ]]; then cp "$site" "$work/previous"; fi
    install -m 644 "$file" "$site"
    if ! nginx -t || ! systemctl reload nginx; then
        if [[ -f $work/previous ]]; then
            install -m 644 "$work/previous" "$site"
        else
            rm -- "$site"
        fi
        die "Nginx rejected the site; restored prior file."
    fi
}

install_https() {
    local cert=/etc/letsencrypt/live/$domain
    local template=$src/deploy/nginx/rocky.cs.kent.edu.conf
    prepare_webroot "$webroot"
    runuser -u www-data -- test -x "$webroot/.well-known/acme-challenge" ||
        die "Nginx cannot reach the ACME challenge directory."
    cat >"$work/http" <<'NGINX'
# Managed by Rocky API-only bootstrap v1
server {
    listen 80;
    listen [::]:80;
    server_name rocky.cs.kent.edu;
    location ^~ /.well-known/acme-challenge/ { root /var/www/rocky-acme; }
    location / { return 308 https://rocky.cs.kent.edu$request_uri; }
}
NGINX
    if [[ ! -s $cert/fullchain.pem || ! -s $cert/privkey.pem ]]; then
        activate_site "$work/http"
        echo "Certbot may ask for a renewal contact and acceptance of the subscriber agreement."
        (umask 022; certbot certonly --webroot -w "$webroot" --cert-name "$domain" -d "$domain" --keep-until-expiring)
    fi
    # Reuse the exact API locations, error handling, limits and proxy headers;
    # omit the frontend proxy and the template's blanket HTTP redirect.
    awk -f "$here/api-site.awk" "$work/http" "$template" >"$work/https"
    activate_site "$work/https"
    install -d -m 755 /etc/letsencrypt/renewal-hooks/deploy
    printf '#!/bin/sh\n/usr/sbin/nginx -t && /usr/bin/systemctl reload nginx\n' >"$work/hook"
    install -m 755 "$work/hook" /etc/letsencrypt/renewal-hooks/deploy/rocky-api
    systemctl enable --now certbot.timer
}

[[ ! -L $site ]] || die "Unexpected Nginx site symlink."
if [[ -e $site ]]; then
    grep -qx '# Managed by Rocky API-only bootstrap v1' "$site" || die "Refusing to replace $site."
fi
if [[ -e $app/.mongo-v1 && ! -s $envfile ]]; then
    die "Existing database setup: restore backend.env rather than generating new credentials."
fi
# A previous failed install may still be retrying every five seconds. Avoid
# starting the old worker halfway through replacing its code and virtualenv.
if [[ $(systemctl show --value -p ExecMainStatus rocky-granite.service) == 200 &&
      $(systemctl show --value -p WorkingDirectory rocky-granite.service) == "$app/granite-llm-server" ]]; then
    systemctl stop rocky-granite.service
fi
packages nginx certbot gnupg
install_python
install -m 644 "$here/api_admin.py" "$src/run-test/integration/deployment_smoke.py" "$app/"
prepare_bridge
install_mongo
install_unit rocky-chat-api
wait_ready rocky-chat-api http://127.0.0.1:5003
install_https
"$py" -I "$app/api_admin.py" smoke
echo "API checks passed: https://rocky.cs.kent.edu/v1 (no website installed)."

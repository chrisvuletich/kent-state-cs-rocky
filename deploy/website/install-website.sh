#!/usr/bin/env bash
# First website install on top of the API-only Rocky deployment.
set -euo pipefail
umask 077
export PATH=/usr/sbin:/usr/bin:/sbin:/bin
unset PYTHONHOME PYTHONPATH
# shellcheck source=website.sh
source "$(dirname -- "$0")/website.sh"
site=/etc/nginx/sites-enabled/rocky-api-only.conf
backend=/etc/rocky/backend.env
frontend=/etc/rocky/frontend.env
original=/etc/rocky/website-api-only.conf
public=https://rocky.cs.kent.edu
units=(rocky-backend rocky-frontend)
[[ $# == 0 || ( $# == 1 && $1 == --check ) ]] || die "Usage: bash $0 [--check]"
[[ $(hostname -s) == rocky && -f /opt/rocky-chat-api/.mongo-configured ]] || die "Expected the rebuilt Rocky API host."
[[ ! -L $site && $(stat -c %u:%a "$site") == 0:644 ]] || die "Review the active Nginx site."
if grep -Fxq '# Managed by Rocky website bootstrap v1' "$site"; then
    if ! api_ready || ! check_site "$public" || ! expect_status 401 "$public/v1/models"; then
        die "Website already installed but not healthy. Check journalctl -u rocky-frontend -u rocky-backend."
    fi
    echo "Existing website and API checks passed."
    exit 0
fi
[[ $(sha256sum "$site" | cut -d' ' -f1) == c6318d4713c92363ddf252e271374acafec725344f7c7f836ef6c349d26b8eb0 ]] ||
    die "The API-only site has changed since review. Check it before installing."
if ! api_ready || ! expect_status 401 "$public/v1/models"; then die "Existing API is not ready."; fi
[[ -x /opt/rocky-chat-api/.venv/bin/gunicorn ]] || die "Missing API Python runtime."
if [[ ! -f $app/.website-v1 ]]; then
    [[ ! -e $app && ! -L $app ]] || die "Review existing $app."
    [[ -z $(ss -Hlnt '( sport = :5001 or sport = :8000 )') ]] || die "Website ports already in use."
    for unit in "${units[@]}"; do
        [[ $(systemctl show --value -p LoadState "$unit.service") == not-found ]] || die "$unit already exists."
    done
    for user in rocky-web-ui rocky-web-api; do
        if id "$user" &>/dev/null; then die "Review existing account $user."; fi
    done
fi
for file in rocky-interface/{package.json,build/index.js,build/handler.js,build/adapter-node.js,build/server/adapter-index.js,build/server/handler.js} rocky-backend/{main.py,seed-data/seed_data.py,backend/route_handlers/auth.py} rocky_common/{course_keys,course_ids}.py rocky_tools/data_check.py manage.py run_env.py; do
    [[ -s $src/$file ]] || die "Missing $file."
done
[[ -z $(find "$src" \( -type l -o -name '.env*' -o -name node_modules -o -name .venv \) -print -quit) ]] ||
    die "Unexpected staging contents. Use an isolated release."
(cd "$src" && find deploy rocky-interface rocky-backend rocky_common rocky_tools manage.py run_env.py -type f -print0 |
    xargs -0 sha256sum | LC_ALL=C sort | cmp -s - SHA256SUMS) || die "Release file list or checksums changed."
work=$(mktemp -d)
trap 'rm -r -- "$work"' EXIT
awk -f "$here/web-site.awk" "$site" >"$work/site"
render_service rocky-backend rocky-web-api "$work"
render_service rocky-frontend rocky-web-ui "$work"
public_id PUBLIC_MICROSOFT_CLIENT_ID >/dev/null
tenant=$(public_id PUBLIC_MICROSOFT_TENANT_ID)
http -f "https://login.microsoftonline.com/$tenant/discovery/v2.0/keys" |
    python3 -c 'import json,sys;sys.exit(not json.load(sys.stdin)["keys"])' || die "Microsoft signing keys unreachable."
if [[ ${1:-} == --check ]]; then
    echo "Website preflight passed. No services or live files changed."
    exit 0
fi
[[ $EUID == 0 && -n ${SUDO_USER:-} && $SUDO_USER != root ]] || die "Run with sudo from the staging directory."
exec 9>>/run/rocky-chat-api-installer.lock
flock -n 9 || die "Another installer is active."
[[ $(stat -c %u:%a "$backend") == 0:600 && ! -L $backend ]] || die "Review backend.env."
for setting in ROCKY_APP_ENV=production ROCKY_DB_BACKEND=mongodb ROCKY_ENABLE_DB_INSPECTOR=false \
    ROCKY_DEV_AUTH_BYPASS=false ROCKY_ENABLE_STREAMING=true ROCKY_PUBLIC_MODEL=qwen4-35b-a3b; do
    grep -Fxq "$setting" "$backend" || die "Expected $setting in backend.env."
done
if [[ ! -f $app/.website-v1 ]]; then
    for path in "$frontend" "$original" /etc/systemd/system/rocky-{backend,frontend}.service; do
        [[ ! -e $path && ! -L $path ]] || die "Not replacing $path."
    done
    install -d -m 755 "$app"
    touch "$app/.website-v1"
fi
[[ ! -L $app && $(stat -c %u:%a "$app") == 0:755 && ! -L $frontend && ! -L $original ]] || die "Unexpected website paths."
if [[ ! -f $original ]]; then install -m 600 "$site" "$original"; fi
cmp -s "$site" "$original" || die "API-only configuration no longer matches the backup."
frontend_config "$backend" "$frontend" >"$work/frontend"
if [[ -e $frontend ]]; then
    cmp -s "$frontend" "$work/frontend" || die "Existing frontend settings differ. Review before changing."
else
    install -m 600 "$work/frontend" "$frontend"
fi

if [[ ! -x /usr/bin/node ]]; then
    (umask 022
     apt-get update
     DEBIAN_FRONTEND=noninteractive apt-get install -y --no-remove --no-install-recommends nodejs)
fi
/usr/bin/node -e '
    const [major, minor] = process.versions.node.split(".").map(Number);
    if (!(major === 22 && minor >= 17 || major >= 24)) process.exit(1);
' || die "Node 22.17+ (22.x) or 24+ required."

# Install only the compiled frontend, Flask sources and their shared Python modules.
# All parent directories must be traversable by the two dynamic service users.
install -m 644 "$src/manage.py" "$src/run_env.py" "$app/"
for tree in rocky-interface rocky-backend rocky_common rocky_tools; do
    while IFS= read -r -d '' dir; do
        install -d -m 755 "$app/${dir#"$src/"}"
    done < <(find "$src/$tree" -type d -print0)
    while IFS= read -r -d '' file; do
        install -m 644 "$file" "$app/${file#"$src/"}"
    done < <(find "$src/$tree" -type f -print0)
done
runuser -u nobody -- test -r "$app/rocky-interface/build/index.js"
runuser -u nobody -- test -r "$app/rocky-backend/backend/route_handlers/auth.py"
for unit in "${units[@]}"; do
    install -m 644 "$work/$unit.service" "/etc/systemd/system/$unit.service"
done
systemctl daemon-reload
systemctl enable "${units[@]}"
systemctl restart rocky-backend
systemctl restart rocky-frontend
for _ in {1..25}; do
    if http -f -o /dev/null http://127.0.0.1:5001/health && http -f -o /dev/null http://127.0.0.1:8000/login; then break; fi
    sleep 1
done
for port in 5001 8000; do
    [[ $(ss -Hlnt "sport = :$port" | awk '{print $4}') == "127.0.0.1:$port" ]] ||
        die "Expected local listener on $port. Check journalctl -u rocky-backend -u rocky-frontend."
done
http -f http://127.0.0.1:5001/health |
    python3 -c 'import json,sys;r=json.load(sys.stdin);sys.exit(not(r["ok"] and r["env"]=="production"))'
expect_status 404 http://127.0.0.1:5001/auth/preview-users
expect_status 403 http://127.0.0.1:5001/auth/session-user
check_site http://127.0.0.1:8000 || die "Website readiness failed. API-only site unchanged."
echo "Local production website checks passed."

rollback() {
    echo "Website activation failed. Restoring the original API-only site." >&2
    install -m 644 "$original" "$site"
    nginx -t && systemctl reload nginx
}
cmp -s "$site" "$original" || die "Nginx configuration changed during installation."
trap 'rollback; rm -r -- "$work"' EXIT
install -m 644 "$work/site" "$site"
nginx -t
systemctl reload nginx
for _ in {1..10}; do
    if http -f -o /dev/null "$public/login"; then break; fi
    sleep 1
done
check_site "$public" || die "Public login or service checks failed."
expect_status 401 "$public/v1/models"
[[ $(http -H 'Content-Type: application/json' -d '{}' -o /dev/null -w '%{http_code}' "$public/v1/responses") == 401 ]]
api_ready
trap 'rm -r -- "$work"' EXIT
echo "Website and API checks passed: $public/login. Verify Microsoft sign-in in a browser."

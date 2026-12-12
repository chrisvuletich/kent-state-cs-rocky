#!/usr/bin/env bash
# Exercise only the directory helpers in a temporary tree, never /opt or /etc.
set -euo pipefail
# shellcheck source=common.sh
source "$(dirname -- "$0")/common.sh"
scratch=$(mktemp -d)
trap 'rm -r -- "$scratch"' EXIT
app=$scratch/application
webroot=$scratch/acme
install -d -m 755 "$app"
touch "$app/.api-only-v1"
if [[ $EUID == 0 ]]; then chmod 755 "$scratch"; fi

check_layout() {
    local dir
    install_sources
    prepare_webroot "$webroot"
    for dir in "$app"/{granite-llm-server,granite-llm-server/app,rocky-backend,rocky-backend/backend,api-rocky,rocky_common} \
               "$webroot" "$webroot/.well-known" "$webroot/.well-known/acme-challenge"; do
        [[ $(stat -c %a "$dir") == 755 ]] || die "Incorrect permissions: $dir"
    done
    [[ $(stat -c %a "$app/.api-only-v1") == 600 && $(umask) == 0077 ]] ||
        die "Private file permissions changed."
    if [[ $EUID == 0 ]]; then
        runuser -u nobody -- test -r "$app/granite-llm-server/app/main.py"
        runuser -u nobody -- test -r "$app/rocky-backend/backend/storage.py"
        runuser -u nobody -- test -r "$app/api-rocky/api.py"
        runuser -u www-data -- test -x "$webroot/.well-known/acme-challenge"
        if runuser -u nobody -- test -r "$app/.api-only-v1"; then die "Private marker exposed."; fi
    fi
}

check_layout
echo "PASS: fresh layout"
chmod 700 "$app/granite-llm-server" "$app/rocky-backend" "$webroot" "$webroot/.well-known"
if [[ $EUID == 0 ]] && runuser -u nobody -- test -r "$app/granite-llm-server/app/main.py"; then
    die "Expected a blocked bridge before repair."
fi
check_layout
check_layout
echo "PASS: repair and repeated install"
install -d -m 700 "$scratch/private"
ln -s "$scratch/private" "$scratch/link"
if (prepare_webroot "$scratch/link") 2>/dev/null; then die "Followed a symlink."; fi
[[ $(stat -c %a "$scratch/private") == 700 ]]
echo "PASS: symlink refused"

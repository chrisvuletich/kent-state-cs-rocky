#!/usr/bin/env bash
# One-time retirement of the specific TLS bridge installed on Granite.
# No change to Ollama, Qwen, hardware metrics, shared packages or firewall.
set -euo pipefail
umask 077
export PATH=/usr/sbin:/usr/bin:/sbin:/bin LC_ALL=C
die() { echo "STOP: $*" >&2; exit 1; }
[[ $# == 1 && ( $1 == --check || $1 == --remove ) ]] || die "Specify --check or --remove."
[[ $(hostname -s) == granite ]] || die "Run only on Granite."
app=/opt/rocky-granite
unit=/etc/systemd/system/rocky-granite.service
envfile=/etc/rocky/granite.env
handoff=/home/bboggia/rocky-api-setup/bridge.handoff
if [[ $1 == --remove ]]; then
    [[ $EUID == 0 && ${SUDO_USER:-} == bboggia ]] || die "Run using sudo as bboggia."
    exec 9>>/run/rocky-granite-installer.lock
    flock -n 9 || die "Another installer is active."
fi

matches() {
    [[ ! -L $1 && $(stat -c '%U:%G:%a' "$1") == "$2" ]] || die "Unexpected metadata: $1"
}
matches "$app" root:root:755
matches "$app/.api-only-v1" root:root:600
matches "$app/bridge.crt" root:root:644
matches "$app/bridge.key" root:rocky-bridge:640
matches "$unit" root:root:644
matches "$envfile" root:root:600
[[ ! -L /etc/rocky && ! -s $app/.api-only-v1 ]] || die "Unexpected installation marker or config directory."
[[ $(sha256sum "$unit" | cut -d' ' -f1) == 8b3e00a4db4961e7ccfe4e664a2673162e9c97b08948c0e7d3d918a91c406c54 ]] ||
    die "The installed service definition has changed."
[[ $(sha256sum "$app/bridge.crt" | cut -d' ' -f1) == 291563f4117d2f83f522890aa8414e2253b5ccb8d66e6f4ae67ee315c04de999 ]] ||
    die "Unexpected certificate."
[[ $(systemctl show -p FragmentPath --value rocky-granite.service) == "$unit" &&
   -z $(systemctl show -p DropInPaths --value rocky-granite.service) ]] || die "Unexpected service override."
[[ $(getent passwd rocky-bridge) == 'rocky-bridge:x:995:987::/opt/rocky-granite:/usr/sbin/nologin' &&
   $(getent group rocky-bridge) == 'rocky-bridge:x:987:' &&
   $(id -G rocky-bridge) == 987 ]] || die "Service identity has changed."
[[ $(find "$app" -mindepth 1 -maxdepth 1 -printf '%f\n' | sort) == $'.api-only-v1\n.venv\nbridge.crt\nbridge.key\ngranite-llm-server\nrocky_common' ]] ||
    die "Unexpected application contents."
for dir in .venv granite-llm-server rocky_common; do
    [[ -d $app/$dir && ! -L $app/$dir ]] || die "Unexpected $dir."
done
if findmnt -rn -o TARGET | grep -E '^/opt/rocky-granite(/|$)' >/dev/null; then die "Unexpected mount under $app."; fi
sources=$(cd "$app" && sha256sum granite-llm-server/app/*.py rocky_common/*.py | sha256sum)
[[ ${sources%% *} == cbdf21f84da1dac2205fdcac4478c8bb6df5f84b0c7f447a17cc197c27af5520 ]] || die "Bridge code has changed."
if [[ -e $handoff || -L $handoff ]]; then matches "$handoff" bboggia:bboggia:600; fi
check_existing_services() {
    systemctl is-active --quiet ollama.service || die "Check Ollama."
    systemctl is-active --quiet granite-hardware-metrics.service || die "Check hardware metrics."
}
check_existing_services
if [[ $1 == --check ]]; then
    echo "Matched the installer-owned Granite bridge. Ollama and metrics active. No changes."
    exit 0
fi

# Only retire the temporary credential if it exactly matches this installation.
grep -Eq '^ROCKY_GRANITE_TOKEN=[0-9a-f]{64}$' "$envfile" || die "Unexpected bridge configuration."
if [[ -e $handoff ]]; then
    { sed -n 's/^ROCKY_GRANITE_TOKEN=//p' "$envfile"; cat "$app/bridge.crt"; } |
        runuser -u bboggia -- cmp -s - "$handoff" || die "Unexpected handoff contents."
    runuser -u bboggia -- rm -- "$handoff"
fi
systemctl disable --now rocky-granite.service
[[ -z $(ss -Hlnt 'sport = :5002') ]] || die "Port 5002 remains in use."
if pgrep -u 995 >/dev/null; then die "Service user still in use; review before removing."; fi
userdel rocky-bridge
if getent group rocky-bridge >/dev/null; then groupdel rocky-bridge; fi
rm -- "$unit" "$envfile"
rm -r --one-file-system -- /opt/rocky-granite
systemctl daemon-reload
check_existing_services
echo "Removed the temporary Granite bridge. Ollama and hardware metrics are still active."

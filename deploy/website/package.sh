#!/usr/bin/env bash
# Create a standalone website release from an already tested adapter-node build.
set -euo pipefail
umask 077
repo=$(cd -- "$(dirname -- "$0")/../.." && pwd -P)
cd "$repo"
[[ $# == 1 && -f $1/build/index.js && -f $1/package.json ]] ||
    { echo 'Usage: bash deploy/website/package.sh /path/to/built/rocky-interface' >&2; exit 1; }
build=$(cd "$1" && pwd -P)
node "$repo/rocky-interface/scripts/check-standalone.mjs" "$build" >&2
release=$(mktemp -d)
mkdir -p "$release/rocky-interface"
export COPYFILE_DISABLE=1
tar --format ustar --exclude='*.map' -C "$build" -cf - package.json build |
    tar -xf - -C "$release/rocky-interface"
tar --format ustar -cf - deploy/website/{install-website.sh,website.sh,web-site.awk} \
    deploy/systemd/rocky-{backend,frontend}.service.example \
    manage.py run_env.py rocky_tools/*.py rocky-backend/main.py rocky-backend/backend/*.py rocky-backend/backend/route_handlers/*.py \
    rocky-backend/seed-data/seed_data.py rocky_common/*.py | tar -xf - -C "$release"
# Extract only the two public registration IDs. Never ship a local .env.
awk -F= '/^PUBLIC_MICROSOFT_(CLIENT|TENANT)_ID=/ && NF==2 && length($2)==36 && $2 ~ /^[a-fA-F0-9-]+$/ {print}' \
    .env >"$release/deploy/website/microsoft.public"
[[ $(wc -l <"$release/deploy/website/microsoft.public") -eq 2 ]] ||
    { echo 'Check the public Microsoft client and tenant IDs.' >&2; exit 1; }
cd "$release"
[[ -z $(find . \( -type l -o -name '.env*' -o -name node_modules -o -name .venv \) -print -quit) ]] ||
    { echo 'Unexpected release contents.' >&2; exit 1; }
find deploy rocky-interface rocky-backend rocky_common rocky_tools manage.py run_env.py -type f -print0 |
    xargs -0 shasum -a 256 | LC_ALL=C sort >SHA256SUMS
printf '%s\n' "$release"

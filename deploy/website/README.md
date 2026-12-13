# Add the website to the rebuilt Rocky host

Use this installer only after the [API-only bootstrap](../api-only/README.md)
is healthy. It expects the reviewed Nginx site from that installer and will
stop on unrelated changes. It does not change Granite, restart the chat API,
create a new database, load sample users or grant administrator privileges.

## Prepare a release

1. Use Node.js 22.17+ (22.x) or 24+ and run `npm ci` in a clean copy of
   the reviewed frontend with its lockfile. Check dependency
   advisories **including build dependencies** before releasing. SvelteKit and
   parts of its dependency tree are bundled into the Node server.
2. Run the frontend unit tests, type checks and production build. Use the Kent
   Microsoft **public** client and tenant IDs and temporary, independent random
   secrets for local verification. Never use Rocky's production secrets locally.
   Run `npm run test:standalone` to check signed-in Chat, Help and Dashboard
   rendering with only `package.json` and `build/`. Packaging repeats this check.
   If a future build needs external Node packages, revise the
   packaging first. Do not deploy a Mac's `node_modules`.
3. At the repository root, run
   `bash deploy/website/package.sh /absolute/path/to/built/rocky-interface`.
   This prints an isolated release directory. Only the two public registration
   IDs come from the root `.env`. The backend imports the seeding module on
   startup but the package contains **no** sample database files.
4. Transfer that directory's contents (including `SHA256SUMS`) over SSH to a
   new private staging directory on Rocky. Check the manifest digest against
   the local copy and run `bash deploy/website/install-website.sh --check`
   from the staging directory. This is a host preflight, not a security review
   or an authenticated sign-in test.

The package includes manage.py, run_env.py and rocky_tools. Run the
[backend release checks](../../run-test/backend-baseline.md) from the trusted
candidate before activation, using the Rocky Python environment and protected
backend settings. Existing installations need a coordinated API and backend
upgrade; the first-install script only checks health if the site already exists.
Do not restart old API workers against new credential records.

## Activate a reviewed release

After the dependency review and host preflight pass, run
`sudo bash deploy/website/install-website.sh` from the staging directory.
Root access is needed to install Ubuntu Node.js, create the two systemd
services, generate the session secret and reload Nginx. The backend reuses the
API Python runtime and MongoDB configuration. Only the proxy and hidden-key
secrets are shared with the Node service via root-only `/etc/rocky/frontend.env`.

The public handoff changes the HTTPS fallback in the **existing** site, not
the exact API routes or certificate renewal location. On a failed cutover,
the installer attempts to restore the original site from
`/etc/rocky/website-api-only.conf`. Check `sudo nginx -t` and
`sudo journalctl -u rocky-frontend -u rocky-backend -n 50 --no-pager`
before retrying. Do not run the API-only bootstrap over the active website.

After activation, verify a Kent Microsoft login with the registered redirect
`https://rocky.cs.kent.edu/login`, chat, an image, a follow-up and course access.
The rebuilt database does not restore prior roles. Verify the instructor's
signed-in identity before separately authorizing any administrator assignment.

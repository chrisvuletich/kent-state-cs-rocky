# Rocky API only: fresh install

Rocky (Ubuntu 26.04, 131.123.236.137) runs Nginx, the authenticated API,
the inference queue/bridge and MongoDB. Granite continues to run the existing
Ollama model `qwen4:35b-a3b-q4_K_M` and its separate hardware metrics service.
There is no website, seed data, anonymous access, firewall change or secret
transfer between hosts. This is a first-install script, not an upgrade tool.

**Network prerequisite:** Public requests use HTTPS. The bridge connects to
Granite's existing `http://131.123.236.138:11434` over plain HTTP. Student keys
stay on Rocky, but model inputs (including images) and outputs cross this link.
Before student use, confirm with Kent IT that the network path is protected,
approved for this data and restricted to authorized hosts. Otherwise arrange
protected transport first. Do not open port 11434 or 5002 to students.

## Run from your Mac, in order

The commands assume each private staging directory is named `rocky-api-setup`
in your SSH home directory and the reviewed source files in their original
relative paths. Keep SSH host-key checking enabled. Do not share credentials.

1. Check the Rocky host, templates and installed model without making changes.

   ```sh
   ssh bboggia@rocky.cs.kent.edu 'cd rocky-api-setup && bash deploy/api-only/install-rocky.sh --check'
   ```

2. Install on Rocky. Review Certbot's terms and enter a renewal contact if
   prompted. Stop if you do not see **API checks passed**.

   ```sh
   ssh -t bboggia@rocky.cs.kent.edu 'cd rocky-api-setup && sudo bash deploy/api-only/install-rocky.sh'
   ```

3. **One-time cleanup only** for the earlier TLS bridge installed on Granite.
   Skip this on a clean Granite server. The check validates the exact unit,
   certificate, source hashes and service account. Removal also checks the
   staged handoff against the root-only configuration if present. It deletes
   that handoff, the dedicated account, unit, `/opt/rocky-granite` and
   `/etc/rocky/granite.env`. It leaves the existing metrics service, Ollama,
   model files, shared packages and other configuration alone.

   ```sh
   ssh bboggia@granite.cs.kent.edu 'cd rocky-api-setup && bash deploy/api-only/remove-granite-bridge.sh --check'
   ssh -t bboggia@granite.cs.kent.edu 'cd rocky-api-setup && sudo bash deploy/api-only/remove-granite-bridge.sh --remove'
   ```

Rocky generates a fresh token locally and verifies the authenticated bridge
on `127.0.0.1:5002` before installing MongoDB. It uses MongoDB's official
signed 9.0 Ubuntu repository, authenticated local MongoDB, a dedicated read/write
application account restricted to `rocky_db`, and a separate user administrator.
It does not drop data or import any old credentials. The only public API routes
are `GET /v1/models` and `POST /v1/responses`; `/` returning 404 is intentional.

The successful last line is **API checks passed**. The smoke test checks missing
credentials, model discovery, text, SSE, an image, rate limit headers and audit
records. It revokes its own short-lived credential even on failure. It does not
issue real student keys. To repeat just those checks on Rocky:

```sh
sudo /opt/rocky-chat-api/.venv/bin/python -I /opt/rocky-chat-api/api_admin.py smoke
```

## Issue a new key on Rocky

Use an interactive, private terminal. Substitute a positive course ID, course
name, instructor address, and one verified student's address. This enrolls that
student and creates the course on first use. Use the same ID, name and instructor
for the rest of that class. Never run this against sample addresses.

```sh
sudo /opt/rocky-chat-api/.venv/bin/python -I /opt/rocky-chat-api/api_admin.py \
  issue 1 "Course name" instructor@kent.edu student@kent.edu
```

Deliver the key through a private approved channel. MongoDB stores only its hash;
the command refuses to rotate existing keys or modify unrelated courses. The API
base is `https://rocky.cs.kent.edu/v1` and the model is `qwen4-35b-a3b`.
Plan off-host [database backups](../README.md#mongodb-backup-and-recovery)
before inviting students. These scripts do not schedule or export backups.

## If a check fails

- For a bridge startup error `200/CHDIR` or a preflight warning about root-only
  code directories, rerun **step 2 on Rocky only** with the updated scripts.
  The installer repairs the code and ACME challenge paths, checks access as
  unprivileged users, and reuses existing credentials. Do not recursively
  change permissions under `/opt` or `/etc/rocky`.
- On Rocky: `sudo journalctl -u rocky-granite -u rocky-chat-api -u mongod -n 40 --no-pager`.
  Both services use `/opt/rocky-chat-api`. Protect `/etc/rocky/backend.env`,
  `/etc/rocky/granite.env` and `/etc/rocky/mongo-admin.secret`. Keep the
  database, bridge and API workers loopback-only.
- If the model check fails, confirm Ollama is running on Granite and check
  Rocky's existing access to it. No new service is needed on Granite.
- Public HTTPS needs Rocky DNS pointing here, inbound TCP 443, and TCP 80 for
  Let's Encrypt HTTP validation. Do not disable verification if ACME is blocked.
  Resolve the network/certificate issue, then rerun the Rocky command. The
  installer keeps its original credentials. Do not delete the state markers.
- When adding the website, adapt the same Nginx site rather than enabling two
  sites for this hostname. Keep the ACME location and API protection intact.

For maintainers: run `bash deploy/api-only/test-permissions.sh` on Linux from
the staged tree or repository to check fresh and interrupted directory setup
in a temporary folder. An isolated root container also tests traversal as
`nobody` and `www-data`. No live services or credentials are needed.

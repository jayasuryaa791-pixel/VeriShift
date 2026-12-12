# VeriShift deployment runbook (layout B)

One Linux VM runs everything:

```
Internet ──► :80/:443  nginx "web" container (Docker Compose, host networking)
                         ├─ Basic Auth, TLS (Let's Encrypt, ACME webroot), rate limits, security headers
                         ├─ serves the built frontend
                         └─ /api ──► 127.0.0.1:8000  verishift-backend.service (systemd, uvicorn, 1 worker)
                                                        ├─ SQLite + artifacts under /var/lib/verishift
                                                        └─ /run/docker.sock ──► runner containers
                                                             (verishift-cobol:dev, verishift-python:dev)
verishift-backup.timer ──► nightly backup to /var/backups/verishift
```

| Path | What | Owner, mode |
|---|---|---|
| `/opt/verishift` | git clone of the repository (a tagged or reviewed commit) | root, read-only for the service |
| `/opt/verishift/venv` | Python virtualenv, `backend/requirements.txt` | root |
| `/etc/verishift/verishift.env` | backend settings and the Gemini key (template `deploy/verishift.env.example`) | `root:verishift` 0640 |
| `/etc/verishift/web.env` | proxy settings, no secrets (template `deploy/web.env.example`) | root 0644 |
| `/etc/verishift/htpasswd` | Basic Auth users (bcrypt) | `root:101` 0640 (101 = nginx worker in the container) |
| `/var/lib/verishift/data` | `verishift.db`, its `.lock.db` and journal | verishift 0750 (created by systemd) |
| `/var/lib/verishift/artifacts` | uploads, inputs, code snapshots, runner evidence | verishift 0750 (created by systemd) |
| `/var/backups/verishift` | backups | root 0700 |
| `/etc/letsencrypt`, `/var/www/certbot` | certificates, ACME webroot | root, written by certbot |

All commands below run as root (`sudo -i`) unless stated otherwise.

> **Security:** the backend's access to the Docker daemon is **root-equivalent** on this VM. Run nothing else as
> `verishift`, give it no login shell, password or sudo, and never expose the Docker daemon over TCP. The backend
> listens on 127.0.0.1 only; everything reaches it through the proxy, which requires a login.

---

## 1. VM prerequisites

- Ubuntu 24.04 LTS, x86_64, a persistent disk for `/var/lib/verishift` and `/var/backups/verishift`.
- A DNS name pointing at the VM (A record, plus AAAA only if you add IPv6 `listen` lines to the nginx template,
  which listens on IPv4 only).
- Inbound ports 22, 80, 443 open in the cloud firewall. Nothing else.

```sh
apt-get update && apt-get -y upgrade
apt-get install -y git python3.12-venv docker.io docker-compose-v2 apache2-utils certbot sqlite3 unattended-upgrades
systemctl enable --now docker
docker compose version          # Compose v2 is required

ufw default deny incoming && ufw default allow outgoing
ufw allow OpenSSH && ufw allow 80/tcp && ufw allow 443/tcp
ufw enable
```

The web container uses host networking and publishes no Docker ports, so ufw rules apply to it (Docker-published
ports would bypass ufw). Port 8000 is bound to 127.0.0.1 and is not reachable from outside.

## 2. Service account

```sh
useradd --system --user-group --home-dir /var/lib/verishift --no-create-home --shell /usr/sbin/nologin verishift
```

Do **not** add it to the `docker` group permanently: the unit grants that group to the service process only
(`SupplementaryGroups=docker`).

## 3. Install the backend

```sh
git clone <repository-url> /opt/verishift
git -C /opt/verishift checkout <reviewed-commit-or-tag>
python3.12 -m venv /opt/verishift/venv
/opt/verishift/venv/bin/pip install -r /opt/verishift/backend/requirements.txt

# Runner images, digest-pinned from sandbox/images.lock.json (same images as sandbox/scripts/build_images.py)
cd /opt/verishift && docker compose build cobol python-runner

install -d -m 0750 -o root -g verishift /etc/verishift
install -m 0640 -o root -g verishift /opt/verishift/deploy/verishift.env.example /etc/verishift/verishift.env
editor /etc/verishift/verishift.env      # GEMINI_API_KEY, GEMINI_MODEL; keep the absolute paths
```

Never create `/opt/verishift/.env` on the VM: the backend would read it for any setting not in the environment.
All settings belong in `/etc/verishift/verishift.env`.

```sh
install -m 0644 /opt/verishift/deploy/systemd/verishift-backend.service /etc/systemd/system/
systemd-analyze verify /etc/systemd/system/verishift-backend.service
systemctl daemon-reload
systemctl enable --now verishift-backend
curl -s http://127.0.0.1:8000/healthz            # {"status":"ok"}
journalctl -u verishift-backend -n 50
```

## 4. Web proxy and TLS

```sh
# Basic Auth users (repeat without -c for more users). Use long random passwords.
htpasswd -B -c /etc/verishift/htpasswd <user>
chown root:101 /etc/verishift/htpasswd && chmod 0640 /etc/verishift/htpasswd

install -m 0644 /opt/verishift/deploy/web.env.example /etc/verishift/web.env
editor /etc/verishift/web.env                    # VERISHIFT_DOMAIN=<your domain>
install -d -m 0755 /etc/letsencrypt /var/www/certbot

cd /opt/verishift
alias vsweb='docker compose --env-file /etc/verishift/web.env --profile proxy'
vsweb build web
```

**First certificate** (no certificate exists yet, so start in bootstrap mode: port 80 serves only the ACME webroot):

```sh
VERISHIFT_TLS_MODE=acme-bootstrap vsweb up -d web     # shell value overrides web.env
certbot certonly --webroot -w /var/www/certbot -d <your domain> --email <ops address> --agree-tos --no-eff-email
vsweb up -d --force-recreate web                      # back to tls mode from web.env
```

**Renewal:** the certbot package's timer runs `certbot renew` twice a day and reuses the webroot. Install the
hook that reloads nginx after a renewal, then test:

```sh
install -m 0755 /opt/verishift/deploy/certbot/verishift-nginx-reload.sh \
    /etc/letsencrypt/renewal-hooks/deploy/verishift-nginx-reload.sh
certbot renew --dry-run
```

**Checks:**

```sh
curl -sI http://<domain>/ | head -1                   # 301 to https
curl -sI https://<domain>/ | head -1                  # 401 without a login
curl -s -u <user> https://<domain>/ -o /dev/null -w '%{http_code}\n'   # 200
vsweb ps                                              # web: healthy
```

After changing `/etc/verishift/htpasswd`, run `vsweb up -d --force-recreate web`: the file is bind-mounted by
inode, and a tool that replaces the file would otherwise leave nginx reading the old one.

Rate limits (per client IP, `deploy/nginx/conf/http.conf`): `POST /api/runs` 6/min burst 2; `POST …/verify` and
`PUT …/code` together 12/min burst 4. Excess requests get HTTP 429. Counters reset when nginx restarts.

## 5. Backups

Nightly online backup of the SQLite database (SQLite backup API, consistent while the backend runs) and the whole
artifact directory, with checksums, an integrity check and 14-backup retention. Details:
`deploy/backup/verishift_backup.py`.

```sh
install -d -m 0700 -o root -g root /var/backups/verishift
install -m 0644 /opt/verishift/deploy/systemd/verishift-backup.service /etc/systemd/system/
install -m 0644 /opt/verishift/deploy/systemd/verishift-backup.timer /etc/systemd/system/
systemd-analyze verify /etc/systemd/system/verishift-backup.service
systemctl daemon-reload
systemctl enable --now verishift-backup.timer
systemctl start verishift-backup && journalctl -u verishift-backup -n 20   # first backup now
```

```sh
VSB='/opt/verishift/venv/bin/python /opt/verishift/deploy/backup/verishift_backup.py'
$VSB list --dest /var/backups/verishift
$VSB verify /var/backups/verishift/verishift-<timestamp>
systemctl list-timers verishift-backup.timer
```

**Off-VM copies are required:** `/var/backups/verishift` is on the same VM. Pull the backups from another machine
so the VM holds no credentials for the backup store, for example nightly on the backup host:

```sh
rsync -a --delete root@<vm>:/var/backups/verishift/ /srv/backups/verishift/
```

Keep the off-VM copies longer than 14 days if you need a longer history. Backups contain uploaded source code
and run evidence; protect them like the VM itself. They never contain `/etc/verishift` (the Gemini key,
passwords): keep those in your secret store.

### Restore

The restore refuses to run while the backend is up (it takes the backend's own instance lock), verifies the backup
first, and keeps the current data as `*.pre-restore-<timestamp>` instead of deleting it.

```sh
systemctl stop verishift-backup.timer
systemctl stop verishift-backend
$VSB --env-file /etc/verishift/verishift.env restore /var/backups/verishift/verishift-<timestamp>        # plan only
$VSB --env-file /etc/verishift/verishift.env restore /var/backups/verishift/verishift-<timestamp> --yes
systemctl start verishift-backend
curl -s http://127.0.0.1:8000/healthz && journalctl -u verishift-backend -n 50
systemctl start verishift-backup.timer
# once the restored system is confirmed good:
rm -r /var/lib/verishift/data/*.pre-restore-* /var/lib/verishift/artifacts.pre-restore-*
```

- Restore to the same `DATABASE_URL` and `ARTIFACTS_DIR` the backup was taken from: the database stores absolute
  artifact paths. The tool refuses a path change unless given `--allow-path-change`.
- The manifest records the code commit (`list` shows it). Run code at least as new as that commit; the backend
  upgrades an older database schema on start, but older code is not guaranteed to work with a newer database.
- Runs that were in progress when the backup was taken come back as failed (startup recovery).
- Practise the restore on a test VM after setup and periodically (restore, start, open a recent run).

## 6. Upgrade

Restarting the backend fails runs that are in progress: upgrade at a quiet time.

```sh
cd /opt/verishift
git rev-parse HEAD                                   # note the current commit for rollback
docker tag verishift-web:prod verishift-web:rollback  # keep the current web image
systemctl start verishift-backup                     # pre-upgrade backup (returns when done)
git fetch && git checkout <new-reviewed-commit-or-tag>
git diff --stat <old>..HEAD                          # decide what must be rebuilt
/opt/verishift/venv/bin/pip install -r backend/requirements.txt
docker compose build cobol python-runner             # if sandbox/ changed
vsweb build web && vsweb up -d web                   # if frontend/ or deploy/nginx/ changed
# if deploy/systemd/ changed: install the units again, systemd-analyze verify, systemctl daemon-reload
systemctl restart verishift-backend
curl -s http://127.0.0.1:8000/healthz && journalctl -u verishift-backend -n 50
```

Then sign in through the browser and open an existing run.

## 7. Rollback

**Code only** (the usual case):

```sh
cd /opt/verishift && git checkout <previous-commit>
/opt/verishift/venv/bin/pip install -r backend/requirements.txt
docker compose build cobol python-runner             # if sandbox/ differed
docker tag verishift-web:rollback verishift-web:prod && vsweb up -d --force-recreate web   # if the web image changed
systemctl restart verishift-backend
```

**Code and data:** if the new version changed data in a way the old version cannot use, restore the pre-upgrade
backup (section 5) after rolling the code back. Everything done since that backup is lost; keep the
`*.pre-restore-*` copies until you are sure.

## 8. Operations

| Task | Command |
|---|---|
| Backend logs | `journalctl -u verishift-backend -f` |
| Proxy logs (rotated, 5 × 10 MB) | `vsweb logs -f web` |
| Backup logs | `journalctl -u verishift-backup` |
| Status | `systemctl status verishift-backend verishift-backup.timer`, `vsweb ps` |
| Leftover runner containers | `systemctl restart verishift-backend` (cleans them on stop and start) |
| Add or remove a user | `htpasswd -B /etc/verishift/htpasswd <user>` / `htpasswd -D …`, then `vsweb up -d --force-recreate web` |
| Rotate the Gemini key | edit `/etc/verishift/verishift.env`, `systemctl restart verishift-backend` |
| Base image updates | change the digests in `frontend/Dockerfile` / `sandbox/images.lock.json` in the repository (reviewed), then upgrade (section 6) |

`/healthz` only shows that the API process answers; it does not check the database or Docker.

## 9. First start on the VM: checks still open

These could not be done on the Windows development machine; do them once on the VM and record the results.

1. `systemd-analyze verify` on all three units, and a real start of each. If the Docker CLI fails with
   "operation not permitted", the backend's `SystemCallFilter=@system-service` is the first thing to loosen.
2. Docker integration tests under the service account, with the service's umask:
   ```sh
   cd /opt/verishift
   systemd-run --wait --pty --uid=verishift --gid=verishift -p SupplementaryGroups=docker -p UMask=0022 \
       -p WorkingDirectory=/opt/verishift -E HOME=/tmp -E PYTHONDONTWRITEBYTECODE=1 \
       /opt/verishift/venv/bin/python -m pytest -q -rs -p no:cacheprovider sandbox/tests/integration
   ```
3. The unit suite on the VM's Python 3.12: the same command with `-m "not integration"` instead of the path.
4. The proxy checks in section 4, including a burst of `POST /api/runs` returning 429, real client addresses in
   `vsweb logs web`, and `certbot renew --dry-run`.
5. One backup, `verify`, and a restore drill on a test VM.

# Security Hardening — proton-faces

Penetration test + hardening pass for proton-faces, scoped for a public-VPS
deployment behind Traefik (Coolify). The threat model assumed here:

- The app is internet-discoverable (URL shared in a public GitHub repo).
- The `demo` admin credentials are shared in the repo (deliberately).
- An attacker with `docker compose logs` access can read the demo password.
- A container restart does NOT clear `/data` — the SQLite index and
  thumbnails persist across restarts.
- Co-tenant risk: 14 other apps share the same VPS via Coolify.

> **Reading this file.** §1–§10 are dated reports: they describe the code as it
> was at each pass, and their `file:line` anchors predate the split of
> `api.py` into `app/src/api_routes_*.py` and of the SPA's inline script into
> `app/src/static/app.js`. Route handlers named `api.py:<name>` below now live
> in the matching `api_routes_*.py` module. §11 records later regressions and
> fixes. For the invariants that must hold today, see `AGENTS.md` §6.

Verdict: **safe for internet exposure after applying the changes in §3**.
Without those changes, the app leaks operational config and lets anonymous
users fetch full-resolution Proton photos if they know a UID.

---

## 1. Layer-by-layer verdict

| Layer | Verdict | Notes |
|---|---|---|
| Docker (compose.yml) | ✅ OK | `cap_drop: ALL`, `no-new-privileges`, UID 1000, internal-only bridge network. The bridge requires `BRIDGE_TOKEN` on every route but `/health` and fails closed without it (A-04, see §11); it is also unreachable from outside compose. |
| Database (SQLite) | ✅ OK | All queries parameterized; WAL + 30 s busy_timeout. |
| Bridge (Bun/TS) | ✅ OK | Range parsing fallback to 200 is benign; uids are validated (`isValidUid`, `[A-Za-z0-9_-]{1,128}`) before they touch filesystem paths, temp filenames, or response headers, and request bodies are capped. |
| Indexer / FFmpeg | ✅ OK | Subprocess args are array-form; no `shell=True`. |
| FastAPI auth (app/src/auth.py) | ⚠️ → ✅ with this PR | Bearer tokens with bcrypt cost 12; pre-fix, the four binary endpoints (`/thumb /full /cover /crop`) were world-readable for any UID. Post-fix, they require either a bearer token OR a short-lived signed URL when `DEMO_ALLOW_PUBLIC_THUMBS=0`. |
| Admin endpoints | ⚠️ → ✅ with this PR | Pre-fix, `/api/admin/backup*` returned the full SQLite VACUUM dump on demand. Post-fix, `DEMO_DISABLE_BACKUPS=1` returns 404 — flipped on by `DEMO_HARDENING_MODE=1`. |
| Front-end (XSS surface) | ✅ OK | All user-controlled strings flow through `esc()`; verified across `cardHtml`, `personCardHtml`, and the admin/status modals. |
| Status endpoint (config disclosure) | ⚠️ → ✅ with this PR | Pre-fix, `/api/status` returned `sync_interval`, `workers`, `face_sim_threshold`, `photos_dir` to anonymous callers. Post-fix, the `config` block requires a valid bearer token. |
| VPS / SSH | ⚠️ → operator action | `PasswordAuthentication yes` is enabled at the server level. fail2ban is not installed. See §3 (operator checklist). |
| Traefik (VPS reverse proxy) | ⚠️ → ✅ with this PR | Pre-fix, no `securityHeaders` middleware. Post-fix, `protonface-security.yaml` in `/data/coolify/proxy/dynamic/` injects HSTS, CSP, X-Frame-Options, X-Content-Type-Options, Referrer-Policy, and a `pf-ratelimit` middleware for `/api/auth/login`. |
| Demo mode quirks | ⚠️ → ✅ with this PR | `ensure_default_admin()` logged the demo password at WARN. Post-fix, `DEMO_LOGIN_LOGS` defaults to OFF, the password itself is never logged, and a loud startup warning fires when the default password is used without hardening. |

---

## 2. Findings

| ID | Severity | Title | Location |
|---|---|---|---|
| F-01 | Critical | `/thumb /full /cover /crop` world-readable by suffix whitelist | `app/src/auth.py:97` (pre-fix) |
| F-02 | Critical | No security headers (HSTS / CSP / XFO / XCTO / RP) | Traefik dynamic config (pre-fix) |
| F-03 | High | `/api/status` leaks operational config to anonymous callers | `app/src/api.py:496` (pre-fix) |
| F-04 | High | No login rate-limit (bcrypt cost 12 ≈ 4 attempts/sec/CPU; brute-force feasible) | Traefik dynamic config (pre-fix) |
| F-05 | High | `/api/admin/backup*` returns full SQLite snapshot containing every user + embedding + photo UID | `app/src/api.py:1568` (pre-fix) |
| F-06 | High | `ensure_default_admin()` logs plaintext demo password at WARN | `app/src/demo.py:239-244` (pre-fix) |
| F-07 | Medium | `purge_expired_tokens()` defined but never called on a schedule — DB bloat | `app/src/store.py:1200`, `app/src/main.py` (pre-fix) |
| F-08 | Medium | Refresh-token not revoked on logout (only the access token is) | `app/src/auth.py:api_logout` — **fixed** (see §3, FP-1 PR) |
| F-09 | Medium | `/api/search/face` accepts arbitrary `UploadFile` with no size cap (CPU DoS) | `app/src/api.py:1283` (pre-fix) |
| F-10 | Medium | `_face_similarity` iterates ALL face embeddings O(N) per request (CPU DoS) | `app/src/api.py:1358` (pre-fix) |
| F-11 | Low | Refresh token does not rotate on `/api/auth/refresh` (long-lived theft window) | `app/src/auth.py:refresh` |
| F-12 | Low | Bridge `/photo/{uid}/full` Range parser fallback to 200 on malformed input | `bridge/src/bridge.ts` |
| F-13 | Operator | `PasswordAuthentication yes` on the VPS sshd_config | VPS `/etc/ssh/sshd_config` |
| F-14 | Operator | fail2ban not installed on the VPS | VPS |

---

## 3. Fix matrix

### Applied in this PR (`feat/signed-url-thumb-full-cover-crop`)

**Server (`app/src/auth.py`):**

- `make_signed_token(path, ttl)` / `verify_signed_token(path, sig, exp)` —
  HMAC-SHA256 over `path|exp` keyed by `SIGNING_SECRET` (explicit secret
  required outside DEMO_MODE — startup fails closed if unset; DEMO_MODE may
  fall back to a per-boot random secret with a WARN log). `exp` is quantized
  UP to the next hour boundary (never earlier than `now + ttl`), so URLs stay
  byte-identical within an hour and the binary endpoints'
  `Cache-Control: private, max-age=31536000, immutable` headers actually get
  used — a fresh `?sig=&exp=` per page load would otherwise re-download every
  thumbnail (see perf: signed-URL exp churn). `verify_signed_token` is
  unchanged: it checks `exp > now` and the HMAC.
- `signed_or_token(request)` — accepts EITHER a valid signed URL OR a bearer
  token. Used by the four binary endpoints.
- `_hardening_overrides(key, default)` — resolves the demo feature flags
  with `DEMO_HARDENING_MODE` as the master switch.
- `allow_public_thumbs()`, `demo_disable_admin_user_management()`,
  `demo_disable_backups()`, `demo_login_logs()`, `demo_hardening_mode()` —
  one getter per flag, all gated by the hardening override.
- `require_user` updated: when `DEMO_ALLOW_PUBLIC_THUMBS=0`, the binary
  endpoints short-circuit on a valid signed URL before falling through to
  the bearer-token check.

**Server (`app/src/api.py`):**

- `POST /api/sign` — issues signed URLs for a list of binary-endpoint paths.
  Requires bearer. Default TTL 300 s; min 30 s, max 1 h. `ttl` is a minimum
  lifetime floor — the returned `exp` is the next hour boundary (up to ~1 h),
  matching how `_sign_if_needed` uses the tokens on the server side.
- `_sign_if_needed(url)` — wraps every `thumb_url` / `cover_url` / `crop_url`
  in API responses when prod mode is on, so `<img src=...>` works without
  any front-end refactor.
- `/api/photos/{uid}/{thumb,full}` — gated by `signed_or_token`.
- `/api/people/{id}/cover` — gated by `signed_or_token`.
- `/api/faces/{id}/crop` — gated by `signed_or_token`.
- `/api/status` — config block hidden from anonymous callers and from the optional monitoring token (`STATUS_TOKEN`).
- `/api/admin/backup`, `/api/admin/backups`, `/api/admin/backups/{name}`,
  `/api/admin/backups/prune` — return 404 when `DEMO_DISABLE_BACKUPS=1`.
- `/api/admin/users`, `POST /api/admin/users`, `PATCH/DELETE /api/admin/users/{id}`,
  `POST /api/admin/users/{id}/logout` — return 404 when
  `demo_disable_admin_user_management()` is True (closes #35: the flag was
  defined but had no callers). Self-service routes (`/api/auth/me`,
  `/api/auth/logout`) remain accessible so an admin who's already logged in
  can still inspect or end their own session.

**Server (`app/src/demo.py`):**

- `ensure_default_admin()` — password log gated by `demo_login_logs()`. When
  `DEMO_HARDENING_MODE=1`, the WARN line is replaced with a "hidden" message.

**Server (`app/src/main.py`):**

- `_start_token_janitor()` — daemon thread that calls
  `store.purge_expired_tokens()` hourly.

**Server (`app/src/config.py`):**

- `demo_hardening_mode()` — aggregate switch. Returns True when
  `DEMO_HARDENING_MODE=1` OR when running in `DEMO_MODE` (default-on for
  the demo profile so a fresh deploy is safe by default).

**Front-end (`app/src/static/index.html`):**

- `_signPaths(paths)` — POSTs to `/api/sign` and returns a `{path: signedUrl}`
  map. Falls back to `{}` on failure (demo mode uses the original paths).
- `openLightbox()` — calls `_signPaths(["/api/photos/{uid}/full"])`.
- `openDetail()` — calls `_signPaths(["/api/photos/{uid}/thumb"])` for the
  detail-modal preview and `["/api/photos/{uid}/full"]` for video.

**Local-only verification file (`compose.demo-prod-test.yml`):**

- Override that sets `DEMO_ALLOW_PUBLIC_THUMBS=0` for local prod-mode
  testing. NOT used in deployment.

### Applied on the VPS (`ssh <user>@<your-vps-hostname>`)

- `/data/coolify/proxy/dynamic/protonface-security.yaml`:
  - `pf-security` middleware: HSTS (2y, includeSubDomains, preload),
    frameDeny, contentTypeNosniff, referrerPolicy=no-referrer,
    CSP `default-src 'self'; img-src 'self' data: blob:; …`.
  - `pf-ratelimit` middleware: 5 rpm avg, burst 10, on `/api/auth/login`.
- File is picked up by Traefik's file provider via `--providers.file.watch=true`
  — **no Traefik restart needed**. Verified via `tail /data/coolify/proxy/traefik.log`:
  no errors.

### Applied in this PR (`feat/refresh-token-http-only-cookie`)

**FP-1 — refresh token moved out of XSS-exfiltratable localStorage into an
HttpOnly cookie** (`app/src/api.py`, `app/src/config.py`,
`app/src/static/index.html`):

- `POST /api/auth/login` and `POST /api/auth/refresh` now set the refresh
  token as the `pf_refresh` cookie: `HttpOnly`, `SameSite=Strict`,
  `Path=/`, `Max-Age=AUTH_REFRESH_TTL`, and `Secure` when
  `AUTH_COOKIE_SECURE=1` (default `0` so local `http://` testing and the
  demo keep working; the `app` compose service sets it behind TLS).
- The refresh token is **still returned in the JSON body** for
  backwards-compatibility with API consumers and
  `scripts/verify-hardening.sh`; the cookie is the primary channel for the
  browser SPA.
- `POST /api/auth/refresh` reads the token from the cookie first, falling
  back to the `{refresh_token}` body field. Rotation (P-02) is unchanged:
  the old refresh token is revoked before a new pair is minted, and the new
  token is re-set as the cookie.
- The SPA (`index.html`) no longer stores `refresh_token` in `localStorage`
  (`pf.auth` holds only `access_token` + `user`), sends `credentials:
  "include"` on every auth fetch so the cookie round-trips, and refreshes
  with an empty body.
- `__Host-` prefix deliberately NOT used: it requires the `Secure` flag,
  which would break the default local-http path. `SameSite=Strict` +
  HttpOnly closes the XSS-exfiltration vector. There is no custom anti-CSRF
  header: every state-changing route requires the `Authorization: Bearer`
  access token, which a cross-site request cannot attach, and the cookie is
  only read by `/api/auth/refresh` and `/api/auth/logout`, where
  `SameSite=Strict` keeps it off cross-site requests.

**F-08 — logout now revokes the refresh token too**
(`app/src/api.py:api_logout`):

- `POST /api/auth/logout` revokes the bearer access token AND the refresh
  token from the `pf_refresh` cookie, then clears the cookie. A logout ends
  the whole session, not just the access token.

**Tests (`tests/test_api.py::TestAuthEndpoints`):**

- `test_login_sets_http_only_cookie` — cookie carries `HttpOnly`,
  `SameSite=Strict`, `Path=/`, and the body still returns `refresh_token`.
- `test_login_cookie_secure_when_flag_on` / `test_login_cookie_not_secure_by_default`
  — `AUTH_COOKIE_SECURE` toggles the `Secure` flag.
- `test_refresh_rotates` — refresh via cookie (empty body) rotates and
  re-sets the cookie; the old token is revoked.
- `test_logout_clears_cookie_and_revokes_refresh` — logout clears the
  cookie and revokes the live refresh token.

### Operator checklist (you apply on the VPS)

```bash
# --- F-13: lock down ssh ---
sudo tee /etc/ssh/sshd_config.d/99-hardening.conf <<'EOF'
PasswordAuthentication no
ChallengeResponseAuthentication no
PermitRootLogin prohibit-password
MaxAuthTries 3
LoginGraceTime 30
ClientAliveInterval 300
ClientAliveCountMax 2
EOF
sudo sshd -t && sudo systemctl reload ssh

# --- F-14: install + enable fail2ban ---
sudo apt-get update && sudo apt-get install -y fail2ban
sudo tee /etc/fail2ban/jail.local <<'EOF'
[DEFAULT]
bantime = 1h
findtime = 10m
maxretry = 5

[sshd]
enabled = true
port = ssh
filter = sshd
logpath = /var/log/auth.log
EOF
sudo systemctl enable --now fail2ban
sudo fail2ban-client status sshd

# --- Traefik middleware: already dropped at
# /data/coolify/proxy/dynamic/protonface-security.yaml. ---
# Attach to the proton-faces router via Coolify's labels:
#   traefik.http.routers.<your-router>.middlewares: pf-security,pf-ratelimit
# (when you create the new Coolify resource for proton-faces)

# --- Let's Encrypt: already provisioned by Traefik ACME HTTP-01 ---
sudo docker exec coolify-proxy wget -qO- http://127.0.0.1:8082/api/overview || true
# (the metrics endpoint requires --api.insecure=true to query from outside
# the container; ignore if it fails — the cert chain is visible from the
# public hostname.)

# --- Optional: harden the Ubuntu user ---
# ubuntu is in the docker group; that lets any compromise spawn privileged
# containers. Create a separate deploy user instead:
sudo useradd -m -s /bin/bash deploy
sudo usermod -aG docker deploy
# then deploy your proton-faces stack from `deploy`, not from `ubuntu`.
```

---

## 4. Coolify deployment recipe (protonface.mornati.ovh)

When you create the new Coolify resource:

- **Type:** Docker Compose
- **Source:** `ghcr.io/mmornati/proton-faces-app:latest` (and the bridge image
  if not using demo mode). For the public demo, the demo profile is enough:
  `ghcr.io/mmornati/proton-faces-app:latest` with `DEMO_MODE=1`.
- **FQDN:** `protonface.mornati.ovh`
- **Port:** `8080` (internal only — Coolify/Traefik publish 80/443).
- **Volumes:** bind `/data/coolify/applications/protonface` (or your
  preferred path) to `/data` inside the container, owned by UID 1000.
- **Environment:**
  - `DEMO_MODE=1`
  - `DEMO_HARDENING_MODE=1`         ← master switch (safe defaults)
  - `DEMO_ADMIN_PASSWORD=<your-strong-password>`
  - `SIGNING_SECRET=<random 64 hex chars>` (run `openssl rand -hex 32`)
  - `PORT=8080`
  - `LOG_LEVEL=INFO`
- **Docker labels (Traefik routing):**
  ```
  traefik.enable=true
  traefik.http.routers.protonface.entrypoints=https
  traefik.http.routers.protonface.rule=Host(`protonface.mornati.ovh`)
  traefik.http.routers.protonface.tls=true
  traefik.http.routers.protonface.tls.certresolver=letsencrypt
  traefik.http.routers.protonface.middlewares=pf-security
  # Apply pf-ratelimit only on the login route via a second router:
  traefik.http.routers.protonface-login.entrypoints=https
  traefik.http.routers.protonface-login.rule=Host(`protonface.mornati.ovh`) && PathPrefix(`/api/auth/login`)
  traefik.http.routers.protonface-login.tls=true
  traefik.http.routers.protonface-login.tls.certresolver=letsencrypt
  traefik.http.routers.protonface-login.middlewares=pf-ratelimit
  traefik.http.services.protonface.loadbalancer.server.port=8080
  ```

(If Coolify's UI doesn't surface middleware-on-router in the form, use
"Custom Labels" in the resource settings.)

---

## 5. Verification

```bash
BASE=https://protonface.mornati.ovh \
  ./scripts/verify-hardening.sh
```

Expected output:

```
=== Reachability ===                     PASS
=== Traefik security headers ===         5 PASS
=== /api/status config redaction ===     PASS (anon hides config)
=== Auth round-trip ===                  PASS
=== /api/status config visibility ===    PASS (authed shows config)
=== Signed URL flow ===                  2 PASS
=== Signed URL tamper detection ===      PASS
=== Login rate-limit ===                 PASS (≥1 429 in burst of 12)
=== Summary ===
  passed: 12+
  failed: 0
```

Run against `http://localhost:8080` for local smoke; the security-header
checks fail locally because Traefik isn't in front. The behavior checks
(signed URL, status redaction, auth round-trip) all pass locally.

---

## 6. Threat-model boundaries (what's still open)

These are NOT in scope for this hardening pass but worth noting:

1. **Photo UID entropy.** The `/thumb /full /cover /crop` signed-URL gate
   raises the bar but does not eliminate the UID-guessing vector entirely.
   If an attacker knows a UID, a signed URL is valid until the next hour
   boundary — up to ~60 minutes, so a captured URL is effectively shareable
   for up to an hour. That is the same risk class as the old 5-minute TTL
   for a self-hosted app; the hour-bucket quantization exists to keep
   browser caches effective, not to widen the exposure: the URL is still
   unguessable without knowledge of `SIGNING_SECRET`. Mitigation: keep the
   lifetime floor short (default 300 s) and ensure UIDs are 128-bit random
   (currently sourced from the Proton SDK; verified random).
2. **Bridge container compromise.** Every bridge route except `/health`
   requires the shared `BRIDGE_TOKEN` (A-04; at the time of this pass the
   bridge had no auth). A caller holding the token can read every photo via
   `/photo/{uid}/full`, and the `app` and `indexer` containers both hold
   it. The bridge is reachable only on the internal compose network.
   Mitigation: keep `proton-bridge` service WITHOUT a `ports:` directive in
   compose (already the case) and keep `BRIDGE_TOKEN` out of logs.
3. **Proton session file.** `credentials/auth-session.json` (the
   `AUTH_SESSION_MOUNT` bind mount, visible only inside the bridge at
   `/data/auth-session.json`) contains the live Proton Drive session
   credentials. Keep it a single-file bind mount with `chmod 600` on the
   host; it is not on the shared `data` volume (issue #32).
4. **`ubuntu` user in `docker` group.** Any compromise of `ubuntu` (e.g.
   via SSH brute-force before fail2ban kicks in) escalates to root via
   `docker run --privileged`. Mitigation: deploy from a dedicated
   `deploy` user (see §3 operator checklist).
5. **Cloudflare in front.** Optional. If you put Cloudflare in front of
   Traefik, set the Traefik `ipStrategy.depth` to 1 and trust
   `CF-Connecting-IP` for rate-limiting. Not needed for the demo.

---

## 7. Known gaps (tracked in #112)

The full remediation backlog (83 findings, #29–#111) is tracked in
[#112](https://github.com/mmornati/proton-faces/issues/112). The items below
are the ones still open as of this document; everything else in the backlog
has landed and is reflected in the sections above.

| ID | Gap | Effort |
|---|---|---|
| FP-3 | `_face_similarity` per-user-per-minute counter | M |
| FP-5 | Admin audit log table | M |

---

## 8. Deployment notes (Coolify + Traefik + Cloudflare)

### Multi-domain on a single Coolify / Traefik setup

The VPS runs a single `coolify-proxy` container (Traefik v3.6) on ports
80/443. Each service is a Docker container attached to the `coolify` network
with its own `Host(\`...\`)` rule. There is **no domain limit**: every
service just declares its hostname in a Traefik label and Traefik + ACME
issue a per-hostname Let's Encrypt cert.

Examples of hostnames already served by this proxy on the same VPS
(verified live):

- `coolify.example.com` — Coolify UI
- `blog.example.com` — blog
- `analytics.example.com` — analytics
- `ollama.example.com`, `api.example.com`, `play.example.com`, etc.
- `protonface.mornati.ovh` — this app (newly added)

Each is a separate Docker container with its own Traefik labels. They
share the `coolify` Docker network but do **not** see each other's ports
unless explicitly configured.

### Cloudflare in front (Universal SSL)

The app's domain is proxied through Cloudflare. Cloudflare handles the
public TLS certificate (Universal SSL covers the domain and its
wildcard via Google Trust Services). When Cloudflare forwards a
request to the origin it expects a valid HTTPS response. If the origin
cert is invalid, Cloudflare returns **HTTP 526 "Invalid SSL certificate"**.

For Traefik + ACME to issue a valid cert for `protonface.mornati.ovh`:

1. **DNS A record** must point `protonface.mornati.ovh → <VPS-IP>` and
   resolve *before* Traefik attempts the ACME challenge.
2. **Cloudflare proxy mode** must be **enabled** (orange cloud on) OR
   **disabled** (grey cloud). Either works; what matters is that when
   Cloudflare is enabled, the SSL/TLS mode determines how Cloudflare
   treats the origin cert:
   - **Full (Strict)** — Cloudflare rejects any origin cert that isn't
     signed by a CA in its trust store. With Let's Encrypt on the origin
     this works.
   - **Full** — Cloudflare accepts any origin cert (including the
     default Traefik self-signed cert).
   - **Flexible** — Cloudflare uses plain HTTP to the origin (no TLS).
     Not recommended; loses end-to-end confidentiality between
     Cloudflare and the origin.
3. **Traefik must retry ACME** — if Traefik attempted the challenge
   before DNS was ready, the cert won't be issued until the next
   renewal test (up to ~6 h). To force a fresh attempt:

   ```bash
   ssh <user>@<your-vps-hostname>
   sudo docker restart coolify-proxy
   sudo tail -f /data/coolify/proxy/traefik.log
   # look for: INF Server responded with a certificate. domains=protonface.mornati.ovh
   ```

### Troubleshooting 526

If `https://protonface.mornati.ovh` returns 526 even after DNS is set:

```bash
# 1. Confirm DNS resolves to your VPS
dig +short protonface.mornati.ovh @8.8.8.8
# 2. Force Traefik to retry ACME
ssh <user>@<your-vps-hostname> 'sudo docker restart coolify-proxy && sleep 10 && sudo tail -20 /data/coolify/proxy/traefik.log'
# 3. Verify the cert was issued
ssh <user>@<your-vps-hostname> 'sudo cat /data/coolify/proxy/acme.json | python3 -c "import json,sys;d=json.loads(sys.stdin.read());[print(c[\"domain\"][\"main\"]) for c in d[\"letsencrypt\"][\"Certificates\"]]"'
# Should list: protonface.mornati.ovh
# 4. Verify the cert serves correctly
echo | openssl s_client -servername protonface.mornati.ovh -connect protonface.mornati.ovh:443 2>/dev/null | openssl x509 -noout -subject -issuer
# Should show: subject=CN=protonface.mornati.ovh, issuer=... Let's Encrypt ...
```

If the cert is issued but Cloudflare still 526s, the Cloudflare SSL
mode is the issue. Switch from "Full (Strict)" to "Full" temporarily
to confirm; once you have a valid Let's Encrypt cert, switch back.

### Adding a second domain (e.g. another service)

Same pattern as `protonface.mornati.ovh`:

```bash
# 1. Add DNS A record
#    newservice.example.com → <your-vps-ip>

# 2. Run the container on the coolify network with the right labels
sudo docker run -d --name newservice \
  --network coolify \
  -e PORT=8080 \
  -l "traefik.enable=true" \
  -l "traefik.docker.network=coolify" \
  -l "traefik.http.services.newservice.loadbalancer.server.port=8080" \
  -l "traefik.http.routers.newservice.entrypoints=https" \
  -l "traefik.http.routers.newservice.rule=Host(\`newservice.example.com\`)" \
  -l "traefik.http.routers.newservice.tls=true" \
  -l "traefik.http.routers.newservice.tls.certresolver=letsencrypt" \
  -l "traefik.http.routers.newservice.middlewares=pf-security@file" \
  -l "traefik.http.routers.newservice-http.entrypoints=http" \
  -l "traefik.http.routers.newservice-http.rule=Host(\`newservice.example.com\`)" \
  -l "traefik.http.routers.newservice-http.middlewares=redirect-to-https@file" \
  -l "traefik.http.routers.newservice-http.service=newservice" \
  your-image:latest

# 3. Force a fresh ACME attempt if Cloudflare 526s after DNS is set:
sudo docker restart coolify-proxy
```

Each service gets its own LE cert. They share the same `pf-security`
and `pf-ratelimit` middlewares (load them with `@file` suffix in the
labels).

---

## 9. Content Security Policy

The Traefik `pf-security` middleware ships the following CSP:

```
default-src 'self';
img-src 'self' data: blob: https://*.tile.openstreetmap.org;
media-src 'self' blob:;
style-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net;
script-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net;
connect-src 'self' https://cdn.jsdelivr.net https://*.tile.openstreetmap.org;
frame-ancestors 'none';
base-uri 'self';
form-action 'self'
```

Why each directive is set the way it is:

- **`default-src 'self'`** — baseline. Everything must come from the
  same origin unless explicitly listed below.
- **`img-src` includes `https://*.tile.openstreetmap.org`** — the map
  loads raster tiles from OSM. Without this, the map view would render
  blank squares.
- **`media-src 'self' blob:`** — videos come from `/api/photos/{uid}/full`,
  which is same-origin. `blob:` is allowed for client-side face crops.
- **`style-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net`** —
  `'unsafe-inline'` is needed because `index.html` has `<style>` blocks
  and inline `style="..."` attributes. `cdn.jsdelivr.net` hosts the
  Leaflet CSS.
- **`script-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net`** —
  `'unsafe-inline'` is needed because the SPA is one big file with a
  giant inline `<script>` block. **Refactor to a nonce-based CSP once
  the inline code is extracted to a separate `.js` file.** `cdn.jsdelivr.net`
  hosts Leaflet + MarkerCluster.
- **`connect-src`** — fetch/XHR targets. The SPA calls same-origin
  APIs, jsdelivr (for the CDN scripts), and OSM tile servers.
- **`frame-ancestors 'none'`** — no embedding in iframes. Belt-and-
  braces alongside `X-Frame-Options: DENY`.
- **`base-uri 'self'`** — prevents `<base>` tag injection that could
  rewrite relative URLs.
- **`form-action 'self'`** — form posts can only target the same origin.

### Tightening `'unsafe-inline'`

**Done in the app (v1.6.0):** the inline code now lives in `static/app.js`,
`static/theme-init.js` and `static/i18n.js`, and the app's own header
(`app/src/security_headers.py`) sends `script-src 'self'` with no
`'unsafe-inline'`; `tests/test_api_structure.py::test_spa_has_no_inline_scripts_or_handlers`
keeps it that way. The Traefik `pf-security` middleware above lives outside the
repository: drop `'unsafe-inline'` (and the stale jsdelivr origin) from its
`script-src` as well, since a browser enforces every CSP it receives. The
original plan, kept for reference:

1. Extract the inline `<script>` block to a separate `app.js` file
   served by FastAPI's StaticFiles. The script tag becomes
   `<script src="/static/app.js"></script>`.
2. Either:
   - Serve the CSP with a per-request nonce (Traefik `headers` middleware
     doesn't natively support nonces; would need a small Lua plugin or
     to compute a nonce in FastAPI and inject it into the HTML).
   - Or hash the script content and pin `script-src 'self' 'sha256-…'`.

Step 1 shipped in v1.6.0, which made step 2 unnecessary for scripts:
`script-src 'self'` needs neither a nonce nor a hash. `'unsafe-inline'`
remains only in `style-src`, for inline `style=""` attributes.

### Troubleshooting CSP errors in the browser console

If a feature breaks after a CSP change, the browser console shows the
exact directive violated. Common cases:

- **"Refused to load the script … because it violates script-src"** —
  the script's origin isn't whitelisted. Add to `script-src`.
- **"Refused to apply inline style because it violates style-src"** —
  either keep `'unsafe-inline'` in `style-src` (current setup) or hash the styles.
- **"Refused to connect to … because it violates connect-src"** —
  fetch/XHR target missing from the allow-list.

---

## 10. Pen-test report (2026-09-01, live on https://protonface.mornati.ovh)

End-to-end blackbox + graybox test. Every finding is annotated with the
exact command used and the observed response. Server survived every test
(no crash, no privilege escalation, no SQL injection, no XSS reached the
DOM). All hardening checks still pass after the run.

### Phase 1 — Blackbox (URL only)

| Probe | Result |
|---|---|
| `GET /api/health` (anon) | 200 — `{"ok":true,...}` |
| `GET /api/status` (anon) | 200 — bridge + indexer + stats + disk; **`config` block hidden** (only with bearer) |
| `GET /openapi.json` | **Full schema exposed**, version 0.1.0, 48 endpoints. Title `proton-faces`. |
| `GET /docs` and `/redoc` | **Interactive Swagger UI + ReDoc are public**. |
| `Server: uvicorn` | Framework disclosed, no version. |
| `GET /api/photos/pic-XXXX/thumb\|full\|meta` (no auth, no signed URL) | 401 — DEMO_HARDENING flipped DEMO_ALLOW_PUBLIC_THUMBS=0 |
| `GET /api/photos/pic-XXXX/cover` (no auth) | 401 |
| `GET /api/faces/X/crop` (no auth) | 401 |
| `POST /api/sign` (no auth) | 401 "missing bearer token" |
| UID guessing (10 variants: `pic-0001`…`face-women-77`) | All 401 — auth-gate is opaque, no enumeration |
| Forged signed URL `?sig=deadbeef…&exp=<future>` | 401 |
| Expired signed URL `?sig=…&exp=1` | 401 |
| Login brute-force (15 attempts, top-12 common passwords) | Traefik rate-limit triggers 429 after ~10 attempts. No username enumeration (all 401). |
| Token brute-force (empty / 64-hex zero / garbage) | All 401. 256-bit entropy. |
| `Origin: https://evil.com` on `GET /api/health` | No `Access-Control-Allow-Origin` header. |
| Preflight `OPTIONS` with `Origin` + `Access-Control-Request-Method` | 405. |
| `DELETE /api/photos`, `PUT /api/health` | 405. |
| `GET /../../../etc/passwd`, `GET /static/../api.py`, `GET /app/src/static/index.html` | 404 — StaticFiles sandboxed. |

### Phase 2 — Graybox (with `demo / protonface-demo-2026-Q9vK3m`)

| Attack | Result |
|---|---|
| `GET /api/admin/users` | Lists 1 user (demo). |
| `GET /api/admin/overview` | Returns Docker hostname `b19b897e565a`, Python 3.11.16, disk free 44.3/76.9 GB. |
| `GET /api/admin/schedule` | Returns schedule config. |
| `GET/POST /api/admin/backup*` | **404 — DEMO_DISABLE_BACKUPS=1** |
| Create `attacker` user (role=read) | 200 |
| `PATCH /api/admin/users/2` with attacker token to self-promote to admin | **403 "requires role >= admin"** |
| `PATCH /api/admin/users/1` (disable admin) with attacker token | **403** |
| `DELETE /api/admin/users/1` (delete last admin) with admin token | **400 "cannot delete the last admin"** |
| `DELETE /api/admin/users/2` (delete attacker) with admin token | 200 — ON DELETE CASCADE revoked 9 tokens |
| Re-use attacker's access token after deletion | 401 |
| Re-use attacker's refresh token after deletion | 401 |
| Create user with `role=admin` from admin token | 200 — admin can promote (by design) |
| Create user with `display_name="Demo Admin"` (impersonation) | 200 — but UI shows `username` not `display_name` in user-context views. **Not exploitable.** |
| `PATCH /api/admin/users/1` with `{"password":"short"}` | 400 "password must be at least 8 characters" |
| `PATCH /api/admin/users/1` with `{"role":"superuser"}` | 400 "role must be one of ['admin','read','write']" |
| `PATCH /api/admin/users/1` with `{"display_name":"<script>alert(1)</script>"}` (stored XSS) | 200 — stored. But `esc()` in the SPA at index.html:2320 escapes it; CSP `script-src` doesn't allow inline `<script>` from non-self origins anyway. **Not exploitable.** |
| `PATCH /api/admin/users/1` with `{"display_name":"../../etc/passwd"}` | 200 — stored, not used in any file path. |
| **`POST /api/auth/refresh` twice with the SAME refresh token** | **200 both times — refresh token NOT rotated** 🚨 |
| `POST /api/auth/refresh` after admin ran `/api/admin/users/1/logout` | 401 — properly revoked (revoked=9 tokens) |
| `PATCH /api/admin/users/1` (admin changes own password) | 200 — **old access token still works. Old refresh token still works.** 🚨 |

### DoS / crash attempts

| Test | Result |
|---|---|
| 10 parallel `/api/search/face` uploads (small faces) | All 200 in 2.8s, server healthy |
| **Single 50 MB random blob** to `/api/search/face` | 400 in 7s (rejected as not-an-image), but the **full 50 MB was read into Python memory** 🚨 |
| **20 parallel 50 MB uploads** | All completed in 47s (CPU-bound). 1 GB peak memory. Server survived but OOM likely on smaller VPS. 🚨 |
| **Decompression-bomb upload** (1.6 MB JPEG → 300 MB raw) | 200 in 2.8s. PIL has no `MAX_IMAGE_PIXELS` cap. **Same family** 🚨 |
| Path traversal in `name` field | 200 — stored but unused |
| SQLi in tag/name/role | All parameterized, no SQL error |
| Malformed Authorization headers (`Bearer null`, `Bearer undefined`, `Bearer NaN`, empty) | All 401 — proper validation |
| `/api/photos/{uid}/meta` → bridge SSRF | BRIDGE_URL is settings-fixed (`http://127.0.0.1:1` in demo = no bridge) |

### Findings (pen-test specific, on top of F-01..F-14)

| ID | Severity | Title | Recommendation | Status |
|---|---|---|---|---|
| **P-01** | ⚠️ Medium | OpenAPI schema + interactive Swagger UI + ReDoc are publicly accessible | Disable `/docs` and `/redoc` in production via `docs_url=None`, `redoc_url=None` when constructing FastAPI. Optionally hide `/openapi.json` too. | **Fixed** by PR (env-gated) |
| **P-02** | 🚨 High | Refresh token is NOT rotated on use — same token mints new access tokens indefinitely until expiry | Rotate on every `/api/auth/refresh`: revoke the old refresh, mint a new one, return both. Front-end must overwrite `pf.auth.refresh_token`. | **Fixed** by PR (see below) |
| **P-03** | 🚨 High | `/api/search/face` has no UploadFile size cap — memory DoS | `await file.read(8 * 1024 * 1024 + 1)` then `413` if over. Also set `Image.MAX_IMAGE_PIXELS = 50_000_000` to block decompression bombs. | **Fixed** by PR (see below) |
| **P-04** | ⚠️ Medium | Password change does not revoke existing tokens | In `api_admin_update_user()`, when `password_hash` is set, call `store.revoke_all_tokens(user_id)` (except the actor's own session). | **Fixed** by PR (with self-edit exception) |
| **P-05** | ℹ️ Low | `/api/admin/overview` leaks Docker container hostname (`b19b897e565a`) + exact disk usage | Add an admin-only flag to redact these, or accept it as operational visibility. | **Fixed** by PR (env-gated) |

### Verdict

**Safe for public internet exposure at this threat level** (demo with public creds). All five pen-test findings (P-01..P-05) are now fixed. The demo is hardened enough for production-with-private-credentials.

### Verifications after the pen test

```
=== Summary ===
  passed: 13
  failed: 0
```

Server uptime preserved through every test. No crash, no corruption.

### P-02 / P-03 fix (live on https://protonface.mornati.ovh)

After the pen test I shipped a follow-up that closes the two HIGH findings.

**P-02 — Refresh-token rotation** (`app/src/auth.py:refresh`, `app/src/api.py:api_refresh`, `app/src/static/index.html:_refreshAccess`):

- `auth.refresh()` now revokes the old refresh token and mints a new
  (access, refresh) pair on every successful call.
- `api_refresh()` returns `refresh_token` in the response body.
- The SPA's `_refreshAccess` overwrites `pf.auth.refresh_token` with the
  new value.

**P-03 — `/api/search/face` upload cap + decompression-bomb defense** (`app/src/api.py:api_face_search`):

- `FACE_SEARCH_MAX_UPLOAD_BYTES` (default 8 MB) — a bounded
  `file.file.read(cap+1)` in a plain `def` route (threadpool, A-01) and
  413 `upload too large` if exceeded. The route now lives in
  `app/src/api_routes_search.py::api_search_face`.
- `FACE_SEARCH_MAX_IMAGE_PIXELS` (default 50M) — pre-check the declared
  width×height from the image header BEFORE decoding. PIL's
  `MAX_IMAGE_PIXELS` is set as a belt-and-braces backup.
- Both env-tunable.

**Verified on production (post-deploy):**

```
=== P-02 ===
first refresh   → HTTP 200, new access + new refresh
second refresh (old RT) → HTTP 401 "invalid refresh token"  ✅ rotated

=== P-03 ===
12 MB upload                  → HTTP 413 "file too large (max 8 MB)"  ✅
10000×10000 bomb (100M pixels) → HTTP 413 "image too large"  ✅
15000×15000 bomb (225M pixels) → HTTP 400 (PIL DecompressionBombError caught)  ✅
Valid 5 KB face                → HTTP 200 with results  ✅
```

`scripts/verify-hardening.sh` still passes **13/13** against the live
public URL. Server uptime preserved through every test.

### P-01 / P-04 / P-05 fix (live on https://protonface.mornati.ovh)

The follow-up PR also closes the three remaining findings.

**P-01 — Hide `/docs`, `/redoc`, `/openapi.json` in production**
(`app/src/api.py`):

- The `FastAPI(...)` constructor now accepts `docs_url`, `redoc_url`, and
  `openapi_url`. All three are set to `None` (returns 404) by default.
- Opt back in with `EXPOSE_API_DOCS=1` if you want to share the schema
  with your own front-end team behind a separate auth gate.

**P-04 — Password change revokes existing tokens**
(`app/src/api.py:api_admin_update_user`):

- When `body.password` is set, the route now calls `revoke_all_tokens(user_id)`
  and returns the count in the response (`tokens_revoked: N`).
- Self-edit exception: if the actor is editing themselves
  (`user_id == actor.id`), the revoke is skipped so the admin's own
  session continues to work. The bearer token doesn't re-validate the
  password, so the new password takes effect on the next login.

**P-05 — Redact Docker hostname + exact disk bytes in
`/api/admin/overview`** (`app/src/admin.py`):

- `hostname`, `platform`, and `disk.path` are replaced with `None` by
  default. Admins still see `python`, `app_version`, `uptime_sec`,
  `free_frac`, and `data_bytes` (the on-host data size is useful for
  capacity planning).
- Opt back in with `EXPOSE_OPERATIONAL_DETAILS=1` for self-hosted
  deployments where the admin UI runs on the same machine and the
  hostname is useful.

**Verified on production:**

```
GET /docs          → 404  ✅
GET /redoc         → 404  ✅
GET /openapi.json  → 404  ✅

admin changes victim's password
  response: tokens_revoked: 2
  victim's old access token  → 401 "invalid token"       ✅
  victim's old refresh token → 401 "invalid refresh"     ✅
  admin changing OWN password → tokens_revoked: 0 (self-edit exception)  ✅

/api/admin/overview:
  server.hostname = None  ✅
  server.platform = None   ✅
  disk.path      = None    ✅
  disk.free_frac  = 0.57   (kept)
  disk.data_bytes = 2.4MB  (kept)
```

`scripts/verify-hardening.sh` now passes **21/21** against the live public
URL (added 3 checks for `/docs`/`/redoc`/`/openapi.json`, 4 checks for
P-04, 1 check for P-05). Server uptime preserved through every test.



## 11. 2026-09 project audit — follow-up fixes

A full code + production audit (September 2026) found two invariants from
the fix matrix that had regressed during the `api.py` split (#231) and a set
of new items. All are fixed on `main` with tests; the list is kept here so the
matrix above stays honest.

| Item | Status | Fix |
|---|---|---|
| F-09 regressed: `/api/search/face` buffered the whole upload before the size check | fixed | bounded `read(MAX+1)`, route moved off the event loop, `TestSecurityRegressions::test_face_search_upload_cap_413` |
| F-03 regressed: `/api/status` `config` block gated on bearer *presence* | fixed | `_bearer_is_valid` resolves the token; bogus/refresh/expired bearer tests |
| Stored XSS in the photo metadata panel (Proton filename rendered unescaped) | fixed | every value escaped unless marked as pre-built pill HTML; static guard test |
| Login CPU exhaustion (bcrypt-12 per attempt, limiter keyed per username) | fixed | per-IP budget, bcrypt concurrency gate (503 + Retry-After), 256 KB JSON body cap, `/api/sign` path cap |
| Login limiter prune reset live counters; TOTP codes replayable in the ±1 window | fixed | age-based prune, `users.totp_last_counter` replay guard |
| Bulk people merge unbounded (`threshold`, `max_sources`) | fixed | clamped, `dry_run` |
| `BRIDGE_TOKEN` failed open | fixed | compose `:?`, bridge exits on empty token unless loopback / `BRIDGE_AUTH_DISABLED=1` |
| Committed demo password in `verify-hardening.sh` | fixed | variable required, no default — **rotate the demo password** |
| `SIGNING_SECRET` doubled as the TOTP root; demo compose hard-coded it | fixed | `TOTP_ENCRYPTION_KEY`, per-boot demo secret shared across workers |
| In-app CSP weaker than the documented proxy CSP; Leaflet from a CDN without SRI | fixed | full directive set in-app, HSTS with `AUTH_COOKIE_SECURE=1`, Leaflet vendored |
| Binary media `Cache-Control: public` | fixed | `private, immutable` |
| Backup script copied a live WAL database | fixed | `VACUUM INTO`, mode 600 |
| Release workflow interpolated an input into `run:` | fixed | passed via `env` |

Not yet done (tracked as follow-ups): nonce-based CSP (issue #47; no longer
needed for scripts since `script-src 'self'` shipped, `style-src` still
allows `'unsafe-inline'`), `read_only` root filesystems in compose, Pydantic request models instead of
`dict` bodies, an image vulnerability scan in the publish workflow.

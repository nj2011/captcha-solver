# captcha-solver — reCAPTCHA v2 solver (Render)

Self-hosted reCAPTCHA v2 token service, 2captcha-compatible API. A headed
Chromium (Playwright + Xvfb) loads the Captcha Plugin extension, whose ONNX
models (`extension/models/grid.onnx`, `type.onnx`) + SQLite hash DB solve
image-grid challenges automatically — checkbox, invisible (form-submit
trigger), static and dynamic challenges.

Based on `icemellow-me/recaptcha-v2-solver` (upstream `server.py` =
`recaptcha-playwright-server.py`), patched for Render: binds `$PORT`,
extension path from env, token-capture hook for invisible widgets, form
fill + submit trigger, API key from `CAPTCHA_PLUGIN_KEY` or `SOLVER_TOKEN`.

## API

Submit (key = `SOLVER_TOKEN` / `CAPTCHA_PLUGIN_KEY`):

```
POST /in.php          (form: key, method=userrecaptcha, version=v2, googlekey, pageurl)
→ OK|<task_id>

GET /res.php?key=<key>&id=<task_id>
→ CAPCHA_NOT_READY | OK|<token> | ERROR|<message>

GET /health → {"status":"ok", ...}
```

```bash
BASE=https://captcha-solver-dlva.onrender.com
KEY=<SOLVER_TOKEN>
ID=$(curl -s $BASE/in.php -d "key=$KEY" -d "method=userrecaptcha" -d "version=v2" \
  -d "googlekey=<sitekey>" -d "pageurl=<page-url>" | cut -d'|' -f2)
curl -s "$BASE/res.php?key=$KEY&id=$ID"   # poll every 5s, up to ~5 min (longer if queued)
```

Solving is parallel: a pool of independent Chromium workers (one browser +
extension instance each) works on tasks concurrently; extra tasks queue for
the next free worker. Pool size auto-detects from the plan's memory limit
(cgroup), budgeted at ~900 MB per worker, capped at 16:

| Plan RAM | Workers |
|---|---|
| 512 MB (free) | 1 |
| 2 GB | 2 |
| 8 GB | 8–9 |
| 96 GB | 16 (cap) |

Override with `SOLVER_WORKERS=<n>` (cap raises via `SOLVER_MAX_WORKERS`).
After changing the plan in the Render dashboard, restart/redeploy the
service so the new memory limit is detected. `/health` reports
`workers`, `workers_ready`, `active`, `queue`, `memory_bytes`.

Tokens expire in ~2 minutes — submit the form that needs the token
immediately, from the same IP the browser solved from when possible.
Clients using `--jobs N` (see `a.py`) should poll at least
~5 min × solves-queued-per-worker.

## Speed

Solves avoid fixed sleeps (widget-ready waits, 0.25 s token polling,
extension challenge loops at 150–250 ms, solve delay forced to 0 at
worker startup). Image recognition runs in the persistent offscreen
document instead of the per-frame content script, so the ONNX sessions
stay warm across solves and WASM can use multiple threads where
cross-origin isolation allows; the type model runs all tiles as one
batch (sequential fallback). Decisions are also cached per solve, and
phash lookups fall back to the extension's own verified logged rows
(`tokenOk` caplog entries), so repeat images and unchanged tiles in
dynamic rounds skip inference. The remaining time is Google serving
each challenge round plus inference.

## Deploy (Render)

Web Service → Docker, repo root is the service root (`render.yaml`
included). Health check `/health`. First build downloads Playwright
Chromium (several minutes). Browser starts at boot (persistent profile in
`/tmp`), Xvfb started directly by `docker-entrypoint.sh`.

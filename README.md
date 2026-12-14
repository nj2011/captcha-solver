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
curl -s "$BASE/res.php?key=$KEY&id=$ID"   # poll every 5s, up to ~120s
```

Requests are serial (one solve at a time). Tokens expire in ~2 minutes —
submit the form that needs the token immediately, from the same IP the
browser solved from when possible.

## Deploy (Render)

Web Service → Docker, repo root is the service root (`render.yaml`
included). Health check `/health`. First build downloads Playwright
Chromium (several minutes). Browser starts at boot (persistent profile in
`/tmp`), Xvfb started directly by `docker-entrypoint.sh`.

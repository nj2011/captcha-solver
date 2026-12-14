# captcha-solver (Render deployment)

Self-hosted captcha token service: one HTTP call hands back a token for
Cloudflare Turnstile, Google reCAPTCHA v2, or a classic image code (OCR).
Based on `turnstile-solver` (genguzzz) — single-file `solver.py`, patchright
headed Chromium under Xvfb, `ddddocr` for image codes.

## Deploy on Render

Blueprint (`render.yaml`) or manually: New Web Service → Docker, root = this
folder. `SOLVER_TOKEN` is auto-generated (see Dashboard → Environment).
Health check: `GET /healthz`. Render injects `$PORT`; the container binds
`0.0.0.0:$PORT` via the Dockerfile CMD. Browser starts on demand and closes
after `IDLE_SEC` to fit small instances.

## API

```
POST /solve
Authorization: Bearer <SOLVER_TOKEN>
Content-Type: application/json
```

| Field | Required | Notes |
|---|---|---|
| `kind` | yes | `turnstile` / `recaptcha_v2` / `image` |
| `page_url` | yes | Page where the captcha appears (token is bound to its domain) |
| `site_key` | turnstile/recaptcha_v2 | Widget sitekey |
| `proxy` | no | `http://user:pass@host:port` — browser egress; use the same IP that will post the form |
| `click` | no | CSS selector of the page's own submit button → click mode on the real page |
| `image` | image kind | Base64 png/jpg; response `token` is the OCR text |

Success: `{"token": "...", "user_agent": "..."}` · Failure: `{"error": "..."}` (HTTP 200).
Requests are serial; allow ≥120 s client timeout.

reCAPTCHA v2: invisible widget is rendered and `execute()`d first; a
checkbox-type key falls back to rendering + clicking the checkbox. If Google
shows an image challenge the request fails with
`recaptcha_v2: image challenge shown (not solved automatically)` — retry, or
use click mode on the real page where a silent pass is more likely.

## Examples

```bash
TOKEN=...  # from Render dashboard env
BASE=https://captcha-solver.onrender.com

# Cloudflare Turnstile
curl -s $BASE/solve -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
  -d '{"kind":"turnstile","site_key":"0x4AAAAAAA...","page_url":"https://shop.example/cart"}'

# Google reCAPTCHA v2 (Webshare register page, invisible)
curl -s $BASE/solve -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
  -d '{"kind":"recaptcha_v2","site_key":"6LeHZ6UUAAAAAKat_YS--O2tj_by3gv3r_l03j9d","page_url":"https://dashboard.webshare.io/register"}'

# Image code (OCR)
curl -s $BASE/solve -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
  -d "{\"kind\":\"image\",\"image\":\"$(base64 -w0 code.png)\",\"page_url\":\"https://shop.example/checkout\"}"
```

Notes: reCAPTCHA/Turnstile tokens expire in ~2 minutes — submit immediately.
On Render's free tier the first request after idle pays a cold start
(build → spin-up → browser start may take a couple of minutes end-to-end).

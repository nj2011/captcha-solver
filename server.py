#!/usr/bin/env python3
"""
reCAPTCHA v2 Solver Server (2captcha-compatible API)
Uses Playwright with persistent contexts to load CaptchaPlugin extension.
Then uses CDP to navigate, click checkbox, and extract token.

Concurrency / plans:
  A pool of independent browser workers (one Chromium + extension instance
  each) solves tasks in parallel. Pool size is auto-detected from the
  memory limit of the hosting plan (cgroup limit, falling back to system
  RAM), budgeted at ~900 MB per worker, capped at 16:
    512 MB free tier -> 1 worker (previous behaviour)
    2 GB             -> 2 workers
    8 GB             -> 8 workers
    96 GB            -> 16 workers (cap; raise via SOLVER_MAX_WORKERS)
  Override with SOLVER_WORKERS. Extra tasks queue for the next free worker.
"""
import asyncio, json, os, sys, time, threading, uuid, urllib.parse, hashlib, signal
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from playwright.async_api import async_playwright

CDP_PORT = 9333
SERVER_PORT = int(os.environ.get("PORT", "8866"))
EXTENSION_PATH = os.environ.get("EXTENSION_PATH", "/app/extension")
MEM_PER_WORKER = 900 * 1024 * 1024  # ~900 MB per Chromium+extension worker
MAX_WORKERS_CAP = int(os.environ.get("SOLVER_MAX_WORKERS", "16"))

HOOK_JS = r"""
window.__tokens = [];
let _gr = undefined;
Object.defineProperty(window, 'grecaptcha', {
  configurable: true,
  get() { return _gr; },
  set(v) {
    _gr = v;
    try {
      const origRender = v.render && v.render.bind(v);
      if (origRender) v.render = (el, params) => {
        try { const oc = params && params.callback;
          if (params) params = {...params, callback: (t) => { window.__tokens.push(t); if (oc) return oc(t); }}; } catch(e) {}
        return origRender(el, params);
      };
      const origExec = v.execute && v.execute.bind(v);
      if (origExec) v.execute = (...a) => {
        try { if (a[1] && typeof a[1] === 'object' && a[1].callback) {
          const oc = a[1].callback;
          a[1] = {...a[1], callback: (t) => { window.__tokens.push(t); return oc(t); }}; } } catch(e) {}
        const r = origExec(...a);
        if (r && r.then) r.then(t => { if (t) window.__tokens.push(t); }).catch(()=>{});
        return r;
      };
    } catch(e) {}
  }
});
"""


try:
    with open("/opt/apikey") as f:
        API_KEY = f.read().strip()
except:
    API_KEY = os.environ.get("CAPTCHA_PLUGIN_KEY", "") or os.environ.get("SOLVER_TOKEN", "")


def detect_memory_bytes():
    """Memory available to this process: cgroup limit if set, else system RAM."""
    # cgroup v2 (Render/Docker default)
    try:
        with open("/sys/fs/cgroup/memory.max") as f:
            v = f.read().strip()
            if v and v != "max":
                return int(v)
    except Exception:
        pass
    # cgroup v1
    try:
        with open("/sys/fs/cgroup/memory/memory.limit_in_bytes") as f:
            v = int(f.read().strip())
            if 0 < v < (1 << 60):  # huge sentinel means unlimited
                return v
    except Exception:
        pass
    # fallback: total system RAM
    try:
        with open("/proc/meminfo") as f:
            for line in f:
                if line.startswith("MemTotal:"):
                    return int(line.split()[1]) * 1024
    except Exception:
        pass
    try:
        return os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES")
    except Exception:
        return 512 * 1024 * 1024


def compute_workers():
    """Pool size: SOLVER_WORKERS override, else RAM/900MB clamped to [1, cap]."""
    override = os.environ.get("SOLVER_WORKERS", "").strip()
    if override:
        try:
            return max(1, int(override))
        except ValueError:
            pass
    mem = detect_memory_bytes()
    return max(1, min(MAX_WORKERS_CAP, mem // MEM_PER_WORKER))


WORKER_COUNT = compute_workers()

# Worker pool state
pw_instance = None
page_pool = asyncio.Queue()          # idle worker pages
browser_ready = asyncio.Event()      # set once the first worker is up
workers_ready = 0
worker_seq = 0
active_solves = 0
desired_workers = WORKER_COUNT       # target pool size (boot default, /workers API changes it)
desired_lock = threading.Lock()


def explicit_worker_cap():
    """Hard ceiling for API-requested workers: >=512MB RAM each, at most 64."""
    return max(1, min(64, detect_memory_bytes() // (512 * 1024 * 1024)))


def get_desired_workers():
    with desired_lock:
        return desired_workers


def set_desired_workers(n):
    global desired_workers
    with desired_lock:
        desired_workers = n

# Task storage
tasks = {}
tasks_lock = threading.Lock()
solved_count = 0
failed_count = 0


def prune_tasks():
    """Drop finished tasks older than 10 min (jobs clients poll, then forget)."""
    now = time.time()
    with tasks_lock:
        old = [tid for tid, t in tasks.items()
               if t.status != "processing" and now - t.created_at > 600]
        for tid in old:
            del tasks[tid]


class Task:
    def __init__(self, sitekey, pageurl):
        self.id = str(uuid.uuid4().int)[:12]
        self.sitekey = sitekey
        self.pageurl = pageurl
        self.status = "processing"
        self.token = None
        self.error = None
        self.created_at = time.time()


async def _configure_extension(page, cdp):
    """Best-effort: set API key / enable WS mode via the extension popup."""
    try:
        result = await cdp.send('Target.getTargets')
        ext_id = None
        for target in result.get('targetInfos', []):
            url = target.get('url', '')
            if 'chrome-extension://' in url and 'captcha' in url.lower():
                ext_id = url.split('chrome-extension://')[1].split('/')[0]
                break
        if ext_id:
            ctx = page.context
            opt_page = await ctx.new_page()
            await opt_page.goto(f"chrome-extension://{ext_id}/popup.html")
            try:
                await opt_page.wait_for_function(
                    "() => document.getElementById('enabled')?.checked === true", timeout=5000)
            except Exception:
                await asyncio.sleep(1)
            await opt_page.evaluate(f"""
                () => {{
                    const delayEl = document.getElementById('delay');
                    if (delayEl) {{ delayEl.value = '0'; delayEl.dispatchEvent(new Event('input', {{bubbles: true}})); }}
                    const inputs = document.querySelectorAll('input');
                    inputs.forEach(i => {{
                        if (i.type === 'text' || i.type === 'password' || i.name?.includes('key') || i.name?.includes('api')) {{
                            i.value = '{API_KEY}';
                            i.dispatchEvent(new Event('input', {{bubbles: true}}));
                        }}
                    }});
                    const buttons = document.querySelectorAll('button');
                    buttons.forEach(b => {{
                        const t = b.textContent.toLowerCase();
                        if (t.includes('save') || t.includes('enable') || t.includes('ws') || t.includes('connect')) {{
                            b.click();
                        }}
                    }});
                }}
            """)
            print("[browser] Configured extension via popup")
            await opt_page.close()
    except Exception as e:
        print(f"[browser] Extension config attempt: {e}")


async def init_one_browser(idx):
    """Launch one worker browser (own persistent profile) and pool its page.

    Returns True on success. The first worker also sets browser_ready."""
    global workers_ready, worker_seq
    user_data_dir = "/tmp/captcha-browser-profile" if idx == 0 else f"/tmp/captcha-browser-profile-{idx}"
    os.makedirs(user_data_dir, exist_ok=True)
    os.environ["DISPLAY"] = ":99"
    ctx = await pw_instance.chromium.launch_persistent_context(
        user_data_dir,
        executable_path=os.environ.get("CHROMIUM_PATH") or None,
        headless=False,  # Must be false for extensions
        args=[
            f"--disable-extensions-except={EXTENSION_PATH}",
            f"--load-extension={EXTENSION_PATH}",
            "--no-sandbox",
            "--disable-gpu",
            "--no-zygote",
            "--aggressive-cache-discard",
            "--disable-background-timer-throttling",
            "--disable-backgrounding-occluded-windows",
            "--disable-renderer-backgrounding",
            "--disk-cache-size=1",
            "--media-cache-size=1",
            "--js-flags=--max-old-space-size=96",
            "--window-size=1280,900",
            f"--remote-debugging-port={CDP_PORT + idx}",
        ],
        ignore_default_args=["--disable-extensions"],
    )
    page = ctx.pages[0] if ctx.pages else await ctx.new_page()
    await page.add_init_script(HOOK_JS)
    await page.goto("about:blank")
    # Wait for extension service worker to initialize
    await asyncio.sleep(2)
    try:
        cdp = await page.context.new_cdp_session(page)
        await _configure_extension(page, cdp)
        try:
            await cdp.detach()
        except Exception:
            pass
    except Exception as e:
        print(f"[browser {idx}] config skipped: {e}")
    await page_pool.put(page)
    workers_ready += 1
    worker_seq = max(worker_seq, idx + 1)
    if workers_ready == 1:
        browser_ready.set()
    print(f"[browser {idx}] ready ({workers_ready}/{get_desired_workers()} workers)")
    return True


async def worker_scaler():
    """Reconcile the pool with desired_workers.

    Boot: brings up workers 2..N in the background (worker 0 serves first).
    /workers API: scales up by launching browsers, down by closing idle
    ones. Also replaces discarded (crashed) workers."""
    global workers_ready
    while True:
        await asyncio.sleep(2)
        desired = get_desired_workers()
        while workers_ready > desired:
            try:
                page = page_pool.get_nowait()
            except asyncio.QueueEmpty:
                break  # all busy; shrink on a later pass once idle
            try:
                await page.context.close()
            except Exception:
                pass
            workers_ready -= 1
            print(f"[scaler] worker closed, {workers_ready}/{desired} ready")
        while workers_ready < desired:
            idx = worker_seq
            try:
                await init_one_browser(idx)
            except Exception as e:
                print(f"[scaler] init worker {idx} failed: {e}")
                break


async def solve_recaptcha(task):
    """Solve on a pooled worker page; concurrent tasks use different pages."""
    global solved_count, failed_count, active_solves, workers_ready

    try:
        await asyncio.wait_for(browser_ready.wait(), timeout=180)
    except Exception:
        task.status = "failed"
        task.error = "browser not ready"
        failed_count += 1
        print(f"[task {task.id}] browser not ready")
        return

    page = await page_pool.get()  # waits for a free worker (the queue)
    active_solves += 1
    cdp = None
    healthy = True
    try:
        print(f"[task {task.id}] Navigating to {task.pageurl}")

        await page.goto(task.pageurl, wait_until="domcontentloaded", timeout=30000)
        try:
            await page.wait_for_function(
                "() => document.querySelector('iframe[src*=\"recaptcha\"][src*=\"anchor\"]') || !!window.grecaptcha",
                timeout=12000)
        except Exception:
            pass

        # Find the reCAPTCHA anchor iframe and click the checkbox
        frames = page.frames
        anchor_frame = None
        for frame in frames:
            url = frame.url
            if 'recaptcha' in url and 'anchor' in url:
                anchor_frame = frame
                break

        if anchor_frame:
            print(f"[task {task.id}] Found anchor frame, clicking checkbox...")
            # Click the checkbox element inside the anchor iframe (best-effort:
            # invisible widgets have a hidden anchor whose click may time out;
            # the form-submit trigger below is the fallback, so never abort here)
            checkbox = anchor_frame.locator('#recaptcha-anchor')
            try:
                await checkbox.click(timeout=3000, force=True)
            except Exception as e:
                print(f"[task {task.id}] anchor click failed ({str(e)[:120]}), continuing to submit trigger")
            print(f"[task {task.id}] Clicked checkbox!")
            # Also dispatch a real mouse event via CDP as backup
            try:
                box = await checkbox.bounding_box()
                if box:
                    cx = box['x'] + box['width'] / 2
                    cy = box['y'] + box['height'] / 2
                    cdp = await page.context.new_cdp_session(page)
                    await cdp.send('Input.dispatchMouseEvent', {
                        'type': 'mousePressed', 'x': cx, 'y': cy,
                        'button': 'left', 'clickCount': 1
                    })
                    await asyncio.sleep(0.05)
                    await cdp.send('Input.dispatchMouseEvent', {
                        'type': 'mouseReleased', 'x': cx, 'y': cy,
                        'button': 'left', 'clickCount': 1
                    })
                    print(f"[task {task.id}] CDP mouse click at ({cx:.0f}, {cy:.0f})")
            except Exception as e:
                print(f"[task {task.id}] CDP click fallback: {e}")
        else:
            print(f"[task {task.id}] No anchor frame found, trying direct click...")
            # Try clicking based on iframe position
            try:
                iframes = await page.query_selector_all('iframe[src*="recaptcha"]')
                for iframe in iframes:
                    src = await iframe.get_attribute('src')
                    if src and 'anchor' in src:
                        box = await iframe.bounding_box()
                        if box:
                            cx = box['x'] + 28
                            cy = box['y'] + box['height'] / 2
                            await page.mouse.click(cx, cy)
                            print(f"[task {task.id}] Clicked at ({cx}, {cy})")
                            break
            except Exception as e:
                print(f"[task {task.id}] Direct click failed: {e}")

        # Invisible widgets: fill form (if any) then submit fires execute()
        for _sel, _val in [
            ("input[type=email], input[name*=email i], input[placeholder*=email i]", "solver@example.com"),
            ("input[type=password]", "SolverPlaceholder1!"),
        ]:
            try:
                await page.locator(_sel).first.fill(_val, timeout=1000)
            except Exception:
                pass
        try:
            await page.locator('input[type="checkbox"]').first.check(timeout=1000, force=True)
        except Exception:
            pass
        try:
            await page.locator("button[type=submit]").first.click(timeout=2500)
            print(f"[task {task.id}] Clicked submit button (invisible trigger)")
        except Exception as e:
            print(f"[task {task.id}] No submit button: {e}")
        # Poll for the token
        start = time.time()
        while time.time() - start < 300:
            try:
                token = await page.evaluate("""
                    () => {
                        if (window.__tokens && window.__tokens.length) return window.__tokens[0];
                        const el = document.getElementById('g-recaptcha-response');
                        if (el && el.value && el.value.length > 10) return el.value;
                        const els = document.querySelectorAll('[name=g-recaptcha-response]');
                        if (els.length && els[0].value && els[0].value.length > 10) return els[0].value;
                        return '';
                    }
                """)
                if token:
                    task.token = token
                    task.status = "solved"
                    solved_count += 1
                    print(f"[task {task.id}] SOLVED in {int(time.time()-start)}s")
                    return
            except Exception:
                pass
            await asyncio.sleep(0.25)

        task.status = "failed"
        task.error = "TIMEOUT"
        failed_count += 1
        print(f"[task {task.id}] TIMEOUT after 300s")

    except Exception as e:
        task.status = "failed"
        task.error = str(e)
        failed_count += 1
        healthy = False
        print(f"[task {task.id}] ERROR: {e}")
    finally:
        active_solves -= 1
        if cdp is not None:
            try:
                await cdp.detach()
            except Exception:
                pass
        if healthy:
            # Reset page state (fresh __tokens via init script) for next task
            try:
                await page.goto("about:blank", timeout=10000)
                await page_pool.put(page)
            except Exception as e:
                print(f"[task {task.id}] page reset failed ({str(e)[:100]}), discarding worker")
                healthy = False
        if not healthy:
            # Discard this worker entirely; the scaler launches a replacement
            try:
                await page.context.close()
            except Exception:
                try:
                    await page.close()
                except Exception:
                    pass
            workers_ready = max(0, workers_ready - 1)


# HTTP Handler
class SolverHandler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        print(f"[http] {args[0]}")

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        params = urllib.parse.parse_qs(parsed.query)

        if parsed.path == '/health':
            with tasks_lock:
                processing = len([t for t in tasks.values() if t.status == "processing"])
            self.send_json({
                "status": "ok",
                "mode": "playwright",
                "workers": WORKER_COUNT,
                "desired_workers": get_desired_workers(),
                "workers_ready": workers_ready,
                "idle_workers": page_pool.qsize(),
                "active": active_solves,
                "queue": max(0, processing - active_solves),
                "tasks_processing": processing,
                "solved": solved_count,
                "failed": failed_count,
                "browser": "chromium-playwright",
                "memory_bytes": detect_memory_bytes(),
            })
            return

        if parsed.path == '/res.php':

            prune_tasks()
            key = params.get('key', [''])[0]
            task_id = params.get('id', [''])[0]

            if key != API_KEY:
                self.send_text("ERROR_WRONG_USER_KEY")
                return

            with tasks_lock:
                task = tasks.get(task_id)

            if not task:
                self.send_text("ERROR_NO_SUCH_TASK")
                return

            if task.status == "processing":
                self.send_text("CAPCHA_NOT_READY")
            elif task.status == "solved":
                self.send_text(f"OK|{task.token}")
            elif task.status == "failed":
                self.send_text(f"ERROR|{task.error}")
            return

        self.send_text("ERROR_WRONG_METHOD", 405)

    def do_POST(self):
        parsed = urllib.parse.urlparse(self.path)

        if parsed.path == '/in.php':
            prune_tasks()
            content_len = int(self.headers.get('Content-Length', 0))
            body = self.rfile.read(content_len).decode()
            params = urllib.parse.parse_qs(body)

            key = params.get('key', [''])[0]

            if key != API_KEY:
                self.send_text("ERROR_WRONG_USER_KEY")
                return

            googlekey = params.get('googlekey', [''])[0]
            pageurl = params.get('pageurl', [''])[0]

            if not googlekey or not pageurl:
                self.send_text("ERROR_MISSING_PARAMS")
                return

            task = Task(googlekey, pageurl)
            with tasks_lock:
                tasks[task.id] = task

            # Schedule solve in the async loop (runs when a worker is free)
            asyncio.run_coroutine_threadsafe(solve_recaptcha(task), loop)

            self.send_text(f"OK|{task.id}")
            return

        if parsed.path == '/workers':
            # JSON {"key":..., "workers":N} (form-encoded also accepted).
            # Scales the browser pool up/down; reply is immediate, watch
            # /health workers_ready for progress.
            content_len = int(self.headers.get('Content-Length', 0))
            body = self.rfile.read(content_len).decode()
            try:
                data = json.loads(body) if body else {}
            except Exception:
                data = {k: v[0] for k, v in urllib.parse.parse_qs(body).items()}
            if data.get('key', '') != API_KEY:
                self.send_json({"errorId": 1, "errorCode": "ERROR_WRONG_USER_KEY"})
                return
            try:
                n = int(data.get('workers'))
            except Exception:
                self.send_json({"errorId": 1, "errorCode": "ERROR_INVALID_WORKERS"}, 400)
                return
            cap = explicit_worker_cap()
            if not 1 <= n <= cap:
                self.send_json({"errorId": 1, "errorCode": f"ERROR_WORKERS_RANGE_1_{cap}"}, 400)
                return
            set_desired_workers(n)
            print(f"[scaler] desired workers set to {n} (ready={workers_ready}, cap={cap})")
            self.send_json({"errorId": 0, "workers_desired": n,
                            "workers_ready": workers_ready, "cap": cap})
            return

        if parsed.path == '/createTask.php':
            prune_tasks()
            content_len = int(self.headers.get('Content-Length', 0))
            body = self.rfile.read(content_len).decode()
            data = json.loads(body) if body else {}

            client_key = data.get('clientKey', '')
            if client_key != API_KEY:
                self.send_json({"errorId": 1, "errorCode": "ERROR_KEY_DOES_NOT_EXIST"})
                return

            task_data = data.get('task', {})
            website_key = task_data.get('websiteKey', '')
            website_url = task_data.get('websiteURL', '')

            task = Task(website_key, website_url)
            with tasks_lock:
                tasks[task.id] = task

            asyncio.run_coroutine_threadsafe(solve_recaptcha(task), loop)

            self.send_json({"errorId": 0, "taskId": int(task.id)})
            return

        if parsed.path == '/getTaskResult.php':
            content_len = int(self.headers.get('Content-Length', 0))
            body = self.rfile.read(content_len).decode()
            data = json.loads(body) if body else {}

            task_id = str(data.get('taskId', ''))
            with tasks_lock:
                task = tasks.get(task_id)

            if not task:
                self.send_json({"errorId": 1, "errorCode": "ERROR_NO_SUCH_TASK"})
                return

            if task.status == "processing":
                self.send_json({"errorId": 0, "status": "processing"})
            elif task.status == "solved":
                self.send_json({"errorId": 0, "status": "ready", "solution": {"gRecaptchaResponse": task.token}})
            elif task.status == "failed":
                self.send_json({"errorId": 1, "status": "failed", "errorCode": task.error})
            return

        self.send_text("ERROR_WRONG_METHOD", 405)

    def send_text(self, text, code=200):
        self.send_response(code)
        self.send_header('Content-Type', 'text/plain')
        self.end_headers()
        self.wfile.write(text.encode())

    def send_json(self, obj, code=200):
        self.send_response(code)
        self.send_header('Content-Type', 'application/json')
        self.end_headers()
        self.wfile.write(json.dumps(obj).encode())


async def main():
    global loop, pw_instance
    loop = asyncio.get_event_loop()

    print(f"reCAPTCHA v2 Solver Server (Playwright Edition)")
    print(f"  API Key: {API_KEY[:4]}...{API_KEY[-4:]} (len={len(API_KEY)})")
    print(f"  Server Port: {SERVER_PORT}")
    print(f"  Extension: {EXTENSION_PATH}")
    print(f"  Memory detected: {detect_memory_bytes() // (1024*1024)} MB -> {WORKER_COUNT} worker(s)")

    # Start HTTP first so port detection/health never depend on browser
    server = ThreadingHTTPServer(('0.0.0.0', SERVER_PORT), SolverHandler)
    server.daemon_threads = True
    server_thread = threading.Thread(target=server.serve_forever, daemon=True)
    server_thread.start()
    print(f"[http] Server listening on :{SERVER_PORT}")

    pw_instance = await async_playwright().start()

    async def init_first_with_retries():
        for attempt in range(1, 6):
            try:
                await init_one_browser(0)
                return
            except Exception as e:
                print(f"[browser] init attempt {attempt} failed: {e}")
                await asyncio.sleep(5)
        print("[browser] init failed after retries; HTTP still serving")

    await init_first_with_retries()
    # Scaler brings up the remaining workers in the background (solves can
    # start on worker 0 meanwhile) and handles later /workers changes.
    asyncio.create_task(worker_scaler())

    # Keep running
    try:
        while True:
            await asyncio.sleep(3600)
    except asyncio.CancelledError:
        pass
    finally:
        await pw_instance.stop()


if __name__ == '__main__':
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass

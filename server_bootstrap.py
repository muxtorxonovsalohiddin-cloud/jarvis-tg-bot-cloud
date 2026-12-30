# -*- coding: utf-8 -*-
"""Cloud bootstrap for @claudegpt1940_bot (Render Free web service or Oracle Always Free VM).

Runs jarvis_telegram_bot.py unmodified after preparing the environment:
- BOT_CONFIG_JSON env -> ROOT/config.json (keeps all secrets out of git & Docker image)
- TZ=Asia/Tashkent for local timestamps
- HTTP health server on 0.0.0.0:$PORT (/healthz) for Render web service port binding
- keep-alive self-ping of public URL (RENDER_EXTERNAL_URL / SELF_PING_URL) every 4 min
- optional GitHub private-repo state persistence (STATE_GH_TOKEN + STATE_GH_REPO):
  restores state.json/convo.log/bot.log on cold start, backs them up periodically and on SIGTERM
- built-in daily report at DAILY_REPORT_AT (default 22:00 Asia/Tashkent) via daily_report.py
- bounds concurrent video uploads to stay well within 512 MB RAM
Flags:
  --no-bot     start bootstrap services (health/config/state/report) without Telegram polling (for tests)
  --selftest   run bot --selftest and exit
"""
import os, sys, time, json, base64, signal, threading, subprocess, importlib.util, traceback
import urllib.request, urllib.error, urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from datetime import datetime, timezone, timedelta

ROOT = os.path.dirname(os.path.abspath(__file__))
TASHKENT_TZ = timezone(timedelta(hours=5))
START_TIME = time.time()
BOOT_ID = str(int(START_TIME * 1000))
PRINT_LOCK = threading.Lock()
SYNC_FILES = ("state.json", "convo.log", "bot.log")
MAX_SYNC_BYTES = 600000  # keep well under GitHub Contents API 1 MB limit
MAX_LOCAL_LOG_BYTES = 4 * 1024 * 1024


def blog(msg):
    line = datetime.now(TASHKENT_TZ).strftime("%Y-%m-%d %H:%M:%S") + " [bootstrap] " + str(msg)
    with PRINT_LOCK:
        print(line, flush=True)


def setup_timezone():
    os.environ.setdefault("TZ", "Asia/Tashkent")
    if hasattr(time, "tzset"):
        try:
            time.tzset()
        except Exception:
            pass


def apply_config_from_env():
    raw = (os.environ.get("BOT_CONFIG_JSON") or "").strip()
    cfg_path = os.path.join(ROOT, "config.json")
    if raw:
        cfg = json.loads(raw)
        if not isinstance(cfg, dict):
            raise ValueError("BOT_CONFIG_JSON must be a JSON object")
        over = (os.environ.get("CFG_OVERRIDES_JSON") or "").strip()
        if over:
            cfg.update(json.loads(over))
        tg_tok = (os.environ.get("TG_BOT_TOKEN") or "").strip()
        if tg_tok:
            cfg["token"] = tg_tok
        tmp = cfg_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(cfg, f, ensure_ascii=False, indent=1)
        os.replace(tmp, cfg_path)
        try:
            if os.name != "nt":
                os.chmod(cfg_path, 0o600)
        except Exception:
            pass
        blog("config.json written from BOT_CONFIG_JSON (%d keys)" % len(cfg))
    elif os.path.exists(cfg_path):
        blog("using existing config.json")
    else:
        raise RuntimeError("Neither BOT_CONFIG_JSON env nor config.json found")


def tail_bytes(raw, limit=MAX_SYNC_BYTES):
    if len(raw) <= limit:
        return raw
    cut = raw[-limit:]
    nl = cut.find(b"\n")
    if 0 <= nl < len(cut) - 1:
        cut = cut[nl + 1:]
    return cut


def trim_local_logs():
    for name in ("bot.log", "convo.log"):
        p = os.path.join(ROOT, name)
        try:
            if os.path.exists(p) and os.path.getsize(p) > MAX_LOCAL_LOG_BYTES:
                data = tail_bytes(open(p, "rb").read(), MAX_LOCAL_LOG_BYTES // 2)
                with open(p, "wb") as f:
                    f.write(data)
                blog("trimmed local %s" % name)
        except Exception as e:
            blog("trim %s failed: %r" % (name, e))


def gh_request(method, url, token, body=None, timeout=20):
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(url, data=data, method=method, headers={
        "Authorization": "Bearer " + token,
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "jarvis-cloud-bootstrap",
        "Content-Type": "application/json",
    })
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read()
            return r.status, (json.loads(raw.decode("utf-8")) if raw else {})
    except urllib.error.HTTPError as e:
        raw = e.read()
        try:
            j = json.loads(raw.decode("utf-8")) if raw else {}
        except Exception:
            j = {"message": raw[:200].decode("utf-8", "replace")}
        return e.code, j


class GhStateStore(object):
    def __init__(self, token, repo):
        self.token = token
        self.repo = repo.strip().strip("/")
        self.branch = None
        self.shas = {}

    def api_base(self):
        return "https://api.github.com/repos/" + self.repo

    def get_branch(self):
        if not self.branch:
            st, obj = gh_request("GET", self.api_base(), self.token, timeout=20)
            if st == 200 and obj.get("default_branch"):
                self.branch = obj["default_branch"]
            else:
                self.branch = "main"
                blog("warning: could not read repo default_branch (HTTP %s), assuming main" % st)
        return self.branch

    def _file_url(self, name):
        return self.api_base() + "/contents/" + urllib.parse.quote(name) + "?ref=" + urllib.parse.quote(self.get_branch())

    def _put_url(self, name):
        return self.api_base() + "/contents/" + urllib.parse.quote(name)

    def get_remote(self, name):
        st, obj = gh_request("GET", self._file_url(name), self.token, timeout=25)
        if st == 404:
            self.shas.pop(name, None)
            return None, None
        if st == 200 and isinstance(obj, dict):
            sha = obj.get("sha")
            self.shas[name] = sha
            content = obj.get("content") or ""
            if content:
                return base64.b64decode("".join(content.split())), sha
            # fallback raw fetch if file returned no inline content
            url = obj.get("url")
            if url:
                req = urllib.request.Request(url, headers={
                    "Authorization": "Bearer " + self.token,
                    "Accept": "application/vnd.github.raw",
                    "User-Agent": "jarvis-cloud-bootstrap",
                })
                with urllib.request.urlopen(req, timeout=30) as r:
                    return r.read(), sha
            return b"", sha
        raise RuntimeError("GitHub get %s failed: HTTP %s %s" % (name, st, str(obj.get("message"))[:200]))

    def put_remote(self, name, data_bytes):
        if name not in self.shas:
            try:
                self.get_remote(name)
            except Exception as e:
                blog("pre-PUT get %s failed (will try create): %r" % (name, e))
        payload = {
            "message": "state backup: %s %s" % (name, datetime.now(TASHKENT_TZ).strftime("%Y-%m-%d %H:%M:%S")),
            "content": base64.b64encode(data_bytes).decode("ascii"),
            "branch": self.get_branch(),
        }
        if self.shas.get(name):
            payload["sha"] = self.shas[name]
        st, obj = gh_request("PUT", self._put_url(name), self.token, body=payload, timeout=30)
        if st in (409, 422):
            self.shas.pop(name, None)
            self.get_remote(name)
            if self.shas.get(name):
                payload["sha"] = self.shas[name]
            elif "sha" in payload:
                del payload["sha"]
            st, obj = gh_request("PUT", self._put_url(name), self.token, body=payload, timeout=30)
        if st in (200, 201):
            self.shas[name] = (obj.get("content") or {}).get("sha")
            return True
        blog("put_remote %s failed: HTTP %s %s" % (name, st, str(obj.get("message"))[:200]))
        return False


def restore_state(store):
    force = os.environ.get("FORCE_STATE_RESTORE", "0") == "1"
    for name in SYNC_FILES:
        p = os.path.join(ROOT, name)
        need = force or (not os.path.exists(p)) or os.path.getsize(p) == 0
        if not need:
            continue
        data, _ = store.get_remote(name)
        if data is not None and len(data) > 0:
            tmp = p + ".restore_tmp"
            with open(tmp, "wb") as f:
                f.write(data)
            os.replace(tmp, p)
            blog("restored %s from state repo (%d bytes)" % (name, len(data)))


def _file_sig(path):
    try:
        st = os.stat(path)
        return (st.st_size, st.st_mtime_ns)
    except OSError:
        return None


def read_for_sync(name):
    p = os.path.join(ROOT, name)
    if not os.path.exists(p):
        return None
    with open(p, "rb") as f:
        if name != "state.json":
            f.seek(0, os.SEEK_END)
            size = f.tell()
            if size > MAX_SYNC_BYTES:
                f.seek(size - MAX_SYNC_BYTES)
            else:
                f.seek(0)
            raw = f.read()
        else:
            raw = f.read()
    if name != "state.json":
        raw = tail_bytes(raw)
    return raw


def backup_once(store, force=False, backed_sig=None):
    for name in SYNC_FILES:
        p = os.path.join(ROOT, name)
        sig = _file_sig(p)
        if sig is None:
            continue
        if not force and backed_sig is not None and backed_sig.get(name) == sig:
            continue
        try:
            data = read_for_sync(name)
            if data is None:
                continue
            if store.put_remote(name, data):
                if backed_sig is not None:
                    backed_sig[name] = sig
        except Exception as e:
            blog("backup %s error: %r" % (name, e))
        time.sleep(1.2)


def state_backup_loop(store, stop_event):
    interval = max(30, int(os.environ.get("STATE_BACKUP_INTERVAL", "150")))
    backed_sig = {}
    stop_event.wait(15)
    while not stop_event.is_set():
        try:
            backup_once(store, force=False, backed_sig=backed_sig)
        except Exception as e:
            blog("backup loop error: %r" % e)
        stop_event.wait(interval)


def keepalive_url():
    base = (os.environ.get("SELF_PING_URL") or os.environ.get("RENDER_EXTERNAL_URL") or "").strip()
    if not base:
        return None
    u = base.rstrip("/")
    path = urllib.parse.urlparse(u).path.rstrip("/")
    if not path:
        u += "/healthz"
    return u


def keepalive_loop(stop_event):
    url = keepalive_url()
    if not url:
        blog("keepalive: no RENDER_EXTERNAL_URL/SELF_PING_URL set (ok for non-Render VPS)")
        return
    interval = max(60, int(os.environ.get("KEEPALIVE_SECONDS", "240")))
    fails = 0
    stop_event.wait(10)
    while not stop_event.is_set():
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "jarvis-self-keepalive/1.0"})
            with urllib.request.urlopen(req, timeout=25) as r:
                r.read(256)
            if fails >= 3:
                blog("keepalive recovered: %s" % url)
            fails = 0
        except Exception as e:
            fails += 1
            if fails >= 3:
                blog("keepalive warning (%d consecutive fails) for %s: %r" % (fails, url, e))
        stop_event.wait(interval)


def parse_hhmm(s):
    try:
        h, m = str(s).strip().split(":")
        h, m = int(h), int(m)
        if 0 <= h < 24 and 0 <= m < 60:
            return h, m
    except Exception:
        pass
    return 22, 0


def daily_report_due(now_dt, at_hhmm, last_done_date):
    h, m = parse_hhmm(at_hhmm)
    cur_min = now_dt.hour * 60 + now_dt.minute
    target_min = h * 60 + m
    today = now_dt.strftime("%Y-%m-%d")
    if target_min <= cur_min < target_min + 10 and last_done_date != today:
        return today
    return None


def daily_report_loop(stop_event):
    if os.environ.get("DAILY_REPORT_ENABLED", "1") == "0":
        blog("daily report scheduler disabled via DAILY_REPORT_ENABLED=0")
        return
    at = os.environ.get("DAILY_REPORT_AT", "22:00")
    last_done = None
    while not stop_event.is_set():
        try:
            due = daily_report_due(datetime.now(TASHKENT_TZ), at, last_done)
            if due:
                blog("running daily report (%s Tashkent)" % at)
                env = dict(os.environ, TZ="Asia/Tashkent")
                r = subprocess.run([sys.executable, os.path.join(ROOT, "daily_report.py")],
                                   cwd=ROOT, timeout=300, env=env)
                blog("daily report finished rc=%s" % r.returncode)
                if r.returncode == 0:
                    last_done = due
        except Exception as e:
            blog("daily report error: %r" % e)
        stop_event.wait(15)


class HealthHandler(BaseHTTPRequestHandler):
    server_version = "JarvisHealth/1.0"

    def _reply(self, head_only=False):
        body = json.dumps({"ok": True, "service": "claudegpt1940_bot", "boot_id": BOOT_ID,
                           "uptime_s": int(time.time() - START_TIME),
                           "tashkent": datetime.now(TASHKENT_TZ).strftime("%Y-%m-%d %H:%M:%S")}).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if not head_only:
            self.wfile.write(body)

    def do_GET(self):
        self._reply(False)

    def do_HEAD(self):
        self._reply(True)

    def log_message(self, fmt, *args):
        pass


class HealthServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def start_health_server(port):
    srv = HealthServer(("0.0.0.0", int(port)), HealthHandler)
    t = threading.Thread(target=srv.serve_forever, name="health-http", daemon=True)
    t.start()
    blog("health HTTP server listening on 0.0.0.0:%s (/healthz)" % port)
    return srv


def load_bot_module():
    path = os.path.join(ROOT, "jarvis_telegram_bot.py")
    spec = importlib.util.spec_from_file_location("jarvis_telegram_bot", path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["jarvis_telegram_bot"] = mod
    spec.loader.exec_module(mod)

    max_mb = (os.environ.get("MAX_VIDEO_MB") or "").strip()
    if max_mb:
        mod.TG_UPLOAD_LIMIT = int(float(max_mb) * 1024 * 1024)
        blog("video size cap set to %s MB" % max_mb)

    sem = threading.BoundedSemaphore(max(1, int(os.environ.get("MAX_PARALLEL_UPLOADS", "2"))))
    orig_send_video = mod.tg_send_video

    def limited_send_video(*a, **kw):
        with sem:
            return orig_send_video(*a, **kw)

    mod.tg_send_video = limited_send_video
    return mod


def main():
    setup_timezone()
    apply_config_from_env()
    trim_local_logs()

    token = (os.environ.get("STATE_GH_TOKEN") or "").strip()
    repo = (os.environ.get("STATE_GH_REPO") or "").strip()
    store = GhStateStore(token, repo) if (token and repo) else None

    active_mode = ("--no-bot" not in sys.argv) and (os.environ.get("POLLING_ENABLED", "1") != "0")
    if store and active_mode:
        for attempt in range(3):
            try:
                restore_state(store)
                break
            except Exception as e:
                blog("restore attempt %d failed: %r" % (attempt + 1, e))
                time.sleep(2 + 2 * attempt)
    elif store:
        blog("standby: not restoring state.json (only active mode restores & pushes state)")
    else:
        blog("state sync not configured (using local filesystem state)")

    port = int(os.environ.get("PORT", "10000"))
    try:
        start_health_server(port)
    except Exception as e:
        blog("health server bind failed on port %s: %r" % (port, e))

    stop_event = threading.Event()

    def _on_sigterm(signum, frame):
        blog("SIGTERM received: saving final state backup before exit")
        try:
            if store and active_mode:
                backup_once(store, force=True, backed_sig=None)
        except Exception as e:
            blog("final backup error: %r" % e)
        stop_event.set()
        os._exit(0)

    try:
        signal.signal(signal.SIGTERM, _on_sigterm)
    except Exception:
        pass

    threading.Thread(target=keepalive_loop, args=(stop_event,), name="keepalive", daemon=True).start()
    if active_mode:
        threading.Thread(target=daily_report_loop, args=(stop_event,), name="daily-report", daemon=True).start()
        if store:
            threading.Thread(target=state_backup_loop, args=(store, stop_event), name="state-backup", daemon=True).start()

    if not active_mode:
        blog("standby mode (--no-bot or POLLING_ENABLED=0): health+keepalive only (no polling, no state push, no report)")
        try:
            while not stop_event.is_set():
                time.sleep(1)
        except KeyboardInterrupt:
            pass
        return

    blog("starting jarvis_telegram_bot.main()")
    mod = load_bot_module()
    try:
        mod.main()
    except KeyboardInterrupt:
        if store:
            try:
                backup_once(store, force=True, backed_sig=None)
            except Exception:
                pass


if __name__ == "__main__":
    main()
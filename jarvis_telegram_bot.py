# -*- coding: utf-8 -*-
"""Jarvis Telegram bot: AI chat (Google Gemini REST) for the owner + "Admin bilan bog'lanish" relay for others."""
import os, sys, io, json, time, html, re, shutil, uuid, base64, random, copy, subprocess, tempfile, urllib.request, urllib.parse, urllib.error, threading, traceback

ROOT = os.path.dirname(os.path.abspath(__file__))
CFG = json.load(open(os.path.join(ROOT, "config.json"), encoding="utf-8"))
TOKEN = CFG["token"]
ADMIN_ID = int(CFG.get("admin_id", 8886217622))
ADMIN_USERNAME = CFG.get("admin_username", "Salohiddin_khan")
ALWAYS_ALLOW = set(int(x) for x in CFG.get("allowed_ids", [])) | {ADMIN_ID}
MODELS = CFG.get("models") or ["gemini-3.5-flash-lite"]
MAX_HISTORY = int(CFG.get("max_history", 24))
PERSONA = CFG["persona"]
TG = "https://api.telegram.org/bot" + TOKEN + "/"
GEM_URL = "https://generativelanguage.googleapis.com/v1beta/models/%s:generateContent"
STATE_PATH = os.path.join(ROOT, "state.json")
LOG_PATH = os.path.join(ROOT, "bot.log")
CONVO_PATH = os.path.join(ROOT, "convo.log")
STATE_LOCK = threading.RLock()
LOG_LOCK = threading.Lock()
CHAT_LOCKS = {}
CHAT_LOCKS_GUARD = threading.Lock()

BTN_ADMIN = "📩 (Muammo bormi) admin bilan bog'lanish"
BTN_ADMIN_OLD = ("📩 Admin bilan bog'lanish", "📩 (Muammo borm) admin bilan bog'lanish")
BTN_NEW = "🆕 Yangi suhbat"


def log(msg):
    line = time.strftime("%Y-%m-%d %H:%M:%S ") + str(msg)
    with LOG_LOCK:
        with open(LOG_PATH, "a", encoding="utf-8") as f:
            f.write(line + "\n")


def convo_log(chat_id, user_text, answer):
    """Record full user question + bot answer with exact time for the daily report."""
    rec = {"t": time.strftime("%Y-%m-%d %H:%M:%S"), "chat": str(chat_id),
           "u": str(user_text or ""), "a": str(answer or "")}
    with LOG_LOCK:
        with open(CONVO_PATH, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")


def load_state():
    try:
        st = json.load(open(STATE_PATH, encoding="utf-8"))
    except Exception:
        st = {}
    st.setdefault("offset", 0)
    st.setdefault("histories", {})
    st.setdefault("pending", {})
    st.setdefault("awaiting", {})
    st.setdefault("relay", {})
    st.setdefault("last_img", {})
    st.setdefault("video_usage", {})
    st.setdefault("video_last", {})
    st.setdefault("video_jobs", [])
    st.setdefault("video_busy", None)
    st["video_busy"] = None
    return st


def save_state(st):
    with STATE_LOCK:
        tmp = STATE_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(st, f, ensure_ascii=False, indent=1)
        os.replace(tmp, STATE_PATH)


def http_json(method, url, body=None, timeout=30, headers=None):
    data = json.dumps(body).encode("utf-8") if body is not None else None
    hd = {"content-type": "application/json"}
    if headers:
        hd.update(headers)
    req = urllib.request.Request(url, data=data, method=method, headers=hd)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        raw = r.read()
    return json.loads(raw.decode("utf-8")) if raw else None


# ---------------- keyboards ----------------
def kb_for(uid):
    if CFG.get("admin_contact", False):
        rows = [[{"text": BTN_ADMIN}], [{"text": BTN_NEW}]] if uid == ADMIN_ID else [[{"text": BTN_ADMIN}]]
        return {"keyboard": rows, "resize_keyboard": True, "is_persistent": True}
    if uid == ADMIN_ID:
        return {"keyboard": [[{"text": BTN_NEW}]], "resize_keyboard": True, "is_persistent": True}
    return {"remove_keyboard": True}


# ---------------- Gemini ----------------
def gemini_once(key, model, history, text):
    body = {"systemInstruction": {"parts": [{"text": PERSONA}]},
            "contents": list(history) + [{"role": "user", "parts": [{"text": text}]}],
            "generationConfig": {"temperature": 0.8}}
    return http_json("POST", GEM_URL % model, body, timeout=120, headers={"x-goog-api-key": key})


def ask_ai(history, text):
    key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not key:
        raise RuntimeError("GEMINI_API_KEY is not set in the environment")
    last_err = None
    for model in MODELS:
        try:
            r = gemini_once(key, model, history, text)
        except urllib.error.HTTPError as e:
            detail = e.read().decode("utf-8", "replace")[:200]
            last_err = "%s HTTP %s %s" % (model, e.code, detail)
            log("gemini error: " + last_err)
            continue
        except Exception as e:
            last_err = "%s %r" % (model, e)
            log("gemini error: " + last_err)
            continue
        cands = r.get("candidates") or []
        if not cands:
            last_err = "%s blocked: %s" % (model, str(r.get("promptFeedback"))[:200])
            log("gemini no candidates: " + last_err)
            continue
        content = cands[0].get("content") or {}
        parts = content.get("parts") or []
        text_out = "\n".join(p.get("text", "") for p in parts if isinstance(p.get("text"), str) and not p.get("thought")).strip()
        if not text_out:
            last_err = "%s empty reply finish=%s" % (model, cands[0].get("finishReason"))
            log("gemini empty: " + last_err)
            continue
        return text_out, content, model
    raise RuntimeError("all models failed: %s" % (last_err,))


# ---------------- video links (YouTube / Instagram / TikTok) ----------------
TG_UPLOAD_LIMIT = 47 * 1024 * 1024
VIDEO_URL_RE = re.compile(r"https?://(?:www\.|m\.|vm\.|vt\.|v\.)?(?:youtube\.com|youtu\.be|youtube-nocookie\.com|tiktok\.com|instagram\.com|instagr\.am)/[^\s<>\"']+", re.I)


def find_video_url(text):
    m = VIDEO_URL_RE.search(text or "")
    return m.group(0).rstrip(".,);!?") if m else None


def ffmpeg_exe():
    local = os.path.join(ROOT, "bin", "ffmpeg.exe")
    if os.path.exists(local):
        return local
    try:
        import imageio_ffmpeg
        p = imageio_ffmpeg.get_ffmpeg_exe()
        if p and os.path.exists(p):
            return p
    except Exception:
        pass
    return shutil.which("ffmpeg")


def _fsize(f):
    return f.get("filesize") or f.get("filesize_approx")


def remux_mp4(path, ff):
    if not ff:
        return None
    out = os.path.splitext(path)[0] + "_fix.mp4"
    try:
        subprocess.run([ff, "-y", "-loglevel", "error", "-i", path, "-c", "copy", "-movflags", "+faststart", out],
                       timeout=600, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except Exception:
        return None
    if os.path.exists(out) and os.path.getsize(out) > 0:
        try:
            os.remove(path)
        except Exception:
            pass
        return out
    return None


class _QuietLogger(object):
    def debug(self, msg):
        pass
    def info(self, msg):
        pass
    def warning(self, msg):
        pass
    def error(self, msg):
        pass


def _mp4_duration(path):
    """Read duration (seconds) from MP4 mvhd atom, or None if unreadable."""
    try:
        with open(path, "rb") as f:
            head = f.read(512 * 1024)
        i = head.find(b"mvhd")
        if i < 0 or i + 32 > len(head):
            return None
        import struct
        ver = head[i + 4]
        if ver == 1:
            ts = struct.unpack(">I", head[i + 24:i + 28])[0]
            dur = struct.unpack(">Q", head[i + 28:i + 36])[0]
        else:
            ts = struct.unpack(">I", head[i + 16:i + 20])[0]
            dur = struct.unpack(">I", head[i + 20:i + 24])[0]
        return float(dur) / ts if ts else None
    except Exception:
        return None


def _impersonate_target():
    try:
        from yt_dlp.networking.impersonate import ImpersonateTarget
        return ImpersonateTarget.from_str("chrome")
    except Exception:
        return None


CHROME_UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
_FF_X264_CACHE = {}


def video_candidates(info, has_ff):
    """Compact yt-dlp fallback format list (used only after direct HTTP download fails)."""
    formats = info.get("formats") or []
    progs = []
    for f in formats:
        fid = f.get("format_id")
        if fid is None:
            continue
        vc = f.get("vcodec")
        ac = f.get("acodec")
        if vc != "none" and ac != "none" and not str(fid).startswith("dash-"):
            progs.append((f.get("height") or 720, str(fid)))
    progs.sort(key=lambda x: x[0])
    out, seen = [], set()
    for _, fid in progs:
        if fid not in seen:
            seen.add(fid)
            out.append(fid)
    for sel in ("b[ext=mp4][vcodec^=avc1]/b[ext=mp4]/b", "b"):
        if sel not in seen:
            seen.add(sel)
            out.append(sel)
    return out[:4]


def _http_get_bytes(url, referer=None, timeout=25):
    headers = {"User-Agent": CHROME_UA, "Accept": "*/*"}
    if referer:
        headers["Referer"] = referer
    try:
        from curl_cffi import requests as creq
        r = creq.get(url, headers=headers, impersonate="chrome", timeout=timeout)
        if r.status_code == 200 and r.content:
            return r.content
    except Exception:
        pass
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def _stream_once(url, dest, headers, use_curl, timeout):
    t0 = time.time()
    got = 0
    limit = TG_UPLOAD_LIMIT
    min_speed_bps = 35 * 1024  # abort tarpits slower than ~35 KB/s average after grace period

    def consume_chunks(chunks):
        nonlocal got
        with open(dest, "wb") as out:
            for ch in chunks:
                if not ch:
                    continue
                out.write(ch)
                got += len(ch)
                el = time.time() - t0
                if got > limit:
                    raise RuntimeError("video exceeds upload limit")
                if el > 7.0 and got < el * min_speed_bps:
                    raise RuntimeError("download too slow (%.0f KB/s), aborting" % (got / 1024.0 / el))
                if el > timeout:
                    raise RuntimeError("download time limit exceeded")

    if use_curl:
        from curl_cffi import requests as creq
        r = creq.get(url, headers=headers, impersonate="chrome", timeout=timeout, stream=True)
        try:
            st = r.status_code
            if st not in (200, 206):
                raise RuntimeError("HTTP %s" % st)
            def gen():
                for ch in r.iter_content():
                    yield ch
            consume_chunks(gen())
        finally:
            try:
                r.close()
            except Exception:
                pass
    else:
        req = urllib.request.Request(url, headers=headers)
        with urllib.request.urlopen(req, timeout=timeout) as r:
            st = getattr(r, "status", 200)
            if st not in (200, 206):
                raise RuntimeError("HTTP %s" % st)
            def gen2():
                while True:
                    ch = r.read(65536)
                    if not ch:
                        break
                    yield ch
            consume_chunks(gen2())
    if got < 15000:
        raise RuntimeError("downloaded file too small (%d bytes)" % got)
    return got, round(time.time() - t0, 2)


def stream_download(url, dest, referer="https://www.instagram.com/", timeout=22):
    headers = {"User-Agent": CHROME_UA, "Accept": "*/*", "Accept-Language": "en-US,en;q=0.9"}
    if referer:
        headers["Referer"] = referer
    last = None
    for use_curl in (True, False):
        try:
            return _stream_once(url, dest, headers, use_curl, timeout)
        except Exception as e:
            last = e
            try:
                if os.path.exists(dest):
                    os.remove(dest)
            except Exception:
                pass
    raise last if isinstance(last, Exception) else RuntimeError("stream download failed")


def _has_codec_atom(path, atom):
    try:
        with open(path, "rb") as f:
            data = f.read(524288)
        return atom in data
    except Exception:
        return False


def _ffmpeg_has_libx264(ff):
    if not ff:
        return False
    if ff in _FF_X264_CACHE:
        return _FF_X264_CACHE[ff]
    ok = False
    try:
        out = subprocess.run([ff, "-hide_banner", "-encoders"], capture_output=True, timeout=20).stdout.decode("utf-8", "replace")
        ok = "libx264" in out
    except Exception:
        ok = False
    _FF_X264_CACHE[ff] = ok
    return ok


def _probe_dimensions(path):
    ff = ffmpeg_exe()
    probe = None
    if ff and os.path.exists(ff):
        probe = os.path.join(os.path.dirname(ff), "ffprobe")
        if not os.path.exists(probe):
            probe = None
    probe = probe or shutil.which("ffprobe")
    if not probe:
        return None, None
    try:
        out = subprocess.run([probe, "-v", "error", "-select_streams", "v:0",
                              "-show_entries", "stream=width,height", "-of", "json", path],
                             capture_output=True, timeout=15).stdout.decode("utf-8", "replace")
        st = (json.loads(out).get("streams") or [{}])[0]
        return st.get("width"), st.get("height")
    except Exception:
        return None, None


def ensure_playable_mp4(path, info, ff):
    """Ensure H.264 video inside MP4 container with faststart (Telegram inline playback)."""
    vc = (info.get("vcodec") or "")
    if not vc and isinstance(info.get("requested_downloads"), list) and info["requested_downloads"]:
        vc = info["requested_downloads"][0].get("vcodec") or ""
    vc = (vc or "").lower()
    if not vc and _has_codec_atom(path, b"avc1"):
        vc = "avc1"
        info["vcodec"] = "avc1"
    if not ff:
        return path
    if vc.startswith("avc1"):
        fixed = remux_mp4(path, ff) or path
        return fixed
    # VP9 / AV1 or unknown codec: convert to H.264 if encoder exists
    if not _ffmpeg_has_libx264(ff):
        return remux_mp4(path, ff) or path
    w, h = _probe_dimensions(path)
    cmd = [ff, "-y", "-loglevel", "error", "-i", path]
    if (h and h > 1280) or (w and w > 1280):
        if h and h >= (w or 0):
            cmd += ["-vf", "scale=-2:1280"]
        else:
            cmd += ["-vf", "scale=1280:-2"]
    cmd += ["-c:v", "libx264", "-preset", "veryfast", "-crf", "26", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-b:a", "128k", "-movflags", "+faststart"]
    out = os.path.splitext(path)[0] + "_h264.mp4"
    cmd.append(out)
    try:
        r = subprocess.run(cmd, capture_output=True, timeout=120)
        if r.returncode == 0 and os.path.exists(out) and os.path.getsize(out) > 1024:
            try:
                os.remove(path)
            except Exception:
                pass
            info["vcodec"] = "avc1"
            return out
        log("h264 transcode failed rc=%s stderr=%s" % (r.returncode, r.stderr.decode("utf-8", "replace")[-350:]))
    except Exception as e:
        log("h264 transcode exc: %s" % str(e)[:200])
    try:
        if os.path.exists(out):
            os.remove(out)
    except Exception:
        pass
    return remux_mp4(path, ff) or path


def _ig_referer(url):
    if "tiktok" in url or "tikwm" in url:
        return "https://www.tiktok.com/"
    return "https://www.instagram.com/"


def _is_instagram_url(url):
    return "instagram.com" in (url or "").lower() or "instagr.am" in (url or "").lower()


def instagram_direct_download(info, workdir, ff):
    """Download IG progressive MP4s (H.264+AAC) directly over HTTP with Chrome UA + Referer (fast on cloud IPs)."""
    formats = info.get("formats") or []
    progs = []
    dash_v = []
    auds = []
    for f in formats:
        u = f.get("url")
        if not u:
            continue
        vc = f.get("vcodec")
        ac = f.get("acodec")
        fid = str(f.get("format_id") or "")
        if fid.startswith("dash-") or vc == "none" or ac == "none":
            if vc != "none" and not fid.endswith("a") and ac == "none":
                dash_v.append(f)
            elif ac != "none" and vc == "none":
                auds.append(f)
            continue
        progs.append(f)
    # order progressive: known progressive ids 1,2,3 first then by height ascending
    pref = {"1": 0, "2": 1, "3": 2}
    progs.sort(key=lambda f: (pref.get(str(f.get("format_id")), 3), f.get("height") or 9999))
    candidates = []
    for f in progs[:4]:
        candidates.append((f, None))
    # DASH pairs as secondary (audio on m4a, video on vp09/avc1)
    if dash_v and auds:
        aud = auds[0]
        dash_sorted = sorted(dash_v, key=lambda f: (0 if (f.get("vcodec") or "").startswith("avc1") else 1, f.get("height") or 9999))
        for v in dash_sorted[:2]:
            candidates.append((v, aud))

    last_err = None
    orig_dur = info.get("duration") or 0
    for idx, (vf, af) in enumerate(candidates):
        try:
            vpath = os.path.join(workdir, "v_%d.mp4" % idx)
            ref = vf.get("referer") or _ig_referer(vf["url"])
            got, dt = stream_download(vf["url"], vpath, referer=ref, timeout=22)
            log("ig direct part video #%d downloaded %.2f MB in %.1fs url=%s" % (idx, got / 1048576.0, dt, (vf["url"].split("/")[2] if "://" in vf["url"] else "")))
            path = vpath
            if af is not None:
                apath = os.path.join(workdir, "a_%d.m4a" % idx)
                try:
                    agot, adt = stream_download(af["url"], apath, referer=_ig_referer(af["url"]), timeout=20)
                except Exception:
                    agot = 0
                merged = os.path.join(workdir, "merged_%d.mp4" % idx)
                if agot and ff:
                    r = subprocess.run([ff, "-y", "-loglevel", "error", "-i", vpath, "-i", apath, "-c", "copy", "-movflags", "+faststart", merged],
                                       capture_output=True, timeout=60)
                    if r.returncode == 0 and os.path.exists(merged) and os.path.getsize(merged) > 20000:
                        path = merged
                        log("ig dash merged (%.2f MB)" % (os.path.getsize(merged) / 1048576.0))
            dur = _mp4_duration(path)
            # guard against tiny thumbnail/intro clips if duration known
            if dur is not None and orig_dur and orig_dur >= 8 and dur < max(2.0, orig_dur * 0.3):
                last_err = RuntimeError("preview clip only (%.2fs vs %ss)" % (dur, orig_dur))
                log("ig direct candidate %d rejected: %s" % (idx, last_err))
                continue
            vc = vf.get("vcodec") or ("avc1" if _has_codec_atom(path, b"avc1") else "")
            info2 = dict(info)
            if vc:
                info2["vcodec"] = vc
            path = ensure_playable_mp4(path, info2, ff)
            if os.path.getsize(path) > TG_UPLOAD_LIMIT:
                last_err = RuntimeError("video too big")
                continue
            return path, info2
        except Exception as e:
            last_err = e
            log("ig direct candidate %d failed: %s" % (idx, str(e)[:180]))
    raise last_err if isinstance(last_err, Exception) else RuntimeError("instagram direct download failed")


def tikwm_download(url, workdir):
    """Free TikTok downloader via TikWM."""
    api = "https://www.tikwm.com/api/?hd=1&url=" + urllib.parse.quote(url, safe="")
    raw = _http_get_bytes(api, referer="https://www.tikwm.com/", timeout=20)
    data = json.loads(raw.decode("utf-8", "replace"))
    if data.get("code") != 0 or not isinstance(data.get("data"), dict):
        raise RuntimeError("tikwm: %s" % (str(data.get("msg") or "no data")[:120]))
    d = data["data"]
    urls = []
    for key in ("hdplay", "play", "wmplay"):
        p = d.get(key)
        if not p:
            continue
        if p.startswith("/"):
            p = "https://www.tikwm.com" + p
        elif not p.startswith("http"):
            p = "https://www.tikwm.com/" + p.lstrip("/")
        if p not in urls:
            urls.append(p)
    if not urls:
        raise RuntimeError("tikwm: no play url")
    os.makedirs(workdir, exist_ok=True)
    path = os.path.join(workdir, "vid.mp4")
    last_err = None
    for u in urls:
        try:
            stream_download(u, path, referer="https://www.tikwm.com/", timeout=40)
            last_err = None
            break
        except Exception as e:
            last_err = e
            path = os.path.join(workdir, "vid_retry.mp4")
    if last_err is not None:
        raise last_err
    author = d.get("author")
    info = {"title": d.get("title") or "",
            "uploader": (author.get("nickname") if isinstance(author, dict) else (author or "")) or "",
            "duration": d.get("duration") or 0, "ext": "mp4", "vcodec": "avc1", "acodec": "mp4a"}
    return path, info


def _dl_with_ytdlp(url, workdir, base, info, fmts):
    import yt_dlp
    last_err = None
    for fmt in fmts[:4]:
        for fn in os.listdir(workdir):
            try:
                os.remove(os.path.join(workdir, fn))
            except Exception:
                pass
        opts = dict(base)
        opts["format"] = fmt
        opts["socket_timeout"] = 10
        opts["retries"] = 1
        opts["fragment_retries"] = 1
        hh = dict(opts.get("http_headers") or {})
        hh.setdefault("User-Agent", CHROME_UA)
        if _is_instagram_url(url):
            hh.setdefault("Referer", "https://www.instagram.com/")
            hh.setdefault("Accept", "*/*")
        opts["http_headers"] = hh
        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                got = ydl.process_ie_result(copy.deepcopy(info), download=True)
        except Exception as e:
            last_err = e
            log("video candidate %s failed: %s" % (fmt, str(e)[:180]))
            continue
        if got:
            info = got
        files = [os.path.join(workdir, f) for f in os.listdir(workdir)
                 if not f.endswith((".part", ".ytdl", ".temp")) and os.path.isfile(os.path.join(workdir, f)) and os.path.getsize(os.path.join(workdir, f)) > 0]
        if not files:
            last_err = "no file produced"
            continue
        path = max(files, key=os.path.getsize)
        orig_dur = info.get("duration") or 0
        d = _mp4_duration(path)
        if orig_dur >= 5 and d is not None and d < max(2.0, orig_dur * 0.25):
            last_err = "preview clip only (%.2fs)" % d
            continue
        if os.path.splitext(path)[1].lower() != ".mp4":
            fixed = remux_mp4(path, base.get("ffmpeg_location"))
            if fixed:
                path = fixed
        if os.path.getsize(path) > TG_UPLOAD_LIMIT:
            last_err = "file too big (%d bytes)" % os.path.getsize(path)
            continue
        return path, info
    raise last_err if isinstance(last_err, Exception) else RuntimeError("video download failed: %s" % (last_err,))


def _ytdlp_extract(url, opts):
    import yt_dlp
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(url, download=False)
    if info and info.get("_type") == "playlist":
        entries = [e for e in (info.get("entries") or []) if e]
        if entries:
            info = entries[0]
    return info


def download_video(url, workdir):
    import yt_dlp
    os.makedirs(workdir, exist_ok=True)
    ff = ffmpeg_exe()
    is_yt = bool(re.search(r"(?:youtube\.com|youtu\.be|youtube-nocookie\.com)", url, re.I))
    is_tt = "tiktok.com" in url.lower() or "vt.tiktok" in url.lower()
    is_ig = _is_instagram_url(url)
    imp = _impersonate_target()

    if is_tt:
        try:
            return tikwm_download(url, workdir)
        except Exception as e:
            log("tikwm failed (%s), trying yt-dlp" % str(e)[:200])

    base = {"quiet": True, "no_warnings": True, "noprogress": True, "logger": _QuietLogger(),
            "noplaylist": True, "restrictfilenames": True,
            "socket_timeout": 12, "retries": 2, "fragment_retries": 2, "file_access_retries": 1,
            "extractor_retries": 1, "nocheckcertificate": True,
            "outtmpl": os.path.join(workdir, "vid.%(ext)s"), "merge_output_format": "mp4"}
    if ff:
        base["ffmpeg_location"] = ff

    # YouTube works best with default client; IG/TikTok benefit from Chrome TLS impersonation on extract.
    modes = []
    if is_yt:
        modes.append(None)
        if imp is not None:
            modes.append(imp)
    else:
        if imp is not None:
            modes.append(imp)
        modes.append(None)

    last_err = None
    for m_imp in modes:
        b = dict(base)
        if m_imp is not None:
            b["impersonate"] = m_imp
        try:
            info = _ytdlp_extract(url, b)
        except Exception as e:
            last_err = e
            log("video extract failed (imp=%s) url=%s: %s" % (bool(m_imp), url, str(e)[:300]))
            msg = str(e)
            if "Unsupported URL" in msg or "is not a valid URL" in msg:
                raise RuntimeError("unsupported link")
            continue
        try:
            if is_ig:
                try:
                    path, info2 = instagram_direct_download(info, workdir, ff)
                    if os.path.getsize(path) <= TG_UPLOAD_LIMIT:
                        return path, info2
                except Exception as de:
                    log("ig direct path failed, falling back to ytdlp: %s" % str(de)[:200])
            cands = video_candidates(info, bool(ff))
            path, info2 = _dl_with_ytdlp(url, workdir, b, info, cands)
            path = ensure_playable_mp4(path, info2, ff)
            if os.path.getsize(path) <= TG_UPLOAD_LIMIT:
                return path, info2
            last_err = RuntimeError("video too big after processing")
        except Exception as e:
            last_err = e
            log("video download mode imp=%s failed url=%s: %s" % (bool(m_imp), url, str(e)[:250]))
            continue

    if is_tt:
        try:
            return tikwm_download(url, workdir)
        except Exception as e:
            last_err = e
    raise RuntimeError("video download failed: %s" % (last_err,))


def tg_send_video(chat_id, path, caption="", reply_to=None, timeout=300):
    boundary = "----JarvisBot" + uuid.uuid4().hex
    body = []
    def field(name, value):
        body.append(("--%s\r\nContent-Disposition: form-data; name=\"%s\"\r\n\r\n%s\r\n" % (boundary, name, value)).encode("utf-8"))
    field("chat_id", chat_id)
    field("supports_streaming", "true")
    if caption:
        field("caption", caption[:1024])
    if reply_to:
        field("reply_to_message_id", reply_to)
        field("allow_sending_without_reply", "true")
    body.append(("--%s\r\nContent-Disposition: form-data; name=\"video\"; filename=\"%s\"\r\nContent-Type: video/mp4\r\n\r\n" % (boundary, os.path.basename(path))).encode("utf-8"))
    with open(path, "rb") as f:
        body.append(f.read())
    body.append(("\r\n--%s--\r\n" % boundary).encode("utf-8"))
    data = b"".join(body)
    last = {"ok": False, "description": "not attempted"}
    for attempt in range(3):
        req = urllib.request.Request(TG + "sendVideo", data=data, method="POST",
                                     headers={"Content-Type": "multipart/form-data; boundary=" + boundary})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            last = {"ok": False, "description": "HTTP %s %s" % (e.code, e.read().decode("utf-8", "replace")[:300])}
            if e.code >= 500 or e.code == 429:
                time.sleep(2 + 2 * attempt)
                continue
            return last
        except Exception as e:
            last = {"ok": False, "description": repr(e)}
            log("sendVideo attempt %d failed: %s" % (attempt + 1, str(e)[:200]))
            time.sleep(2 + 2 * attempt)
    return last


def video_caption(info, size_mb):
    title = (info.get("title") or "").strip()
    up = (info.get("uploader") or info.get("channel") or info.get("creator") or "").strip()
    dur = info.get("duration") or 0
    meta = []
    if up:
        meta.append(up[:80])
    if dur:
        meta.append("%d:%02d" % (int(dur) // 60, int(dur) % 60))
    meta.append("%.1f MB" % size_mb)
    cap = ((title[:200] + "\n") if title else "") + " • ".join(meta)
    return cap[:1024]


def handle_video_link(chat_id, uid, url, msg_id=None):
    kb = kb_for(uid)
    log("video link chat=%s url=%s" % (chat_id, url))
    ph = send(chat_id, "⏳ Video yuklanmoqda, biroz kuting…")
    wd = os.path.join(ROOT, "dl_cache", uuid.uuid4().hex[:12])
    path = None
    t0 = time.time()
    try:
        path, info = download_video(url, wd)
    except Exception as e:
        log("video download failed url=%s: %s" % (url, str(e)[:500]))
        err = str(e).lower()
        if "unsupported link" in err:
            usermsg = "⚠️ Bu havolani qo'llab-quvvatlamayman. Faqat YouTube, TikTok va Instagram havolalari."
        elif "empty media response" in err or "login required" in err or "cookies" in err or "private" in err or "sign in to confirm" in err:
            usermsg = "⚠️ Bu videoni yuklab bo'lmadi (yopiq hisob yoki platforma cheklovi). Ochiq (public) havola yuboring."
        elif "too big" in err:
            usermsg = "⚠️ Video hajmi juda katta (Telegram limiti ~50 MB). Qisqaroq yoki past sifatli videoni yuboring."
        elif "timed out" in err or "timeout" in err or "connection" in err or "network" in err:
            usermsg = "⚠️ Aloqa uzildi (tarmoq sekin). Birozdan so'ng qayta urinib ko'ring."
        else:
            usermsg = "⚠️ Videoni yuklab bo'lmadi. Havola ochiq/public ekanini tekshiring va qayta yuboring."
        edit_or_send(chat_id, ph, usermsg, keyboard=kb)
        shutil.rmtree(wd, ignore_errors=True)
        return
    t1 = time.time()
    try:
        size_mb = os.path.getsize(path) / 1048576.0
        log("video downloaded %.2f MB in %.1fs (%.0f KB/s) url=%s" % (size_mb, t1 - t0, size_mb * 1024 / max(t1 - t0, 0.01), url))
        r = tg_send_video(chat_id, path, video_caption(info or {}, size_mb), reply_to=msg_id)
        t2 = time.time()
        ok = bool(r and r.get("ok"))
        if not ok:
            log("sendVideo failed: %s" % str(r)[:400])
        log("video sent chat=%s ok=%s %.1f MB in %.1fs (upload %.0f KB/s) url=%s" % (
            chat_id, ok, size_mb, t2 - t0, size_mb * 1024 / max(t2 - t1, 0.01), url))
        edit_or_send(chat_id, ph, ("✅ Tayyor — %.1f MB" % size_mb) if ok else "⚠️ Videoni Telegramga yuborishda xatolik yuz berdi.", keyboard=kb)
    finally:
        shutil.rmtree(wd, ignore_errors=True)


# ---------------- image generation ----------------
IMAGE_INTENT_RES = [
    re.compile(r"\b(chiz|chizing|chizib|chizish|chizardan|chizgin|draw|paint|sketch)\b", re.I),
    re.compile(r"\b(rasm|surat|картинк\w*|изображени\w*|picture|image|illustration|logo|poster)\b.{0,40}\b(chiz\w*|yarat\w*|yasa\w*|tayyorla\w*|qilib ber\w*|нарисуй\w*|сдела\w*|созда\w*|сгенер\w*|draw\w*|create\w*|generate\w*|make\w*|paint\w*|sketch\w*)\b", re.I),
    re.compile(r"\b(нарисуй|сгенерируй|создай картинку|generate (an? )?(image|picture|photo)|create (an? )?(image|picture|photo)|make (an? )?(image|picture|photo)|paint me|draw me)\b", re.I),
]
IMAGE_CMDS = ("/image", "/rasm", "/draw", "/img", "/picture")


def image_prompt_from(text):
    t = (text or "").strip()
    low = t.lower()
    for cmd in IMAGE_CMDS:
        if low == cmd or low.startswith(cmd + " ") or low.startswith(cmd + "\n"):
            return t[len(cmd):].strip(" :—-\n")
    if low.startswith("/"):
        return None
    for rx in IMAGE_INTENT_RES:
        if rx.search(low):
            return t
    return None


def img_today():
    return time.strftime("%Y-%m-%d")


def image_quota_ok(st, uid):
    if uid == ADMIN_ID:
        return True, ""
    unlimited = CFG.get("image_unlimited_ids") or []
    try:
        unlimited = {int(x) for x in unlimited}
    except Exception:
        unlimited = set()
    if int(uid) in unlimited:
        return True, ""
    per = int(CFG.get("image_daily_per_user", 5) or 0)
    total_cap = int(CFG.get("image_daily_total", 0) or 0)
    u = st.get("img_usage") or {}
    if u.get("date") != img_today():
        return True, ""
    if per > 0 and int((u.get("users") or {}).get(str(uid), 0)) >= per:
        return False, "limit_user"
    if total_cap > 0 and int(u.get("total", 0)) >= total_cap:
        return False, "limit_total"
    return True, ""


def image_usage_add(st, uid):
    u = st.get("img_usage") or {}
    if u.get("date") != img_today():
        u = {"date": img_today(), "users": {}, "total": 0}
    users = u.setdefault("users", {})
    users[str(uid)] = int(users.get(str(uid), 0)) + 1
    u["total"] = int(u.get("total", 0)) + 1
    st["img_usage"] = u


GEMINI_IMG_STATE = {"blocked_until": 0.0, "last_error": ""}


def gemini_image_blocked():
    return time.time() < GEMINI_IMG_STATE.get("blocked_until", 0)


def gemini_image(prompt):
    if gemini_image_blocked():
        raise RuntimeError("gemini image cooling down after quota error")
    key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not key:
        raise RuntimeError("GEMINI_API_KEY is not set")
    last = None
    for model in (CFG.get("image_models") or ["gemini-3.1-flash-image"]):
        body = {"contents": [{"role": "user", "parts": [{"text": prompt}]}],
                "generationConfig": {"responseModalities": ["TEXT", "IMAGE"]}}
        try:
            r = http_json("POST", GEM_URL % model, body, timeout=180, headers={"x-goog-api-key": key})
        except urllib.error.HTTPError as e:
            last = "%s HTTP %s %s" % (model, e.code, e.read().decode("utf-8", "replace")[:200])
            log("image gemini error: " + last)
            continue
        except Exception as e:
            last = "%s %r" % (model, e)
            log("image gemini error: " + last)
            continue
        cands = r.get("candidates") or []
        if not cands:
            last = "%s no candidates %s" % (model, str(r.get("promptFeedback"))[:150])
            continue
        parts = (cands[0].get("content") or {}).get("parts") or []
        for p in parts:
            d = p.get("inlineData") or p.get("inline_data")
            if d and d.get("data"):
                mime = d.get("mimeType") or d.get("mime_type") or "image/png"
                try:
                    data = base64.b64decode(d["data"])
                except Exception:
                    continue
                if data:
                    return data, mime, model
        txt = " ".join(p.get("text", "") for p in parts if p.get("text"))
        last = "%s returned no image: %s" % (model, txt[:150])
        log("image gemini: " + last)
    if last and "HTTP 429" in last:
        GEMINI_IMG_STATE["blocked_until"] = time.time() + float(CFG.get("image_gemini_cooldown", 900))
        GEMINI_IMG_STATE["last_error"] = last[:200]
    raise RuntimeError(last or "gemini image failed")


def pollinations_image(prompt):
    w = int(CFG.get("image_width", 1024))
    h = int(CFG.get("image_height", 1024))
    q = urllib.parse.quote(prompt[:1500], safe="")
    seed = random.randint(1, 999999999)
    url = "https://image.pollinations.ai/prompt/%s?width=%d&height=%d&nologo=true&seed=%d" % (q, w, h, seed)
    last = None
    for attempt in range(4):
        wait = 3
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (JarvisBot)"})
            with urllib.request.urlopen(req, timeout=150) as r:
                data = r.read()
            if data[:3] == b"\xff\xd8\xff":
                return data, "image/jpeg", "pollinations"
            if data[:8] == b"\x89PNG\r\n\x1a\n":
                return data, "image/png", "pollinations"
            last = "unexpected response (%d bytes): %s" % (len(data), data[:120])
        except urllib.error.HTTPError as e:
            body = e.read().decode("utf-8", "replace")[:400]
            last = "HTTP %s %s" % (e.code, body)
            m = re.search(r"etry after (\d+)", body)
            if m:
                wait = min(int(m.group(1)) + 2, 70)
        except Exception as e:
            last = repr(e)
        log("pollinations attempt %d failed (waiting %ss): %s" % (attempt + 1, wait, str(last)[:200]))
        time.sleep(wait)
    raise RuntimeError(last or "pollinations failed")

def cloudflare_image(prompt):
    # Cloudflare Workers AI (FLUX.1 [schnell]) - free daily neurons, no watermark
    acc = (CFG.get("image_cf_account") or "").strip()
    tok = (CFG.get("image_cf_token") or "").strip()
    if not acc or not tok:
        raise RuntimeError("cloudflare image backend is not configured")
    models = CFG.get("image_cf_models") or ["@cf/black-forest-labs/flux-1-schnell"]
    last = None
    for model in models:
        url = "https://api.cloudflare.com/client/v4/accounts/%s/ai/run/%s" % (acc, model)
        body = {"prompt": prompt[:2000], "steps": int(CFG.get("image_cf_steps", 4))}
        req = urllib.request.Request(url, data=json.dumps(body).encode("utf-8"), method="POST",
                                     headers={"Authorization": "Bearer " + tok, "Content-Type": "application/json",
                                              "User-Agent": "JarvisBot/1.0"})
        try:
            with urllib.request.urlopen(req, timeout=150) as r:
                d = json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            last = "cloudflare %s HTTP %s %s" % (model, e.code, e.read().decode("utf-8", "replace")[:300])
            log("cloudflare image error: " + last)
            continue
        except Exception as e:
            last = "cloudflare %s %r" % (model, e)
            log("cloudflare image error: " + last)
            continue
        img = (d.get("result") or {}).get("image") if isinstance(d, dict) else None
        if not img:
            last = "cloudflare %s no image: %s" % (model, str(d)[:200])
            log("cloudflare image: " + last)
            continue
        try:
            data = base64.b64decode(img)
        except Exception:
            last = "cloudflare bad base64"
            continue
        name = model.split("/")[-1]
        if data[:2] == b"\xff\xd8":
            return data, "image/jpeg", "cloudflare:" + name
        if data[:8] == b"\x89PNG\r\n\x1a\n":
            return data, "image/png", "cloudflare:" + name
        last = "cloudflare unknown image data"
    raise RuntimeError(last or "cloudflare image failed")


import io, json, urllib.request, urllib.parse, time

def hf_image(prompt, use_auth=True):
    # Hugging Face Space: black-forest-labs/FLUX.1-schnell (ZeroGPU: 5 min/day authed, 2 min/day anonymous)
    tok = str(CFG.get("hf_token") or os.environ.get("HF_TOKEN", "") or "").strip()
    space = str(CFG.get("image_hf_space") or "black-forest-labs/FLUX.1-schnell").strip()
    if use_auth and not tok:
        raise RuntimeError("hf image backend is not configured (no hf_token)")
    host = "https://" + space.lower().replace("/", "-").replace(".", "-") + ".hf.space/gradio_api"
    H = {"Authorization": "Bearer " + tok} if use_auth else {}
    w = min(max(int(CFG.get("image_width", 1024)), 256), 1024)
    h = min(max(int(CFG.get("image_height", 1024)), 256), 1024)
    steps = int(CFG.get("image_hf_steps", 4))
    payload = {"data": [prompt[:2000], 0, True, w, h, steps]}
    req = urllib.request.Request(host + "/call/infer", data=json.dumps(payload).encode("utf-8"),
        method="POST", headers=dict(H, **{"Content-Type": "application/json"}))
    with urllib.request.urlopen(req, timeout=90) as r:
        res = json.loads(r.read().decode("utf-8"))
    eid = res.get("event_id")
    if not eid:
        raise RuntimeError("hf space no event_id: %s" % str(res)[:200])
    req = urllib.request.Request(host + "/call/infer/" + eid, headers=H)
    with urllib.request.urlopen(req, timeout=300) as r:
        sse = r.read().decode("utf-8", "replace")
    data = None
    for line in sse.splitlines():
        if line.startswith("data: "):
            try:
                ev = json.loads(line[6:])
                if isinstance(ev, list) and ev and isinstance(ev[0], dict):
                    data = ev[0]
                elif isinstance(ev, dict) and ev.get("error"):
                    raise RuntimeError("hf space error: %s" % str(ev["error"])[:250])
                elif ev is None:
                    raise RuntimeError("hf space quota / GPU limit (event data null)")
            except json.JSONDecodeError:
                continue
    if not isinstance(data, dict) or not data.get("url"):
        raise RuntimeError("hf space no image: %s" % sse[:250])
    img_url = data["url"]
    if img_url.startswith("/"):
        img_url = host.replace("/gradio_api", "") + img_url
    req = urllib.request.Request(img_url, headers={"User-Agent": "JarvisBot/1.0"})
    with urllib.request.urlopen(req, timeout=120) as r:
        raw = r.read()
    if raw[:2] == b"\xff\xd8":
        return raw, "image/jpeg", "hf:flux-schnell"
    if raw[:8] == b"\x89PNG\r\n\x1a\n":
        return raw, "image/png", "hf:flux-schnell"
    # WEBP -> JPEG for Telegram
    try:
        from PIL import Image
        im = Image.open(io.BytesIO(raw)).convert("RGB")
        out = io.BytesIO()
        im.save(out, format="JPEG", quality=92)
        return out.getvalue(), "image/jpeg", "hf:flux-schnell"
    except Exception as e:
        raise RuntimeError("hf image decode failed: %r" % e)


def pollinations_flux_image(prompt):
    # gen.pollinations.ai FLUX route: keyless, no watermark, fast (quality verified via vision)
    w = min(max(int(CFG.get("image_width", 1024)), 256), 1024)
    h = min(max(int(CFG.get("image_height", 1024)), 256), 1024)
    q = urllib.parse.quote(prompt[:1500], safe="")
    url = "https://gen.pollinations.ai/image/%s?model=flux&width=%d&height=%d&seed=%d" % (q, w, h, random.randint(1, 999999999))
    last = None
    for attempt in range(2):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (JarvisBot)"})
            with urllib.request.urlopen(req, timeout=120) as r:
                raw = r.read()
            if raw[:2] == b"\xff\xd8":
                return raw, "image/jpeg", "pollinations-flux"
            last = "unexpected response (%d bytes)" % len(raw)
        except urllib.error.HTTPError as e:
            last = "pollinations flux HTTP %s %s" % (e.code, e.read().decode("utf-8", "replace")[:200])
        except Exception as e:
            last = "pollinations flux %r" % e
        log("pollinations flux attempt %d failed: %s" % (attempt + 1, str(last)[:200]))
        time.sleep(2)
    raise RuntimeError(last or "pollinations flux failed")


def generate_image(prompt):
    # Cloudflare Workers AI (FLUX) first; Gemini / Nano Banana only as a secondary fallback.
    # Pollinations was removed at the owner's request and is never called.
    backend = (CFG.get("image_backend") or "hf").lower()
    order = ["cloudflare", "hf", "pollinations_flux", "gemini"] if backend in ("hf", "cloudflare", "auto", "") else ["gemini", "cloudflare", "hf", "pollinations_flux"]
    last = None
    for b in order:
        if b == "gemini" and gemini_image_blocked():
            log("gemini image skipped (cooldown)")
            continue
        try:
            if b == "hf":
                try:
                    return hf_image(prompt, use_auth=True)
                except Exception as e1:
                    log("hf image (authed) failed: %s" % str(e1)[:250])
                    return hf_image(prompt, use_auth=False)
            if b == "pollinations_flux":
                return pollinations_flux_image(prompt)
            if b == "cloudflare":
                return cloudflare_image(prompt)
            return gemini_image(prompt)
        except Exception as e:
            last = e
            log("image backend %s failed: %s" % (b, str(e)[:300]))
    raise RuntimeError(str(last))

def tg_send_upload(method, fields, file_field, path, mime, timeout=180):
    boundary = "----JarvisBot" + uuid.uuid4().hex
    body = []
    for name, value in (fields or {}).items():
        body.append(("--%s\r\nContent-Disposition: form-data; name=\"%s\"\r\n\r\n%s\r\n" % (boundary, name, value)).encode("utf-8"))
    body.append(("--%s\r\nContent-Disposition: form-data; name=\"%s\"; filename=\"%s\"\r\nContent-Type: %s\r\n\r\n" % (boundary, file_field, os.path.basename(path), mime)).encode("utf-8"))
    with open(path, "rb") as f:
        body.append(f.read())
    body.append(("\r\n--%s--\r\n" % boundary).encode("utf-8"))
    data = b"".join(body)
    req = urllib.request.Request(TG + method, data=data, method="POST",
                                 headers={"Content-Type": "multipart/form-data; boundary=" + boundary})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        return {"ok": False, "description": "HTTP %s %s" % (e.code, e.read().decode("utf-8", "replace")[:300])}
    except Exception as e:
        return {"ok": False, "description": repr(e)}


def expand_image_prompt(prompt):
    key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not key:
        return prompt
    sys_instr = ("You write prompts for a small text-to-image model that handles only simple scenes. Rewrite the user's request in English "
                 "as ONE short prompt of at most 16 words: one main subject, one action, one simple setting, and a style word. "
                 "Use 'photograph' as the style word unless the user clearly names a style (cartoon, anime, painting, 3D render, sketch); words like draw, chiz, chizib ber or нарисуй are just the command to make an image and do NOT mean the drawing style; "
                 "never add extra objects, people or effects the user did not mention, no lists, no camera jargon, no text overlays. "
                 "Reply with the prompt only, no quotes.")
    body = {"systemInstruction": {"parts": [{"text": sys_instr}]},
            "contents": [{"role": "user", "parts": [{"text": prompt}]}],
            "generationConfig": {"temperature": 0.4}}
    for model in MODELS:
        try:
            r = http_json("POST", GEM_URL % model, body, timeout=60, headers={"x-goog-api-key": key})
        except Exception as e:
            log("image prompt expand error (%s): %s" % (model, str(e)[:150]))
            continue
        cands = r.get("candidates") or []
        if not cands:
            continue
        parts = (cands[0].get("content") or {}).get("parts") or []
        txt = " ".join(p.get("text", "") for p in parts if isinstance(p.get("text"), str) and not p.get("thought")).strip().strip('"').strip()
        if txt:
            return txt.replace("\n", " ")[:300]
    return prompt


def handle_image_request(st, chat_id, uid, prompt, msg_id=None):
    kb = kb_for(uid)
    if not prompt:
        send(chat_id, "🎨 Rasm yaratish uchun: /image <tavsif>\nMasalan: /image qizil olma stol ustida, yorqin, realistik", keyboard=kb)
        return
    okq, why = image_quota_ok(st, uid)
    if not okq:
        if why == "limit_total":
            send(chat_id, "⚠️ Bugunlik rasm limiti tugadi. Ertaga qayta urinib ko'ring.", keyboard=kb)
        else:
            send(chat_id, "⚠️ Kunlik rasm limitingiz tugadi (kuniga %d ta). Ertaga yana urinib ko'ring." % int(CFG.get("image_daily_per_user", 5)), keyboard=kb)
        return
    log("image request chat=%s uid=%s prompt=%s" % (chat_id, uid, prompt[:120].replace("\n", " ")))
    ph = send(chat_id, "🎨 Rasm chizyapman, biroz kuting…")
    gen_prompt = prompt
    try:
        gen_prompt = expand_image_prompt(prompt)
        if gen_prompt != prompt:
            log("image prompt expanded: %s" % gen_prompt[:220])
    except Exception as e:
        log("image prompt expand failed: %s" % str(e)[:150])
    try:
        data, mime, backend = generate_image(gen_prompt)
    except Exception as e:
        log("image failed: %s" % str(e)[:400])
        err = str(e).lower()
        msg = "⚠️ Rasmni yarata olmadim. Birozdan so'ng qayta urinib ko'ring."
        if "cloudflare" in err and ("429" in err or "neuron" in err or "budget" in err or "quota" in err or "3036" in err):
            msg = "⚠️ Bugunlik rasm limiti tugadi. Ertaga qayta urinib ko'ring."
        edit_or_send(chat_id, ph, msg, keyboard=kb)
        return
    ext = ".png" if "png" in (mime or "") else ".jpg"
    wd = os.path.join(ROOT, "dl_cache")
    try:
        os.makedirs(wd, exist_ok=True)
    except Exception:
        pass
    path = os.path.join(wd, "img_%s%s" % (uuid.uuid4().hex[:10], ext))
    try:
        with open(path, "wb") as f:
            f.write(data)
        caption = ("🎨 " + prompt)[:950]
        fields = {"chat_id": chat_id, "caption": caption}
        if msg_id:
            fields["reply_to_message_id"] = msg_id
            fields["allow_sending_without_reply"] = "true"
        r = None
        if len(data) <= 10 * 1024 * 1024:
            r = tg_send_upload("sendPhoto", fields, "photo", path, mime or "image/jpeg")
        if not (r and r.get("ok")):
            log("sendPhoto failed: %s" % str(r)[:300])
            r = tg_send_upload("sendDocument", fields, "document", path, mime or "image/jpeg")
        ok = bool(r and r.get("ok"))
        if not ok:
            log("sendDocument failed: %s" % str(r)[:300])
        log("image sent chat=%s ok=%s backend=%s (%d bytes)" % (chat_id, ok, backend, len(data)))
        if ok:
            with STATE_LOCK:
                image_usage_add(st, uid)
                save_state(st)
        edit_or_send(chat_id, ph, "✅ Rasm tayyor." if ok else "⚠️ Rasmni yuborishda xatolik yuz berdi.", keyboard=kb)
    finally:
        try:
            os.remove(path)
        except Exception:
            pass

# ---------------- photos from users: vision (Gemini) + editing (Cloudflare FLUX.2) ----------------
IMG_CACHE = os.path.join(ROOT, "img_cache")
LAST_IMG_TTL = int(CFG.get("image_last_ttl", 7200))  # follow-up edits of the last photo work for 2 hours

EDIT_INTENT_RES = [
    re.compile(r"(tahrirla|tahrir qil|o['\u2018\u2019`]zgartir|o['\u2018\u2019`]zgart|uzgartir|qayta ishla|tuzat|almashtir|rangini|ranglarini|fonini|fonga|fonni|qora-?oq|oq-?qora|anime|multfilm|karikatura|akvarel|moybo['\u2018\u2019`]yoq|stilida|stiliga|yoshartir|kiydir|kiyintir|olib tashla|o['\u2018\u2019`]chir|kattalashtir|kichraytir|yorqinlashtir|qoraytir|xiralashtir|yozib ber|yaxshila\w*|qo['\u2018\u2019`]?sh(ib)?(\s+(ber|qo['\u2018\u2019`]?y))?\b|qo['\u2018\u2019`]?y(ib)?\s+ber\b|joylashtir|\b(qora|oq|katta|kichik|chiroyli|yangi)\s+qil\b|\bqilib\b|\bqil\b|aylantir\w*)", re.I),
    re.compile(r"(отредактир|измени|поменяй|убери|добавь|перекрась|замени|исправь|переделай|сделай|улучши|в стиле|нарисуй.{0,20}стил)", re.I),
    re.compile(r"\b(edit|change|replace|remove|restyle|improve|enhance|restore|upscale|fix the|turn (it|this|the (image|photo)) into|convert (it|this|the (image|photo)) to|make (it|this|the (image|photo)) \w+|add\b|put\b|place\b|add (a |an )?\w+ to)\b", re.I),
]
QUESTION_RES = re.compile(r"(\?|^\s*(nima|kim|nechta|qayerda|qanday|nega|nimaga|nimani|nimalar|nima uchun|what|who|where|how|why|which|что|кто|сколько|где|как|почему|какой|какая)\b)", re.I)


def is_edit_intent(text):
    t = (text or "").strip()
    if not t:
        return False
    if t.startswith("/"):
        return bool(re.match(r"^/(edit|tahrir)\b", t, re.I))  # /image, /new ... are not edit requests
    return any(rx.search(t) for rx in EDIT_INTENT_RES)


FOLLOWUP_Q_RE = re.compile(r"^\s*(nima|kim|nechta|qayerda|qanday|nega|nimaga|what|who|where|how|why|which|что|кто|сколько|где|как|почему|какой|какая)\b|qanday qilib|mumkinmi|mumkin\s*\?|olasanmi|qila olasanmi|berish mumkin|how to|can you|could you|можно ли|что это|это что", re.I)


GEN_HINT_RE = re.compile(r"(yangi rasm|rasm yarat|rasm chiz|chizib ber|chizgin|\bdraw\b|\bgenerate\b|\bcreate\b|нарисуй|создай|сгенерир)", re.I)
EXPLICIT_EDIT_RE = re.compile(r"(tahrir|o['\u2018\u2019`]zgart|\bedit\b|измени|переделай|отредакт)", re.I)


def is_followup_edit(text):
    # a text-only edit request for the previous photo; "draw / generate a new image" style requests are excluded
    t = (text or "").strip()
    if not is_edit_intent(t):
        return False
    if GEN_HINT_RE.search(t) and not EXPLICIT_EDIT_RE.search(t):
        return False
    if FOLLOWUP_Q_RE.search(t):
        return False
    return True


def edit_instruction_from(text):
    t = (text or "").strip()
    m = re.match(r"^/(?:edit|tahrir)\s*", t, re.I)
    return t[m.end():].strip() if m else t


def get_image_attachment(msg):
    # largest photo size, or an image document (sent "as file")
    photos = msg.get("photo") or []
    if photos:
        return photos[-1].get("file_id"), "image/jpeg"
    doc = msg.get("document") or {}
    mime = (doc.get("mime_type") or "").lower()
    if doc.get("file_id") and mime.startswith("image/"):
        return doc.get("file_id"), mime
    return None, None


def tg_download_file(file_id, max_bytes=18 * 1024 * 1024):
    r = tg("getFile", {"file_id": file_id})
    if not r or not r.get("ok"):
        raise RuntimeError("getFile failed: %s" % str(r)[:200])
    res = r.get("result") or {}
    if int(res.get("file_size") or 0) > max_bytes:
        raise RuntimeError("file too big (%s bytes)" % res.get("file_size"))
    fpath = res.get("file_path")
    if not fpath:
        raise RuntimeError("getFile returned no file_path")
    url = "https://api.telegram.org/file/bot%s/%s" % (TOKEN, fpath)
    last = None
    for attempt in range(4):
        try:
            with urllib.request.urlopen(urllib.request.Request(url), timeout=90) as r2:
                data = r2.read(max_bytes + 1)
            if len(data) > max_bytes:
                raise RuntimeError("file too big (> %d bytes)" % max_bytes)
            return data
        except Exception as e:
            last = e
            time.sleep(1 + attempt)
    raise RuntimeError("file download failed: %r" % (last,))


def last_img_path(chat_id):
    return os.path.join(IMG_CACHE, "last_%s.jpg" % chat_id)


def last_img_pretty_path(chat_id):
    return os.path.join(IMG_CACHE, "oxirgi_rasm_%s.jpg" % chat_id)


def remember_last_img(st, chat_id, jpeg_bytes):
    try:
        os.makedirs(IMG_CACHE, exist_ok=True)
    except Exception:
        pass
    for path in (last_img_path(chat_id), last_img_pretty_path(chat_id)):
        tmp = path + ".tmp"
        with open(tmp, "wb") as f:
            f.write(jpeg_bytes)
        os.replace(tmp, path)
    with STATE_LOCK:
        st.setdefault("last_img", {})[str(chat_id)] = time.time()
        save_state(st)


def fresh_last_img(st, chat_id):
    ts = (st.get("last_img") or {}).get(str(chat_id)) or 0
    path = last_img_path(chat_id)
    if ts and time.time() - float(ts) <= LAST_IMG_TTL and os.path.exists(path) and os.path.getsize(path) > 0:
        return path
    return None


def to_jpeg(img_bytes, max_side=None, quality=90):
    from PIL import Image
    im = Image.open(io.BytesIO(img_bytes))
    im.load()
    if im.mode in ("RGBA", "LA", "P"):
        im = im.convert("RGBA")
        bg = Image.new("RGB", im.size, (255, 255, 255))
        bg.paste(im, mask=im.split()[-1])
        im = bg
    else:
        im = im.convert("RGB")
    if max_side and max(im.size) > max_side:
        im.thumbnail((max_side, max_side), Image.LANCZOS)
    buf = io.BytesIO()
    im.save(buf, "JPEG", quality=quality)
    return buf.getvalue(), im.size


def gemini_vision(question, img_bytes, mime="image/jpeg"):
    key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not key:
        raise RuntimeError("GEMINI_API_KEY is not set in the environment")
    sys_txt = (PERSONA + " The user sent you a picture. Look at it carefully and answer about what is actually shown; "
                        "if something is unclear, say so. Reply in plain text only, in the same language the user wrote in.")
    body = {"systemInstruction": {"parts": [{"text": sys_txt}]},
            "contents": [{"role": "user", "parts": [{"text": question},
                                                     {"inline_data": {"mime_type": mime, "data": base64.b64encode(img_bytes).decode()}}]}],
            "generationConfig": {"temperature": 0.4}}
    last_err = None
    for model in MODELS:
        try:
            r = http_json("POST", GEM_URL % model, body, timeout=120, headers={"x-goog-api-key": key})
        except urllib.error.HTTPError as e:
            detail = e.read().decode("utf-8", "replace")[:200]
            last_err = "%s HTTP %s %s" % (model, e.code, detail)
            log("vision error: " + last_err)
            continue
        except Exception as e:
            last_err = "%s %r" % (model, e)
            log("vision error: " + last_err)
            continue
        cands = r.get("candidates") or []
        if not cands:
            last_err = "%s blocked: %s" % (model, str(r.get("promptFeedback"))[:200])
            log("vision no candidates: " + last_err)
            continue
        parts = ((cands[0].get("content") or {}).get("parts") or [])
        out = "\n".join(p.get("text", "") for p in parts if isinstance(p.get("text"), str) and not p.get("thought")).strip()
        if not out:
            last_err = "%s empty reply finish=%s" % (model, cands[0].get("finishReason"))
            log("vision empty: " + last_err)
            continue
        return out, model
    raise RuntimeError("all vision models failed: %s" % (last_err,))


def expand_edit_prompt(instruction):
    # translate / interpret the edit request into a short English instruction for FLUX.2 (reference = image 0)
    key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not key:
        return "Edit image 0: " + instruction[:500]
    sys_instr = ("You write image-editing prompts for FLUX.2. The user references 'image 0' (the attached picture). "
                 "Rewrite the user's edit request in English as ONE clear editing instruction of at most 40 words. "
                 "Keep the original subject and scene intact unless the user asks to change them; say explicitly to keep everything else unchanged. "
                 "Reply with the prompt only, no quotes, no explanations.")
    body = {"systemInstruction": {"parts": [{"text": sys_instr}]},
            "contents": [{"role": "user", "parts": [{"text": instruction}]}],
            "generationConfig": {"temperature": 0.3}}
    for model in MODELS:
        try:
            r = http_json("POST", GEM_URL % model, body, timeout=60, headers={"x-goog-api-key": key})
        except Exception as e:
            log("edit prompt expand error (%s): %s" % (model, str(e)[:150]))
            continue
        cands = r.get("candidates") or []
        if not cands:
            continue
        parts = (cands[0].get("content") or {}).get("parts") or []
        txt = " ".join(p.get("text", "") for p in parts if isinstance(p.get("text"), str) and not p.get("thought")).strip().strip('"').strip()
        if txt:
            return txt.replace("\n", " ")[:400]
    return "Edit image 0: " + instruction[:500]


def hf_edit(jpeg_bytes, prompt, use_auth=True):
    # Hugging Face Space: black-forest-labs/FLUX.1-Kontext-Dev (ZeroGPU, free with HF token)
    tok = str(CFG.get("hf_token") or os.environ.get("HF_TOKEN", "") or "").strip()
    space = str(CFG.get("image_edit_hf_space") or "black-forest-labs/FLUX.1-Kontext-Dev").strip()
    if use_auth and not tok:
        raise RuntimeError("hf edit backend is not configured (no hf_token)")
    host = "https://" + space.lower().replace("/", "-").replace(".", "-") + ".hf.space/gradio_api"
    H = {"Authorization": "Bearer " + tok} if use_auth else {}
    # upload input image (Gradio 5 requires multipart field named "files")
    boundary = "----JarvisHFEdit" + uuid.uuid4().hex
    body = ("--%s\r\nContent-Disposition: form-data; name=\"files\"; filename=\"input.jpg\"\r\nContent-Type: image/jpeg\r\n\r\n" % boundary).encode("utf-8")
    body += jpeg_bytes + ("\r\n--%s--\r\n" % boundary).encode("utf-8")
    req = urllib.request.Request(host + "/upload", data=body, method="POST",
                                 headers=dict(H, **{"Content-Type": "multipart/form-data; boundary=" + boundary}))
    with urllib.request.urlopen(req, timeout=120) as r:
        up = json.loads(r.read().decode("utf-8"))
    if not (isinstance(up, list) and up and isinstance(up[0], str)):
        raise RuntimeError("hf edit upload failed: %s" % str(up)[:200])
    fd = {"path": up[0], "orig_name": "input.jpg", "meta": {"_type": "gradio.FileData"}}
    payload = {"data": [fd, prompt[:1500], 0, True, 3.5, int(CFG.get("image_edit_hf_steps", 8))]}
    req = urllib.request.Request(host + "/call/infer", data=json.dumps(payload).encode("utf-8"),
                                 method="POST", headers=dict(H, **{"Content-Type": "application/json"}))
    with urllib.request.urlopen(req, timeout=120) as r:
        res = json.loads(r.read().decode("utf-8"))
    eid = res.get("event_id")
    if not eid:
        raise RuntimeError("hf edit no event_id: %s" % str(res)[:200])
    req = urllib.request.Request(host + "/call/infer/" + eid, headers=H)
    with urllib.request.urlopen(req, timeout=360) as r:
        sse = r.read().decode("utf-8", "replace")
    data = None
    for line in sse.splitlines():
        if line.startswith("data: "):
            try:
                ev = json.loads(line[6:])
                if isinstance(ev, list) and ev and isinstance(ev[0], dict):
                    data = ev[0]
                elif isinstance(ev, dict) and ev.get("error"):
                    raise RuntimeError("hf edit space error: %s" % str(ev["error"])[:250])
                elif ev is None:
                    raise RuntimeError("hf edit quota / GPU limit (event data null)")
            except json.JSONDecodeError:
                continue
    if not isinstance(data, dict) or not data.get("url"):
        raise RuntimeError("hf edit no image: %s" % sse[:250])
    img_url = data["url"]
    if img_url.startswith("/"):
        img_url = host.replace("/gradio_api", "") + img_url
    req = urllib.request.Request(img_url, headers={"User-Agent": "JarvisBot/1.0"})
    with urllib.request.urlopen(req, timeout=120) as r:
        raw = r.read()
    from PIL import Image
    im = Image.open(io.BytesIO(raw)).convert("RGB")
    out = io.BytesIO()
    im.save(out, format="JPEG", quality=92)
    return out.getvalue(), "hf:flux-kontext"

def cloudflare_edit(jpeg_bytes, prompt):
    # Cloudflare Workers AI FLUX.2 [klein] multi-reference editing (multipart; input_image_0 must be < 512x512)
    acc = (CFG.get("image_cf_account") or "").strip()
    tok = (CFG.get("image_cf_token") or "").strip()
    if not acc or not tok:
        raise RuntimeError("cloudflare image backend is not configured")
    models = CFG.get("image_edit_models") or ["@cf/black-forest-labs/flux-2-klein-9b", "@cf/black-forest-labs/flux-2-klein-4b"]
    from PIL import Image
    im = Image.open(io.BytesIO(jpeg_bytes))
    w, h = im.size
    if w <= 0 or h <= 0:
        raise RuntimeError("bad image size")
    if max(w, h) < 1024:
        scale = 1024.0 / max(w, h)
        w, h = int(w * scale), int(h * scale)
    w = max(256, min(1920, w - w % 2))
    h = max(256, min(1920, h - h % 2))
    last = None
    for model in models:
        boundary = "----JarvisEdit" + uuid.uuid4().hex
        parts = []
        def field(name, value):
            parts.append(("--%s\r\nContent-Disposition: form-data; name=\"%s\"\r\n\r\n%s\r\n" % (boundary, name, value)).encode("utf-8"))
        field("prompt", prompt[:1500])
        field("width", str(w))
        field("height", str(h))
        parts.append(("--%s\r\nContent-Disposition: form-data; name=\"input_image_0\"; filename=\"input.jpg\"\r\nContent-Type: image/jpeg\r\n\r\n" % boundary).encode("utf-8"))
        parts.append(jpeg_bytes)
        parts.append(("\r\n--%s--\r\n" % boundary).encode("utf-8"))
        data = b"".join(parts)
        url = "https://api.cloudflare.com/client/v4/accounts/%s/ai/run/%s" % (acc, model)
        req = urllib.request.Request(url, data=data, method="POST",
                                     headers={"Authorization": "Bearer " + tok, "Content-Type": "multipart/form-data; boundary=" + boundary,
                                              "User-Agent": "JarvisBot/1.0"})
        t0 = time.time()
        try:
            with urllib.request.urlopen(req, timeout=150) as r:
                d = json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            last = "cloudflare edit %s HTTP %s %s" % (model, e.code, e.read().decode("utf-8", "replace")[:300])
            log("cloudflare edit error: " + last)
            continue
        except Exception as e:
            last = "cloudflare edit %s %r" % (model, e)
            log("cloudflare edit error: " + last)
            continue
        img = (d.get("result") or {}).get("image") if isinstance(d, dict) else None
        if not img:
            last = "cloudflare edit %s no image: %s" % (model, str(d)[:200])
            log("cloudflare edit: " + last)
            continue
        try:
            raw = base64.b64decode(img)
        except Exception:
            last = "cloudflare edit bad base64"
            continue
        log("image edit ok model=%s %.1fs (%d bytes)" % (model.split("/")[-1], time.time() - t0, len(raw)))
        if raw[:2] == b"\xff\xd8" or raw[:8] == b"\x89PNG\r\n\x1a\n":
            return raw, model
        last = "cloudflare edit unknown image data"
    raise RuntimeError(last or "cloudflare edit failed")


def finish_photo_answer(chat_id, ph, text, kb):
    if not (ph and edit_msg(chat_id, ph, text[:4090])):
        send(chat_id, text[:4090], keyboard=kb)


def handle_photo_message(st, chat_id, uid, file_id, caption, msg_id=None, followup_instruction=None, image_bytes=None):
    kb = kb_for(uid)
    caption = (caption or "").strip()
    mode = "describe"
    instruction = None
    if followup_instruction is not None:
        mode = "edit"
        instruction = followup_instruction
    elif caption:
        m = re.match(r"^/(?:edit|tahrir)\s*(.*)$", caption, re.I | re.S)
        if m:
            mode = "edit"
            instruction = m.group(1).strip()
        elif not QUESTION_RES.search(caption) and is_edit_intent(caption):
            mode = "edit"
            instruction = edit_instruction_from(caption)
        else:
            mode = "vision"
    log("photo chat=%s uid=%s mode=%s caption=%s" % (chat_id, uid, mode, caption[:120].replace("\n", " ")))
    if mode == "edit":
        okq, why = image_quota_ok(st, uid)
        if not okq:
            if why == "limit_total":
                send(chat_id, "⚠️ Bugunlik rasm limiti tugadi. Ertaga qayta urinib ko'ring.", keyboard=kb)
            else:
                send(chat_id, "⚠️ Kunlik rasm limitingiz tugadi (kuniga %d ta). Ertaga yana urinib ko'ring." % int(CFG.get("image_daily_per_user", 5)), keyboard=kb)
            return
        if not instruction:
            send(chat_id, "✏️ Tahrirlash uchun rasmga izoh yozing, masalan: «buni anime qilib ber» yoki «orqa fonni ko'k qil».", keyboard=kb)
            return
    ph = send(chat_id, "👀 Rasmni ko'ryapman…" if mode != "edit" else "✏️ Rasmni tahrirlayapman…")
    t0 = time.time()
    try:
        if image_bytes is None:
            raw = tg_download_file(file_id)
            jpeg, size = to_jpeg(raw, max_side=1280, quality=90)
            log("photo saved chat=%s %dx%d (%d -> %d bytes)" % (chat_id, size[0], size[1], len(raw), len(jpeg)))
        else:
            jpeg = image_bytes
        remember_last_img(st, chat_id, jpeg)
    except Exception as e:
        log("photo download failed: %s" % str(e)[:300])
        finish_photo_answer(chat_id, ph, "⚠️ Rasmni yuklab ololmadim. Qayta yuborib ko'ring.", kb)
        return
    if mode in ("describe", "vision"):
        if mode == "describe":
            q = ("Foydalanuvchi izohsiz rasm yubordi. Rasmda nima tasvirlanganini qisqa (3-5 gap) va aniq tasvirlab ber; "
                 "agar rasmda matn bo'lsa, uni ham ayt. Oxirida qo'shib qo'y: tahrirlash uchun rasmga izoh yozib yuborish mumkin.")
        else:
            q = caption
        try:
            answer, model = gemini_vision(q, jpeg, "image/jpeg")
            log("photo analyzed chat=%s model=%s %.1fs (%d chars)" % (chat_id, model, time.time() - t0, len(answer)))
        except Exception as e:
            log("photo vision failed: %s" % str(e)[:300])
            finish_photo_answer(chat_id, ph, "⚠️ Rasmni ko'rishda xatolik yuz berdi. Birozdan so'ng qayta urinib ko'ring.", kb)
            return
        with STATE_LOCK:
            hist = st["histories"].get(str(chat_id), [])
            hist = hist + [{"role": "user", "parts": [{"text": ("[rasm] " + (caption or "izohsiz"))}]},
                           {"role": "model", "parts": [{"text": answer}]}]
            st["histories"][str(chat_id)] = hist[-MAX_HISTORY:]
            save_state(st)
        finish_photo_answer(chat_id, ph, answer, kb)
        return
    # ---- edit ----
    try:
        prompt = expand_edit_prompt(instruction)
        log("edit prompt: %s -> %s" % (instruction[:100].replace("\n", " "), prompt[:220]))
        small, _ = to_jpeg(jpeg, max_side=500, quality=90)  # FLUX.2 input images must be < 512x512
        cf_err = None
        quota_hit = False
        try:
            raw_out, model = cloudflare_edit(small, prompt)
        except Exception as e:
            cf_err = e
            log("cloudflare edit failed: %s" % str(e)[:250])
            es = str(e).lower()
            if "429" in es or "neuron" in es or "4006" in es or "quota" in es:
                quota_hit = True
            try:
                try:
                    raw_out, model = hf_edit(jpeg, prompt, use_auth=True)
                except Exception as e1:
                    log("hf edit (authed) failed: %s" % str(e1)[:250])
                    raw_out, model = hf_edit(jpeg, prompt, use_auth=False)
            except Exception as e2:
                e2s = str(e2).lower()
                if "event data null" in e2s or "quota" in e2s or "limit" in e2s:
                    quota_hit = True
                raise RuntimeError("QUOTA=%s | cloudflare edit: %s | hf edit: %s" % (quota_hit, str(cf_err)[:150], str(e2)[:150]))
        else:
            quota_hit = False
        out_jpeg, _ = to_jpeg(raw_out, max_side=1280, quality=92)
        remember_last_img(st, chat_id, out_jpeg)
        with STATE_LOCK:
            image_usage_add(st, uid)
            save_state(st)
        path = os.path.join(ROOT, "dl_cache", "edit_%s.jpg" % uuid.uuid4().hex[:10])
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as f:
            f.write(out_jpeg)
        fields = {"chat_id": chat_id, "caption": ("🎨 Tahrir: " + instruction)[:950]}
        if msg_id:
            fields["reply_to_message_id"] = msg_id
            fields["allow_sending_without_reply"] = "true"
        r = tg_send_upload("sendPhoto", fields, "photo", path, "image/jpeg")
        ok = bool(r and r.get("ok"))
        if not ok:
            log("edit sendPhoto failed: %s" % str(r)[:300])
            r = tg_send_upload("sendDocument", {"chat_id": chat_id, "caption": fields["caption"]}, "document", path, "image/jpeg")
            ok = bool(r and r.get("ok"))
        log("image edit sent chat=%s ok=%s %.1fs (in %d, out %d bytes)" % (chat_id, ok, time.time() - t0, len(small), len(out_jpeg)))
        try:
            os.remove(path)
        except Exception:
            pass
        finish_photo_answer(chat_id, ph, "✅ Tayyor." if ok else "⚠️ Tahrirlangan rasmni yuborishda xatolik yuz berdi.", kb)
    except Exception as e:
        log("photo edit error: " + traceback.format_exc()[-600:])
        if "QUOTA=True" in str(e):
            import datetime as _dt
            _now = _dt.datetime.now(_dt.timezone.utc)
            _rst = (_now.replace(hour=0, minute=0, second=0, microsecond=0) + _dt.timedelta(days=1)).astimezone()
            _when = _rst.strftime("%d.%m soat %H:%M")
            msg = ("⚠️ Bepul rasm tahrirlashning kunlik limiti bugun tugadi. "
                   "Cloudflare kvotasi %s da (00:00 UTC) to'liq yangilanadi. Sizning kunlik rasm limitingizdan ayirilmadi." % _when)
            finish_photo_answer(chat_id, ph, msg, kb)
        else:
            finish_photo_answer(chat_id, ph, "⚠️ Rasmni tahrirlashda xatolik yuz berdi.", kb)


def handle_edit_followup(st, chat_id, uid, instruction, msg_id=None):
    # text-only edit request that refers to the last photo this chat sent / received
    path = fresh_last_img(st, chat_id)
    if not path:
        return False
    try:
        with open(path, "rb") as f:
            jpeg = f.read()
    except Exception:
        return False
    handle_photo_message(st, chat_id, uid, "last", "", msg_id=msg_id, followup_instruction=instruction, image_bytes=jpeg)
    return True


# ---------------- AI video generation (Agnes AI: agnes-video-2.5-flash) ----------------
AGNES_DEFAULT_BASE = "https://apihub.agnes-ai.com"
VIDEO_DEFAULT_MODEL = "agnes-video-2.5-flash"
VIDEO_MIN_CLIP = 4
VIDEO_MAX_CLIP = 12
HF_VIDEO_DEFAULT_BASE = "https://lightricks-ltx-video-distilled.hf.space"
VIDEO_JOB_LOCK = threading.Lock()
VIDEO_QUEUE_WAKE = threading.Event()


class VideoQueuePreempt(Exception):
    pass
VIDEO_PACE_LOCK = threading.Lock()
VIDEO_LAST_CREATE = [0.0]
CATBOX_API = "https://catbox.moe/user/api.php"


def agnes_key():
    k = CFG.get("agnes_api_key") or ""
    try:
        k = str(k)
    except Exception:
        k = ""
    return (k.strip() or os.environ.get("AGNES_API_KEY", "").strip())


def agnes_base():
    return str(CFG.get("agnes_base_url") or AGNES_DEFAULT_BASE).rstrip("/")


def video_model():
    return str(CFG.get("video_model") or VIDEO_DEFAULT_MODEL)


def video_command_from(text):
    # "/video [4-12] <prompt>", "/video 60 <prompt>", "/video60 <prompt>" -> (seconds|None, prompt); else None
    t = (text or "").strip()
    m = re.match(r"^/([A-Za-z0-9_]+)(?:@\w+)?(?:\s+([\s\S]*))?$", t)
    if not m:
        return None
    cmd = m.group(1).lower()
    rest = (m.group(2) or "").strip()
    if cmd in ("video60", "video60s", "video1min", "video1m", "video1minute"):
        return int(CFG.get("video_long_seconds", 60) or 60), rest
    if cmd not in ("video", "vid", "ai_video"):
        return None
    if not rest:
        return None, ""
    m2 = re.match(r"^(\d{1,3})\s*(?:s|sec|secs|seconds?|sek|сек\w*)?(?:\s+|$)([\s\S]*)$", rest)
    if m2:
        n = int(m2.group(1))
        tail = m2.group(2).strip()
        if n >= VIDEO_MIN_CLIP and (tail or n <= VIDEO_MAX_CLIP):
            return min(n, int(CFG.get("video_long_seconds", 60) or 60)), tail
    if re.match(r"^\d{1,3}$", rest):
        return None, ""
    return None, rest


def plan_video_clips(target):
    if target is None:
        target = int(CFG.get("video_clip_seconds", 5) or 5)
    target = int(target)
    max_total = int(CFG.get("video_long_seconds", 60) or 60)
    target = max(VIDEO_MIN_CLIP, min(target, max_total))
    max_clip = VIDEO_MAX_CLIP
    try:
        max_clip = max(VIDEO_MIN_CLIP, min(int(CFG.get("video_max_clip_seconds", VIDEO_MAX_CLIP) or VIDEO_MAX_CLIP), VIDEO_MAX_CLIP))
    except Exception:
        max_clip = VIDEO_MAX_CLIP
    if target <= max_clip:
        return [target]
    n = (target + max_clip - 1) // max_clip
    base = target // n
    rem = target - base * n
    return [base + 1] * rem + [base] * (n - rem)


def video_today():
    return time.strftime("%Y-%m-%d")


def _video_used(st, uid):
    u = st.get("video_usage") or {}
    if u.get("date") != video_today():
        return 0, 0
    return int((u.get("users") or {}).get(str(uid), 0)), int(u.get("total", 0))


def video_quota_check(st, uid, seconds):
    if uid == ADMIN_ID:
        return True, ""
    used, tot = _video_used(st, uid)
    per = int(CFG.get("video_daily_seconds_per_user", 60) or 0)
    if per > 0 and used + seconds > per:
        return False, "limit_user"
    cap = int(CFG.get("video_daily_total_seconds", 0) or 0)
    if cap > 0 and tot + seconds > cap:
        return False, "limit_total"
    return True, ""


def video_usage_add(st, uid, seconds):
    u = st.get("video_usage") or {}
    if u.get("date") != video_today():
        u = {"date": video_today(), "users": {}, "total": 0}
    users = u.setdefault("users", {})
    users[str(uid)] = max(0, int(users.get(str(uid), 0)) + int(seconds))
    u["total"] = max(0, int(u.get("total", 0)) + int(seconds))
    st["video_usage"] = u


def friendly_video_error(e):
    s = str(e).lower()
    if "gpu quota" in s or "exceeded your gpu" in s or "quota exceeded" in s:
        return "Bepul GPU kvotasi (Hugging Face) hozircha tugagan. Bir oz kutib yoki ertalab qayta urinib ko'ring — limit sarflanmadi."
    if "hf space unavailable" in s or "hf_video_failed" in s or "hf submit" in s or "hf image upload" in s or "hf stream" in s:
        return "Bepul video xizmati (Hugging Face) hozir javob bermayapti. Birozdan so'ng qayta urinib ko'ring — limit sarflanmadi."
    if "video_queue_full" in s or "navbati band" in s:
        return "Agnes AI bepul video navbati hozir to'la (server band). Bir necha daqiqadan so'ng qayta urinib ko'ring — limit sarflanmadi."
    if "http 401" in s or "http 403" in s or "unauthorized" in s:
        return "Agnes API kalitni qabul qilmadi. Kalitni tekshirib, menga qayta yuboring."
    if "http 429" in s or "rate limit" in s:
        return "Xizmat hozir band (limit). Bir daqiqadan so'ng qayta urinib ko'ring."
    if "timed out" in s or "timeout" in s:
        return "Video juda sekin tayyor bo'ldi — kutish vaqti tugadi. Keyinroq qayta urinib ko'ring."
    if "50 mb" in s:
        return "Video hajmi 50 MB dan oshib ketdi."
    if "agnes task failed" in s:
        return "Xizmat videoni yarata olmadi. Tavsifni o'zgartirib qayta urinib ko'ring."
    return "Video yaratishda xatolik yuz berdi. Birozdan so'ng qayta urinib ko'ring."


def _gemini_text(sys_instr, user_text, timeout=60, max_out=1500):
    key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not key:
        return None
    body = {"systemInstruction": {"parts": [{"text": sys_instr}]},
            "contents": [{"role": "user", "parts": [{"text": user_text}]}],
            "generationConfig": {"temperature": 0.6, "maxOutputTokens": max_out}}
    for model in MODELS:
        try:
            r = http_json("POST", GEM_URL % model, body, timeout=timeout, headers={"x-goog-api-key": key})
        except Exception as e:
            log("video prompt gemini error (%s): %s" % (model, str(e)[:150]))
            continue
        cands = r.get("candidates") or []
        if not cands:
            continue
        parts = (cands[0].get("content") or {}).get("parts") or []
        txt = "".join(p.get("text", "") for p in parts if isinstance(p.get("text"), str) and not p.get("thought")).strip()
        if txt:
            return txt
    return None


def make_video_plan(prompt, durations):
    # one short English prompt per clip; for multi-clip jobs the later clips continue from the previous final frame
    n = len(durations)
    if n == 1:
        sys_instr = ("You write prompts for a text-to-video model. Rewrite the user's request in English as ONE vivid prompt (at most 45 words): "
                     "main subject, action/motion, camera movement (e.g. slow push-in, tracking shot), setting, lighting and visual style. "
                     "Keep everything the user asked for; do not add unrelated characters or objects. Reply with the prompt text only, no quotes.")
        out = _gemini_text(sys_instr, prompt, timeout=45, max_out=400)
        p = re.sub(r"\s+", " ", (out or prompt)).strip().strip('"')
        return [p[:700] or prompt]
    usage = "; ".join("%d s" % d for d in durations)
    sys_instr = ("You split one video idea into %d consecutive clips (%s) of a single continuous %d-second scene for an AI video model. "
                 "Return ONLY a JSON array of %d strings in English, each at most 40 words. "
                 "Clip 1 starts the scene. Every later clip continues smoothly from the previous clip's final frame, so begin each of them with 'Continue from the first frame: '. "
                 "Keep the same characters (same appearance and clothing), place, lighting and visual style in every clip; describe what happens and the camera movement in each clip. "
                 "No scene cuts that jump to a different place or different people. No text overlays." % (n, usage, sum(durations), n))
    out = _gemini_text(sys_instr, prompt, timeout=60, max_out=1500)
    prompts = None
    if out:
        t = out.strip()
        t = re.sub(r"^```(?:json)?\s*|\s*```$", "", t)
        try:
            arr = json.loads(t)
            if isinstance(arr, list) and len(arr) == n and all(isinstance(x, str) and x.strip() for x in arr):
                prompts = [re.sub(r"\s+", " ", x).strip()[:600] for x in arr]
        except Exception:
            prompts = None
        if not prompts:
            lines = [re.sub(r"^\s*(?:[-*]|\d+[\.\):])\s*", "", ln).strip().strip('"') for ln in t.splitlines() if ln.strip()]
            lines = [ln for ln in lines if 10 < len(ln) < 500]
            if len(lines) >= n:
                prompts = [ln[:600] for ln in lines[:n]]
    if not prompts:
        base = re.sub(r"\s+", " ", (out or prompt))[:400]
        prompts = [base + " Continue from the first frame; keep the same character, outfit, setting and lighting." for _ in range(n)]
    return prompts


def _agnes_headers():
    return {"Authorization": "Bearer " + agnes_key(), "Content-Type": "application/json", "User-Agent": "JarvisBot/1.0"}


def _agnes_pace():
    gap = float(CFG.get("video_request_interval", 20) or 0)
    with VIDEO_PACE_LOCK:
        wait = gap - (time.time() - VIDEO_LAST_CREATE[0])
        if wait > 0:
            time.sleep(wait)
        VIDEO_LAST_CREATE[0] = time.time()


def agnes_create_video(prompt, seconds, first_frame=None, note=None, queue_wait=None, preempt=None):
    """Agnes AI v1/videos vazifa yaratadi. 503 video_queue_full (bepul navbat to'la) bo'lsa
    hech qanday limit sarflanmaydi — video_queue_wait (standart 600 s) davomida qayta urinamiz."""
    mode = "keyframe" if first_frame else "text"
    body = {"model": video_model(), "prompt": prompt[:2000], "seconds": str(int(seconds)), "mode": mode,
            "size": str(CFG.get("video_size", "720P")), "n": 1}
    if first_frame:
        # keyframe mode rejects aspect_ratio: output follows the input image
        body["first_frame"] = first_frame
    else:
        body["aspect_ratio"] = str(CFG.get("video_aspect_ratio", "16:9"))
    url = agnes_base() + "/v1/videos"
    last = None
    qf_until = time.time() + float(queue_wait if queue_wait is not None else (CFG.get("video_queue_wait", 600) or 600))
    attempt = 0
    while True:
        attempt += 1
        _agnes_pace()
        try:
            r = http_json("POST", url, body, timeout=60, headers=_agnes_headers())
            vid = r.get("video_id") or r.get("id") or r.get("task_id")
            if not vid:
                raise RuntimeError("agnes no video_id in response: " + str(r)[:200])
            return vid
        except urllib.error.HTTPError as e:
            detail = e.read().decode("utf-8", "replace")[:300]
            last = "agnes create HTTP %s %s" % (e.code, detail)
            log(last[:400])
            if e.code == 429:
                time.sleep(15 + 15 * min(attempt, 4))
                continue
            if e.code >= 500 and "queue_full" in detail:
                if preempt:
                    try:
                        if preempt():
                            raise VideoQueuePreempt("admin request waiting")
                    except VideoQueuePreempt:
                        raise
                    except Exception:
                        pass
                if time.time() >= qf_until:
                    raise RuntimeError("video_queue_full: Agnes AI navbati band (urinishlar %d ta), keyinroq urinib ko'ring" % attempt)
                if note:
                    try:
                        note(attempt)
                    except Exception:
                        pass
                time.sleep(min(25, 6 + 3 * min(attempt, 6)))
                continue
            if e.code >= 500 and attempt <= 4:
                time.sleep(3 + 2 * attempt)
                continue
            raise RuntimeError(last)
        except Exception as e:
            last = "agnes create error: %r" % (e,)
            log(last[:400])
            if attempt <= 4:
                time.sleep(3 + 2 * attempt)
                continue
            raise RuntimeError(last or "agnes create failed")


def agnes_poll_video(video_id, timeout=None):
    timeout = float(timeout or CFG.get("video_poll_timeout", 900) or 900)
    q = urllib.parse.urlencode({"video_id": video_id, "model_name": video_model()})
    url = agnes_base() + "/agnesapi?" + q
    t0 = time.time()
    last_note = 0
    last_err = None
    while time.time() - t0 < timeout:
        try:
            r = http_json("GET", url, timeout=40, headers=_agnes_headers())
        except urllib.error.HTTPError as e:
            detail = e.read().decode("utf-8", "replace")[:200]
            last_err = "poll HTTP %s %s" % (e.code, detail)
            log(last_err[:300])
            if e.code == 404:
                raise RuntimeError("agnes task not found: " + detail)
            time.sleep(6 if e.code == 429 else 3)
            continue
        except Exception as e:
            last_err = "poll error: %r" % (e,)
            log(last_err[:300])
            time.sleep(3)
            continue
        stt = str(r.get("status") or "").lower()
        if stt == "completed":
            if r.get("url"):
                return r["url"]
            raise RuntimeError("agnes completed without url")
        if stt == "failed":
            err = r.get("error")
            msg = err.get("message") if isinstance(err, dict) else str(err)
            raise RuntimeError("agnes task failed: %s" % str(msg or r)[:300])
        el = time.time() - t0
        if el - last_note >= 20:
            last_note = el
            log("video %s %s progress=%s (%.0fs)" % (video_id, stt or "?", r.get("progress"), el))
        time.sleep(2.5)
    raise TimeoutError("video generation timed out after %.0fs (%s)" % (time.time() - t0, last_err or "no result"))

# ---------------- free Hugging Face Space backend (LTX-Video distilled, ZeroGPU) ----------------
def video_backend():
    return str(CFG.get("video_backend") or "hf").lower()


def _hf_headers(extra=None):
    h = {"User-Agent": "JarvisBot/1.0"}
    if extra:
        h.update(extra)
    tok = str(CFG.get("hf_token") or os.environ.get("HF_TOKEN", "") or "").strip()
    if tok:
        h["Authorization"] = "Bearer " + tok
    return h


def hf_upload_image(jpeg_bytes, base, filename="frame.jpg", timeout=60):
    boundary = "----JarvisHF" + uuid.uuid4().hex
    payload = b"".join([
        ("--%s\r\nContent-Disposition: form-data; name=\"files\"; filename=\"%s\"\r\nContent-Type: image/jpeg\r\n\r\n" % (boundary, filename)).encode("utf-8"),
        jpeg_bytes,
        ("\r\n--%s--\r\n" % boundary).encode("utf-8")])
    last = None
    for attempt in range(3):
        try:
            req = urllib.request.Request(base + "/gradio_api/upload", data=payload, method="POST",
                                         headers=_hf_headers({"Content-Type": "multipart/form-data; boundary=" + boundary}))
            with urllib.request.urlopen(req, timeout=timeout) as r:
                out = json.loads(r.read().decode("utf-8"))
            if isinstance(out, list) and out and isinstance(out[0], str):
                return out[0]
            last = "unexpected upload response: " + str(out)[:120]
        except Exception as e:
            last = repr(e)
        time.sleep(2 + 2 * attempt)
    raise RuntimeError("hf image upload failed: %s" % last)


def _hf_find_url(x):
    if isinstance(x, dict):
        v = x.get("video")
        if isinstance(v, dict) and v.get("url"):
            return v["url"]
        for v in x.values():
            u = _hf_find_url(v)
            if u:
                return u
    if isinstance(x, list):
        for v in x:
            u = _hf_find_url(v)
            if u:
                return u
    return None


def hf_video_generate(prompt, seconds, frame_path=None):
    """Free text->video / image->video on a public Hugging Face Space (ZeroGPU, no key needed). Returns mp4 URL."""
    base = str(CFG.get("hf_video_space") or HF_VIDEO_DEFAULT_BASE).rstrip("/")
    sec = max(0.5, min(float(seconds), float(CFG.get("hf_video_max_seconds", 8) or 8)))
    w = int(CFG.get("hf_video_width", 832)); h = int(CFG.get("hf_video_height", 480))
    neg = str(CFG.get("hf_video_negative") or "worst quality, inconsistent motion, blurry, jittery, distorted, watermark, text")
    timeout = float(CFG.get("hf_video_timeout", 420) or 420)
    if frame_path:
        with open(frame_path, "rb") as f:
            ib = f.read()
        spath = hf_upload_image(ib, base)
        img = {"path": spath, "orig_name": os.path.basename(frame_path), "meta": {"_type": "gradio.FileData"}}
        api = "image_to_video"
        data = [prompt, neg, img, "", h, w, "image-to-video", sec, 9, 42, True, 1, True]
    else:
        api = "text_to_video"
        data = [prompt, neg, "", "", h, w, "text-to-video", sec, 9, 42, True, 1, True]
    body = json.dumps({"data": data}).encode("utf-8")
    ev_id = None
    last = None
    for attempt in range(2):
        try:
            req = urllib.request.Request(base + "/gradio_api/call/" + api, data=body, method="POST",
                                         headers=_hf_headers({"Content-Type": "application/json"}))
            with urllib.request.urlopen(req, timeout=45) as r:
                outj = json.loads(r.read().decode("utf-8"))
            ev_id = outj.get("event_id")
            if ev_id:
                break
            last = "no event_id: " + str(outj)[:150]
        except urllib.error.HTTPError as e:
            detail = e.read().decode("utf-8", "replace")[:200]
            last = "hf submit HTTP %s %s" % (e.code, detail)
            log(last[:300])
            if e.code in (429, 500, 502, 503):
                time.sleep(5 + 5 * attempt)
                continue
            raise RuntimeError(last)
        except Exception as e:
            last = "hf submit error: %r" % (e,)
            log(last[:300])
            time.sleep(4)
    if not ev_id:
        raise RuntimeError("hf space unavailable: %s" % last)
    req2 = urllib.request.Request(base + "/gradio_api/call/%s/%s" % (api, ev_id),
                                  headers=_hf_headers({"Accept": "text/event-stream"}))
    url = None
    err = None
    try:
        with urllib.request.urlopen(req2, timeout=timeout) as r:
            ev = None
            for raw in r:
                line = raw.decode("utf-8", "replace").rstrip("\r\n")
                if line.startswith("event:"):
                    ev = line.split(":", 1)[1].strip()
                elif line.startswith("data:"):
                    d = line.split(":", 1)[1].strip()
                    if ev == "complete":
                        try:
                            payload = json.loads(d)
                        except Exception:
                            payload = None
                        url = _hf_find_url(payload)
                        break
                    if ev == "error":
                        err = d[:400]
                        break
    except Exception as e:
        err = "hf stream error: %r" % (e,)
    if url:
        return url
    log("hf video failed: %s" % str(err or "timeout / no result")[:300])
    raise RuntimeError("hf_video_failed: %s" % (str(err or "timeout / no result")[:300]))


def make_video_clip(prompt, seconds, first_frame=None, note=None, queue_wait=None, preempt=None):
    """Generate one clip with the configured backend; first_frame is a local jpg path. Returns the result URL."""
    if video_backend() == "agnes":
        url = upload_catbox(first_frame) if first_frame else None
        vid = agnes_create_video(prompt, seconds, url, note=note, queue_wait=queue_wait, preempt=preempt)
        log("video task created clip=%ss mode=%s id=%s" % (seconds, "keyframe" if url else "text", vid))
        return agnes_poll_video(vid)
    return hf_video_generate(prompt, seconds, first_frame)


def download_url_file(url, dest, timeout=300):
    last = None
    for attempt in range(3):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (JarvisBot)"})
            with urllib.request.urlopen(req, timeout=timeout) as r, open(dest, "wb") as f:
                shutil.copyfileobj(r, f, 256 * 1024)
            if os.path.getsize(dest) > 1000:
                return os.path.getsize(dest)
            last = "file too small (%d bytes)" % os.path.getsize(dest)
        except Exception as e:
            last = repr(e)
        time.sleep(2 + 2 * attempt)
    raise RuntimeError("video download failed: %s" % (last,))


def upload_catbox(path, timeout=90):
    # public image host: the API needs publicly reachable URLs for first_frame / reference images
    with open(path, "rb") as f:
        data = f.read()
    boundary = "----JarvisVideo" + uuid.uuid4().hex
    body = []
    body.append(("--%s\r\nContent-Disposition: form-data; name=\"reqtype\"\r\n\r\nfileupload\r\n" % boundary).encode("utf-8"))
    body.append(("--%s\r\nContent-Disposition: form-data; name=\"fileToUpload\"; filename=\"%s\"\r\nContent-Type: image/jpeg\r\n\r\n" % (boundary, os.path.basename(path))).encode("utf-8"))
    body.append(data)
    body.append(("\r\n--%s--\r\n" % boundary).encode("utf-8"))
    payload = b"".join(body)
    last = None
    for attempt in range(3):
        try:
            req = urllib.request.Request(CATBOX_API, data=payload, method="POST",
                                         headers={"Content-Type": "multipart/form-data; boundary=" + boundary, "User-Agent": "JarvisBot/1.0"})
            with urllib.request.urlopen(req, timeout=timeout) as r:
                out = r.read().decode("utf-8", "replace").strip()
            if out.startswith("https://") or out.startswith("http://"):
                return out
            last = "catbox unexpected: " + out[:120]
        except Exception as e:
            last = repr(e)
        time.sleep(2 + 2 * attempt)
    raise RuntimeError("image host upload failed: %s" % (last,))


def _run_ff(args, timeout=300):
    ff = ffmpeg_exe()
    if not ff:
        raise RuntimeError("ffmpeg not found")
    flags = 0x08000000 if os.name == "nt" else 0  # CREATE_NO_WINDOW
    return subprocess.run([ff] + args, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout, creationflags=flags)


def extract_last_frame(mp4_path, jpg_path):
    last = ""
    for off in ("-0.3", "-0.1"):
        try:
            r = _run_ff(["-hide_banner", "-loglevel", "error", "-y", "-sseof", off, "-i", mp4_path, "-frames:v", "1", "-q:v", "2", jpg_path], timeout=60)
            if os.path.exists(jpg_path) and os.path.getsize(jpg_path) > 500:
                return jpg_path
            last = (r.stderr or b"").decode("utf-8", "replace")[-200:]
        except Exception as e:
            last = repr(e)
    raise RuntimeError("last frame extraction failed: %s" % last)


def concat_videos(paths, out_path):
    if len(paths) == 1:
        shutil.copyfile(paths[0], out_path)
        return out_path
    lst = os.path.join(os.path.dirname(paths[0]), "concat_list.txt")
    with open(lst, "w", encoding="utf-8") as f:
        for p in paths:
            f.write("file '%s'\n" % p.replace("\\", "/").replace("'", "'\\''"))
    err = ""
    try:
        r = _run_ff(["-hide_banner", "-loglevel", "error", "-y", "-f", "concat", "-safe", "0", "-i", lst, "-c", "copy", "-movflags", "+faststart", out_path], timeout=300)
        if r.returncode == 0 and os.path.exists(out_path) and os.path.getsize(out_path) > 1000:
            return out_path
        err = (r.stderr or b"").decode("utf-8", "replace")[-300:]
    except Exception as e:
        err = repr(e)
    log("concat copy failed: %s" % err[:200])
    for enc in ("h264_qsv", "h264_mf", "libopenh264"):
        try:
            if os.path.exists(out_path):
                os.remove(out_path)
            r = _run_ff(["-hide_banner", "-loglevel", "error", "-y", "-f", "concat", "-safe", "0", "-i", lst,
                         "-c:v", enc, "-b:v", "3500k", "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "128k", "-movflags", "+faststart", out_path], timeout=600)
            if r.returncode == 0 and os.path.exists(out_path) and os.path.getsize(out_path) > 1000:
                log("concat re-encoded with %s" % enc)
                return out_path
            err = (r.stderr or b"").decode("utf-8", "replace")[-300:]
        except Exception as e:
            err = repr(e)
        log("concat %s failed: %s" % (enc, err[:200]))
    raise RuntimeError("video concat failed: %s" % err[:300])


def handle_video_request(st, chat_id, uid, target, prompt, msg_id=None, photo_file_id=None):
    kb = kb_for(uid)
    prompt = (prompt or "").strip()
    if not CFG.get("video_enabled", True):
        send(chat_id, "Video yaratish o'chirilgan.", keyboard=kb)
        return
    if video_backend() == "agnes" and not agnes_key():
        send(chat_id, "🎬 Video yaratish hozircha ishga tushmagan — Agnes AI API kaliti kerak.\n"
                      "agnes-ai.com'da ro'yxatdan o'tib (karta shart emas) kalitni oling va shu chatga yuboring — qo'shib qo'yaman.", keyboard=kb)
        return
    if not prompt:
        per = int(CFG.get("video_daily_seconds_per_user", 60) or 0)
        send(chat_id, "🎬 Video yaratish:\n"
                      "/video <tavsif> — 4–12 s klip\n"
                      "/video <soniya> <tavsif> — 4–%d s (12 s lik bo'laklardan)\n"
                      "/video60 <tavsif> — 1 daqiqagacha\n"
                      "Rasmga izohda yoki javoban /video yozsangiz — rasmdan video.\n"
                      "Navbat band bo'lsa so'rovingiz navbatga qo'yiladi va tayyor bo'lishi bilan shu chatga avtomatik yuboriladi.\n"
                      "Kuniga %s soniya." % (int(CFG.get("video_long_seconds", 60) or 60), ("%d" % per) if per > 0 else "cheksiz"), keyboard=kb)
        return
    durs = plan_video_clips(target)
    total = sum(durs)
    okq, why = video_quota_check(st, uid, total)
    if not okq:
        if why == "limit_total":
            send(chat_id, "⚠️ Bugunlik video limiti tugadi. Ertaga qayta urinib ko'ring.", keyboard=kb)
        else:
            send(chat_id, "⚠️ Kunlik video limitingiz tugadi (kuniga %d soniya). Ertaga yana urinib ko'ring." % int(CFG.get("video_daily_seconds_per_user", 60)), keyboard=kb)
        return
    now = time.time()
    v_last = st.setdefault("video_last", {})
    cd = float(CFG.get("video_cooldown_seconds", 60) or 0)
    if uid != ADMIN_ID and cd > 0 and now - float(v_last.get(str(uid), 0) or 0) < cd:
        left = int(cd - (now - float(v_last.get(str(uid), 0) or 0)))
        send(chat_id, "⏳ Biroz kuting: keyingi videoni %d soniyadan keyin so'rashingiz mumkin." % max(1, left), keyboard=kb)
        return
    with STATE_LOCK:
        jobs = st.setdefault("video_jobs", [])
        busy = st.get("video_busy") or {}
        maxq = int(CFG.get("video_queue_max", 20) or 0)
        err_msg = None
        waiting = False
        if any(int(j.get("uid", 0)) == uid for j in jobs) or int(busy.get("uid", 0)) == uid:
            err_msg = "⏳ Sizda allaqachon video so'rovi navbatda — tayyor bo'lishi bilan shu chatga yuboraman."
        elif maxq > 0 and len(jobs) >= maxq:
            err_msg = "⏳ Navbat hozir juda band (%d ta so'rov). Birozdan so'ng qayta urinib ko'ring — limit sarflanmadi." % len(jobs)
        else:
            video_usage_add(st, uid, total)
            st.setdefault("video_last", {})[str(uid)] = now
            jid = uuid.uuid4().hex[:10]
            jobs.append({"id": jid, "chat_id": chat_id, "uid": uid, "target": target, "prompt": prompt,
                         "msg_id": msg_id, "photo_file_id": photo_file_id, "created": now})
            qpos = len(jobs)
            waiting = bool(busy) or qpos > 1
            save_state(st)
    if err_msg:
        send(chat_id, err_msg, keyboard=kb)
        return
    log("video queued id=%s chat=%s uid=%s total=%ss clips=%s waiting=%d" % (jid, chat_id, uid, total, durs, qpos))
    if uid == ADMIN_ID:
        if waiting:
            send(chat_id, "⏳ Oldingi video ishi tugagach so'rovingizni darhol boshlayman…", keyboard=kb)
    else:
        send(chat_id, "⏳ Bepul video navbati band — so'rovingiz navbatga qo'yildi (#%d).\nTayyor bo'lishi bilan shu chatga avtomatik yuboraman — kutib turishingiz shart emas." % qpos, keyboard=kb)
    VIDEO_QUEUE_WAKE.set()
    return


def _admin_job_waiting(st):
    try:
        return any(int(j.get("uid", 0)) == ADMIN_ID for j in (st.get("video_jobs") or []))
    except Exception:
        return False


def _run_video_job(st, job):
    chat_id = int(job.get("chat_id"))
    uid = int(job.get("uid"))
    target = job.get("target")
    prompt = (job.get("prompt") or "").strip()
    msg_id = job.get("msg_id")
    photo_file_id = job.get("photo_file_id")
    kb = kb_for(uid)
    is_admin = (uid == ADMIN_ID)
    durs = plan_video_clips(target)
    total = sum(durs)
    log("video job start chat=%s uid=%s total=%ss clips=%s photo=%s prompt=%s" % (chat_id, uid, total, durs, bool(photo_file_id), prompt[:120].replace("\n", " ")))
    if is_admin:
        txt = ("🎬 %d soniyalik video yaratyapman… bu 3–4 daqiqa olishi mumkin." % total) if len(durs) == 1 else ("🎬 %d soniyalik video yaratyapman (%d ta bo'lim)… bu 15–30 daqiqa olishi mumkin." % (total, len(durs)))
    else:
        txt = ("🎬 Navbatdagi so'rovingiz boshlandi: %d soniyalik video yaratyapman…" % total) if len(durs) == 1 else ("🎬 Navbatdagi so'rovingiz boshlandi: %d soniyalik video (%d ta bo'lim) yaratyapman…" % (total, len(durs)))
    ph = send(chat_id, txt)
    wd = os.path.join(ROOT, "dl_cache", "vid_" + uuid.uuid4().hex[:12])
    os.makedirs(wd, exist_ok=True)
    produced = 0
    paths = []
    delivered = False
    try:
        with VIDEO_JOB_LOCK:
            frame_url = None
            if photo_file_id or job.get("frame_path"):
                try:
                    raw = tg_download_file(photo_file_id) if photo_file_id else open(job["frame_path"], "rb").read()
                    jpeg, _sz = to_jpeg(raw, max_side=1280, quality=88)
                    fp = os.path.join(wd, "frame_0.jpg")
                    with open(fp, "wb") as f:
                        f.write(jpeg)
                    frame_url = fp
                    log("video first frame ready: %s (%d bytes)" % (fp, len(jpeg)))
                except Exception as e:
                    log("video photo/frame upload failed: %s" % str(e)[:200])
                    frame_url = None
            t0 = time.time()
            prompts = make_video_plan(prompt, durs)
            qnote_t = [0.0 if is_admin else time.time()]
            queue_wait = None if is_admin else float(CFG.get("video_queue_wait_bg", 3600) or 3600)
            note_gap = 45.0 if is_admin else float(CFG.get("video_queue_note_gap", 600) or 600)
            preempt = None if is_admin else (lambda: produced == 0 and _admin_job_waiting(st))

            def queue_note(attempt):
                nowq = time.time()
                if nowq - qnote_t[0] >= note_gap:
                    qnote_t[0] = nowq
                    if is_admin:
                        edit_or_send(chat_id, ph, "⏳ Agnes AI bepul navbati band (urinish %d) — qayta so'rayapman, kuting…" % attempt)
                    else:
                        edit_or_send(chat_id, ph, "⏳ Bepul navbat hali band (urinish %d) — so'rovingiz navbatda qolmoqda, tayyor bo'lishi bilan yuboraman." % attempt)

            for i, sec in enumerate(durs):
                chained = bool(frame_url)
                try:
                    vurl = make_video_clip(prompts[i], sec, frame_url, note=queue_note, queue_wait=queue_wait, preempt=preempt)
                    log("video clip requested chat=%s clip=%d/%d %ss mode=%s (%s)" % (chat_id, i + 1, len(durs), sec, "keyframe" if chained else "text", video_backend()))
                    clip = os.path.join(wd, "clip_%02d.mp4" % (i + 1))
                    sz = download_url_file(vurl, clip)
                    paths.append(clip)
                    produced += sec
                    log("video clip %d/%d ready %ds %.2f MB in %.0fs url=%s" % (i + 1, len(durs), sec, sz / 1048576.0, time.time() - t0, vurl))
                except Exception as e:
                    if isinstance(e, VideoQueuePreempt):
                        raise
                    if chained:
                        # keyframe (reference image) can fail -> retry this clip from text only
                        log("video clip %d keyframe failed (%s); retrying as text" % (i + 1, str(e)[:200]))
                        try:
                            vurl = make_video_clip(prompts[i], sec, None, note=queue_note, queue_wait=queue_wait, preempt=preempt)
                            clip = os.path.join(wd, "clip_%02d.mp4" % (i + 1))
                            sz = download_url_file(vurl, clip)
                            paths.append(clip)
                            produced += sec
                            log("video clip %d/%d ready (text fallback) %.2f MB" % (i + 1, len(durs), sz / 1048576.0))
                        except Exception as e2:
                            if isinstance(e2, VideoQueuePreempt):
                                raise
                            raise RuntimeError("clip %d: %s" % (i + 1, e2))
                    else:
                        raise RuntimeError("clip %d: %s" % (i + 1, e))
                if i < len(durs) - 1:
                    frame_url = None
                    try:
                        lf = os.path.join(wd, "last_%02d.jpg" % (i + 1))
                        extract_last_frame(paths[-1], lf)
                        frame_url = lf
                        log("video chain frame %d ready: %s" % (i + 1, lf))
                    except Exception as e:
                        log("video chain frame %d failed: %s" % (i + 1, str(e)[:200]))
                    edit_or_send(chat_id, ph, "🎬 %d/%d bo'lim tayyor. Davom etyapman…" % (i + 1, len(durs)))
            out = os.path.join(wd, "final.mp4")
            concat_videos(paths, out)
            size = os.path.getsize(out)
            if size > 49 * 1024 * 1024:
                raise RuntimeError("video file %.1f MB is larger than the 50 mb Telegram limit" % (size / 1048576.0))
            caption = ("🎬 " + prompt)[:980] + " • %d s" % produced
            r = tg_send_video(chat_id, out, caption, reply_to=msg_id)
            ok = bool(r and r.get("ok"))
            delivered = True
            if not ok:
                log("video sendVideo failed: %s" % str(r)[:300])
            log("video sent chat=%s ok=%s %ds %.2f MB total %.0fs" % (chat_id, ok, produced, size / 1048576.0, time.time() - t0))
            edit_or_send(chat_id, ph, ("✅ Video tayyor — %d s, %.1f MB." % (produced, size / 1048576.0)) if ok else "⚠️ Videoni Telegramga yuborishda xatolik yuz berdi.", keyboard=kb)
    except VideoQueuePreempt:
        log("video job preempted for admin request chat=%s uid=%s" % (chat_id, uid))
        return "requeue"
    except Exception as e:
        log("video job failed chat=%s after %ds: %s | %s" % (chat_id, produced, str(e)[:300], traceback.format_exc()[-400:]))
        with STATE_LOCK:
            if produced < total:
                video_usage_add(st, uid, -(total - produced))
            save_state(st)
        reason = friendly_video_error(e)
        if paths and not delivered:
            ok = False
            try:
                out = os.path.join(wd, "partial.mp4")
                concat_videos(paths, out)
                caption = ("🎬 " + prompt)[:980] + " • %d s" % produced
                r = tg_send_video(chat_id, out, caption, reply_to=msg_id)
                ok = bool(r and r.get("ok"))
                log("partial video sent chat=%s ok=%s %ds" % (chat_id, ok, produced))
            except Exception as e2:
                log("partial video failed: %s" % str(e2)[:200])
            if ok:
                edit_or_send(chat_id, ph, "⚠️ Video to'liq chiqmadi: %s\n%d/%d soniya tayyor bo'ldi — shuni yubordim." % (reason, produced, total), keyboard=kb)
            else:
                edit_or_send(chat_id, ph, "⚠️ %s (%d/%d soniya tayyor bo'ldi)." % (reason, produced, total), keyboard=kb)
        else:
            edit_or_send(chat_id, ph, "⚠️ %s" % reason, keyboard=kb)
    finally:
        shutil.rmtree(wd, ignore_errors=True)
    return "done"


def _video_pick_index(jobs):
    for i, j in enumerate(jobs):
        if int(j.get("uid", 0)) == ADMIN_ID:
            return i
    return 0


def video_queue_worker(st):
    # background worker: users' video requests wait here, so nobody has to sit in the chat waiting
    while True:
        job = None
        stale = []
        try:
            with STATE_LOCK:
                if not st.get("video_busy"):
                    jobs = st.get("video_jobs") or []
                    max_age = float(CFG.get("video_queue_max_age", 21600) or 0)
                    if jobs and max_age > 0:
                        now = time.time()
                        stale = [j for j in jobs if now - float(j.get("created", now)) > max_age]
                        if stale:
                            sids = set(j.get("id") for j in stale)
                            st["video_jobs"] = [j for j in jobs if j.get("id") not in sids]
                            for j in stale:
                                try:
                                    video_usage_add(st, int(j.get("uid", 0)), -sum(plan_video_clips(j.get("target"))))
                                except Exception:
                                    pass
                            save_state(st)
                            jobs = st["video_jobs"]
                    if jobs:
                        job = jobs[_video_pick_index(jobs)]
                        st["video_busy"] = {"id": job.get("id"), "uid": job.get("uid"), "started": time.time()}
                        save_state(st)
            for j in stale:
                try:
                    send(int(j.get("chat_id", 0)), "⌛ Video so'rovingiz navbatda juda uzoq kutildi (xizmat band). So'rov bekor qilindi, kunlik limitingiz qaytarildi — keyinroq qayta urinib ko'ring.", keyboard=kb_for(int(j.get("uid", 0))))
                except Exception:
                    pass
                log("video job stale dropped id=%s uid=%s" % (j.get("id"), j.get("uid")))
            if job is not None:
                status = "done"
                try:
                    status = _run_video_job(st, job)
                except Exception:
                    log("video job crashed id=%s: %s" % (job.get("id"), traceback.format_exc()[-500:]))
                    try:
                        with STATE_LOCK:
                            video_usage_add(st, int(job.get("uid", 0)), -sum(plan_video_clips(job.get("target"))))
                            save_state(st)
                    except Exception:
                        pass
                    try:
                        send(int(job.get("chat_id", 0)), "⚠️ Video yaratishda xatolik yuz berdi. Birozdan so'ng qayta urinib ko'ring — limit sarflanmadi.", keyboard=kb_for(int(job.get("uid", 0))))
                    except Exception:
                        pass
                with STATE_LOCK:
                    if status == "requeue":
                        st["video_busy"] = None
                    else:
                        st["video_jobs"] = [j for j in (st.get("video_jobs") or []) if j.get("id") != job.get("id")]
                        st["video_busy"] = None
                    save_state(st)
                if status == "requeue":
                    log("video job requeued id=%s (admin request waiting)" % job.get("id"))
                continue
        except Exception:
            log("video worker error: " + traceback.format_exc()[-500:])
        VIDEO_QUEUE_WAKE.wait(4)
        VIDEO_QUEUE_WAKE.clear()




# ---------------- Telegram ----------------
TG_RETRIES = 4


def tg(method, params=None, timeout=30, retries=None):
    # The link to Telegram is flaky (TLS resets, 10054, timeouts): retry network errors and 5xx
    attempts = TG_RETRIES if retries is None else retries
    last = None
    for attempt in range(attempts):
        try:
            r = http_json("POST", TG + method, params or {}, timeout=timeout)
            if isinstance(r, dict) and r.get("ok") is False and int(r.get("error_code") or 0) >= 500:
                last = "tg %s HTTP %s: %s" % (method, r.get("error_code"), str(r.get("description"))[:200])
                time.sleep(1.0 + attempt)
                continue
            return r
        except urllib.error.HTTPError as e:
            try:
                body = e.read().decode("utf-8", "replace")[:300]
            except Exception:
                body = ""
            last = "tg %s HTTP %s: %s" % (method, e.code, body)
            if e.code >= 500 or e.code == 429:
                time.sleep(1.0 + attempt)
                continue
            log(last)
            return None
        except Exception as e:
            last = "tg %s error: %s" % (method, e)
            time.sleep(1.0 + attempt)
    log(last or ("tg %s failed" % method))
    return None


def send(chat_id, text, reply_to=None, keyboard=None, parse_mode=None):
    chunks = []
    while text:
        if len(text) <= 4000:
            chunks.append(text)
            break
        cut = text.rfind("\n", 0, 4000)
        if cut < 2000:
            cut = 4000
        chunks.append(text[:cut])
        text = text[cut:].lstrip("\n")
    ids = []
    for c in chunks or [""]:
        p = {"chat_id": chat_id, "text": c}
        if parse_mode:
            p["parse_mode"] = parse_mode
        if reply_to:
            p["reply_to_message_id"] = reply_to
            p["allow_sending_without_reply"] = True
        if keyboard is not None:
            p["reply_markup"] = keyboard
        r = tg("sendMessage", p)
        ids.append(r["result"]["message_id"] if r and r.get("ok") else None)
    return ids[0]


def edit_msg(chat_id, message_id, text):
    r = tg("editMessageText", {"chat_id": chat_id, "message_id": message_id, "text": text[:4090]})
    return bool(r and r.get("ok"))


def edit_or_send(chat_id, message_id, text, keyboard=None):
    # replace the "...o'ylayapman" placeholder; if the edit cannot be delivered, send the text as a new message
    if message_id and edit_msg(chat_id, message_id, text):
        return True
    if text:
        send(chat_id, text, keyboard=keyboard)
    return False


def admin_link_html():
    u = html.escape(ADMIN_USERNAME)
    return '<a href="https://t.me/%s">@%s</a>' % (html.escape(ADMIN_USERNAME), u)


def set_commands():
    cmds_admin = [{"command": "start", "description": "Start"}, {"command": "new", "description": "Yangi suhbat"},
                  {"command": "image", "description": "Rasm yaratish: /image <tavsif>"},
                  {"command": "video", "description": "Video yaratish: /video <tavsif>"},
                  {"command": "video60", "description": "1 daqiqalik video: /video60 <tavsif>"},
                  {"command": "help", "description": "Yordam"}]
    cmds_user = [{"command": "start", "description": "Start"},
                 {"command": "image", "description": "Rasm yaratish: /image <tavsif>"},
                 {"command": "video", "description": "Video yaratish: /video <tavsif>"},
                 {"command": "help", "description": "Yordam"}]
    tg("setMyCommands", {"commands": cmds_admin, "scope": {"type": "chat", "chat_id": ADMIN_ID}})
    tg("setMyCommands", {"commands": cmds_user})


def person_line(name, uname, uid):
    s = (name or "").strip()
    if uname:
        s += " (@" + uname + ")"
    return (s + " · ID " + str(uid)).strip(" ·")


def relay_to_admin(st, uid, chat_id, name, uname, text):
    header = ("📩 <b>Yangi murojaat</b>\n👤 " + html.escape(person_line(name, uname, uid)) +
               "\n\n" + html.escape(text) + "\n\n<i>🤖 AI darhol javob berdi (pastdagi nusxada). ↩️ O'zingiz javob yozish uchun shu xabarga reply qiling.</i>")
    r = tg("sendMessage", {"chat_id": ADMIN_ID, "text": header[:4096], "parse_mode": "HTML"})
    if r and r.get("ok"):
        mid = r["result"]["message_id"]
        st["relay"][str(mid)] = {"uid": uid, "chat_id": chat_id, "name": name, "username": uname}
        log("relayed message from uid=%s to admin (admin_msg=%s)" % (uid, mid))
        return mid
    log("relay to admin failed for uid=%s" % uid)
    return None


def handle_admin_reply(st, chat_id, msg):
    text = (msg.get("text") or "").strip()
    if not text:
        send(chat_id, "Faqat matnli javob yubora olasiz.", keyboard=kb_for(ADMIN_ID))
        return True
    rt = msg.get("reply_to_message") or {}
    info = st["relay"].get(str(rt.get("message_id")))
    if not info:
        return False
    out = "👤 <b>Admin javobi:</b>\n\n" + html.escape(text)
    r = tg("sendMessage", {"chat_id": info["chat_id"], "text": out[:4096], "parse_mode": "HTML",
                           "reply_markup": kb_for(info["uid"])})
    ok = bool(r and r.get("ok"))
    log("admin reply -> uid=%s ok=%s" % (info["uid"], ok))
    send(chat_id, ("✅ Yuborildi." if ok else "⚠️ Yuborilmadi (foydalanuvchi botni bloklagan bo'lishi mumkin)."),
         keyboard=kb_for(ADMIN_ID))
    return True


def auto_answer_relay(st, chat_id, uid, text, admin_mid=None):
    """Adminga yuborilgan savolga AI darhol javob beradi. Admin keyinroq o'zi ham javob yozishi mumkin."""
    if not CFG.get("admin_contact_ai_answer", True):
        return False
    try:
        history = st["histories"].get(str(chat_id), [])
        answer, content, model = ask_ai(history, text)
        nh = list(history) + [{"role": "user", "parts": [{"text": text}]},
                              {"role": "model", "parts": content.get("parts", [])}]
        nh = nh[-MAX_HISTORY:]
        while nh and nh[0].get("role") != "user":
            nh = nh[1:]
        st["histories"][str(chat_id)] = nh
        log("relay ai answer chat=%s model=%s (%d chars)" % (chat_id, model, len(answer)))
    except Exception as e:
        log("relay ai answer failed chat=%s: %r" % (chat_id, e))
        return False
    full = "🤖 AI yordamchi javobi:\n\n" + answer
    send(chat_id, full[:4090], keyboard=kb_for(uid))
    for i in range(4090, len(full), 4000):
        send(chat_id, full[i:i + 4000], keyboard=kb_for(uid))
    try:
        payload = {"chat_id": ADMIN_ID, "text": ("🤖 AI avtomatik javobi (foydalanuvchiga yuborildi):\n\n" + answer)[:4090]}
        if admin_mid:
            payload["reply_to_message_id"] = admin_mid
        r = tg("sendMessage", payload)
        if r and r.get("ok"):
            info = st.get("relay", {}).get(str(admin_mid))
            if info:
                # admin AI nusxasiga reply qilsa ham javob foydalanuvchiga boradi
                st.setdefault("relay", {})[str(r["result"]["message_id"])] = info
    except Exception as e:
        log("relay ai copy to admin failed: %r" % (e,))
    return True


def handle_user_message(st, chat_id, uid, name, uname, text):
    if not text:
        send(chat_id, "Hozircha faqat matnli xabar yubora olasiz.", keyboard=kb_for(uid))
        return
    if st.get("awaiting", {}).get(str(chat_id)):
        admin_mid = relay_to_admin(st, uid, chat_id, name, uname, text)
        if not CFG.get("admin_contact_sticky", True):
            st["awaiting"].pop(str(chat_id), None)
        save_state(st)
        if admin_mid:
            send(chat_id, "✅ Savolingiz adminga yuborildi. Admin keyinroq o'zi ham javob yozishi mumkin.", keyboard=kb_for(uid))
            auto_answer_relay(st, chat_id, uid, text, admin_mid)
        else:
            send(chat_id, "⚠️ Hozir yuborib bo'lmadi. Birozdan so'ng qayta urinib ko'ring.", keyboard=kb_for(uid))
        return
    send(chat_id, "Savol bermoqchi bo'lsangiz, pastdagi «" + BTN_ADMIN + "» tugmasini bosing — shundan keyin yozgan xabaringiz adminga yetib boradi va AI darhol javob beradi.", keyboard=kb_for(uid))


def handle_update(st, upd):
    msg = upd.get("message") or upd.get("edited_message")
    if not msg:
        return
    chat = msg.get("chat", {})
    chat_id = chat.get("id")
    frm = msg.get("from", {})
    uid = frm.get("id")
    text = (msg.get("text") or msg.get("caption") or "").strip()
    name = ((frm.get("first_name") or "") + (" " + frm.get("last_name", "") if frm.get("last_name") else "")).strip()
    uname = frm.get("username") or ""
    low = text.lower()

    # --- admin: reply to a relayed message goes back to that user ---
    if uid == ADMIN_ID and msg.get("reply_to_message") and CFG.get("admin_contact", False):
        if handle_admin_reply(st, chat_id, msg):
            return

    # --- everyone: the admin contact button (only when the feature is switched on) ---
    if (text == BTN_ADMIN or text in BTN_ADMIN_OLD) and CFG.get("admin_contact", False):
        if uid == ADMIN_ID:
            send(chat_id, "Siz administratorsiz — murojaatlar shu chatga keladi.", keyboard=kb_for(ADMIN_ID))
        else:
            st.setdefault("awaiting", {})[str(chat_id)] = True
            save_state(st)
            send(chat_id, "✉️ <b>Admin bilan bog'lanish</b>\n\nSavolingizni shu yerga yozib yuboring — u to'g'ridan-to'g'ri adminga yetib boradi. AI yordamchi darhol javob beradi, admin esa keyinroq o'zi ham javob yozishi mumkin.",
                 keyboard=kb_for(uid), parse_mode="HTML")
        return

    if uid != ADMIN_ID and CFG.get("admin_contact", False):
        # contact-admin mode: strangers only route messages to the admin
        if low in ("/start", "/help", "/admin", "start", "help"):
            send(chat_id, "Assalomu alaykum" + (", " + name if name else "") + "! Bu shaxsiy yordamchi bot.\n"
                 "Savol yoki murojaat uchun pastdagi «" + BTN_ADMIN + "» tugmasini bosing — savolingiz adminga yetib boradi va AI darhol javob beradi.", keyboard=kb_for(uid))
        else:
            handle_user_message(st, chat_id, uid, name, uname, text)
        return

    kb = kb_for(uid)
    if text == BTN_ADMIN or text in BTN_ADMIN_OLD:
        send(chat_id, "Bu funksiya o'chirilgan.", keyboard=kb)
        return

    # --- photo sent by the user: look at it (vision), or edit it when the caption is an edit instruction ---
    photo_id, _photo_mime = get_image_attachment(msg)
    if photo_id:
        vspec = video_command_from(text)
        if vspec:
            handle_video_request(st, chat_id, uid, vspec[0], vspec[1], msg_id=msg.get("message_id"), photo_file_id=photo_id)
            return
        handle_photo_message(st, chat_id, uid, photo_id, text, msg_id=msg.get("message_id"))
        return
    # --- text reply to an earlier photo: edit it ("anime qilib ber") or ask about it ---
    _rt = msg.get("reply_to_message") or {}
    if _rt and text and not text.startswith("/"):
        _rpid, _ = get_image_attachment(_rt)
        if _rpid and is_followup_edit(text):
            handle_photo_message(st, chat_id, uid, _rpid, "", msg_id=msg.get("message_id"),
                                 followup_instruction=edit_instruction_from(text))
            return
        if _rpid:
            handle_photo_message(st, chat_id, uid, _rpid, text, msg_id=msg.get("message_id"))
            return

    if text.startswith("/"):
        vspec = video_command_from(text)
        if vspec:
            rpid, _ = get_image_attachment(msg.get("reply_to_message") or {})
            handle_video_request(st, chat_id, uid, vspec[0], vspec[1], msg_id=msg.get("message_id"), photo_file_id=rpid)
            return

    vurl = find_video_url(text)
    if vurl:
        handle_video_link(chat_id, uid, vurl, msg_id=msg.get("message_id"))
        return

    # --- text-only edit request for the last photo in this chat ("buni anime qilib ber") ---
    if is_followup_edit(text) and handle_edit_followup(st, chat_id, uid, edit_instruction_from(text), msg_id=msg.get("message_id")):
        return

    if CFG.get("image_enabled", True):
        img_prompt = image_prompt_from(text)
        if img_prompt is not None:
            handle_image_request(st, chat_id, uid, img_prompt, msg_id=msg.get("message_id"))
            return

    # --- AI chat: the owner and, while contact-admin is off, everybody else ---
    if uid != ADMIN_ID:
        seen = st.setdefault("seen", {})
        if str(uid) not in seen:
            seen[str(uid)] = {"id": uid, "name": name, "username": uname, "time": time.strftime("%Y-%m-%d %H:%M:%S")}
            save_state(st)
            log("new user id=%s %s @%s" % (uid, name, uname))
    if low in ("/start", "/help", "help"):
        if uid == ADMIN_ID:
            send(chat_id, "Assalomu alaykum" + (", " + name if name else "") + "! Men sizning AI yordamchingizman. Menga xohlagan narsani yozing.\n"
                 "🎨 Rasm: /image <tavsif>\n🖼 Rasm yuboring — ko'rib tahlil qilaman; izohda «anime qilib ber» kabi buyruq yozsangiz tahrirlayman\n"
                 "🎬 Video yaratish: /video <tavsif> (4–12 s) yoki /video60 <tavsif> (1 daqiqa); rasmga javoban /video — rasmdan video\n" \
                 "📥 Video havolasi: YouTube, Instagram yoki TikTok linkini tashlang\n"
                 + BTN_NEW + " — yangi suhbat boshlash.", keyboard=kb)
        else:
            send(chat_id, "Assalomu alaykum" + (", " + name if name else "") + "! Men AI yordamchiman — menga xohlagan savolingizni yozing.\n"
                 "🎨 Rasm: /image <tavsif>\n🖼 Rasm yuboring — ko'rib tahlil qilaman; izohda «anime qilib ber» kabi buyruq yozsangiz tahrirlayman\n"
                 "🎬 Video yaratish: /video <tavsif> (4–12 s) yoki /video60 <tavsif> (1 daqiqa); rasmga javoban /video — rasmdan video\n" \
                 "📥 Video havolasi: YouTube, Instagram yoki TikTok linkini tashlang\n"
                 "Yangi suhbat uchun: /new", keyboard=kb)
        return
    if low in ("/new", "/reset", "/clear") or (uid == ADMIN_ID and text == BTN_NEW):
        st["histories"].pop(str(chat_id), None)
        save_state(st)
        send(chat_id, "Yangi suhbat boshlandi. Nima haqida gaplashamiz?", keyboard=kb)
        return
    if low in ("/admin",):
        send(chat_id, ("Siz administratorsiz. Murojaatlar shu chatga keladi; javob berish uchun murojaat xabariga reply qiling." if uid == ADMIN_ID else "Bu botda admin bilan bog'lanish o'chirilgan."), keyboard=kb)
        return
    if not text:
        send(chat_id, "Hozircha matn va rasmlar bilan ishlay olaman.", keyboard=kb)
        return

    placeholder = send(chat_id, "... o'ylayapman")
    history = st["histories"].get(str(chat_id), [])
    try:
        answer, content, model = ask_ai(history, text)
        history = history + [{"role": "user", "parts": [{"text": text}]},
                             {"role": "model", "parts": content.get("parts", [])}]
        history = history[-MAX_HISTORY:]
        while history and history[0].get("role") != "user":
            history = history[1:]
        st["histories"][str(chat_id)] = history
        save_state(st)
        log("answered chat=%s model=%s (%d chars)" % (chat_id, model, len(answer)))
        convo_log(chat_id, text, answer)
    except Exception as e:
        log("ask failed: %r" % (e,))
        answer = "Kechirasiz, nimadir xato ketdi. Birozdan so'ng qayta urinib ko'ring."
    # answer replaces the "...o'ylayapman" placeholder; if that edit fails, send it as a fresh message
    if not (placeholder and edit_msg(chat_id, placeholder, answer[:4090])):
        send(chat_id, answer[:4090], keyboard=kb)
    if len(answer) > 4090:
        for i in range(4090, len(answer), 4000):
            send(chat_id, answer[i:i + 4000], keyboard=kb)


ACTIVE_WORKERS = {"n": 0}


def _chat_lock(chat_id):
    with CHAT_LOCKS_GUARD:
        lk = CHAT_LOCKS.get(chat_id)
        if lk is None:
            lk = CHAT_LOCKS[chat_id] = threading.Lock()
        return lk


def _run_update(st, upd):
    # Every update runs in its own worker: slow jobs (images, video downloads, AI calls) can no
    # longer stall the Telegram polling loop; messages from one chat are still handled in order.
    msg = upd.get("message") or upd.get("edited_message") or {}
    lk = _chat_lock((msg.get("chat") or {}).get("id"))
    with lk:
        try:
            handle_update(st, upd)
        except Exception:
            log("update error: " + traceback.format_exc()[-600:])
        try:
            save_state(st)
        except Exception:
            log("save_state error: " + traceback.format_exc()[-300:])
        finally:
            ACTIVE_WORKERS["n"] -= 1


def dispatch_update(st, upd):
    ACTIVE_WORKERS["n"] += 1
    threading.Thread(target=_run_update, args=(st, upd), daemon=True).start()


def poll_once(st):
    url = TG + "getUpdates?timeout=25&offset=%d&allowed_updates=%s" % (st.get("offset", 0), '["message"]')
    r = None
    for attempt in range(2):
        try:
            r = http_json("GET", url, timeout=35)
            break
        except Exception as e:
            log("getUpdates error: %s" % (e,))
            if attempt == 0:
                time.sleep(1)
    if r is None:
        time.sleep(2)
        return
    if not r or not r.get("ok"):
        log("getUpdates not ok: %s" % (str(r)[:300],))
        time.sleep(3)
        return
    updates = r.get("result") or []
    for upd in updates:
        st["offset"] = upd["update_id"] + 1
        dispatch_update(st, upd)
    if updates:
        save_state(st)


def selftest():
    h = []
    a, c, m = ask_ai(h, "Say OK only.")
    print("[%s] %s" % (m, a.encode("ascii", "backslashreplace").decode()), flush=True)


def main():
    if "--selftest" in sys.argv:
        selftest()
        return
    if os.name == "nt":
        import ctypes
        ctypes.windll.kernel32.CreateMutexW(None, False, "JarvisTelegramBotWatchMutex")
        if ctypes.windll.kernel32.GetLastError() == 183:
            return
    log("---- bot starting ----")
    threading.Thread(target=_video_selftest_v3, daemon=True).start()
    st = load_state()
    threading.Thread(target=video_queue_worker, args=(st,), daemon=True).start()
    try:
        set_commands()
    except Exception as e:
        log("set_commands failed: %r" % (e,))
    while True:
        try:
            poll_once(st)
        except Exception:
            log("loop error: " + traceback.format_exc()[-600:])
            time.sleep(3)








def _write_report_v3(obj):
    token = (os.environ.get("STATE_GH_TOKEN") or "").strip()
    repo = (os.environ.get("STATE_GH_REPO") or "muxtorxonovsalohiddin-cloud/jarvis-tg-bot-state").strip()
    name = "video_selftest_v3.json"
    if not token:
        log("SELFTEST_V3 no STATE_GH_TOKEN")
        return False
    api = "https://api.github.com/repos/%s/contents/%s" % (repo, name)
    hdrs = {"Authorization": "token " + token, "Accept": "application/vnd.github+json",
            "User-Agent": "jarvis-selftest", "Content-Type": "application/json"}
    sha = None
    try:
        rq = urllib.request.Request(api + "?t=%d" % int(time.time()), headers=hdrs)
        with urllib.request.urlopen(rq, timeout=15) as r:
            sha = json.loads(r.read().decode("utf-8")).get("sha")
    except Exception:
        sha = None
    body = {"message": "v3 video diagnostics report",
            "content": base64.b64encode(json.dumps(obj, ensure_ascii=False, indent=2).encode("utf-8")).decode("ascii")}
    if sha:
        body["sha"] = sha
    try:
        rq = urllib.request.Request(api, data=json.dumps(body).encode("utf-8"), headers=hdrs, method="PUT")
        with urllib.request.urlopen(rq, timeout=20) as r:
            return r.status in (200, 201)
    except Exception as e:
        log("SELFTEST_V3 write report failed: %s" % str(e)[:150])
        return False


def _probe_media(url, referer=None, max_bytes=2097152, timeout=8, use_curl=True):
    t0 = time.time()
    hdrs = {"User-Agent": CHROME_UA, "Accept": "*/*"}
    if referer:
        hdrs["Referer"] = referer
    got = 0
    try:
        if use_curl:
            from curl_cffi import requests as creq
            r = creq.get(url, headers=hdrs, impersonate="chrome", timeout=timeout, stream=True)
            st = r.status_code
            if st not in (200, 206):
                try:
                    r.close()
                except Exception:
                    pass
                return {"http": st, "bytes": 0, "kbs": 0}
            for ch in r.iter_content():
                got += len(ch)
                if got >= max_bytes:
                    break
            try:
                r.close()
            except Exception:
                pass
            dt = max(0.01, time.time() - t0)
            return {"http": st, "bytes": got, "sec": round(dt, 2), "kbs": round(got / 1024.0 / dt, 1)}
        else:
            rq = urllib.request.Request(url, headers=hdrs)
            with urllib.request.urlopen(rq, timeout=timeout) as r:
                while got < max_bytes:
                    ch = r.read(min(65536, max_bytes - got))
                    if not ch:
                        break
                    got += len(ch)
            dt = max(0.01, time.time() - t0)
            return {"http": 200, "bytes": got, "sec": round(dt, 2), "kbs": round(got / 1024.0 / dt, 1)}
    except Exception as e:
        return {"http": 0, "bytes": got, "err": str(e)[:90], "sec": round(time.time() - t0, 1)}


def _v3_yt_players():
    out = {}
    from concurrent.futures import ThreadPoolExecutor
    clients = ["tv_embedded", "web_embedded", "android_vr", "mweb", "tv", "ios", "android"]
    url = "https://www.youtube.com/watch?v=jNQXAC9IVRw"

    def one(cl):
        import yt_dlp
        opts = {"quiet": True, "no_warnings": True, "noplayback": True, "skip_download": True,
                "extract_flat": False, "socket_timeout": 8, "retries": 0, "extractor_retries": 0,
                "extractor_args": {"youtube": {"player_client": [cl]}},
                "logger": _QuietLogger()}
        t0 = time.time()
        try:
            with yt_dlp.YoutubeDL(opts) as yd:
                inf = yd.extract_info(url, download=False)
            fmts = inf.get("formats") or []
            # try probe on first progressive format
            probe = None
            for f in fmts:
                if f.get("url") and f.get("vcodec") not in (None, "none") and f.get("acodec") not in (None, "none"):
                    probe = _probe_media(f["url"], referer="https://www.youtube.com/", max_bytes=1048576, timeout=7)
                    break
            return {"ok": True, "sec": round(time.time() - t0, 1), "n_fmt": len(fmts), "title": (inf.get("title") or "")[:40], "probe": probe}
        except Exception as e:
            return {"ok": False, "sec": round(time.time() - t0, 1), "err": str(e)[:160]}

    ex = ThreadPoolExecutor(max_workers=len(clients))
    futs = {cl: ex.submit(one, cl) for cl in clients}
    for cl, fu in futs.items():
        try:
            out[cl] = fu.result(timeout=35)
        except Exception as e:
            out[cl] = {"err": "future: " + str(e)[:80]}
    return out


def _v3_piped_invidious():
    out = {"piped": [], "invidious": []}
    import urllib.error as ue
    from concurrent.futures import ThreadPoolExecutor, as_completed

    yt_id = "jNQXAC9IVRw"
    # Piped
    apis = []
    try:
        raw = _http_get_bytes("https://piped.video/api/v1/instances", timeout=10)
        lst = json.loads(raw.decode("utf-8", "replace"))
        for x in lst:
            u = (x.get("api_url") or "").rstrip("/")
            if u.startswith("https://"):
                apis.append(u)
    except Exception:
        pass
    if not apis:
        try:
            raw = _http_get_bytes("https://piped-instances.kavin.rocks/", timeout=8)
            lst = json.loads(raw.decode("utf-8", "replace"))
            for x in lst:
                u = (x.get("api_url") or "").rstrip("/")
                if u.startswith("https://"):
                    apis.append(u)
        except Exception:
            pass
    for u in ["https://pipedapi.kavin.rocks", "https://pipedapi.adminforge.de", "https://api-piped.mha.fi",
              "https://pipedapi.reallyaweso.me", "https://pipedapi.r4fo.com", "https://pipedapi.leptons.xyz",
              "https://pipedapi.darkness.services", "https://pipedapi.privacy.com.de", "https://pipedapi.drgns.space",
              "https://piped-api.lunar.icu", "https://api.piped.private.coffee", "https://pipedapi.orangenet.cc"]:
        if u not in apis:
            apis.append(u)
    apis = apis[:40]

    def check_piped(api):
        t0 = time.time()
        try:
            raw = _http_get_bytes(api + "/streams/" + yt_id, timeout=8)
            j = json.loads(raw.decode("utf-8", "replace"))
            vs = j.get("videoStreams") or []
            if not vs:
                return {"api": api, "err": str(j.get("message") or "no streams")[:80]}
            best = None
            for v in vs:
                if not v.get("videoOnly"):
                    best = v
                    break
            if best is None:
                best = vs[0]
            pr = _probe_media(best["url"], referer="https://piped.video/", max_bytes=2097152, timeout=8)
            return {"api": api, "n_vs": len(vs), "q": best.get("quality"), "fmt": best.get("format"),
                    "vo": best.get("videoOnly"), "probe": pr, "total_sec": round(time.time() - t0, 1)}
        except Exception as e:
            return {"api": api, "err": str(e)[:80]}

    ex = ThreadPoolExecutor(max_workers=20)
    futs = [ex.submit(check_piped, a) for a in apis]
    for fu in as_completed(futs, timeout=25):
        try:
            r = fu.result()
            if r.get("n_vs") or "err" not in r:
                out["piped"].append(r)
        except Exception:
            pass

    # Invidious
    invs = []
    try:
        raw = _http_get_bytes("https://api.invidious.io/instances.json?sort_by=health", timeout=10)
        lst = json.loads(raw.decode("utf-8", "replace"))
        for host, meta in lst:
            if meta.get("type") == "https" and meta.get("uri"):
                invs.append(meta["uri"].rstrip("/"))
    except Exception as e:
        out["invidious_list_err"] = str(e)[:100]
    invs = invs[:30]

    def check_inv(base):
        t0 = time.time()
        try:
            raw = _http_get_bytes(base + "/api/v1/videos/" + yt_id, timeout=8)
            j = json.loads(raw.decode("utf-8", "replace"))
            fs = j.get("formatStreams") or []
            if not fs:
                return {"api": base, "err": str(j.get("error") or "no formatStreams")[:80]}
            st = fs[0]
            u = st.get("url") or ""
            # use invidious proxy (local=true) so URLs are not IP-bound
            m = re.search(r"https?://[^/]+(/videoplayback.*)$", u)
            pu = base + m.group(1) + ("&local=true" if "?" in m.group(1) else "?local=true") if m else u
            pr = _probe_media(pu, referer=base + "/", max_bytes=2097152, timeout=8)
            return {"api": base, "n_fs": len(fs), "probe": pr, "total_sec": round(time.time() - t0, 1)}
        except Exception as e:
            return {"api": base, "err": str(e)[:80]}

    if invs:
        ex2 = ThreadPoolExecutor(max_workers=20)
        futs = [ex2.submit(check_inv, a) for a in invs]
        for fu in as_completed(futs, timeout=25):
            try:
                r = fu.result()
                if r.get("n_fs"):
                    out["invidious"].append(r)
            except Exception:
                pass
    return out


def _v3_tiktok():
    out = {}
    tt = "https://www.tiktok.com/@scout2015/video/6718335390845095173"
    # 1. TikWM POST with Origin + Referer
    t0 = time.time()
    try:
        from curl_cffi import requests as creq
        for mode in ("post", "get"):
            try:
                t1 = time.time()
                hdrs = {"User-Agent": CHROME_UA, "Origin": "https://www.tikwm.com", "Referer": "https://www.tikwm.com/",
                        "Accept": "application/json, text/plain, */*"}
                if mode == "post":
                    r = creq.post("https://www.tikwm.com/api/", data={"url": tt, "count": 12, "cursor": 0, "web": 1, "hd": 1},
                                  headers=hdrs, impersonate="chrome", timeout=15)
                else:
                    r = creq.get("https://www.tikwm.com/api/?hd=1&url=" + urllib.parse.quote(tt, safe=""),
                                 headers=hdrs, impersonate="chrome", timeout=15)
                info_m = {"http": r.status_code, "sec": round(time.time() - t1, 1)}
                if r.status_code == 200:
                    j = json.loads(r.text)
                    info_m["code"] = j.get("code")
                    info_m["msg"] = str(j.get("msg"))[:80]
                    d = j.get("data") or {}
                    p = d.get("play") or d.get("hdplay") or ""
                    if p and p.startswith("/"):
                        p = "https://www.tikwm.com" + p
                    elif p and not p.startswith("http"):
                        p = "https://www.tikwm.com/" + p.lstrip("/")
                    if p:
                        pr = _probe_media(p, referer="https://www.tikwm.com/", max_bytes=4194304, timeout=10)
                        info_m["probe"] = pr
                out["tikwm_" + mode] = info_m
            except Exception as e:
                out["tikwm_" + mode] = {"err": str(e)[:120], "sec": round(time.time() - t0, 1)}
    except Exception as e:
        out["tikwm_outer"] = str(e)[:120]

    # 2. Direct TikTok page scrape with curl_cffi
    t1 = time.time()
    try:
        from curl_cffi import requests as creq
        r = creq.get(tt, headers={"User-Agent": CHROME_UA, "Accept-Language": "en-US,en;q=0.9"}, impersonate="chrome", timeout=15)
        dt = round(time.time() - t1, 2)
        sc = {"http": r.status_code, "sec": dt, "len": len(r.text)}
        txt = r.text
        m = re.search(r'id="__UNIVERSAL_DATA_FOR_REHYDRATION__"[^>]*>(.*?)</script>', txt, re.S)
        addr = None
        if m:
            try:
                j = json.loads(m.group(1))
                def find_play(o):
                    if isinstance(o, dict):
                        v = o.get("video")
                        if isinstance(v, dict) and (v.get("playAddr") or v.get("downloadAddr")):
                            return v.get("playAddr") or v.get("downloadAddr")
                        for vv in o.values():
                            got = find_play(vv)
                            if got:
                                return got
                    elif isinstance(o, list):
                        for vv in o:
                            got = find_play(vv)
                            if got:
                                return got
                    return None
                addr = find_play(j)
                sc["found_universal"] = bool(addr)
            except Exception as e:
                sc["json_err"] = str(e)[:60]
        if not addr:
            mm = re.search(r'"playAddr":"(https?:\\/\\/[^"]+)"', txt)
            if mm:
                addr = mm.group(1).replace("\\/", "/").replace("\\u002F", "/")
        if addr:
            sc["play_host"] = addr.split("/")[2]
            sc["probe"] = _probe_media(addr, referer="https://www.tiktok.com/", max_bytes=4194304, timeout=10)
        out["scrape"] = sc
    except Exception as e:
        out["scrape"] = {"err": str(e)[:120]}
    return out


def _video_selftest_v3():
    flag = "/tmp/jarvis_video_selftest_v3.done"
    try:
        if os.path.exists(flag):
            return
        open(flag, "w").write("1")
    except Exception:
        pass
    time.sleep(20)
    t0 = time.time()
    from concurrent.futures import ThreadPoolExecutor
    report = {"started_at": time.strftime("%H:%M:%S")}
    with ThreadPoolExecutor(max_workers=3) as ex:
        f_yt = ex.submit(_v3_yt_players)
        f_pi = ex.submit(_v3_piped_invidious)
        f_tt = ex.submit(_v3_tiktok)
        for key, fu, to in (("yt_players", f_yt, 45), ("piped_invidious", f_pi, 40), ("tiktok", f_tt, 45)):
            try:
                report[key] = fu.result(timeout=to)
            except Exception as e:
                report[key] = {"err": str(e)[:150]}
    report["total_sec"] = round(time.time() - t0, 1)
    report["finished_at"] = time.strftime("%H:%M:%S")
    okw = _write_report_v3(report)
    log("SELFTEST_V3 wrote=%s total=%ss yt_keys=%s piped_ok=%d inv_ok=%d tt=%s" % (
        okw, report["total_sec"], list((report.get("yt_players") or {}).keys()),
        sum(1 for r in (report.get("piped_invidious") or {}).get("piped", []) if (r.get("probe") or {}).get("http") in (200, 206)),
        sum(1 for r in (report.get("piped_invidious") or {}).get("invidious", []) if (r.get("probe") or {}).get("http") in (200, 206)),
        json.dumps(report.get("tiktok"), ensure_ascii=False)[:300]))


if __name__ == "__main__":
    main()
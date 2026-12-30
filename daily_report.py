# -*- coding: utf-8 -*-
"""Daily summary of Telegram bot conversations (who, exact time, user text + full bot reply), sent ONLY to admin."""
import os, sys, json, re, time, html, collections, urllib.request

ROOT = os.path.dirname(os.path.abspath(__file__))
CFG = json.load(open(os.path.join(ROOT, "config.json"), encoding="utf-8"))
TOKEN = CFG["token"]
ADMIN = int(CFG.get("admin_id", 8886217622))
TG = "https://api.telegram.org/bot" + TOKEN + "/"
STATE = os.path.join(ROOT, "state.json")
LOG = os.path.join(ROOT, "bot.log")
CONVO = os.path.join(ROOT, "convo.log")
RLOG = os.path.join(ROOT, "daily_report.log")

def rlog(msg):
    with open(RLOG, "a", encoding="utf-8") as f:
        f.write(time.strftime("%Y-%m-%d %H:%M:%S ") + str(msg) + "\n")

def send(text):
    data = json.dumps({"chat_id": ADMIN, "text": text, "parse_mode": "HTML",
                       "disable_web_page_preview": True}).encode("utf-8")
    req = urllib.request.Request(TG + "sendMessage", data=data,
                                 headers={"content-type": "application/json"}, method="POST")
    for attempt in range(4):
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                return json.loads(r.read().decode("utf-8"))
        except Exception as e:
            rlog("send attempt %d failed: %r" % (attempt + 1, e))
            time.sleep(1 + attempt)
    return None

def chat_text(m):
    return " ".join(str(p.get("text", "")).strip() for p in (m.get("parts") or [])
                    if isinstance(p, dict) and p.get("text")).strip()

def esc(s, limit=None):
    s = str(s or "").replace("\n", " ").strip()
    if limit and len(s) > limit:
        s = s[:limit] + "..."
    return html.escape(s)

def main():
    today = time.strftime("%Y-%m-%d")
    st = json.load(open(STATE, encoding="utf-8"))
    seen = st.get("seen", {})
    hists = st.get("histories", {})

    # Full user questions + bot answers logged with exact timestamps by the bot (convo.log)
    pair_at = collections.defaultdict(dict)   # uid -> {HH:MM:SS: (u, a)}
    if os.path.exists(CONVO):
        for ln in open(CONVO, encoding="utf-8", errors="replace"):
            try:
                rec = json.loads(ln)
            except Exception:
                continue
            t = str(rec.get("t", ""))
            if not t.startswith(today) or len(t) < 19:
                continue
            uid = str(rec.get("chat", ""))
            if uid:
                pair_at[uid][t[11:19]] = (str(rec.get("u") or ""), str(rec.get("a") or ""))

    pat = re.compile(r"^(\d{4}-\d\d-\d\d) (\d\d:\d\d:\d\d) (.+)$")
    cnt = collections.defaultdict(collections.Counter)
    events = []
    lognames = {}
    ans_times = collections.defaultdict(list)
    for ln in open(LOG, encoding="utf-8", errors="replace"):
        m = pat.match(ln)
        if not m or m.group(1) != today:
            continue
        ts, body = m.group(2), m.group(3).strip()
        chat, kind, detail = None, None, ""

        m = re.match(r"^answered chat=(\d+) model=(\S+) \((\d+) chars\)", body)
        if m:
            chat, kind = m.group(1), "AI javob"
            detail = "%s belgi" % m.group(3)
            if m.group(2) not in ("mock", "e2e"):
                ans_times[chat].append(ts)
        else:
            m = re.match(r"^image request chat=(\d+) uid=\d+ prompt=(.*)$", body)
            if m: chat, kind, detail = m.group(1), "Rasm so'rovi", m.group(2)
            else:
                m = re.match(r"^image sent chat=(\d+) ok=(\S+) backend=(\S+)", body)
                if m: chat, kind, detail = m.group(1), "Rasm yuborildi", m.group(3)
                else:
                    m = re.match(r"^image edit sent chat=(\d+) ok=(\S+)", body)
                    if m: chat, kind = m.group(1), "Rasm tahrirlandi"
                    else:
                        m = re.match(r"^photo chat=(\d+) uid=\d+ mode=(\S+) caption=(.*)$", body)
                        if m:
                            chat = m.group(1)
                            kind = "Rasm tahriri" if m.group(2) == "edit" else "Rasm (tavsif)"
                            detail = m.group(3)
                        else:
                            m = re.match(r"^video link chat=(\d+) url=(\S+)", body)
                            if m: chat, kind, detail = m.group(1), "Video havola", m.group(2)
                            else:
                                m = re.match(r"^video sent chat=(\d+) ok=(\S+)", body)
                                if m: chat, kind, detail = m.group(1), "Video yuborildi", "ok=" + m.group(2)
                                else:
                                    m = re.match(r"^video queued id=\S+ chat=(\d+) uid=\d+ total=(\S+)", body)
                                    if m: chat, kind, detail = m.group(1), "Video navbat", m.group(2)
                                    else:
                                        m = re.match(r"^video job start chat=(\d+) uid=\d+ total=(\S+) clips=\S+ photo=(\S+) prompt=(.*)$", body)
                                        if m: chat, kind, detail = m.group(1), "Video yaratish", m.group(4)
                                        else:
                                            m = re.match(r"^video job failed chat=(\d+)", body)
                                            if m: chat, kind = m.group(1), "Video xato"
                                            else:
                                                m = re.match(r"^new user id=(\d+)(?:\s+(.*))?$", body)
                                                if m:
                                                    chat, kind = m.group(1), "Yangi foydalanuvchi"
                                                    detail = (m.group(2) or "").strip()
                                                    lognames[chat] = detail
        if chat and kind:
            cnt[chat][kind] += 1
            events.append((ts, chat, kind, detail))

    # Fallback for conversations before convo.log existed: align state.json histories to answer times
    for uid, h in hists.items():
        pairs = []
        i = 0
        while i < len(h):
            if h[i].get("role") == "user":
                u = chat_text(h[i])
                a = chat_text(h[i + 1]) if i + 1 < len(h) and h[i + 1].get("role") == "model" else ""
                if u and not u.startswith("E2E_OK") and a != "TEST_JAVOB":
                    pairs.append((u, a))
                i += 2
            else:
                i += 1
        times = ans_times.get(uid, [])
        n = min(len(pairs), len(times))
        for (u, a), ts in zip(pairs[-n:], times[-n:]):
            pair_at[uid].setdefault(ts, (u, a))

    def name_of(uid, with_id=False, with_at=False):
        v = seen.get(str(uid)) or {}
        if str(uid) == str(ADMIN) and not v:
            v = {"name": "Salohiddin", "username": "Salohiddin_khan"}
        s = (v.get("name") or lognames.get(str(uid)) or
             ("Admin" if int(uid) == ADMIN else "Noma'lum")).strip()
        un = str(v.get("username") or "").strip()
        if not un and "@" in lognames.get(str(uid), ""):
            un = lognames[str(uid)].split("@", 1)[1].strip()
        if with_at and un:
            s += " (@" + un + ")"
        if with_id:
            s += " — ID " + str(uid)
        return s

    pair_lookup = {(uid, ts): v for uid, d in pair_at.items() for ts, v in d.items()}

    # Exclude the admin (owner) himself from the report
    events = [e for e in events if e[1] != str(ADMIN)]
    active = sorted(set(cnt) - {str(ADMIN)}, key=lambda c: -sum(cnt[c].values()))
    lines = ["📋 <b>Kunlik bot hisoboti (kim, qachon, soat nechida + bot javoblari)</b> · " + today, ""]

    for uid in active:
        c = cnt.get(uid, collections.Counter())
        total = sum(c.values())
        if total == 0:
            continue
        first = min((e[0] for e in events if e[1] == uid), default=None)
        last = max((e[0] for e in events if e[1] == uid), default=None)
        lines.append("<b>👤 " + esc(name_of(uid, with_id=True, with_at=True)) + "</b>")
        lines.append("  Faol: " + (first + " – " + last if first and last else "bugun faollik yo'q") +
                     " | %d ta harakat" % total)
        lines.append("  Faollik: " + ", ".join("%s: %d" % (k, v) for k, v in c.items()))
        hrs = collections.Counter(e[0][:2] for e in events if e[1] == uid)
        if hrs:
            lines.append("  Soatlar: " + ", ".join("%s:00(%d)" % (h, n) for h, n in sorted(hrs.items())))
        prs = sorted(pair_at.get(uid, {}).items())[-3:]
        if prs:
            lines.append("  So'nggi suhbat (oxirgi %d, bot javobi bilan):" % len(prs))
            for ts, (u, a) in prs:
                lines.append("    ▸ [" + ts + "] Foydalanuvchi: " + esc(u, 300))
                lines.append("      Bot: " + (esc(a, 700) if a else "(javob saqlanmagan)"))
        else:
            lines.append("  Matnli suhbat saqlanmagan (faqat buyruq/faollik bor).")
        lines.append("")

    if len(lines) <= 2:
        lines.append("Bugun hech qanday faollik bo'lmadi.")

    lines.append("🕒 <b>Vaqt jadvali (kim qachon, nima yozdi, bot nima javob berdi) · %d ta voqea</b>" % len(events))
    for ts, uid, kind, detail in events[-200:]:
        who = esc(name_of(uid, with_at=True))
        extra = ""
        if kind == "AI javob" and (uid, ts) in pair_lookup:
            u, a = pair_lookup[(uid, ts)]
            extra = " — «%s» → BOT: «%s»" % (esc(u, 120), esc(a, 450))
        elif detail:
            extra = " — " + esc(detail, 120)
        lines.append("  %s 👤 %s: %s%s" % (ts, who, esc(kind), extra))
    lines.append("")
    lines.append("<i>Faqat admin uchun. Vaqt: mahalliy (UTC+5). Admin faolligi hisobotga kirmaydi.</i>")
    report = "\n".join(lines)

    chunks, cur = [], ""
    for ln in report.split("\n"):
        if len(cur) + len(ln) + 1 > 3900:
            chunks.append(cur); cur = ""
        cur += ln + "\n"
    if cur.strip(): chunks.append(cur)
    ok = 0
    for ch in chunks:
        r = send(ch)
        if r and r.get("ok"): ok += 1
        else: rlog("send failed: " + str(r)[:300])
    rlog("report %s: %d/%d chunks sent to admin %d (%d events, with bot replies)" %
         (today, ok, len(chunks), ADMIN, len(events)))

if __name__ == "__main__":
    main()

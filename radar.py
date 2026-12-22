#!/usr/bin/env python3
"""Maritime Radar: maritime news -> one Telegram chat.

  python radar.py alerts    every 10 min: fetch, classify (Gemini), send real breaking news
  python radar.py morning   08:45 Vilnius: the one daily summary (skips if already sent today)
  python radar.py init      first run: mark everything seen, send "live" message
  python radar.py test      classify the last 3 days, print a table, send nothing, save nothing
  python radar.py preview   build the morning message and print it (add --send to send it)

Env: TELEGRAM_TOKEN, TELEGRAM_CHAT_ID, GEMINI_API_KEY, YOUTUBE_API_KEY.
"""
import hashlib, html, json, os, re, statistics, sys, time, urllib.parse
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import feedparser, requests, yaml
from email.utils import parsedate_to_datetime

ROOT = Path(__file__).resolve().parent
CFG = yaml.safe_load((ROOT / "config.yaml").read_text())
STATE = Path(os.environ.get("RADAR_STATE") or ROOT / "state")  # RADAR_STATE: test in a copy, not the live folder
TZ = ZoneInfo(CFG["timezone"])
NOW = datetime.now(timezone.utc)
UA = {"User-Agent": "Mozilla/5.0 (MaritimeRadar; +github actions)"}
LABEL = CFG["label"]

# ---------- small helpers ----------
def load(name, default):
    p = STATE / name
    return json.loads(p.read_text()) if p.exists() else default

def save(name, data):
    p = STATE / name
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(data, indent=1, ensure_ascii=False, sort_keys=True))

def local_today():
    return NOW.astimezone(TZ).date().isoformat()

def daily(date=None):
    return load(f"daily/{date or local_today()}.json",
                {"alerts": [], "blocked": [], "items": [], "ai_calls": 0, "yt_searches": 0, "morning_sent": False})

def save_daily(d, date=None):
    save(f"daily/{date or local_today()}.json", d)

def iso(dt): return dt.astimezone(timezone.utc).isoformat(timespec="seconds")
def parse(s): return datetime.fromisoformat(s)
def ago(dt):
    m = int((NOW - dt).total_seconds() // 60)
    return f"{m} min ago" if m < 60 else f"{m // 60} h ago" if m < 48 * 60 else f"{m // 1440} days ago"
def e(s): return html.escape(str(s or ""), quote=False)
def norm(t): return re.sub(r"[^a-z0-9 ]", "", t.lower()).strip()
def hid(t): return hashlib.sha1(norm(t)[:90].encode()).hexdigest()[:12]
def k(n): return f"{n/1e6:.1f}M" if n >= 1e6 else f"{n/1e3:.0f}K" if n >= 1e3 else str(n)

# ---------- filters (no AI) ----------
NOISE = re.compile(r"\b(stocks?|shares (rose|fell|rise|fall|jump)|earnings|quarterly|dividend|price target|"
                   r"analyst|nyse|nasdaq|hiring|job (fair|opening)|careers?|cruise deals?|best cruises|"
                   r"cheapest|discount|sale\b|% off|coupon|top \d+ (cruise|ship)|things to do|itinerar(y|ies) for 20)",
                   re.I)
# Second safety layer: always blocked, even if the AI says it is fine.
CONFLICT = re.compile(r"\b(houthis?|hezbollah|hamas|gaza|idf|irgc|crimea(n)? bridge|kerch bridge|sevastopol|"
                      r"shadow fleet|missiles?|torpedo(ed)?|naval drones?|sea drones?|drone (attack|strike)s?|"
                      r"airstrikes?|military strikes?|strikes?\b[^.]{0,30}\bdrug boats?|drug boats?\b[^.]{0,30}\bstrikes?|boat strikes? (in|off) (the )?(caribbean|pacific)|war zone|warship attack|"
                      r"kyiv|zelensky|putin|hormuz|bab[- ]el[- ]mandeb)\b", re.I)
ACCIDENT = re.compile(r"\b(collision|collides|capsiz\w*|sank|sinks|sinking|aground|grounded|fire|explosion|"
                      r"man overboard|missing|rescued|stranded|allision|bridge strike|lost power|adrift)\b", re.I)

# ---------- fetching ----------
def gn_url(q, window):
    return CFG["google_news"].format(q=urllib.parse.quote_plus(q), w=window)

def str_names(xs, n=8):
    """Only real, non-empty strings (the AI sometimes returns null or numbers inside lists)."""
    return [x.strip() for x in xs if isinstance(x, str) and x.strip()][:n] if isinstance(xs, list) else []

def hot_queries():
    hot = load("hot_stories.json", {})
    names = []
    for _, h in sorted(hot.items(), key=lambda x: x[1].get("last_seen", ""), reverse=True):
        names += [n for n in str_names(h.get("names")) if n not in names]
    names = names[:60]
    ctx = "(ship OR yacht OR boat OR vessel OR cruise)"  # keep it short: long queries make Google ignore when:1d
    return ["(" + " OR ".join(f'"{n}"' for n in names[i:i + 6]) + ") " + ctx for i in range(0, len(names), 6)]

def learned_queries():
    """Searches the system taught itself (ytwatch.py): story types it once missed + outlets that are often first."""
    qs = [q for q in load("learned_queries.json", {}) if isinstance(q, str) and len(q) < 200]
    feeds = " ".join(CFG["feeds"].values())
    src = sorted(load("learned_sources.json", {}).items(), key=lambda x: -x[1].get("points", 0))
    doms = [d for d, v in src if v.get("points", 0) >= 5 and len(v.get("stories", [])) >= 2 and d not in feeds][:12]
    words = "(ship OR boat OR yacht OR cruise OR vessel)"
    qs += ["(" + " OR ".join(f"site:{d}" for d in doms[i:i + 3]) + ") " + words for i in range(0, len(doms), 3)]
    return qs

def fetch(window="1d", extra=(), slow=True):
    """slow=True also runs the hourly searches (hot-story names, learned searches); False = base searches only."""
    qs = list(CFG["queries"]) + (hot_queries() + learned_queries() if slow else []) + list(extra)
    srcs = [(None, gn_url(q, window)) for q in qs]
    srcs += [(name, url) for name, url in CFG["feeds"].items()]
    by_id, g_ok, g_fail, g_blocked = {}, 0, 0, False
    for name, url in srcs:
        if name is None and g_blocked: g_fail += 1; continue
        try:
            r = requests.get(url, headers=UA, timeout=25)
            if r.status_code != 200:
                print("feed fail", r.status_code, url[:100])
                if name is None:
                    g_fail += 1
                    if r.status_code in (429, 503): g_blocked = True  # Google says slow down: stop asking this run
                continue
            f = feedparser.parse(r.content)
        except Exception as ex:
            print("feed fail", url[:100], ex)
            if name is None: g_fail += 1
            continue
        if name is None:
            g_ok += 1; time.sleep(0.4)
        for en in f.entries:
            title = (en.get("title") or "").strip()
            src = name
            if name is None:  # Google News: "Headline - Source"
                src = (en.get("source") or {}).get("title") or title.rsplit(" - ", 1)[-1]
                if src and title.endswith(" - " + src): title = title[: -len(src) - 3]
                while " - " in title and title.rsplit(" - ", 1)[1].strip() in (src, "ABC News", "CBS News", "NBC News", "AP News", "Yahoo"):
                    title = title.rsplit(" - ", 1)[0]
                if " - " in title and len(title.rsplit(" - ", 1)[1]) < 30: title = title.rsplit(" - ", 1)[0]
            t = en.get("published_parsed") or en.get("updated_parsed")
            try: pub = min(datetime(*t[:6], tzinfo=timezone.utc), NOW) if t else NOW
            except (TypeError, ValueError): pub = NOW
            i = hid(title)
            if not title or not en.get("link"): continue
            first = by_id.get(i)
            if first:  # same headline from another outlet: keep it as a second source
                if src != first["source"] and all(a["source"] != src for a in first["also"]):
                    first["also"].append({"source": src, "published": iso(pub), "direct": name is not None})
                continue
            summ = re.sub(r"<[^>]+>|\s+", " ", en.get("summary") or "").strip()[:220] if name else ""
            by_id[i] = {"id": i, "title": title, "link": en.get("link"), "source": src, "published": iso(pub),
                        "summary": summ, "direct": name is not None, "also": []}
    health = load("fetch_health.json", {})
    health["google_fail_runs"] = health.get("google_fail_runs", 0) + 1 if (g_fail and not g_ok) else 0
    save("fetch_health.json", health)
    return list(by_id.values())

def prefilter(items, max_age_h):
    out = []
    for it in items:
        if NOW - parse(it["published"]) > timedelta(hours=max_age_h): continue
        if NOISE.search(it["title"]): continue
        out.append(it)
    return out

# ---------- run clock (2026-12-22: runs hit GitHub's 20-min job timeout, were cancelled and saved nothing) ----------
# RADAR_JOB_START (set by alerts.yml at the start of the job) makes radar.py and ytwatch.py share one clock;
# without it the clock starts with this process.
START = float(os.environ.get("RADAR_JOB_START") or time.time())
_LATE = set()
def time_left(): return START + CFG.get("run_deadline_min", 15) * 60 - time.time()
def past_deadline(where):
    """True once the run's time is used: no new AI call starts, the run saves and ends. One log line per place."""
    if time_left() > 0: return False
    if where not in _LATE: _LATE.add(where); print(f"run deadline ({CFG.get('run_deadline_min', 15)} min): {where} stops here, saving")
    return True

def pacific_day(): return datetime.now(ZoneInfo("America/Los_Angeles")).date().isoformat()  # Google quotas reset at Pacific midnight

# ---------- Gemini ----------
class AIError(Exception): pass
class AIQuota(AIError): pass  # 2026-12-22: no model has quota left (or the run deadline passed): fail at once, never wait
DEAD = set()  # keys that were refused in this run: the run ends red so GitHub emails the owner

def quota_429(r):
    """A 429 body -> (per_day, retry_seconds). Per day = QuotaFailure quotaId with "PerDay" or the message says so."""
    try: err = r.json().get("error") or {}
    except ValueError: err = {}
    per_day, wait = "per day" in str(err.get("message", "")).lower(), None
    for d in err.get("details") or []:
        if not isinstance(d, dict): continue
        if any("PerDay" in str(v.get("quotaId", "")) for v in d.get("violations") or [] if isinstance(v, dict)): per_day = True
        m = re.fullmatch(r"([\d.]+)s", str(d.get("retryDelay") or ""))
        if m: wait = float(m.group(1))
    if per_day and wait is not None: wait = max(wait, 600.0)  # a short delay next to a per-day limit would retry every run
    return per_day, wait

def gemini(prompt, day):
    # 2026-12-22: each model has its own free DAILY quota (500 requests, Pacific day). A per-day 429 marks the model
    # used up until its RetryInfo delay passes (state/ai_quota.json) and the next model is tried at once, no sleep;
    # used-up models are skipped up front. The old 8/16/24 s waits x 3 models x 2 tries made every run pass 20 min.
    if past_deadline("AI"): raise AIQuota("run deadline passed")
    q = load("ai_quota.json", {})
    if q.get("day") != pacific_day(): q.update(day=pacific_day(), n=0, sent={})
    if q["n"] >= CFG["gemini_max_calls_per_day"]: raise AIQuota("daily AI budget used")
    key = os.environ.get("GEMINI_API_KEY")
    if not key: raise AIError("no GEMINI_API_KEY")
    body = {"contents": [{"parts": [{"text": prompt}]}],
            "generationConfig": {"responseMimeType": "application/json", "temperature": 0.2, "maxOutputTokens": 32768}}
    now = lambda: datetime.now(timezone.utc)
    out = q.setdefault("exhausted", {})
    for m_ in [m_ for m_, u in out.items() if parse(u) <= now()]: out.pop(m_)
    models = [m_ for m_ in CFG["gemini_models"] if m_ not in out]
    if not models: raise AIQuota("every model's daily quota is used: " + ", ".join(f"{m_} until {u[11:16]}Z" for m_, u in out.items()))
    last = None
    try:
        for model in models:
            for attempt in range(2):
                if q["n"] >= CFG["gemini_max_calls_per_day"]: raise AIQuota("daily AI budget used")
                q["n"] += 1; q["sent"][model] = q["sent"].get(model, 0) + 1; day["ai_calls"] = day.get("ai_calls", 0) + 1  # sent requests only
                try:
                    r = requests.post(f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
                                      headers={"x-goog-api-key": key}, json=body, timeout=max(20, min(120, time_left() + 90)))
                    per_day, wait = quota_429(r) if r.status_code == 429 else (False, None)
                    if per_day:  # used up for today: remember it, next model now
                        until = now() + timedelta(seconds=wait) if wait else \
                            datetime.fromisoformat(pacific_day()).replace(tzinfo=ZoneInfo("America/Los_Angeles")) + timedelta(days=1)
                        out[model] = iso(until); last = f"{model} daily quota used (until {iso(until)[11:16]}Z)"; print(last); break
                    if r.status_code == 429 or r.status_code >= 500:  # per-minute limit or overload: one short wait, then the next model
                        last = f"{model} HTTP {r.status_code}"
                        if attempt == 0 and time_left() > 30: time.sleep(min(wait or 5, 10))
                        continue
                    if r.status_code != 200:
                        last = f"{model} HTTP {r.status_code}: {r.text[:200]}"
                        if r.status_code in (401, 403): DEAD.add("GEMINI_API_KEY")
                        break
                    txt = "".join(p.get("text", "") for p in r.json()["candidates"][0]["content"]["parts"])
                    txt = re.sub(r"^```(json)?|```$", "", txt.strip()).strip()
                    return json.loads(txt)
                except (requests.RequestException, KeyError, ValueError) as ex:
                    last = f"{model}: {ex}"
                    if attempt == 0 and time_left() > 30: time.sleep(3)
    finally:
        save("ai_quota.json", q)
    if all(m_ in out for m_ in CFG["gemini_models"]): raise AIQuota(last)
    raise AIError(last)

CLASSIFY = """You screen news for a US YouTube channel about maritime news (ships, cruise ships, boats,
shipwrecks, ocean incidents). Today is {today}. Judge each item by MEANING and context, not by keywords.

For every item return one JSON object:
- "id": same id as given
- "war_related": true if connected in ANY way to an ongoing war or armed conflict: attacks on ships, blockades,
  war-linked sanctions or "shadow fleet", naval moves in a conflict zone, sabotage blamed on a party to a conflict,
  military strikes on boats (including US military strikes on alleged drug boats), or even a maritime angle on a war target (e.g. the Crimea Bridge). New conflicts count.
  FALSE for historical wars (a WWII wreck), peacetime navy news (decommissioning, a ship sunk as a reef, a training
  accident), Coast Guard rescues, piracy or smuggling not tied to a war.
- "war_reason": short reason (always fill it)
- "war_conf": 0-100 how sure you are about war_related
- "politics_only": true if it is only politics/policy/business with no event a viewer would watch
- "us_related": true if US people, US ships/ports/waters, US cruise lines, or a story US viewers follow
- "breaking": true only for a sudden event happening now: collision, sinking, capsizing, grounding, fire, rescue,
  missing people, ship stranded/stuck, bridge strike, or a major report on a famous accident just released.
  FALSE for look-backs, anniversaries, trials and follow-ups of events that happened days or months ago.
- "story_key": stable short kebab-case name of the STORY (not the article). Items about the same event MUST share
  one key. Reuse a key from KNOWN STORIES only when it is truly the same event (same ship, place and date);
  a different accident gets a new key even if it looks similar.
- "topic": 2-5 plain words naming the story for a human, e.g. "Dali bridge strike"
- "names": the specific ship names and people central to the story (max 4, exact spelling). Never agencies,
  companies, cruise lines, ports, cities or seas.
- "score": 0-100 = how well a video on this would do on the channel. Learned from 158 viral maritime videos:
  * Footage first: real video of the moment (onboard, CCTV, drone, phone) raises the score sharply. No video and no
    strong official document = medium at best.
  * A big familiar vessel with passengers (cruise ship, riverboat, ferry, famous liner) beats a small or niche one;
    ship-vs-ship or ship-vs-dock contact is enough even with zero deaths. Yacht-only stories score lower unless
    there is a death, a crime or a household-name owner.
  * US link multiplies: US port, river or coast, US passengers, or NTSB / Coast Guard / FBI involved.
  * Serial potential: an open question with dated next steps (investigation, arrest, court, bankruptcy, salvage)
    means several videos. A new report, briefing or arrest on an older big story scores high again.
  * Human stakes in one sentence: a named person, a number and a clear "how did that happen".
  * Famous-name hook: a ship or owner viewers already know (SS United States, Titanic-linked, Icon of the Seas).
  * Score low (under 35): cruise prices, deals, loyalty and policy news, shipyard finance, broker lawsuits, yacht
    tours, orders and deliveries, routine medevacs, minor outbreaks with no name or video, anything not maritime.
- "one_line": one plain sentence: what happened

KNOWN STORIES (key: topic):
{known}

ITEMS:
{items}

Return only a JSON array."""

def known_stories(limit=150):
    """Story keys the AI should reuse: the newest stories plus the whole hot memory, with names."""
    stories, hot = load("stories.json", {}), load("hot_stories.json", {})
    def label(v):
        ns = str_names(v.get("names"), 3)
        return str(v.get("topic") or "") + (f" ({', '.join(ns)})" if ns else "")
    recent = sorted(stories.items(), key=lambda x: str(x[1].get("last_seen") or ""), reverse=True)[:limit]
    known = {k_: label(v) for k_, v in recent}
    for k_, h in hot.items(): known.setdefault(k_, label(h))
    return known

def slug(x): return re.sub(r"[^a-z0-9]+", "-", str(x).lower()).strip("-")[:80]

COMMON = set("""ship ships boat boats vessel vessels cruise cruises yacht yachts ferry tanker cargo container news
video videos what when where with from that this they have after into over about their were been will says said
first world worlds large year years still really happened story maritime marine navy coast guard port ocean
crash crashes crashed report reports reported ntsb faa preliminary final fatal deadly killed killing dead dies died
before plane planes aircraft flight flights pilot pilots airport investigators investigation probe says new update
breaking people injured hurt collision accident incident""".split())  # 2026-12-16: generic accident words made the
# Learjet NTSB report "the same story" as a Flagler Beach landing (report, crash, ntsb, fatal, before) and it was never sent
def words(t): return {w for w in re.findall(r"[a-z0-9]{4,}", str(t or "").lower()) if w not in COMMON}
def same_story(text, st, extra_names=(), need=2):
    """Is this text (a video title + description) really about story st? A shared ship/person name, or 2+ shared
    distinctive words. The AI alone is not trusted to join a video to a story."""
    low = str(text or "").lower()
    names = [n.lower() for n in str_names(st.get("names")) + list(extra_names)]
    if any(n in low for n in names): return True
    ref = words(" ".join([str(st.get("topic")), str(st.get("title")), " ".join(st.get("headlines") or [])]))
    return len(words(text) & ref) >= need

def clean(r):
    """Force the AI's answer into the types the code expects."""
    try: r["score"] = max(0, min(100, int(float(r.get("score") or 0))))
    except (TypeError, ValueError): r["score"] = 0
    r["names"] = str_names(r.get("names"), 4)
    key = r.get("story_key")
    r["story_key"] = slug(key) if isinstance(key, (str, int)) and key else ""
    for f in ("topic", "one_line", "war_reason"): r[f] = str(r.get(f) or "")[:240] if not isinstance(r.get(f), (list, dict)) else ""
    if re.fullmatch(r"[0-9a-f]{12}", r["story_key"]) or r["story_key"] == str(r.get("id") or "").lower():
        r["story_key"] = slug(r["topic"])  # the AI copied an item id as the story name: such a key means nothing
    return r

def classify(items, day):
    known = known_stories()
    out = {}
    for i in range(0, len(items), 30):
        if i and past_deadline("classify"): break  # 2026-12-22: the rest waits in pending.json for the next run
        batch = items[i:i + 30]
        lines = "\n".join(json.dumps({"id": it["id"], "title": it["title"], "source": it["source"],
                                      "summary": it["summary"]}, ensure_ascii=False) for it in batch)
        known_txt = "\n".join(f"{k_}: {v}" for k_, v in known.items()) or "(none)"
        try: res = gemini(CLASSIFY.format(today=local_today(), known=known_txt, items=lines), day)
        except AIError as ex:
            if not out: raise
            print("classify stopped:", ex); break  # 2026-12-22: keep the batches already judged; the rest waits
        for r in res if isinstance(res, list) else []:
            if isinstance(r, dict) and isinstance(r.get("id"), str):
                out[r["id"]] = clean(r)
                if r["story_key"]: known.setdefault(r["story_key"], r["topic"])  # later batches reuse new keys
        if i + 30 < len(items): time.sleep(4)
    return out

def hot_match(it, c):
    """Is this item about a remembered hot story? By the AI's story key, or by a full multi-word name in the title
    (single words like "Dali" or "Barents" match too much, so those rely on the AI)."""
    hot = load("hot_stories.json", {})
    if c.get("story_key") in hot: return c["story_key"]
    t = it["title"].lower()
    for key, h in hot.items():
        if any(re.search(r"\b" + re.escape(n.lower()) + r"\b", t) for n in str_names(h.get("names")) if " " in n and len(n) > 7):
            return key
    return None

# ---------- Telegram ----------
def tg(text, preview=False):
    """Send one message. True = delivered (or dry run). Never raises."""
    tok, chat = os.environ.get("TELEGRAM_TOKEN"), os.environ.get("TELEGRAM_CHAT_ID")
    if not tok or not chat:
        print("[no telegram env] would send:\n" + text); return True
    data = {"chat_id": chat, "text": text[:4090], "parse_mode": "HTML",
            "disable_web_page_preview": "false" if preview else "true"}
    for attempt in range(3):
        try:
            r = requests.post(f"https://api.telegram.org/bot{tok}/sendMessage", timeout=30, data=data)
        except (requests.ConnectionError, requests.ConnectTimeout) as ex:
            print("telegram not reached", type(ex).__name__); time.sleep(3); continue
        except requests.RequestException as ex:  # e.g. read timeout: it may have been delivered, do not send twice
            print("telegram unsure", type(ex).__name__); return True
        if r.status_code == 200: return True
        print("telegram error", r.status_code, r.text[:200])
        if r.status_code in (401, 403, 404): DEAD.add("TELEGRAM_TOKEN"); return False
        if r.status_code == 400 and "parse_mode" in data:  # bad HTML: send as plain text
            data.pop("parse_mode"); data["text"] = re.sub(r"<[^>]+>", "", text)[:4090]; continue
        if r.status_code == 429 or r.status_code >= 500:
            try: wait = int(r.json().get("parameters", {}).get("retry_after", 3))
            except (ValueError, TypeError): wait = 3
            time.sleep(min(wait, 20)); continue
        return False
    return False

def alert_text(it, c, kind):
    head = {"update": "🔥 UPDATE", "us": "🇺🇸🚨 US BREAKING", "world": "🌍🚨 WORLD BREAKING"}[kind]
    topic = c.get("topic") or "Breaking"
    lines = [f"{LABEL} · {e(topic)}", head, f'<b><a href="{e(it["link"])}">{e(it["title"])}</a></b>']
    if c.get("one_line"): lines.append(e(c["one_line"]))
    lines.append(f"{e(it['source'])} · {ago(parse(it['published']))}")
    return "\n".join(lines)

# ---------- state updates ----------
def remember(it, c, hot_key):
    stories = load("stories.json", {})
    key = c["story_key"]
    s = stories.setdefault(key, {"topic": c.get("topic") or key, "title": it["title"], "link": it["link"],
                                 "one_line": c.get("one_line", ""), "score": 0, "first_seen": iso(NOW),
                                 "sources": [], "names": [], "us": False, "breaking": False,
                                 "alerted": None, "big_sent": False, "headlines": []})
    if c["score"] > s["score"]:
        s.update(score=c["score"], title=it["title"], link=it["link"], one_line=c.get("one_line") or s["one_line"])
    s["last_seen"] = iso(NOW)
    s["us"] = bool(s["us"]) or c.get("us_related") is True
    s["breaking"] = bool(s["breaking"]) or c.get("breaking") is True
    s["hot"] = hot_key
    s.setdefault("recent", [])
    for src in [it] + it.get("also", []):  # every outlet that carries this headline
        if src["source"] not in s["sources"]: s["sources"].append(src["source"])
        s["recent"].append({"source": src["source"], "published": src["published"], "trade": bool(src.get("direct"))})
    s["recent"] = [r for r in s["recent"] if NOW - parse(r["published"]) < timedelta(hours=12)][-20:]
    s["sources"] = s["sources"][-40:]
    if c.get("breaking") is True and NOW - parse(it["published"]) < timedelta(hours=12):
        s["brk_at"] = iso(NOW); s["brk_score"] = max(s.get("brk_score", 0), c["score"])  # a fresh breaking report
    s["names"] = list(dict.fromkeys(str_names(s["names"]) + c["names"]))[:6]
    s["headlines"] = (s["headlines"] + [it["title"]])[-6:]
    if not s.get("latest") or it["published"] >= s["latest"]["published"]:  # the newest development, with its date
        s["latest"] = {"title": it["title"], "link": it["link"], "published": it["published"]}
    stories[key] = s
    save("stories.json", stories)
    if c["score"] >= CFG["hot_min_score"]:
        hot = load("hot_stories.json", {})
        h = hot.setdefault(hot_key or key, {"topic": c.get("topic") or key, "names": [], "added": iso(NOW)})
        h["names"] = list(dict.fromkeys(str_names(h.get("names")) + c["names"]))[:8]
        h["last_seen"] = iso(NOW)
        save("hot_stories.json", hot)
    return s

def prune():
    seen = load("seen.json", {})
    save("seen.json", {i: t for i, t in seen.items() if NOW - parse(t) < timedelta(days=14)})
    stories = load("stories.json", {})
    save("stories.json", {k_: s for k_, s in stories.items() if NOW - parse(s["last_seen"]) < timedelta(days=7)})
    hot = load("hot_stories.json", {})
    save("hot_stories.json", {k_: h for k_, h in hot.items()
                              if NOW - parse(h.get("last_seen", h["added"])) < timedelta(days=365)})

# ---------- modes ----------
def notice(text):
    tg(f"{LABEL} · ⚠️ Radar problem\n{text}")

def run_alerts():
    day = daily()
    seen = load("seen.json", {})
    pending = load("pending.json", [])  # items the AI could not check yet
    last_slow = load("last_slow.json", {}).get("at")
    slow = not last_slow or NOW - parse(last_slow) > timedelta(minutes=50)
    if slow: save("last_slow.json", {"at": iso(NOW)})
    fresh = [it for it in prefilter(fetch(slow=slow), CFG["max_age_hours"]) if it["id"] not in seen]
    if load("fetch_health.json", {}).get("google_fail_runs") == 6:  # exactly 6: one notice per outage
        notice("Google News refused 6 runs in a row. The trade feeds still work. I keep trying.")
    todo = {it["id"]: it for it in pending + fresh}.values()
    todo = [it for it in todo if NOW - parse(it["published"]) < timedelta(hours=CFG["max_age_hours"])]
    print(f"new items: {len(fresh)}, to classify: {len(todo)}")
    if not todo:
        save("pending.json", []); save_daily(day); prune(); maybe_morning_fallback(); return
    for it in todo:
        if CONFLICT.search(it["title"] + " " + it["summary"]):
            day["blocked"].append({"title": it["title"], "reason": "conflict word (safety layer)", "conf": 100})
            seen[it["id"]] = iso(NOW)
    todo = [it for it in todo if it["id"] not in seen]
    last_ai = load("last_ai.json", {}).get("at")
    urgent = any(ACCIDENT.search(it["title"]) for it in todo)
    if not urgent and len(todo) < 30 and last_ai and NOW - parse(last_ai) < timedelta(minutes=30):
        print("nothing urgent; AI waits")
        save("pending.json", todo); save("seen.json", seen); save_daily(day); maybe_morning_fallback(); return
    save("last_ai.json", {"at": iso(NOW)})
    try:
        cls = classify(todo, day)
    except AIError as ex:
        # Nothing unchecked is ever sent: items wait until the AI is back (they expire after max_age_hours).
        print("AI failed:", ex)
        fails = load("ai_fail.json", {"n": 0}); fails["n"] += 1; save("ai_fail.json", fails)
        if fails["n"] == 6: notice("The AI check failed 6 runs in a row, so no alerts go out until it is back. I keep trying.")
        save("pending.json", todo[-300:]); save("seen.json", seen); save_daily(day); maybe_morning_fallback(); return
    save("ai_fail.json", {"n": 0})
    pending = [it for it in todo if it["id"] not in cls][-300:]  # AI skipped them: retry next run
    try:
        for it in todo:
            c = cls.get(it["id"])
            if not c: continue
            seen[it["id"]] = iso(NOW)
            try: handle_item(it, c, day)
            except Exception as ex: print("item failed:", it["title"][:80], repr(ex))  # one bad item never stops the run
    finally:
        save("pending.json", pending); save("seen.json", seen); save_daily(day)
    prune()
    maybe_morning_fallback()

def handle_item(it, c, day):
    if c.get("war_related") is not False:  # anything but a clear "false" is blocked
        conf = c.get("war_conf")
        day["blocked"].append({"title": it["title"], "reason": c["war_reason"],
                               "conf": conf if isinstance(conf, (int, float)) else 50})
        return
    if c.get("politics_only") is True: return
    hot_key = hot_match(it, c)
    if hot_key: c["score"] = min(100, c["score"] + 10)
    c["story_key"] = c["story_key"] or it["id"]
    s = remember(it, c, hot_key)
    day["items"] = (day["items"] + [{"title": it["title"], "story": c["story_key"], "score": c["score"],
                                     "breaking": c.get("breaking") is True, "us": c.get("us_related") is True}])[-600:]
    stories = load("stories.json", {})
    recently = s["alerted"] and NOW - parse(s["alerted"]) < timedelta(days=3)
    # Google News sometimes re-dates old articles: alert only when a trade feed or 2+ outlets report it right now,
    # a fresh article was judged breaking in the last 12 hours, and the story itself is new (or a remembered hot one).
    rec = s.get("recent", [])
    confirmed = any(r.get("trade") for r in rec) or len({r["source"] for r in rec}) >= 2
    fresh_brk = s.get("brk_at") and NOW - parse(s["brk_at"]) < timedelta(hours=12) \
        and s.get("brk_score", 0) >= CFG["alert"]["min_score"]
    young = bool(hot_key) or NOW - parse(s["first_seen"]) < timedelta(hours=48)
    if fresh_brk and young and not recently and confirmed and not hot_key and "checked_old" not in s:
        s["checked_old"] = event_started(it, c)  # one Google News look-up per story, only when it would be alerted
        if s["checked_old"]: s.setdefault("started", s["checked_old"]); print("old event, no alert:", it["title"][:90])
    if s.get("checked_old") and not hot_key: young = False  # an old event dressed as news goes to the morning only
    if fresh_brk and young and not recently and confirmed:
        kind = "update" if hot_key else "us" if s["us"] else "world"
        if CFG.get("boat_alerts", True) and tg(alert_text(it, c, kind), preview=True):  # off since 2026-12-14 (world only)
            s["alerted"] = iso(NOW)
            day["alerts"].append({"title": it["title"], "link": it["link"], "story": c["story_key"],
                                  "topic": c.get("topic"), "time": iso(NOW)})
    elif CFG.get("boat_alerts", True) and recently and not s["big_sent"] and len(s["sources"]) >= CFG["alert"]["big_sources"]:
        if tg(f'{LABEL} · {e(s["topic"])}\n🔥🔥 BIG — now {len(s["sources"])} sources · <a href="{e(s["link"])}">open</a>'):
            s["big_sent"] = True
    stories[c["story_key"]] = s
    save("stories.json", stories)

def maybe_morning_fallback():
    """GitHub cron can be late or skipped: the alerts run sends the morning message if it is still missing."""
    loc = NOW.astimezone(TZ)
    hh, mm = map(int, CFG["morning_time"].split(":"))
    start = loc.replace(hour=hh, minute=mm, second=0, microsecond=0)
    # no 20-minute wait (2026-12-03): GitHub's timer does not run here, so the first alerts run after 08:45 sends it
    if start <= loc < start + timedelta(hours=3) and not daily()["morning_sent"]:
        run_morning()

# ---------- YouTube ----------
def yt(path, **params):
    params["key"] = os.environ["YOUTUBE_API_KEY"]
    r = requests.get(f"https://www.googleapis.com/youtube/v3/{path}", params=params, timeout=30)
    r.raise_for_status(); return r.json()

def channel_median(cid, cache):
    c = cache.get(cid)
    if c and NOW - parse(c["at"]) < timedelta(days=7): return c["median"], c["subs"]
    ch = yt("channels", part="statistics,contentDetails", id=cid)["items"][0]
    up = ch["contentDetails"]["relatedPlaylists"]["uploads"]
    ids = [x["contentDetails"]["videoId"] for x in yt("playlistItems", part="contentDetails", playlistId=up, maxResults=15)["items"]]
    views = [int(v["statistics"].get("viewCount", 0)) for v in yt("videos", part="statistics", id=",".join(ids))["items"]]
    med = statistics.median(views) if views else 0
    subs = int(ch["statistics"].get("subscriberCount", 0))
    cache[cid] = {"median": med, "subs": subs, "at": iso(NOW)}
    return med, subs

def dm(x):
    """'25 Oct' (adds the year when it is not this year)."""
    d = (parse(x) if isinstance(x, str) else x).astimezone(TZ)
    return f"{d.day} {d.strftime('%b')}" + ("" if d.year == NOW.astimezone(TZ).year else f" {d.year}")

def story_start(st):
    """When the story really began: the start of its main wave of news reports in the last 12 months (Google News).
    The day WE first saw a story says nothing: an October accident can reach us in December through a follow-up."""
    names = str_names(st.get("names"))[:2]
    q = " ".join(f'"{n}"' for n in names) or str(st.get("topic") or "")
    if not q: return None
    q += " after:" + (NOW - timedelta(days=365)).date().isoformat()
    try:
        r = requests.get("https://news.google.com/rss/search?q=" + urllib.parse.quote_plus(q) + "&hl=en-US&gl=US&ceid=US:en",
                         headers=UA, timeout=25)
        if r.status_code != 200: return None
        ds = sorted(datetime(*x.published_parsed[:6], tzinfo=timezone.utc)
                    for x in feedparser.parse(r.content).entries if x.get("published_parsed"))
    except Exception as ex:
        print("story_start fail", ex); return None
    if len(ds) < 3: return None
    # The busiest 3 days = the story's main wave; walk back from there while reports are at most 4 days apart.
    # (The plain earliest article is often an unrelated older event with the same words.)
    n = max(range(len(ds)), key=lambda i: sum(1 for x in ds[i:] if x - ds[i] <= timedelta(days=3)))
    while n > 0 and ds[n] - ds[n - 1] <= timedelta(days=4): n -= 1
    return iso(min(ds[n], NOW))

def event_started(it, c):
    """Old news dressed as new (2026-12-05: a woman lost in the Bahamas in April came back as "missing at sea" when the
    search ended). Search the last 12 months for the same event: if it was reported more than 3 days ago, return that
    first date; else None. Same event = a shared ship/person name, or most of the headline's distinctive words."""
    names = str_names(c.get("names"))[:2]
    tw = words(it["title"])
    if not names and len(tw) < 3: return None
    q = " ".join(f'"{n}"' for n in names) if names else " ".join(sorted(tw))
    q += " after:" + (NOW - timedelta(days=365)).date().isoformat()
    try:
        r = requests.get("https://news.google.com/rss/search?q=" + urllib.parse.quote_plus(q) + "&hl=en-US&gl=US&ceid=US:en",
                         headers=UA, timeout=25)
        if r.status_code != 200: return None
        rows = [(datetime(*x.published_parsed[:6], tzinfo=timezone.utc), x.get("title", ""))
                for x in feedparser.parse(r.content).entries if x.get("published_parsed")]
    except Exception as ex:
        print("event_started fail", ex); return None
    nw = words(" ".join(names))
    def same(t):  # a name alone is not enough ("Pezeshkian", "Senator" are everywhere): it needs one more shared word
        if names: return any(n.lower() in t.lower() for n in names) and len((words(t) & tw) - nw) >= 1
        return len(words(t) & tw) >= 0.7 * len(tw)
    old = sorted(d for d, t in rows if NOW - d > timedelta(days=3) and same(t))
    return iso(old[0]) if len(old) >= 2 else None

# ---------- morning ----------
RANK = """You pick today's video topics for a US YouTube channel about maritime news. Today is {today}.
The channel posts 1 video a day and often makes 2-4 videos in a row on one big story.

CANDIDATE STORIES (from the last 7 days; "eff" = score minus 10 per day since the last new development):
{cands}

THE CHANNEL'S RECENT UPLOADS (newest first):
{uploads}

"competitor_videos" = other maritime channels already have an outlier video on it: proof that viewers want this
story. Best of all is a strong story with real demand that few channels covered yet. A story with many news outlets
now but no competitor video is an open field: say so.

Rules:
- Pick at most 3, best first. Rank old and new together by eff and real value. Never push weak news just because
  it is new. If nothing is strong (eff below about 50), pick fewer.
- "started" = the date the story really began (first news reports). "first_seen" is only when we noticed it and
  proves nothing. "latest_news" = the newest headline with its date.
- A story that started more than 7 days ago is NOT a pick, unless latest_news
  is a real new development (investigation report, arrest, verdict, salvage, new footage). A ship simply returning
  to service, an anniversary or a recap is not a development: leave such stories out.
- posted: how many of the channel's uploads cover this story (0 if none). If posted > 0, the angle MUST be new
  (new facts, backstory, investigation, what happens next, a similar past disaster). If no new angle is left, skip it.
- why: one short line. angle: one short line. yt_query: 3-6 words to search YouTube for this story.
- also: up to 3 other notable stories whose "started" or latest_news is in the last 3 days, each one short line
  (max 12 words), not war, not the picks. Never present an old event as if it just happened.

Return JSON: {{"picks":[{{"key":"...","posted":0,"why":"...","angle":"...","yt_query":"..."}}],
"also":["..."]}}"""

def run_morning(send=True, force=False):
    day = daily()
    if send and day["morning_sent"] and not force: print("morning already sent"); return
    stories = load("stories.json", {})
    cands = []
    def war(*texts): return bool(CONFLICT.search(" ".join(str(t or "") for t in texts)))
    for key, s in stories.items():
        if war(s.get("title"), s.get("topic"), s.get("one_line")): continue  # second safety layer for the digest
        days_quiet = (NOW - parse(s["last_seen"])).total_seconds() / 86400
        s["eff"] = round(s["score"] - 10 * max(0, days_quiet - 0.5))
        if s["eff"] >= 35: cands.append((key, s))
    cands = sorted(cands, key=lambda x: -x[1]["eff"])[:14]
    try:
        up = feedparser.parse(requests.get(f"https://www.youtube.com/feeds/videos.xml?channel_id={CFG['my_channel_id']}",
                                           headers=UA, timeout=25).content).entries[:15]
    except Exception as ex:
        print("uploads feed fail", ex); up = []
    uploads = "\n".join(f"- {x.get('title', '')} ({x.get('published', '')[:10]})" for x in up) or "(none)"
    picks, also = [], []
    hot = load("hot_stories.json", {})
    for key, s in cands[:6]:  # real start date, for the strongest candidates only
        h = hot.get(s.get("hot") or key)
        if "started" not in s: s["started"] = (h or {}).get("started") or story_start(s)
        if h is not None and s.get("started") and not h.get("started"): h["started"] = s["started"]
    save("hot_stories.json", hot); save("stories.json", stories)
    if cands:
        ctext = "\n".join(json.dumps({"key": key, "topic": s["topic"], "title": s["title"], "one_line": s["one_line"],
                                      "score": s["score"], "eff": s["eff"], "first_seen": s["first_seen"][:10],
                                      "started": (s.get("started") or "unknown")[:10],
                                      "latest_news": f'{(s.get("latest") or {}).get("title", s["title"])} ({(s.get("latest") or {}).get("published", s["last_seen"])[:10]})',

                                      "last_new": s["last_seen"][:16], "sources": len(s["sources"]),
                                      "hot": bool(s.get("hot")), "headlines": s["headlines"][-4:],
                                      "news_outlets_now": len({r["source"] for r in s.get("recent", [])}),
                                      "competitor_videos": [f'{y["channel"]}: {k(y["views"])} views in {y["hours"]}h, x{y["ratio"]} their normal'
                                                            for y in s.get("yt", [])[:2]]},
                                     ensure_ascii=False) for key, s in cands)
        try:
            r = gemini(RANK.format(today=local_today(), cands=ctext, uploads=uploads), day)
            if not isinstance(r, dict): raise AIError("bad rank shape")
            ok = {key for key, _ in cands}
            picks = [p for p in (r.get("picks") or []) if isinstance(p, dict) and isinstance(p.get("key"), str)
                     and p["key"] in ok and not war(p.get("why"), p.get("angle"))][:3]
            also = [a for a in (r.get("also") or []) if isinstance(a, str) and not war(a)][:3]
        except Exception as ex:
            print("AI rank failed:", ex)
            picks = [{"key": key, "why": "", "angle": ""} for key, s in cands[:3]
                     if not s.get("started") or NOW - parse(s["started"]) < timedelta(days=7)]
    loc = NOW.astimezone(TZ)
    L = [f"{LABEL} · ☀️ Morning — {loc.strftime('%a')} {loc.day} {loc.strftime('%b')}", ""]
    if picks:
        L.append("🎯 <b>TODAY'S PICKS</b>")
        for n, p in enumerate(picks, 1):
            s = stories[p["key"]]
            lat = s.get("latest") or {"title": s["title"], "link": s["link"], "published": s["last_seen"]}
            began = parse(s["started"]) if s.get("started") else None
            old = bool(began) and NOW - began > timedelta(days=3)
            fresh_news = NOW - parse(lat["published"]) < timedelta(hours=48)
            if not began: lab = f"news {dm(lat['published'])} · start date not found"
            elif not old: lab = f"NEW · {dm(began)}"
            else: lab = ("UPDATE" if fresh_news else "STILL BEST") + f" · story from {dm(began)} · latest news {dm(lat['published'])}"
            if isinstance(p.get("posted"), int) and p["posted"] > 0: lab += f" · you posted {p['posted']}"
            head = lat if old else s  # an old story is shown by its newest development, not by the old headline
            if "youtu" in head["link"]:  # the story came from the competitor watch: show it as news, not as a video
                head = {"title": s.get("one_line") or s["topic"],
                        "link": "https://news.google.com/search?q=" + urllib.parse.quote_plus(s["topic"])}
            L.append(f'{n}. <b><a href="{e(head["link"])}">{e(head["title"])}</a></b>  [{e(lab)}]')
            if p.get("why") or p.get("angle"): L.append(f"   Why: {e(p.get('why'))}   Angle: {e(p.get('angle'))}")
    else:
        L.append("🎯 No strong story today.")
    since = NOW - timedelta(hours=24)
    alerts = [a for d in (daily(), daily((loc - timedelta(days=1)).date().isoformat())) for a in d["alerts"]
              if parse(a["time"]) >= since]
    if alerts:
        L += ["", "🚨 Yesterday's breaking: " + " · ".join(f'<a href="{e(a["link"])}">{e(a.get("topic") or a["title"])}</a>'
                                                       for a in alerts[:6])]
    if also: L += ["➕ Also: " + " · ".join(e(a) for a in also)]
    blocked_24 = len(daily((loc - timedelta(days=1)).date().isoformat())["blocked"]) + len(day["blocked"])
    L.append(f"🛡 Blocked as war: {blocked_24}")
    if loc.weekday() == 0:
        week = [b for i in range(7) for b in daily((loc - timedelta(days=i)).date().isoformat())["blocked"]]
        L.append(f"🔎 Filter check: blocked {len(week)} as war this week.")  # count only: never print war headlines
        days = [daily((loc - timedelta(days=i)).date().isoformat()) for i in range(7)]
        learned = [x for d in days for x in d.get("learned", [])]
        if learned:
            had = sum(1 for x in learned if x.get("known_before_video"))
            src = sorted(load("learned_sources.json", {}).values(), key=lambda v: -v.get("points", 0))[:3]
            L.append(f"🧠 Learning: {len(learned)} viral competitor stories this week, I had {had} before their video. "
                     f"New searches learned: {sum(len(d.get('misses', [])) for d in days)}. Fastest sources: "
                     + (", ".join(e(v.get("outlet")) for v in src) or "none yet"))
    text = "\n".join(L)
    if send:
        if not CFG.get("boat_morning", True) or tg(text): day["morning_sent"] = True  # boat_morning off = never sent   # not delivered -> the next 10-minute run tries again
    else:
        print(text)
    save_daily(day)

def run_init():
    seen = load("seen.json", {})
    for it in fetch(): seen[it["id"]] = iso(NOW)
    save("seen.json", seen)
    if not load("hot_stories.json", {}):
        save("hot_stories.json", json.loads((ROOT / "hot_seed.json").read_text()))
    tg(f"{LABEL} · ✅ Maritime Radar is live\nBreaking news comes at once. Everything else: one message at {CFG['morning_time']}.")
    print(f"marked {len(seen)} items as seen")

def run_test():
    """Classify the last 3 days. No state change, no send. Prints a table."""
    checks = ['"Crimea Bridge"', 'Houthi ship Red Sea', '"Black Sea" tanker', '"shadow fleet" tanker',
              '"American Heritage" New Orleans', '"SS United States" reef', '"Villa Vie Odyssey"', 'Schettino']
    items = prefilter(fetch("3d", checks), 72)
    print(f"{len(items)} items after pre-filter")
    day = {"ai_calls": 0}
    cls = classify(items, day)
    rows = []
    hot = json.loads((ROOT / "hot_seed.json").read_text())
    for it in items:
        c = cls.get(it["id"], {})
        sc = int(c.get("score") or 0)
        hk = c.get("story_key") in hot
        if hk: sc = min(100, sc + 10)
        if CONFLICT.search(it["title"] + " " + it["summary"]) or c.get("war_related") is not False: route = "blocked"
        elif c.get("breaking") and sc >= 65 and not c.get("politics_only"): route = "instant"
        else: route = "morning"
        rows.append((route, sc, it["title"][:90], c.get("war_related"), (c.get("war_reason") or "")[:60],
                     c.get("us_related"), c.get("breaking"), "safety-layer" if CONFLICT.search(it["title"] + " " + it["summary"]) else ""))
    rows.sort(key=lambda r: ({"instant": 0, "blocked": 2}.get(r[0], 1), -r[1]))
    print(f"AI calls: {day['ai_calls']}")
    print("| title | war? (reason) | US? | breaking? | score | route |")
    print("|---|---|---|---|---|---|")
    for route, sc, t, w, wr, us, br, layer in rows:
        print(f"| {t} | {'YES' if w else 'no'} ({wr}){' +' + layer if layer else ''} | {'Y' if us else ''} | {'Y' if br else ''} | {sc} | {route} |")
    json.dump(rows, open(ROOT / ".test_rows.json", "w"), ensure_ascii=False)

# ---------- WORLD: only the biggest breaking news on the planet (operator 2026-12-14) ----------
W = CFG.get("world") or {}
WSTOP = set("""the and for with from that this after into over about their were been will says said amid more than
have has had its are was not but who what when where why how new news video watch live update updates latest breaking
report reports year years day days week weeks today tonight just could would after before near home homes people
officials police least first one two three four five dozens hundreds thousands least killed dead injured death toll
says amp via""".split())

def wtoks(t):
    out = set()
    for w in re.findall(r"[a-z0-9]{3,}", str(t or "").lower()):
        if w in WSTOP: continue
        if len(w) > 4 and w.endswith("s") and not w.endswith("ss"): w = w[:-1]
        out.add(w)
    return out

JUNK = set(W.get("junk_outlets") or [])

def world_fetch(all_q=False):
    """Every niche search + Google's top-story pages + USGS. One item per headline, with every outlet that ran it."""
    allq = [(niche, q) for niche, qs in (W.get("queries") or {}).items() for q in qs]
    parts = W.get("search_parts", 3)  # each run asks one part of the searches: every search every parts x 30 min
    half = load("world_half.json", {}).get("n", 0) % parts
    srcs = [(None, name, url) for name, url in (W.get("top_feeds") or {}).items()]  # the best signal first
    fast = set(W.get("fast_niches") or [])  # our channels' searches run every run; the rest a part per run (2026-12-15)
    srcs += [(niche.removeprefix("R_"), None, gn_url(q, "1d")) for n, (niche, q) in enumerate(allq)
             if all_q or niche.removeprefix("R_") in fast or n % parts == half]
    srcs += [(niche, name, url) for niche, feeds in (W.get("niche_feeds") or {}).items() for name, url in feeds.items()]
    by_id, g_blocked, slowed = {}, False, False
    for niche, name, url in srcs:
        if g_blocked and "news.google" in url: continue
        try:
            r = requests.get(url, headers=UA, timeout=25)
            if r.status_code in (429, 503) and "news.google" in url and not slowed:
                slowed = True; time.sleep(25)  # Google asks us to slow down: wait once, then go on slower
                r = requests.get(url, headers=UA, timeout=25)
            if r.status_code != 200:
                print("world feed fail", r.status_code, url[:90])
                if r.status_code in (429, 503) and "news.google" in url: g_blocked = True
                continue
            f = feedparser.parse(r.content)
        except Exception as ex:
            print("world feed fail", url[:90], ex); continue
        if "news.google" in url: time.sleep(3.0 if slowed else 1.5)
        for en in f.entries:
            title = (en.get("title") or "").strip()
            src = name if name and "news.google" not in url else (en.get("source") or {}).get("title") or title.rsplit(" - ", 1)[-1]
            if src in JUNK: continue  # content farms that copy real news: they made a minor story look big
            if src and title.endswith(" - " + src): title = title[: -len(src) - 3]
            t = en.get("published_parsed") or en.get("updated_parsed")
            try: pub = min(datetime(*t[:6], tzinfo=timezone.utc), NOW) if t else NOW
            except (TypeError, ValueError): pub = NOW
            if not title or not en.get("link") or NOW - pub > timedelta(hours=36): continue
            i = hid(title)
            it = by_id.setdefault(i, {"id": i, "title": title, "link": en.get("link"), "published": iso(pub),
                                      "outlets": [], "niches": [], "auth": name == "USGS"})
            if src and src not in it["outlets"]: it["outlets"].append(src)
            if niche and niche not in it["niches"]: it["niches"].append(niche)
            if iso(pub) < it["published"]: it["published"] = iso(pub)
    for it in bsky_items():
        if it["id"] in by_id: by_id[it["id"]]["outlets"] += [o for o in it["outlets"] if o not in by_id[it["id"]]["outlets"]]
        else: by_id[it["id"]] = it
    print(f"world: {len(by_id)} headlines" + (" (Google slowed us down)" if g_blocked else ""))
    if not g_blocked: save("world_half.json", {"n": half + 1})  # a blocked part is asked again next run
    return list(by_id.values())

def bsky_items():
    """Bluesky search (free, no login) for our niches: local TV and newsrooms post links there hours before Google
    News has them (2026-12-15: Flagler Beach plane on Bluesky 13.7 h earlier). Only posts that carry a link card count:
    the card's headline is the item, the poster's handle is the outlet."""
    out = {}
    for niche, qs in (W.get("bsky_queries") or {}).items():
        for q in qs:
            try:
                r = requests.get("https://api.bsky.app/xrpc/app.bsky.feed.searchPosts", headers=UA, timeout=20,
                                 params={"q": q, "sort": "latest", "limit": 50, "since": iso(NOW - timedelta(hours=12))})
                if r.status_code != 200:
                    print("bsky fail", r.status_code, q[:40]); return list(out.values())  # blocked: stop, Google still runs
                posts = r.json().get("posts", [])
            except Exception as ex:
                print("bsky fail", q[:40], ex); continue
            for p in posts:
                ext = ((p.get("embed") or {}).get("external") or {})
                title, link = (ext.get("title") or "").strip(), ext.get("uri")
                if not title or not link or "bsky" in link: continue
                try: pub = min(parse((p.get("record") or {}).get("createdAt", "").replace("Z", "+00:00")), NOW)
                except ValueError: pub = NOW
                i = hid(title)
                it = out.setdefault(i, {"id": i, "title": title[:200], "link": link, "published": iso(pub),
                                        "outlets": [], "niches": [niche], "auth": False})
                who = (p.get("author") or {}).get("handle")
                if who and who not in it["outlets"]: it["outlets"].append(who)
                if iso(pub) < it["published"]: it["published"] = iso(pub)
            time.sleep(1)
    return list(out.values())

# common incident words: they describe many events at once, so they never link two headlines on their own
WLINKSTOP = set("""crash crashe crashed fire fires blast explosion storm storms flood flooding flood snow wind winds
tornado plane jet flight helicopter ship boat train truck bus car vehicle vehicles multi multiple road highway
interstate emergency warning rescue rescued missing collapse earthquake quake magnitude rain power outage weather
dies died kill kills family man woman driver pilot passenger passengers crew county city state north south east west
national service coast guard officials authority""".split())

def world_cluster(items):
    """Group headlines about the same event: 2+ shared rare words and enough overlap. Union-find over a word index."""
    toks = [wtoks(it["title"]) for it in items]
    df = {}
    for ts in toks:
        for w in ts: df[w] = df.get(w, 0) + 1
    limit = max(8, len(items) // 40)  # words in more headlines than this ("storm", "crash") cannot link alone
    idx = {}
    for n, ts in enumerate(toks):
        for w in ts:
            if df[w] <= limit and w not in WLINKSTOP: idx.setdefault(w, []).append(n)
    par = list(range(len(items)))
    def root(a):
        while par[a] != a: par[a] = par[par[a]]; a = par[a]
        return a
    for n, ts in enumerate(toks):
        cnt = {}
        for w in ts:
            for m in idx.get(w, ()):
                if m > n: cnt[m] = cnt.get(m, 0) + 1
        for m, c in cnt.items():
            if c >= 2 and c / max(1, len(ts | toks[m])) >= 0.25: par[root(m)] = root(n)
    groups = {}
    for n, it in enumerate(items): groups.setdefault(root(n), []).append(it)
    out = []
    for g in groups.values():
        outlets = sorted({o for it in g for o in it["outlets"]})
        g.sort(key=lambda it: -len(it["outlets"]))
        heads = list(dict.fromkeys(it["title"] for it in g))[:6]
        out.append({"cid": hid(heads[0]), "outlets": outlets, "n": len(outlets), "headlines": heads,
                    "link": g[0]["link"], "title": g[0]["title"], "first": min(it["published"] for it in g),
                    "niches": sorted({x for it in g for x in it["niches"]}), "auth": any(it["auth"] for it in g)})
    out.sort(key=lambda c: -c["n"])
    return out

def rss_down():
    """2026-12-22: YouTube's public RSS answers 503 for almost every channel (outage since mid-December, on and off).
    The last yt_pulse probe is shared with ytwatch.py through state/yt_rss.json (trusted for 2 h)."""
    st = load("yt_rss.json", {})
    return bool(st.get("down")) and NOW - parse(st["at"]) < timedelta(hours=2)

def pulse_rows(ch, vids):
    """Rows of one channel: videos of the last 48 h with views, hours, views per hour and x the median of its
    newest uploads (vids = newest first, each {title, vid, views, pub})."""
    med = statistics.median([v["views"] for v in vids]) if vids else 0
    out = []
    for v in vids:
        h = max(0.5, (NOW - v["pub"]).total_seconds() / 3600)
        if h > 48 or v["views"] < 1000: continue
        out.append({"channel": ch["name"], "comp": bool(ch.get("comp")), "title": v["title"], "vid": v["vid"], "views": v["views"],
                    "hours": round(h, 1), "vph": int(v["views"] / h), "x": (lambda x: round(x) if x >= 10 else round(x, 1))(v["views"] / med) if med else 0})
    return out

def pulse_api(chans):
    """2026-12-22: RSS fallback through the Data API: uploads playlist (1 unit) + videos.list per 50 ids (1 unit).
    Own budget per Pacific day (world.yt_pulse_api_units_per_day, apart from the searches), spread over the runs
    left in that day and capped per run. Competitors first, then fast niches, the rest in turn (longest unchecked)."""
    if not chans or not os.environ.get("YOUTUBE_API_KEY"): return []
    qs = load("yt_pulse_quota.json", {})
    if qs.get("day") != pacific_day(): qs.update(day=pacific_day(), units=0)
    last = qs.setdefault("last", {})
    left = W.get("yt_pulse_api_units_per_day", 2500) - qs["units"]
    la = datetime.now(ZoneInfo("America/Los_Angeles"))
    runs_left = max(1, ((la.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)) - la).total_seconds()
                    / 60 / W.get("every_minutes", 30))
    allow = int(min(W.get("yt_pulse_api_units_per_run", 150), left, max(26, -(-left // runs_left))))  # 26 = 20 channels at least
    fast = set(W.get("fast_niches") or [])
    def need(ch):  # minutes since the last API look, weighted: competitors x4, fast niches x2; never looked = first
        t = last.get(ch["id"])
        age = (NOW - parse(t)).total_seconds() / 60 if t else 1e9
        return age * (4 if ch.get("comp") else 2 if ch.get("niche") in fast else 1)
    order = sorted(chans, key=lambda ch: -need(ch))
    n = 0
    while n < len(order) and (n + 1) + -(-(n + 1) * 15 // 50) <= allow: n += 1  # n playlists + their videos.list calls
    pick = order[:n]
    if len(order) > n: print(f"youtube pulse API: {n} of {len(order)} channels this run ({qs['units']} units used today, {left} left)")
    if not pick: save("yt_pulse_quota.json", qs); return []
    def ids_of(ch):
        try:
            items = yt("playlistItems", part="contentDetails", playlistId="UU" + ch["id"][2:], maxResults=15).get("items", [])
            return ch, [x["contentDetails"]["videoId"] for x in items], None
        except Exception as ex: return ch, [], ex
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(12) as ex:
        got = list(ex.map(ids_of, pick))
    qs["units"] += len(got)
    fails = [str(err)[:80] for _, _, err in got if err]
    if fails: print(f"youtube pulse API: {len(fails)} playlist fails, e.g. {fails[0]}")
    ids = [v for _, vs, _ in got for v in vs]
    stats = {}
    for i in range(0, len(ids), 50):
        qs["units"] += 1
        try:
            for v in yt("videos", part="statistics,snippet", id=",".join(ids[i:i + 50])).get("items", []):
                stats[v["id"]] = v
        except Exception as ex_:
            print("youtube pulse API: videos fail", str(ex_)[:120]); break  # quota or key trouble: stop this run
    rows = []
    for ch, vs, err in got:
        if err or (vs and not any(v in stats for v in vs)): continue  # not seen: stays first in line
        last[ch["id"]] = iso(NOW)
        vids = []
        for vid in vs:
            v = stats.get(vid)
            if not v: continue
            try: vids.append({"title": v["snippet"]["title"], "vid": vid, "views": int(v["statistics"].get("viewCount", 0)),
                              "pub": parse(v["snippet"]["publishedAt"].replace("Z", "+00:00"))})
            except (KeyError, TypeError, ValueError): continue
        rows += pulse_rows(ch, vids)
    keep = {c["id"] for c in W.get("watch_channels") or []}
    qs["last"] = {k_: v for k_, v in last.items() if k_ in keep}
    save("yt_pulse_quota.json", qs)
    return rows

def yt_pulse():
    """YouTube is the judge: every watched channel's newest uploads (free RSS, view counts included). For each video
    of the last 48 h: views, hours, views per hour, and x its channel's normal (median of its last 15 uploads).
    2026-12-22: RSS outage -> the first 10 tries decide; if 7+ fail, RSS is skipped for the run and the channels go
    to the Data API (pulse_api, own unit budget). Single RSS failures go there too."""
    import xml.etree.ElementTree as ET
    ns = {"a": "http://www.w3.org/2005/Atom", "m": "http://search.yahoo.com/mrss/",
          "yt": "http://www.youtube.com/xml/schemas/2015"}
    rows = []
    def one(ch):  # rows, or None when RSS failed
        try:
            r = requests.get(f"https://www.youtube.com/feeds/videos.xml?channel_id={ch['id']}", headers=UA, timeout=10)
            if r.status_code != 200: return None
            root = ET.fromstring(r.content)
        except Exception:
            return None
        vids = []
        for en in root.findall("a:entry", ns):
            st = en.find(".//m:statistics", ns)
            pub = en.findtext("a:published", "", ns)
            try: views, pub = int(st.get("views")), datetime.fromisoformat(pub.replace("Z", "+00:00"))
            except (AttributeError, TypeError, ValueError): continue
            vids.append({"title": en.findtext("a:title", "", ns), "vid": en.findtext("yt:videoId", "", ns),
                         "views": views, "pub": pub})
        return pulse_rows(ch, vids)
    from concurrent.futures import ThreadPoolExecutor
    chans = W.get("watch_channels") or []
    failed = []
    with ThreadPoolExecutor(12) as ex:
        probe = list(ex.map(one, chans[:10]))
        down = sum(1 for p in probe if p is None) >= 7
        save("yt_rss.json", {"at": iso(NOW), "down": down, "probe_fail": sum(1 for p in probe if p is None)})
        rest = [None] * len(chans[10:]) if down else list(ex.map(one, chans[10:]))
    for ch, out in zip(chans, probe + rest):
        if out is None: failed.append(ch)
        else: rows += out
    if failed:
        print(f"youtube pulse: RSS {'down (probe ' + str(sum(1 for p in probe if p is None)) + '/10 failed), skipped' if down else 'failed'} "
              f"for {len(failed)} channels, Data API fallback")
        try: rows += pulse_api(failed)
        except Exception as ex_: print("youtube pulse API failed:", repr(ex_))
    rows.sort(key=lambda r: -(r["x"] * 2 + r["vph"] / 5000))
    print(f"youtube pulse: {len(rows)} videos of the last 48 h")
    return rows

def google_trends():
    """Google Trends US: what Americans search right now, with traffic and the news headlines behind it."""
    try:
        t = requests.get(W.get("trends_url", "https://trends.google.com/trending/rss?geo=US"), headers=UA, timeout=25).text
    except Exception as ex:
        print("trends fail", ex); return []
    out = []
    for it in re.findall(r"<item>(.*?)</item>", t, re.S):
        q = html.unescape(re.sub(r"<[^>]+>", "", (re.search(r"<title>(.*?)</title>", it, re.S) or [None, ""])[1])).strip()
        tr = (re.search(r"<ht:approx_traffic>([^<]*)", it) or [None, ""])[1]
        heads = [html.unescape(x).strip() for x in re.findall(r"<ht:news_item_title>(.*?)</ht:news_item_title>", it, re.S)]
        srcs = [html.unescape(x).strip() for x in re.findall(r"<ht:news_item_source>(.*?)</ht:news_item_source>", it, re.S)]
        url = (re.search(r"<ht:news_item_url>(.*?)</ht:news_item_url>", it, re.S) or [None, ""])[1]
        try: tpub = iso(min(parsedate_to_datetime((re.search(r"<pubDate>(.*?)</pubDate>", it) or [None, ""])[1]), NOW))
        except (TypeError, ValueError, IndexError): tpub = iso(NOW - timedelta(hours=12))  # unknown: never "just now"
        mm = re.match(r"\s*([\d.,]+)\s*([KkMm]?)", tr or "")
        n = int(float(mm.group(1).replace(",", "")) * {"k": 1e3, "m": 1e6}.get(mm.group(2).lower(), 1)) if mm else 0
        if q and heads and n >= 2000 and re.search(r"[A-Za-z]", heads[0]):
            out.append({"query": q, "traffic": n, "headlines": heads[:4], "sources": [x for x in srcs if x not in JUNK],
                        "link": html.unescape(url), "pub": tpub})
    print(f"google trends: {len(out)} searches over 2K")
    return out

WORLD = """You are the news desk for a network of US YouTube channels (many niches) that cover the craziest REAL EVENTS
the day they happen. Today is {today}. The network will run many channels, each posting 3-14 videos a day, so it
needs every story that can pull big YouTube views in the US: American first, visual first (footage or photos a
video can show), big and fresh. Missing a giant story is the worst failure; small local news with nothing to show
is the second worst.

You get three kinds of evidence:
1. GROUPS: headlines our news searches clustered together, with how many distinct outlets ran them in the last 36 h.
2. ON YOUTUBE NOW: the strongest videos of the last 48 h from 250 channels (national news, 50 US local TV stations,
   and news-driven channels in every niche), with views, hours, views per hour and "x" = times that channel's normal
   video. A story whose videos run 3x+ their channel's normal, or 50K+ views per hour, is proven demand: the
   strongest signal of all. A local TV station at 30x+ its normal = a story breaking out nationally.
3. GOOGLE TRENDS US: what Americans are searching right now, with search traffic. 200K+ searches = huge interest.

WHAT WE LEARNED FROM 2026 YOUTUBE DATA (use it when sizing):
- US first: about 3 of 4 top news videos are US events. Foreign events win only with dramatic footage or a huge toll.
- Footage first: bodycam, dashcam, CCTV, doorbell, phone, drone and aerial video make 10-100x the views of the same
  story with no footage. "Bodycam released", "911 call released", court video and verdicts start a second, often
  bigger, wave. Photos are enough for a celebrity death.
- What explodes: nationwide outages and hacks of US brands (Microsoft, banks, airlines, FAA): 1-2.5M the same day;
  US tornado outbreaks, quakes and storms with live video; a person vs animal near home (mountain lion by a child,
  dogs kill a family); police chases, shootings of officers, manhunts; same-day celebrity deaths; a named star in a
  violent or shocking moment; sports ejections, brawls, scary injuries, betting scandals; airliner emergencies with
  ATC audio or passenger video; Waymo/Tesla crashes and bans; rare space firsts (Starship catch) and failures;
  consumer-danger scams at Walmart/Costco/ATMs; mass sickness on a cruise or mystery illness; a child found alive.
- What flops: routine launches, routine derailments with no video, store closures and corporate news, routine CDC
  updates, foreign news without footage, trades and game results.
- Numbers in the headline (dead, without power, inches, magnitude, records) predict clicks.

For every group return one JSON object:
- "cid": same cid as given
- "key": stable short kebab-case name of the EVENT. Groups about the same event MUST share one key. Reuse a key from
  KNOWN EVENTS only when it is truly the same event.
- "event": true for a real story a viewer would watch: accident, disaster, extreme weather, crash, explosion,
  collapse, animal attack, discovery, survival story, outage or hack, outbreak,
  mystery, celebrity death or arrest, viral moment, rocket or space event, major official report.
  FALSE for politics, elections, policy, economy and markets news, opinion, routine business, reviews, gossip
  without an event, and ROUTINE SPORTS: game results, highlights, a trade, a first basket, a press-conference quote,
  a fan reaction clip. Sports count only when something unusual happens: a scary injury that stops a game, a death,
  a brawl, a viral ejection, a scandal or arrest, an all-time record.
- "war_related": true if tied in any way to a war or armed conflict (strikes, attacks, drones, missiles, sabotage
  blamed on a party to a war). A military TRAINING accident or an air-show crash is not war.
- "fresh": true if the event itself (or a big new development: death toll jump, arrest, verdict, video released,
  report) happened in the last 48 hours. False for anniversaries, look-backs, old events re-reported.
- "yt": list of the numbers [n] of ON YOUTUBE NOW videos that are about this same event (empty if none)
- "trend": the Google Trends US search about this same event, exactly as given, or "" if none
- "size": 0-10 = how BIG this will be on YouTube in the US in the next 2 days:
    10 = everyone is talking about it: a deadly M7+ quake, an airliner crash, a famous person dies in shock news,
         a historic disaster, a crime the whole country follows; big channels already at 10x normal.
     9 = e.g. "Nevada tunnel fire: fuel and propane trucks burn, I-80 shut" (a small channel got 1.6M views);
         "Serbia explosives factory blast: 11 dead, 1,770 injured"; a manhunt the whole US follows; a shocking
         on-field collapse of a star athlete.
     8 = e.g. a deadly derailment, a rocket explosion, a ferry sinking with many missing, a viral bodycam video,
         a major hurricane forecast to hit the US, a jaw-dropping archaeological find.
     7 = e.g. "Washington windstorm: 102,000 without power"; a tornado through a town; a shark attack at a famous
         beach; a huge heist; a nationwide outage.
   4-6 = regional or niche-only news. 0-3 = minor, local, or not an event.
  An incident where nothing really happened (no injuries, no damage, no video: an aborted takeoff, a go-around,
  a diversion, a precautionary landing, a scare) is size 5 at most, unless it is a household-name near-disaster.
  Raise the size for: proven YouTube demand, high Google Trends traffic, deaths and many people affected, a famous
  place, person or object, dramatic video, a clear "how did this happen?", a US link (the audience is in the US).
- CRIME and SPORTS are out of scope (operator): still label them CRIME or SPORTS so they can be dropped.
- "niche": one of FLIGHT, BOAT, RAIL, ROAD, ENG (bridges, tunnels, dams, buildings, plants, mines, grid), WEATHER,
  DISASTER (quake, volcano, tsunami, wildfire, landslide), SPACE, CRIME, SPORTS, ANIMALS, SCIENCE, TECH, MYSTERY,
  HEALTH, SURVIVAL, MONEY, VIRAL, CELEB, MILITARY, OTHER
- "us": 2 = it happened in the US (or to Americans abroad, or a US-famous person/brand); 1 = abroad but US viewers
  care a lot (huge death toll, famous place, could happen here); 0 = foreign news US viewers ignore.
- "visual": what a YouTube video can SHOW. 3 = dramatic raw footage of the moment exists or is coming (bodycam,
  CCTV, dashcam, phone video, drone, "caught on camera", "video shows", live stream, stadium broadcast replay);
  2 = news video of the aftermath (aerials, scene video, press conference with images); 1 = photos only;
  0 = nothing to show (documents, a statement, a number).
- "visual_what": 1-4 words: what can be shown, e.g. "bodycam", "CCTV of blast", "aerial flood video", "photos"
- "angle": one YouTube title a news channel would post on it now (plain, specific, with the key number); never
  invent facts
- "next": the next dated development that will bring a new wave of videos (bodycam release, NTSB preliminary report,
  arraignment, landfall, launch retry), or "" if none
- "next_date": when "next" is expected, YYYY-MM-DD, or "" if unknown. Use known patterns when no date is given:
  NTSB preliminary report about 30 days after a crash, NTSB final report 12-24 months, bodycam often 1-4 weeks,
  first court appearance 1-3 days after an arrest.
- "topic": 2-6 plain words naming the event, e.g. "Carlin tunnel fire, Nevada"
- "one_line": one plain sentence with the key numbers (dead, injured, affected, magnitude, money) and the place.
  Only facts present in the evidence; never invent numbers.

KNOWN EVENTS (key: topic):
{known}

ON YOUTUBE NOW (last 48 h):
{yt}

GOOGLE TRENDS US:
{trends}

GROUPS:
{groups}

Return only a JSON array."""

NICHE_ICON = {"FLIGHT": "✈️", "BOAT": "⚓", "RAIL": "🚆", "ROAD": "🚗", "ENG": "🏗", "WEATHER": "🌪",
              "DISASTER": "🌋", "SPACE": "🚀", "CRIME": "🚨", "SPORTS": "🏟", "ANIMALS": "🦈", "SCIENCE": "🔬",
              "TECH": "💻", "MYSTERY": "🛸", "HEALTH": "🦠", "SURVIVAL": "🧗", "MONEY": "💰", "VIRAL": "📱",
              "CELEB": "⭐", "MILITARY": "🎖", "OTHER": "📰"}

def world_text(s, n_today, update=False):
    flags = (" · 🇺🇸" if s.get("us") == 2 else "") + (f' · 🎥 {e(s.get("visual_what") or "footage")}' if s.get("visual") == 3
                                                      else f' · 📹 {e(s.get("visual_what") or "video")}' if s.get("visual") == 2 else "")
    lines = [f'{W.get("label", "🌍 WORLD")} #{n_today}{" · 🔁 UPDATE" if update else ""} · {NICHE_ICON.get(s["niche"], "📰")} {e(s["niche"])}{flags} · {s.get("pot", 0)}/100',
             f'<b>{e(s.get("topic") or s["title"])}</b>']
    if s.get("one_line"): lines.append(e(s["one_line"]))
    if s.get("angle"): lines.append(f'💡 {e(s["angle"])}')
    lines.append(f'<a href="{e(s["link"])}">{e(s["title"])}</a> · {len(s["outlets"])} outlets · first report {ago(parse(s["first"]))}')
    y, yc = s.get("yt_best"), s.get("ytc") or {}
    if y: lines.append(f'▶️ YouTube: <a href="https://youtu.be/{e(y["vid"])}">{e(y["channel"])}</a> {k(y["views"])} views in {y["hours"]:g}h'
                       + (f' (×{y["x"]:g} their normal)' if y.get("x") else "")
                       + (f' · {yc["n"]} videos so far' if yc else ""))
    elif yc: lines.append(f'▶️ YouTube: {yc["n"]} videos so far — open field')
    if s.get("trend"): lines.append(f'🔎 Google: "{e(s["trend"])}" {k(s.get("trend_traffic", 0))}+ searches')
    if s.get("next"): lines.append(f'⏭ {e(s["next"])}')
    return "\n".join(lines)

def run_world(send=True, force=False):
    day = daily()
    last = load("world_last.json", {}).get("at")
    if not force and last and NOW - parse(last) < timedelta(minutes=W.get("every_minutes", 30) - 2):
        return
    save("world_last.json", {"at": iso(NOW)})
    clusters = world_cluster(world_fetch())
    pulse, trends = yt_pulse(), google_trends()
    for t in trends:  # a big Google search is a group of its own (its news titles), even if our searches missed it
        clusters.append({"cid": hid("trend " + t["query"]), "outlets": sorted(set(t["sources"])), "n": len(set(t["sources"])),
                         "headlines": t["headlines"], "link": t["link"], "title": t["headlines"][0], "first": t["pub"],
                         "niches": ["TRENDS"], "auth": True})
    no_group = {c["name"] for c in W.get("watch_channels") or [] if c.get("group") is False}
    for v in pulse:  # so is a big channel's video far above its normal (proof of demand); not highlight channels
        big = v["x"] >= W.get("yt_outlier_ratio", 5) and v["views"] >= W.get("yt_outlier_views", 200000)
        local_break = v["x"] >= W.get("yt_local_ratio", 30) and v["views"] >= W.get("yt_local_views", 80000)
        # a competitor of our channels taking off (operator 2026-12-15: news channels first, competitors as well)
        comp_break = v.get("comp") and v["x"] >= W.get("comp_ratio", 5) and v["views"] >= W.get("comp_views", 30000)
        if v["channel"] not in no_group and (big or local_break or comp_break):
            clusters.append({"cid": hid("yt " + v["vid"]), "outlets": [], "n": 0, "headlines": [v["title"]],
                             "link": f'https://youtu.be/{v["vid"]}', "title": v["title"],
                             "first": iso(NOW - timedelta(hours=v["hours"])), "niches": ["YOUTUBE"], "auth": True})
    stories = load("world_stories.json", {})
    sent_keys = {k_ for k_, s in stories.items() if s.get("sent")}
    # what goes to the AI: the biggest groups, authoritative quake reports, nothing war-worded, nothing already sent
    fast = set(W.get("fast_niches") or [])
    ours = lambda c: bool(fast & set(c.get("niches") or []))
    # our niches go to the AI from 2 outlets, the rest from 3 (2026-12-15: our events were first seen 8-22 h late)
    pick = [c for c in clusters if (c["n"] >= (2 if ours(c) else 3) or c["auth"]) and not CONFLICT.search(" ".join(c["headlines"]))]
    auth = sorted([c for c in pick if c["auth"]], key=lambda c: (c["niches"] != ["YOUTUBE"], c["niches"] != ["TRENDS"]))
    def fresh_rank(c):  # outlets, with a lift for groups whose first report is under 6 h old (breaking now)
        return c["n"] + (8 if NOW - parse(c["first"]) < timedelta(hours=6) else 0) + (20 if ours(c) else 0)
    rest = sorted([c for c in pick if not c["auth"]], key=lambda c: -fresh_rank(c))
    pick = auth[:35] + rest[: W.get("max_clusters", 80)]
    if len(auth) > 35 or len(rest) > W.get("max_clusters", 80):
        print(f"world: {max(0, len(auth) - 35) + max(0, len(rest) - W.get('max_clusters', 80))} weaker groups not judged this run")
    if not pick: print("world: nothing big"); return
    # KNOWN: every sent event and every real event first (so the AI reuses their keys), then the newest of the rest
    imp = [(k_, s) for k_, s in stories.items() if s.get("sent") or (s.get("event") and s.get("size", 0) >= 6)]
    other = sorted([(k_, s) for k_, s in stories.items() if (k_, s) not in imp], key=lambda x: x[1].get("last_seen", ""), reverse=True)
    known = (imp + other)[:220]
    known_txt = "\n".join(f'{k_}: {s.get("topic")}' + (" (already sent)" if s.get("sent") else "") for k_, s in known) or "(none)"
    ytl = pulse[:90]
    yt_txt = "\n".join(f'[{n}] {v["channel"]}: "{v["title"]}" {k(v["views"])} views in {v["hours"]:g}h, '
                        f'{k(v["vph"])}/h, x{v["x"]:g} normal' for n, v in enumerate(ytl)) or "(none)"
    tr_txt = "\n".join(f'"{t["query"]}" {k(t["traffic"])}+ searches: {t["headlines"][0]}' for t in trends) or "(none)"
    tr_by = {t["query"].lower(): t for t in trends}
    groups = "\n".join(json.dumps({"cid": c["cid"], "outlets": c["n"], "first_report": ago(parse(c["first"])),
                                   "search_niche": c["niches"], "headlines": c["headlines"]}, ensure_ascii=False)
                       for c in pick)
    res, no_ai = [], False
    for b in range(0, len(pick), 40):  # 40 groups per call; later calls reuse the keys of earlier ones
        if no_ai or past_deadline("world batches"): break  # 2026-12-22: stop starting AI calls; what is judged gets saved
        part = "\n".join(groups.split("\n")[b:b + 40])
        got = None
        for attempt in range(2):  # Gemini is sometimes overloaded (503): wait and try the whole chain once more
            try:
                got = gemini(WORLD.format(today=local_today(), known=known_txt, yt=yt_txt, trends=tr_txt, groups=part), day); break
            except AIQuota as ex:  # 2026-12-22: no quota left (or out of time): no wait, no more batches this run
                print("world AI stopped:", ex); no_ai = True; break
            except AIError as ex:
                print("world AI failed:", ex)
                if attempt == 0 and time_left() > 60: time.sleep(5)  # was 20 s: with the per-model fallback a short pause is enough
        if got is None: continue  # this batch is lost; the next batches still run
        got = [r for r in got if isinstance(r, dict)] if isinstance(got, list) else []
        res += got
        known_txt += "".join(f'\n{slug(r.get("key") or "")}: {r.get("topic")}' for r in got if r.get("key"))
    if not res: save_daily(day); return
    by_cid = {c["cid"]: c for c in pick}
    merged = {}
    for r in res if isinstance(res, list) else []:
        if not isinstance(r, dict) or not isinstance(r.get("cid"), str) or r["cid"] not in by_cid: continue
        if not isinstance(r.get("yt"), list): r["yt"] = []
        c = by_cid[r["cid"]]
        key = slug(r.get("key") or "") or c["cid"]
        try: size = max(0, min(10, int(float(r.get("size") or 0))))
        except (TypeError, ValueError): size = 0
        m = merged.setdefault(key, {"outlets": set(), "size": 0, "first": c["first"], "event": False, "war": False,
                                    "fresh": False, "best": c, "r": r})
        m["outlets"] |= set(c["outlets"])
        m["first"] = min(m["first"], c["first"])
        m["event"] |= r.get("event") is True
        m["war"] |= r.get("war_related") is not False
        m["fresh"] |= r.get("fresh") is True
        if r.get("fresh") is True and NOW - parse(c["first"]) < timedelta(hours=6):
            m["new_wave"] = True  # fresh reports in the last 6 h: a new development (bodycam, verdict, new toll)
        for f_, hi in (("us", 2), ("visual", 3)):
            try: m[f_] = max(m.get(f_, 0), max(0, min(hi, int(float(r.get(f_) or 0)))))
            except (TypeError, ValueError): pass
        for n in r.get("yt") or []:
            if isinstance(n, int) and 0 <= n < len(ytl): m.setdefault("yt", []).append(ytl[n])
        t = tr_by.get(str(r.get("trend") or "").lower())
        if t and t["traffic"] > m.get("trend_traffic", 0): m["trend"], m["trend_traffic"] = t["query"], t["traffic"]
        if size > m["size"] or c["n"] > m["best"]["n"] and size == m["size"] and c["n"] > 0:
            m["size"], m["best"], m["r"] = size, c, r
    for key, m in merged.items():
        s = stories.setdefault(key, {"first_seen": iso(NOW), "outlets": [], "sent": None})
        r, c = m["r"], m["best"]
        old_dev = s.get("last_dev") or s.get("first") or m["first"]
        fresh_before = s.get("fresh") and NOW - parse(old_dev) < timedelta(hours=48)
        s.update(topic=str(r.get("topic") or s.get("topic") or key)[:120], last_seen=iso(NOW),
                 one_line=str(r.get("one_line") or s.get("one_line") or "")[:300],
                 niche=str(r.get("niche") or s.get("niche") or "OTHER").upper()[:10],
                 title=c["title"], link=c["link"],
                 event=bool(s.get("event")) or m["event"], war=bool(s.get("war")) or m["war"],  # sticky; war only upward
                 fresh=m["fresh"] or bool(fresh_before), first=min(s.get("first", m["first"]), m["first"]))
        if m.get("new_wave") and NOW - parse(s["first"]) > timedelta(hours=12): s["last_dev"] = iso(NOW)
        s.setdefault("last_dev", s["first"])
        s["size"] = max(s.get("size", 0), m["size"])
        s["us"], s["visual"] = max(s.get("us", 0), m.get("us", 0)), max(s.get("visual", 0), m.get("visual", 0))
        for f_ in ("visual_what", "angle", "next", "next_date"):
            if isinstance(r.get(f_), str) and r[f_].strip(): s[f_] = r[f_].strip()[:160]
        ys = m.get("yt", []) + ([s["yt_best"]] if s.get("yt_best") else [])
        if ys:
            s["yt_best"] = max(ys, key=lambda v: (v["x"], v["vph"]))
        if m.get("trend_traffic", 0) >= s.get("trend_traffic", 0) and m.get("trend"):
            s["trend"], s["trend_traffic"] = m["trend"], m["trend_traffic"]
        y = s.get("yt_best") or {}
        s["proven"] = bool(s.get("proven")) or (y.get("x", 0) >= 5 and y.get("vph", 0) >= 5000) \
            or y.get("vph", 0) >= 50000 or (s.get("ytc") or {}).get("best_vph", 0) >= 20000 \
            or s.get("trend_traffic", 0) >= 200000
        s["outlets"] = sorted(set(s["outlets"]) | m["outlets"])[:200]
    for s in stories.values(): s["pot"] = potential(s)
    yt_check(stories, day)  # YouTube search for the strongest new events: demand, competition, footage
    for s in stories.values(): s["pot"] = potential(s)
    try:
        followups(stories, day, send)  # watchlist of big events: reports, bodycam, charges, verdicts (12 months)
    except Exception as ex:
        import traceback; traceback.print_exc(); print("followups failed:", repr(ex))
    # Telegram: only the very top, each event once; one UPDATE later if a big new wave comes (operator 2026-12-14)
    sent_today = day.setdefault("world_sent", [])
    # the cap counts only FIRST alerts sent today in our niches (2026-12-15: updates on old stories and the old
    # all-niche sends had used today's whole cap, so a new big event would have been dropped)
    today = local_today()
    is_today = lambda t: bool(t) and parse(t).astimezone(TZ).date().isoformat() == today
    n_sent = lambda: sum(1 for k_ in set(sent_today) if k_ in stories and is_today(stories[k_].get("sent"))
                         and tg_niche_ok(stories[k_].get("niche"), stories[k_].get("size", 0)))
    n_upd = lambda: sum(1 for k_ in set(sent_today) if k_ in stories and is_today(stories[k_].get("update_sent")))
    recent_sent = [s for s in stories.values() if s.get("sent") and NOW - parse(s["sent"]) < timedelta(hours=72)]
    ready = []
    try: sd = sent_devs()  # everything already sent, under any key (first alerts, updates, follow-ups)
    except Exception as ex: print("sent_dev failed (alerts go on without it):", repr(ex)); sd = []
    for key, s in stories.items():
        if not eligible(s) or key in sent_keys and not s.get("sent"): continue
        if not tg_niche_ok(s.get("niche"), s.get("size", 0)): continue  # Telegram: our channels' niches only (2026-12-15)
        age = NOW - parse(s.get("last_dev") or s["first"])
        if age > timedelta(hours=36): continue  # too old to be news
        # a first alert is only worth it while we can still be first (2026-12-15: alerts came 9-34 h late because
        # events held by the daily cap were all sent at midnight). Never held for later: late = not sent.
        if not s.get("sent") and age > timedelta(hours=W.get("tg_max_age_h", 12)): continue
        if not s.get("sent") and s.get("cap_skipped"): continue
        if s.get("sent"):  # an update only for a big new wave on a sent story, once
            if s.get("update_sent") or s.get("pot", 0) < 80 or not s.get("last_dev") \
                    or parse(s["last_dev"]) <= parse(s["sent"]) + timedelta(hours=12): continue
        elif any(o is not s and o.get("niche") == s.get("niche") and same_story(
                " ".join([s.get("topic", ""), s.get("title", "")]), o, need=3) for o in recent_sent):
            s["dup_of_sent"] = True; continue  # the AI gave a sent event a new key: never send it twice
        try:  # a fault in this check must never stop an alert: on any error the event goes on as before
            ev = dedupe.make(key, s.get("niche"), "update" if s.get("sent") else "event", s.get("one_line"), s.get("topic"),
                             s.get("one_line"), iso(NOW))
            if s.get("sent"):  # an UPDATE repeats nothing that went out as a follow-up in the last 24 h
                rep_ = any(NOW - parse(d_["at"]) < timedelta(hours=24) and (d_["key"] == key or dedupe.same_event(ev, d_))
                           for d_ in sd if d_.get("src") != "first")
            else:  # operator 2026-12-19: the same NTSB report came as a "new event" under new keys; same event + same news = sent
                rep_, _ = dedupe.find_dup(ev, sd, NOW, days=W.get("followup_dedupe_days", 7), strict=True)
                if rep_: s["dup_of_sent"] = True; s["dup_why"] = rep_
        except Exception as ex:
            print("dedupe check failed for", key, repr(ex)); rep_ = None
        if rep_: continue
        huge = s["size"] >= 9 or s.get("proven")
        need = 0 if s.get("proven") and s["size"] >= 8 else W.get("min_outlets_huge", 4) if huge \
            else W.get("min_outlets_8", 6) if s["size"] >= 8 else W.get("min_outlets", 8)
        gate = W.get("tg_min_pot", 72) if s["size"] < 9 else W.get("tg_min_pot_size9", 64)
        # operator 2026-12-16 («lower it»): in our niches size 8+ is enough, no potential floor (the backtest: a
        # 1.6M-view helicopter crash had potential 64 and would never have been sent)
        big_enough = s["size"] >= W.get("tg_size_gate", 99) or s.get("pot", 0) >= gate
        if big_enough and len(s["outlets"]) >= need:
            ready.append((key, s))
    ready.sort(key=lambda x: -x[1]["pot"])
    this_run = []  # the AI sometimes gives one event two keys in the same run: send it once
    for key, s in ready:
        upd = bool(s.get("sent"))
        if not upd and any(o.get("niche") == s.get("niche") and same_story(
                " ".join([s.get("topic", ""), s.get("title", "")]), o, need=3) for o in this_run):
            s["dup_of_sent"] = True; continue
        if upd:
            if n_upd() >= W.get("tg_daily_updates", 2): continue  # updates never take a first alert's place
        else:
            cap = W.get("daily_max_huge", 18) if s["pot"] >= 88 else W.get("daily_max", 14)
            if n_sent() >= cap:
                s["cap_skipped"] = iso(NOW)  # over today's cap: dropped, never sent stale tomorrow
                print("world: over daily cap, not sent:", key); continue
        text = world_text(s, n_sent() + 1, update=upd)
        if not send:
            print("WOULD SEND:\n" + re.sub(r"<[^>]+>", "", text) + "\n"); sent_today.append(key); continue
        if tg(text, preview=True):
            this_run.append(s)
            try:
                sd.append(dict(dedupe.make(key, s.get("niche"), "update" if upd else "event", s.get("one_line"), s.get("topic"),
                                           s.get("one_line"), iso(NOW)), src="update" if upd else "first"))
                save("sent_dev.json", sd)
            except Exception as ex: print("sent_dev save failed:", repr(ex))
            if upd: s["update_sent"] = iso(NOW)
            else:
                s["sent"] = iso(NOW)
                with open(STATE / "speed.jsonl", "a") as fh:  # first report -> radar -> Telegram, for the weekly check
                    fh.write(json.dumps({"key": key, "niche": s.get("niche"), "size": s.get("size"), "pot": s.get("pot"),
                                         "first": s.get("first"), "first_seen": s.get("first_seen"), "sent": s["sent"],
                                         "lag_h": round((NOW - parse(s["first"])).total_seconds() / 3600, 1)}) + "\n")
            sent_today.append(key)
            save("world_stories.json", stories); save_daily(day)  # at once: a crash later must never send it twice
    print(f"world: {len(pick)} groups judged, {len(merged)} events, {len(ready)} for Telegram, sent today {len(sent_today)}")
    stories = {k_: s for k_, s in stories.items() if NOW - parse(s["last_seen"]) < timedelta(days=5)}
    if send:
        save("world_stories.json", stories)
        save_daily(day)
    try:
        write_board(stories, out_dir=None if send else STATE / "board_preview")
    except Exception as ex:
        print("board failed:", repr(ex))
    if not send:
        for key, s in sorted(stories.items(), key=lambda x: -x[1].get("pot", 0))[:40]:
            y = s.get("ytc") or {}
            print(f'{s.get("pot",0):>3} s{s.get("size",0)} us{s.get("us",0)} v{s.get("visual",0)} {len(s["outlets"]):>3}o '
                  f'{"OK" if eligible(s) else "--"}{" dup" if s.get("dup_of_sent") else ""} {s.get("niche"):8} {s.get("topic")} [{s.get("visual_what","")}]'
                  + (f' | YT search: {y.get("n")} vids, best {k(y.get("best_vph",0))}/h' if y else ""))

def tg_niche_ok(niche, size):
    """Telegram goes only to the niches of the channels we run now (operator 2026-12-15: «we don't need that many news
    in that alert»); the board keeps every niche. Some niches need a bigger event (tg_niche_min_size)."""
    ok = W.get("tg_niches")
    if ok and niche not in ok: return False
    return size >= (W.get("tg_niche_min_size") or {}).get(niche, 0)

def eligible(s):
    """A real, fresh, peaceful event (crime and sports included; war, politics, markets never)."""
    if s.get("niche") in (W.get("drop_niches") or []): return False  # operator 2026-12-14: no crime, no sports
    return bool(s.get("event") and s.get("fresh") and not s.get("war")) and \
        not CONFLICT.search(" ".join([s.get("title", ""), s.get("topic", ""), s.get("one_line", "")]))

def potential(s):
    """0-100: how well a video on this would do on US YouTube today. Size first; then US, footage, proven demand."""
    p = s.get("size", 0) * 6 + {0: 0, 1: 7, 2: 15}.get(s.get("us", 0), 0) \
        + {0: 0, 1: 4, 2: 9, 3: 15}.get(s.get("visual", 0), 0)
    if s.get("proven"): p += 10
    y = s.get("ytc") or {}
    if y.get("best_vph", 0) >= 20000: p += 6
    ref = s.get("last_dev") or s.get("first")
    age_h = (NOW - parse(ref)).total_seconds() / 3600 if ref else 0
    p -= max(0, int((age_h - 18) / 12) * 4)  # older than 18 h: -4 per 12 h (a new development refreshes "first")
    return max(0, min(100, int(p)))

FOOTAGE = re.compile(r"\b(bodycam|body ?cam(era)? (video|footage)|cctv|dash ?cam|surveillance (video|footage)|doorbell (cam|video)|"
                     r"caught on (camera|video)|video shows|(raw|new|dramatic|drone|aerial|helicopter) (video|footage)|"
                     r"911 call|livestream)\b", re.I)

def yt_check(stories, day):
    """YouTube Data API search for the strongest events not checked yet (100 quota units each; at most
    world.yt_checks_per_day). Gives: how many videos already, the best views per hour, and whether footage exists.
    Lots of views and few videos = an open field for a fast channel."""
    if not os.environ.get("YOUTUBE_API_KEY"): return
    qday = NOW.astimezone(ZoneInfo("America/Los_Angeles")).date().isoformat()  # YouTube quota resets at Pacific midnight
    quota = load("yt_quota.json", {})
    if quota.get("day") != qday: quota = {"day": qday, "n": 0}
    left = W.get("yt_checks_per_day", 60) - quota["n"]
    todo = [(k_, s) for k_, s in stories.items() if eligible(s) and not s.get("sent") and s.get("pot", 0) >= W.get("yt_check_min_pot", 62)
            and (not s.get("ytc_at") or NOW - parse(s["ytc_at"]) > timedelta(hours=8))]
    todo.sort(key=lambda x: (bool(x[1].get("ytc_at")), -x[1]["pot"]))  # never-checked first
    for key, s in todo[: max(0, min(left, W.get("yt_checks_per_run", 6)))]:
        try:
            after = (parse(s["first"]) - timedelta(hours=12)).strftime("%Y-%m-%dT%H:%M:%SZ")
            q = s.get("topic") or s["title"]
            quota["n"] += 1; save("yt_quota.json", quota)
            res = yt("search", part="snippet", q=q, type="video", order="viewCount", maxResults=10,
                     publishedAfter=after, regionCode="US", relevanceLanguage="en")
            ids = [x["id"]["videoId"] for x in res.get("items", []) if x.get("id", {}).get("videoId")]
            vids = yt("videos", part="statistics,snippet", id=",".join(ids)).get("items", []) if ids else []
        except Exception as ex:
            print("yt check fail", type(ex).__name__, str(ex)[:120]); break  # quota or key trouble: stop this run
        rows = []
        for v in vids:
            sn = v["snippet"]
            if not same_story(sn["title"] + " " + sn.get("description", "")[:300], {"topic": s.get("topic"), "title": s["title"],
                                                                                      "headlines": [s.get("one_line", "")]}, need=2):
                continue
            h = max(0.5, (NOW - parse(sn["publishedAt"].replace("Z", "+00:00"))).total_seconds() / 3600)
            views = int(v["statistics"].get("viewCount", 0))
            rows.append({"title": sn["title"], "channel": sn["channelTitle"], "vid": v["id"], "views": views,
                         "vph": int(views / h), "hours": round(h, 1)})
        best = max(rows, key=lambda r: r["vph"], default=None)
        s["ytc"] = {"n": len(rows), "best_vph": best["vph"] if best else 0, "best": best,
                    "footage": any(FOOTAGE.search(r["title"]) and r["views"] >= 10000 for r in rows)}
        s["ytc_at"] = iso(NOW)
        if s["ytc"]["footage"]: s["visual"] = 3
        if best and best["vph"] >= 20000: s["proven"] = True
        if best and (not s.get("yt_best") or best["vph"] > s["yt_best"].get("vph", 0)):
            s["yt_best"] = dict(best, x=0)

# ---------- FOLLOW-UPS (operator 2026-12-14: «we need to track followups somehow - like reports») ----------
FOLLOW_WORDS = ('(report OR bodycam OR "body camera" OR "911 call" OR released OR footage OR charged OR arrested OR '
                'indicted OR verdict OR sentenced OR lawsuit OR NTSB OR cause OR identified OR "death toll" OR investigation)')

import dedupe  # one development of one event is sent once (2026-12-19)


def sent_devs():
    """Developments already sent to Telegram (first alerts, updates, follow-ups), newest last, 21 days. Built once
    from the watchlist's sent waves, so the rule knows the past from its first run."""
    sd = load("sent_dev.json", None)
    if sd is None:
        sd = []
        wl = load("followups.json", {})
        old = sorted([(w_["at"], k_, f, w_) for k_, f in wl.items() for w_ in f.get("waves", []) if w_.get("tg")],
                     key=lambda x: x[0])
        for at, k_, f, w_ in old:
            d = dedupe.make(k_, f.get("niche"), w_.get("kind"), w_.get("what"), f.get("topic"), f.get("one_line"), at)
            try: hit, _ = dedupe.find_dup(d, sd, parse(at))
            except Exception: hit = None
            if not hit: sd.append(dict(d, src="followup"))
        for k_, st in load("world_stories.json", {}).items():
            if st.get("sent"):
                sd.append(dict(dedupe.make(k_, st.get("niche"), "event", st.get("one_line"), st.get("topic"),
                                           st.get("one_line"), st["sent"]), src="first"))
        sd.sort(key=lambda d: d.get("at") or "")
    return [d for d in sd if d.get("at") and NOW - parse(d["at"]) < timedelta(days=21)]


FOLLOW = """You track follow-ups of big news events for US YouTube news channels. Today is {today}.
For each EVENT below you get fresh headlines (last 2 days) found by searching its name with follow-up words.
Decide for each event whether there is a REAL NEW DEVELOPMENT that would start a new wave of YouTube videos:
an official report (NTSB, police, coroner, fire marshal), bodycam / 911 / CCTV / court video released, an arrest,
charges, verdict or sentence, a new death toll, a lawsuit, the cause found, a new discovery, a recall, a reopening.
A headline that only retells the original event, or is about a DIFFERENT event, is NOT a development.

Return a JSON array, one object per event that HAS a new development (leave the others out):
{{"key": "...", "what": "one plain sentence: the new development with its key fact",
  "kind": "report|video|arrest|charges|verdict|toll|lawsuit|cause|other", "size": 0-10 how big this new wave is
  on YouTube, "headline": "the exact headline that shows it",
  "next": "the next expected development or ''", "next_date": "YYYY-MM-DD or ''"}}

EVENTS:
{events}"""

def followups(stories, day, send):
    """Watchlist (12 months) of every event that was sent or reached potential 70: each is searched again with
    follow-up words (young events every 6 h, older ones every 3 days, at most world.followup_checks_per_run per run).
    Gemini confirms real new developments; size 7+ goes to Telegram as 🔁 FOLLOW-UP; all go to the board."""
    wl = load("followups.json", {})
    recent_wl = {k_: dedupe.make(k_, f.get("niche"), "event", "", f.get("topic"), f.get("one_line"), f.get("added"))
                 for k_, f in wl.items() if NOW - parse(f["added"]) < timedelta(days=7)}
    for key, s in stories.items():
        if (s.get("sent") or s.get("pot", 0) >= W.get("followup_min_pot", 70)) and eligible(s):
            if key not in wl:  # 2026-12-19: one crash had 68 watch keys; a new name for a watched event is filed under it
                me = dedupe.make(key, s.get("niche"), "event", "", s.get("topic"), s.get("one_line"), iso(NOW))
                twin = next((k_ for k_, d_ in recent_wl.items() if dedupe.same_event(me, d_)), None)
                if twin:
                    wl[twin]["aka"] = sorted(set(wl[twin].get("aka", [])) | {key})[-60:]; continue
                recent_wl[key] = me
            f = wl.setdefault(key, {"topic": s.get("topic"), "niche": s.get("niche"), "first": s.get("first"),
                                    "added": iso(NOW), "last_check": None, "waves": []})
            f.update(topic=s.get("topic") or f["topic"], one_line=s.get("one_line", ""), link=s.get("link"))
            if s.get("next"): f["next"], f["next_date"] = s["next"], s.get("next_date", "")
    # operator 2026-12-16: every event we made a video about is watched for good (world.our_topics in config.yaml),
    # checked every 6 h, and a smaller new wave reaches Telegram (the Learjet NTSB prelim was missed on our own topic)
    for o in W.get("our_topics") or []:
        f = wl.setdefault(o["key"], {"topic": o["topic"], "niche": o["niche"], "first": o.get("first"),
                                     "added": iso(NOW), "last_check": None, "waves": []})
        f.update(ours=True, topic=o["topic"], niche=o["niche"], one_line=o.get("one_line", f.get("one_line", "")))
    wl = {k_: f for k_, f in wl.items() if f.get("ours") or NOW - parse(f["added"]) < timedelta(days=365)}
    def due(f):
        age = NOW - parse(f.get("first") or f["added"])
        gap = timedelta(hours=6) if age < timedelta(days=7) or f.get("ours") else timedelta(days=3)
        nd = f.get("next_date") or ""
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", nd) and abs((NOW.date() - datetime.fromisoformat(nd).date()).days) <= 2:
            gap = timedelta(hours=6)  # the expected report or hearing is around now: look often
        return not f.get("last_check") or NOW - parse(f["last_check"]) > gap
    todo = sorted([k_ for k_, f in wl.items() if due(f)], key=lambda k_: (not wl[k_].get("ours"), wl[k_].get("last_check") or ""))
    todo = todo[: W.get("followup_checks_per_run", 6) + W.get("our_checks_per_run", 4)]
    found = {}
    for key in todo:
        if past_deadline("follow-up searches"): break  # 2026-12-22: unchecked ones stay due for the next run
        f = wl[key]; f["last_check"] = iso(NOW)
        words = " ".join(w for w in re.findall(r"[A-Za-z0-9-]+", f["topic"] or "") if w.lower() not in WSTOP)[:80]
        if not words: continue
        try:
            r = requests.get(gn_url(f"{words} {FOLLOW_WORDS}", "2d"), headers=UA, timeout=25)
            if r.status_code != 200: print("followup search", r.status_code); break
            ents = feedparser.parse(r.content).entries
        except Exception as ex:
            print("followup search fail", ex); break
        time.sleep(1.5)
        seen_t = {w_["headline"] for w_ in f["waves"]}
        heads = []
        for en in ents[:25]:
            t = (en.get("title") or "").rsplit(" - ", 1)[0].strip()
            pt = en.get("published_parsed")
            if not t or t in seen_t or not pt: continue
            if datetime(*pt[:6], tzinfo=timezone.utc) < NOW - timedelta(hours=48): continue
            if not same_story(t, {"topic": f["topic"], "title": f.get("one_line", "")}, need=2): continue
            heads.append({"t": t, "link": en.get("link"), "src": (en.get("source") or {}).get("title", "")})
        if heads: found[key] = heads[:8]
    save("followups.json", wl)
    if not found: print(f"followups: {len(wl)} watched, {len(todo)} checked, nothing new"); return
    if past_deadline("follow-up AI"):  # 2026-12-22: the fresh headlines are found again next run (no wave was saved)
        for k_ in found: wl[k_]["last_check"] = None
        save("followups.json", wl); return
    ev = "\n".join(json.dumps({"key": k_, "event": wl[k_]["topic"], "what_happened": wl[k_].get("one_line", ""),
                               "first_report": (wl[k_].get("first") or "")[:10],
                               "fresh_headlines": [h["t"] + " (" + h["src"] + ")" for h in hs]}, ensure_ascii=False)
                   for k_, hs in found.items())
    try:
        res = gemini(FOLLOW.format(today=local_today(), events=ev), day)
    except AIError as ex:
        print("followup AI failed:", ex)
        for k_ in found: wl[k_]["last_check"] = None  # 2026-12-22: look again next run, not in 6 h / 3 days
        save("followups.json", wl); return
    sent_dev = sent_devs()
    for r in res if isinstance(res, list) else []:
        if not isinstance(r, dict) or r.get("key") not in found: continue
        f, hs = wl[r["key"]], found[r["key"]]
        h = next((x for x in hs if x["t"] == r.get("headline")), hs[0])
        try: size = max(0, min(10, int(float(r.get("size") or 0))))
        except (TypeError, ValueError): size = 0
        wave = {"at": iso(NOW), "what": str(r.get("what") or "")[:240], "kind": str(r.get("kind") or "other")[:12],
                "size": size, "headline": h["t"], "link": h["link"], "outlets": len({x["src"] for x in hs})}
        if CONFLICT.search(wave["what"] + " " + wave["headline"]): continue
        f["waves"] = (f["waves"] + [wave])[-12:]
        if r.get("next"): f["next"], f["next_date"] = str(r["next"])[:160], str(r.get("next_date") or "")[:10]
        st = stories.get(r["key"])
        if st is not None: st["last_dev"] = iso(NOW)
        # ONE development of ONE event is sent ONCE (operator 2026-12-19: the same NTSB report came 56 times in four
        # days, because the AI had given the Learjet crash 68 keys and each key sent its own follow-up). dedupe.py
        # compares with everything sent in the last days, whatever key it was sent under. A new KIND on a known
        # event (bodycam after a report, a lawsuit, a verdict) still goes through once (operator 2026-12-16).
        min_size = W.get("our_tg_size", 5) if f.get("ours") else W.get("followup_tg_size", 7)
        if not (size >= min_size and (f.get("ours") or tg_niche_ok(f.get("niche"), size))): continue
        dev = dedupe.make(r["key"], f.get("niche"), wave["kind"], wave["what"], f.get("topic"), f.get("one_line"), iso(NOW))
        why, _ = dedupe.find_dup(dev, sent_dev, NOW, days=W.get("followup_dedupe_days", 7))
        if why:
            wave["dup"] = why; print("followup not sent (already sent):", r["key"], "|", why); continue
        fu_today = sum(1 for d_ in sent_dev if d_.get("src") == "followup" and parse(d_["at"]).astimezone(TZ).date().isoformat() == local_today())
        if fu_today >= W.get("followup_daily_max", 6):
            wave["cap"] = True; print("followup not sent (daily cap):", r["key"]); continue
        if True:
            text = (f'{W.get("label", "🌍 WORLD")} · 🔁 FOLLOW-UP{" · ⭐ OUR VIDEO TOPIC" if f.get("ours") else ""} · {NICHE_ICON.get(f.get("niche"), "📰")} {e(f.get("niche"))} · {e(wave["kind"])} · size {size}/10\n'
                    f'<b>{e(f["topic"])}</b> (first report {dm(f.get("first") or f["added"])})\n{e(wave["what"])}\n'
                    f'<a href="{e(wave["link"])}">{e(wave["headline"])}</a>'
                    + (f'\n⏭ {e(f["next"])}' + (f' ({e(f["next_date"])})' if f.get("next_date") else "") if f.get("next") else ""))
            if not send: print("WOULD SEND FOLLOW-UP:\n" + re.sub(r"<[^>]+>", "", text) + "\n"); wave["tg"] = True
            elif tg(text, preview=True): wave["tg"] = iso(NOW)
            if wave.get("tg"):
                sent_dev.append(dict(dev, src="followup"))
                if send: save("sent_dev.json", sent_dev)  # at once: a crash later must never send it twice
    save("followups.json", wl)
    if send: save("sent_dev.json", sent_dev)  # also keeps the wordings learned from blocked repeats
    print(f"followups: {len(wl)} watched, {len(todo)} checked, {len(found)} with fresh headlines")

def followup_md():
    wl = load("followups.json", {})
    new = sorted([(f, w_) for f in wl.values() for w_ in f.get("waves", []) if NOW - parse(w_["at"]) < timedelta(days=3)],
                 key=lambda x: x[1]["at"], reverse=True)
    coming = sorted([f for f in wl.values() if re.fullmatch(r"\d{4}-\d{2}-\d{2}", f.get("next_date") or "")
                     and datetime.fromisoformat(f["next_date"]).date() >= NOW.date() - timedelta(days=2)],
                    key=lambda f: f["next_date"])
    L = [f"\n## 🔁 FOLLOW-UPS (last 3 days) — {len(wl)} events watched for 12 months"]
    L += [f'- **{w_["size"]}** {NICHE_ICON.get(f.get("niche"), "")} **{f["topic"]}** — {w_["kind"]}: {w_["what"]} · [news]({w_["link"]})'
          for f, w_ in new[:25]] or ["- nothing new yet"]
    L += ["\n## 📅 COMING UP (expected next developments)"]
    L += [f'- {f["next_date"]} · {NICHE_ICON.get(f.get("niche"), "")} **{f["topic"]}** — {f.get("next", "")}' for f in coming[:30]] or ["- none dated yet"]
    return "\n".join(L)

BOARD_NICHES = ["CRIME", "WEATHER", "DISASTER", "FLIGHT", "ROAD", "RAIL", "BOAT", "ENG", "SPACE", "SPORTS", "CELEB",
                "VIRAL", "ANIMALS", "SURVIVAL", "MYSTERY", "TECH", "HEALTH", "MONEY", "SCIENCE", "MILITARY", "OTHER"]

def board_row(s):
    y, yc = s.get("yt_best") or {}, s.get("ytc") or {}
    d = {"topic": s.get("topic"), "pot": s.get("pot", 0), "size": s.get("size", 0), "us": s.get("us", 0),
         "visual": s.get("visual", 0), "visual_what": s.get("visual_what", ""), "angle": s.get("angle", ""),
         "one_line": s.get("one_line", ""), "next": s.get("next", ""), "link": s.get("link"), "title": s.get("title"),
         "outlets": len(s.get("outlets", [])), "first_report": s.get("first"), "sent_to_telegram": s.get("sent"),
         "youtube_videos_found": yc.get("n"), "youtube_best": {k_: y.get(k_) for k_ in ("channel", "title", "views", "hours", "vid")} if y else None,
         "google_searches": s.get("trend_traffic") or None}
    d["open_field"] = bool(yc) and yc.get("n", 0) <= 3 and s.get("pot", 0) >= 70  # big story, few videos yet
    return d

def write_board(stories, out_dir=None):
    """The per-niche feed for the channels (every niche, ranked by YouTube potential): board/board.json for the
    pipeline, board/README.md + board/<NICHE>.md to read on a phone. Events of the last 48 h, potential 40+."""
    out = Path(out_dir) if out_dir else ROOT / "board"
    out.mkdir(parents=True, exist_ok=True)
    rows = {}
    for key, s in stories.items():
        if not eligible(s) or s.get("pot", 0) < W.get("board_min_pot", 40): continue
        if len(s.get("outlets", [])) < 2 and not (s.get("proven") and s.get("size", 0) >= 7): continue  # news must back it
        if NOW - parse(s.get("first") or s["first_seen"]) > timedelta(hours=48): continue
        n = s.get("niche") if s.get("niche") in BOARD_NICHES else "OTHER"
        rows.setdefault(n, []).append(dict(board_row(s), key=key))
    for n in rows: rows[n].sort(key=lambda r: -r["pot"])
    loc = NOW.astimezone(TZ)
    (out / "board.json").write_text(json.dumps({"updated": iso(NOW), "niches": rows}, indent=1, ensure_ascii=False))
    def md(r):
        flags = ("🇺🇸 " if r["us"] == 2 else "") + ("🎥 " if r["visual"] == 3 else "📹 " if r["visual"] == 2 else "") \
            + ("🟢 open field " if r["open_field"] else "") + ("📨 sent " if r["sent_to_telegram"] else "")
        yb = r["youtube_best"]
        ytl = f' · YT best: {yb["channel"]} {k(yb["views"] or 0)} in {yb["hours"]:g}h' if yb else ""
        return (f'- **{r["pot"]}** {flags}**{r["topic"]}** — {r["one_line"]}\n'
                f'  - Angle: {r["angle"] or "-"} · Show: {r["visual_what"] or "-"}' + (f' · Next: {r["next"]}' if r["next"] else "") + "\n"
                f'  - {r["outlets"]} outlets · first report {ago(parse(r["first_report"]))}{ytl} · [news]({r["link"]})')
    head = f'# News board — {loc.strftime("%a %d %b %H:%M")} Vilnius\n\nYouTube potential 0-100 (size, 🇺🇸 US, 🎥 raw footage / 📹 news video, proven demand). 🟢 open field = big story, few YouTube videos yet. Updated every 30 min.\n'
    summary = [head]
    for n in BOARD_NICHES:
        if n not in rows: continue
        summary.append(f'\n## {NICHE_ICON.get(n, "")} {n} ({len(rows[n])}) — [all]({n}.md)\n' + "\n".join(md(r) for r in rows[n][:5]))
        (out / f"{n}.md").write_text(head + f"\n## {n}\n" + "\n".join(md(r) for r in rows[n]) + "\n")
    for f in out.glob("*.md"):
        if f.stem not in rows and f.stem != "README": f.unlink()
    summary.insert(1, followup_md())
    (out / "README.md").write_text("\n".join(summary) + "\n")

if __name__ == "__main__":
    mode = sys.argv[1] if len(sys.argv) > 1 else "alerts"
    if mode == "alerts":
        run_alerts()
        try: run_world()
        except Exception as ex:
            import traceback; traceback.print_exc(); print("world failed:", repr(ex))
    elif mode == "world": run_world(send="--send" in sys.argv, force=True)
    elif mode == "morning":
        loc = NOW.astimezone(TZ)
        hh, mm = map(int, CFG["morning_time"].split(":"))
        # cron fires at two UTC times to cover summer/winter time; only the one near 08:45 local sends
        forced = "--force" in sys.argv or os.environ.get("GITHUB_EVENT_NAME") == "workflow_dispatch"
        if forced or loc.replace(hour=hh, minute=mm) - timedelta(minutes=20) <= loc < loc.replace(hour=hh, minute=mm) + timedelta(hours=3):
            run_morning(force=forced)
        else: print("not morning in Vilnius yet:", loc)
    elif mode == "preview": run_morning(send="--send" in sys.argv)
    elif mode == "init": run_init()
    elif mode == "test": run_test()
    if DEAD:
        print("::error::refused key(s):", ", ".join(sorted(DEAD)), "- update them in the repo: Settings > Secrets")
        sys.exit(1)

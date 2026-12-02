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

ROOT = Path(__file__).resolve().parent
CFG = yaml.safe_load((ROOT / "config.yaml").read_text())
STATE = ROOT / "state"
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
                      r"kyiv|zelensky|putin)\b", re.I)
US_WORDS = re.compile(r"\b(coast guard|uscg|ntsb|carnival|royal caribbean|norwegian cruise|florida|texas|louisiana|"
                      r"new orleans|mississippi|alaska|hawaii|california|new york|baltimore|miami|galveston|"
                      r"seattle|u\.s\.|us\b|american|ohio river|great lakes|chesapeake|puget|gulf of america)", re.I)
ACCIDENT = re.compile(r"\b(collision|collides|capsiz\w*|sank|sinks|sinking|aground|grounded|fire|explosion|"
                      r"man overboard|missing|rescued|stranded|allision|bridge strike|lost power|adrift)\b", re.I)

# ---------- fetching ----------
def gn_url(q, window):
    return CFG["google_news"].format(q=urllib.parse.quote_plus(q), w=window)

def hot_queries():
    hot = load("hot_stories.json", {})
    names = []
    for _, h in sorted(hot.items(), key=lambda x: x[1].get("last_seen", ""), reverse=True):
        names += [n for n in h.get("names", []) if n not in names]
    names = names[:30]
    ctx = "(ship OR yacht OR boat OR vessel OR ferry OR cruise OR wreck OR captain OR crew OR sank OR sea)"
    return ["(" + " OR ".join(f'"{n}"' for n in names[i:i + 5]) + ") " + ctx for i in range(0, len(names), 5)]

def fetch(window="1d", extra=()):
    srcs = [(None, gn_url(q, window)) for q in list(CFG["queries"]) + hot_queries() + list(extra)]
    srcs += [(name, url) for name, url in CFG["feeds"].items()]
    items, seen_ids = [], set()
    for name, url in srcs:
        try:
            f = feedparser.parse(requests.get(url, headers=UA, timeout=25).content)
        except Exception as ex:
            print("feed fail", url, ex); continue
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
            pub = datetime(*t[:6], tzinfo=timezone.utc) if t else NOW
            i = hid(title)
            if not title or i in seen_ids: continue
            seen_ids.add(i)
            summ = re.sub(r"<[^>]+>|\s+", " ", en.get("summary") or "").strip()[:220] if name else ""
            items.append({"id": i, "title": title, "link": en.get("link"), "source": src,
                          "published": iso(pub), "summary": summ})
    return items

def prefilter(items, max_age_h):
    out = []
    for it in items:
        if NOW - parse(it["published"]) > timedelta(hours=max_age_h): continue
        if NOISE.search(it["title"]): continue
        out.append(it)
    return out

# ---------- Gemini ----------
class AIError(Exception): pass

def gemini(prompt, day):
    if day["ai_calls"] >= CFG["gemini_max_calls_per_day"]: raise AIError("daily AI budget used")
    key = os.environ.get("GEMINI_API_KEY")
    if not key: raise AIError("no GEMINI_API_KEY")
    body = {"contents": [{"parts": [{"text": prompt}]}],
            "generationConfig": {"responseMimeType": "application/json", "temperature": 0.2}}
    last = None
    for model in CFG["gemini_models"]:
        for attempt in range(3):
            day["ai_calls"] += 1
            try:
                r = requests.post(f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
                                  headers={"x-goog-api-key": key}, json=body, timeout=120)
                if r.status_code == 429 or r.status_code >= 500:
                    last = f"{model} HTTP {r.status_code}"; time.sleep(8 * (attempt + 1)); continue
                if r.status_code != 200:
                    last = f"{model} HTTP {r.status_code}: {r.text[:200]}"; break
                txt = "".join(p.get("text", "") for p in r.json()["candidates"][0]["content"]["parts"])
                txt = re.sub(r"^```(json)?|```$", "", txt.strip()).strip()
                return json.loads(txt)
            except (requests.RequestException, KeyError, ValueError) as ex:
                last = f"{model}: {ex}"; time.sleep(4)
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
- "names": ship names and people central to the story (max 4)
- "score": 0-100 value for the channel: US connection, drama, famous name (Titanic, Concordia, Carnival,
  SS United States...), visual footage likely, novelty, follow-up to a hot story. Routine industry news < 30.
- "one_line": one plain sentence: what happened

KNOWN STORIES (key: topic):
{known}

ITEMS:
{items}

Return only a JSON array."""

def classify(items, day):
    stories, hot = load("stories.json", {}), load("hot_stories.json", {})
    known = {**{k_: v.get("topic", "") for k_, v in hot.items()}, **{k_: v["topic"] for k_, v in stories.items()}}
    known_txt = "\n".join(f"{k_}: {v}" for k_, v in list(known.items())[-150:]) or "(none)"
    out = {}
    for i in range(0, len(items), 30):
        batch = items[i:i + 30]
        lines = "\n".join(json.dumps({"id": it["id"], "title": it["title"], "source": it["source"],
                                      "summary": it["summary"]}, ensure_ascii=False) for it in batch)
        res = gemini(CLASSIFY.format(today=local_today(), known=known_txt, items=lines), day)
        for r in res if isinstance(res, list) else []:
            if isinstance(r, dict) and r.get("id"): out[r["id"]] = r
        if i + 30 < len(items): time.sleep(4)
    return out

def hot_match(it, c):
    hot = load("hot_stories.json", {})
    if c.get("story_key") in hot: return c["story_key"]
    t = it["title"].lower()
    for key, h in hot.items():
        if any(n.lower() in t for n in h.get("names", []) if len(n) > 3): return key
    return None

# ---------- Telegram ----------
def tg(text, preview=False):
    tok, chat = os.environ.get("TELEGRAM_TOKEN"), os.environ.get("TELEGRAM_CHAT_ID")
    if not tok or not chat:
        print("[no telegram env] would send:\n" + text); return
    r = requests.post(f"https://api.telegram.org/bot{tok}/sendMessage", timeout=30,
                      data={"chat_id": chat, "text": text, "parse_mode": "HTML",
                            "disable_web_page_preview": "false" if preview else "true"})
    if r.status_code != 200: print("telegram error", r.status_code, r.text[:200])

def alert_text(it, c, kind, unchecked=False):
    head = {"update": "🔥 UPDATE", "us": "🇺🇸🚨 US BREAKING", "world": "🌍🚨 WORLD BREAKING"}[kind]
    topic = c.get("topic") or "Breaking"
    lines = [f"{LABEL} · {e(topic)}", head, f'<b><a href="{e(it["link"])}">{e(it["title"])}</a></b>']
    if c.get("one_line"): lines.append(e(c["one_line"]))
    lines.append(f"{e(it['source'])} · {ago(parse(it['published']))}")
    if unchecked: lines.append("⚠️ unchecked (AI was down)")
    return "\n".join(lines)

# ---------- state updates ----------
def remember(it, c, hot_key):
    stories = load("stories.json", {})
    key = c["story_key"]
    s = stories.setdefault(key, {"topic": c.get("topic", key), "title": it["title"], "link": it["link"],
                                 "one_line": c.get("one_line", ""), "score": 0, "first_seen": iso(NOW),
                                 "sources": [], "names": [], "us": False, "breaking": False,
                                 "alerted": None, "big_sent": False, "headlines": []})
    if c["score"] > s["score"]:
        s.update(score=c["score"], title=it["title"], link=it["link"], one_line=c.get("one_line", s["one_line"]))
    s["last_seen"] = iso(NOW)
    s["us"] |= bool(c.get("us_related")); s["breaking"] |= bool(c.get("breaking"))
    s["hot"] = hot_key
    if it["source"] not in s["sources"]: s["sources"].append(it["source"])
    s.setdefault("recent", []).append({"source": it["source"], "published": it["published"],
                                       "trade": it["source"] in CFG["feeds"]})
    s["recent"] = [r for r in s["recent"] if NOW - parse(r["published"]) < timedelta(hours=12)][-20:]
    s["names"] = list(dict.fromkeys(s["names"] + (c.get("names") or [])))[:6]
    s["headlines"] = (s["headlines"] + [it["title"]])[-6:]
    stories[key] = s
    save("stories.json", stories)
    if c["score"] >= CFG["hot_min_score"]:
        hot = load("hot_stories.json", {})
        h = hot.setdefault(hot_key or key, {"topic": c.get("topic", key), "names": [], "added": iso(NOW)})
        h["names"] = list(dict.fromkeys(h["names"] + (c.get("names") or [])))[:8]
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
def run_alerts():
    day = daily()
    seen = load("seen.json", {})
    pending = load("pending.json", [])  # items the AI could not check yet
    fresh = [it for it in prefilter(fetch(), CFG["max_age_hours"]) if it["id"] not in seen]
    todo = {it["id"]: it for it in pending + fresh}.values()
    todo = [it for it in todo if NOW - parse(it["published"]) < timedelta(hours=CFG["max_age_hours"])]
    print(f"new items: {len(fresh)}, to classify: {len(todo)}")
    if not todo:
        save_daily(day); prune(); maybe_morning_fallback(); return
    for it in todo:
        if CONFLICT.search(it["title"] + " " + it["summary"]):
            day["blocked"].append({"title": it["title"], "reason": "conflict word (safety layer)", "conf": 100})
            seen[it["id"]] = iso(NOW)
    todo = [it for it in todo if it["id"] not in seen]
    last_ai = load("last_ai.json", {}).get("at")
    urgent = any(ACCIDENT.search(it["title"]) for it in todo)
    if not urgent and len(todo) < 30 and last_ai and NOW - parse(last_ai) < timedelta(minutes=30):
        print("nothing urgent; AI waits"); save("pending.json", todo); save("seen.json", seen); save_daily(day); return
    save("last_ai.json", {"at": iso(NOW)})
    try:
        cls = classify(todo, day)
        pending = [it for it in todo if it["id"] not in cls]  # AI skipped them: retry next run
    except AIError as ex:
        print("AI failed:", ex)
        fallback_sent = set(day.setdefault("fallback_sent", []))
        for it in todo:  # strict fallback: clear US accidents only
            txt = it["title"]
            if it["id"] in fallback_sent or not (US_WORDS.search(txt) and ACCIDENT.search(txt)): continue
            tg(alert_text(it, {"topic": "Unchecked alert"}, "us", unchecked=True), preview=True)
            fallback_sent.add(it["id"])
        day["fallback_sent"] = sorted(fallback_sent)
        save("pending.json", todo[-200:]); save("seen.json", seen); save_daily(day)
        return
    for it in todo:
        c = cls.get(it["id"])
        if not c: continue
        seen[it["id"]] = iso(NOW)
        c["score"] = int(c.get("score") or 0)
        if c.get("war_related"):
            day["blocked"].append({"title": it["title"], "reason": c.get("war_reason", ""),
                                   "conf": c.get("war_conf", 50)}); continue
        hot_key = hot_match(it, c)
        if hot_key: c["score"] = min(100, c["score"] + 10)
        c["story_key"] = c.get("story_key") or it["id"]
        s = remember(it, c, hot_key)
        day["items"].append({"title": it["title"], "story": c["story_key"], "score": c["score"],
                             "breaking": c.get("breaking"), "us": c.get("us_related")})
        if c.get("politics_only") or it["id"] in day.get("fallback_sent", []): continue
        stories = load("stories.json", {})
        recently = s["alerted"] and NOW - parse(s["alerted"]) < timedelta(days=3)
        # Google News sometimes re-dates old articles: alert only when a trade site or 2+ outlets report it now
        rec = s.get("recent", [])
        confirmed = any(r["trade"] for r in rec) or len({r["source"] for r in rec}) >= 2
        if s["breaking"] and s["score"] >= CFG["alert"]["min_score"] and not recently and confirmed:
            kind = "update" if hot_key else "us" if s["us"] else "world"
            tg(alert_text(it, c, kind), preview=True)
            s["alerted"] = iso(NOW)
            day["alerts"].append({"title": it["title"], "link": it["link"], "story": c["story_key"],
                                  "topic": c.get("topic"), "time": iso(NOW)})
        elif s["alerted"] and not s["big_sent"] and len(s["sources"]) >= CFG["alert"]["big_sources"]:
            tg(f'{LABEL} · {e(s["topic"])}\n🔥🔥 BIG — now {len(s["sources"])} sources · <a href="{e(s["link"])}">open</a>')
            s["big_sent"] = True
        stories[c["story_key"]] = s
        save("stories.json", stories)
    save("pending.json", pending); save("seen.json", seen); save_daily(day); prune()
    maybe_morning_fallback()

def maybe_morning_fallback():
    """GitHub cron can be late or skipped: the alerts run sends the morning message if it is still missing."""
    loc = NOW.astimezone(TZ)
    hh, mm = map(int, CFG["morning_time"].split(":"))
    start = loc.replace(hour=hh, minute=mm, second=0, microsecond=0)
    if start + timedelta(minutes=20) <= loc < start + timedelta(hours=3) and not daily()["morning_sent"]:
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

def yt_line(query, day):
    if not os.environ.get("YOUTUBE_API_KEY") or day["yt_searches"] >= CFG["youtube_max_searches_per_day"]:
        return "▶ (YouTube check skipped)"
    try:
        day["yt_searches"] += 1
        res = yt("search", part="id", q=query, type="video", order="relevance", maxResults=10,
                 publishedAfter=iso(NOW - timedelta(hours=72)).replace("+00:00", "Z"), relevanceLanguage="en")
        ids = [x["id"]["videoId"] for x in res.get("items", [])]
        if not ids: return "▶ No videos yet — open field"
        v = max(yt("videos", part="statistics,snippet", id=",".join(ids))["items"],
                key=lambda x: int(x["statistics"].get("viewCount", 0)))
        views = int(v["statistics"].get("viewCount", 0))
        if views < 5000: return "▶ No big videos yet — open field"
        hrs = max(1, int((NOW - parse(v["snippet"]["publishedAt"].replace("Z", "+00:00"))).total_seconds() // 3600))
        cache = load("yt_channels.json", {})
        med, subs = channel_median(v["snippet"]["channelId"], cache)
        save("yt_channels.json", cache)
        out = f" · ×{views / med:.0f} outlier" if med and views / med >= 1.5 else ""
        return f"▶ {k(views)} views in {hrs}h · {e(v['snippet']['channelTitle'])} ({k(subs)}){out}"
    except Exception as ex:
        print("youtube error", ex); return "▶ (YouTube check failed)"

# ---------- morning ----------
RANK = """You pick today's video topics for a US YouTube channel about maritime news. Today is {today}.
The channel posts 1 video a day and often makes 2-4 videos in a row on one big story.

CANDIDATE STORIES (from the last 7 days; "eff" = score minus 10 per day since the last new development):
{cands}

THE CHANNEL'S RECENT UPLOADS (newest first):
{uploads}

Rules:
- Pick at most 3, best first. Rank old and new together by eff and real value. Never push weak news just because
  it is new. If nothing is strong (eff below about 50), pick fewer.
- label: "NEW" (first seen in the last 24 h), "UPDATE" (older or hot story with a new development),
  "STILL BEST" (older story that still beats today's news, nothing new), "SERIES" (the channel already posted on it).
- posted: how many of the channel's uploads cover this story (0 if none). If posted > 0, the angle MUST be new
  (new facts, backstory, investigation, what happens next, a similar past disaster). If no new angle is left, skip it.
- why: one short line. angle: one short line. yt_query: 3-6 words to search YouTube for this story.
- also: up to 3 other notable stories, each one short line (max 12 words), not war, not the picks.

Return JSON: {{"picks":[{{"key":"...","label":"...","posted":0,"why":"...","angle":"...","yt_query":"..."}}],
"also":["..."]}}"""

def run_morning(send=True, force=False):
    day = daily()
    if send and day["morning_sent"] and not force: print("morning already sent"); return
    stories = load("stories.json", {})
    cands = []
    for key, s in stories.items():
        days_quiet = (NOW - parse(s["last_seen"])).total_seconds() / 86400
        s["eff"] = round(s["score"] - 10 * max(0, days_quiet - 0.5))
        if s["eff"] >= 35: cands.append((key, s))
    cands = sorted(cands, key=lambda x: -x[1]["eff"])[:14]
    up = feedparser.parse(requests.get(f"https://www.youtube.com/feeds/videos.xml?channel_id={CFG['my_channel_id']}",
                                       headers=UA, timeout=25).content).entries[:15]
    uploads = "\n".join(f"- {x.title} ({x.get('published', '')[:10]})" for x in up) or "(none)"
    picks, also = [], []
    if cands:
        ctext = "\n".join(json.dumps({"key": key, "topic": s["topic"], "title": s["title"], "one_line": s["one_line"],
                                      "score": s["score"], "eff": s["eff"], "first_seen": s["first_seen"][:10],
                                      "last_new": s["last_seen"][:16], "sources": len(s["sources"]),
                                      "hot": bool(s.get("hot")), "headlines": s["headlines"][-4:]},
                                     ensure_ascii=False) for key, s in cands)
        try:
            r = gemini(RANK.format(today=local_today(), cands=ctext, uploads=uploads), day)
            picks = [p for p in r.get("picks", []) if p.get("key") in stories][:3]
            also = r.get("also", [])[:3]
        except AIError as ex:
            print("AI rank failed:", ex)
            picks = [{"key": key, "label": "", "why": "", "angle": "", "yt_query": s["topic"]} for key, s in cands[:3]]
    loc = NOW.astimezone(TZ)
    L = [f"{LABEL} · ☀️ Morning — {loc.strftime('%a')} {loc.day} {loc.strftime('%b')}", ""]
    if picks:
        L.append("🎯 <b>TODAY'S PICKS</b>")
        for n, p in enumerate(picks, 1):
            s = stories[p["key"]]
            lab = p.get("label", "")
            if lab == "STILL BEST": lab += f" — since {parse(s['first_seen']).astimezone(TZ).strftime('%-d %b')}"
            if p.get("posted"): lab += f" · you posted {p['posted']}"
            L.append(f'{n}. <b><a href="{e(s["link"])}">{e(s["title"])}</a></b>  [{e(lab)}]')
            if p.get("why") or p.get("angle"): L.append(f"   Why: {e(p.get('why'))}   Angle: {e(p.get('angle'))}")
            L.append("   " + yt_line(p.get("yt_query") or s["topic"], day))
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
        border = sorted(week, key=lambda b: b.get("conf", 50))[:2]
        L.append(f"🔎 Filter check: blocked {len(week)} as war this week. Most borderline: "
                 + (" · ".join(e(b["title"][:70]) for b in border) or "none"))
    text = "\n".join(L)
    if send:
        tg(text); day["morning_sent"] = True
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
        hk = c.get("story_key") in hot or any(n.lower() in it["title"].lower() for h in hot.values() for n in h["names"])
        if hk: sc = min(100, sc + 10)
        if CONFLICT.search(it["title"] + " " + it["summary"]) or c.get("war_related"): route = "blocked"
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

if __name__ == "__main__":
    mode = sys.argv[1] if len(sys.argv) > 1 else "alerts"
    if mode == "alerts": run_alerts()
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

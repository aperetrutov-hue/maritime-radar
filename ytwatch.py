#!/usr/bin/env python3
"""Competitor watch: which maritime videos are going viral on YouTube right now?

Runs after radar.py alerts, about once an hour. For every channel in config `watch_channels` it reads the newest
uploads, compares their views with that channel's normal (median) video, and when one is an outlier it:
  - asks Gemini which real story it is about (and blocks war/politics),
  - puts the story into the 7-day ranking and the 12-month hot memory (so follow-ups are tracked),
  - if our news searches had missed that story, saves a new generic search so the same kind is caught next time,
  - sends one "📺 VIRAL ON YOUTUBE" alert only for very big ones.
Costs about 150-400 free YouTube quota units a day (limit 10,000). No search.list here.
"""
import re, statistics, sys
from datetime import timedelta

import feedparser, requests

import radar as R
from radar import CFG, NOW, load, save, iso, parse, e, k

W = CFG.get("watch", {})
MIN_VIEWS = W.get("min_views", 20000)

def dur(s):
    m = re.match(r"PT(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?", s or "")
    h, mi, se = (int(x or 0) for x in m.groups()) if m else (0, 0, 0)
    return h * 3600 + mi * 60 + se

def txt(x): return (" ".join(map(str, x)) if isinstance(x, list) else str(x or "")).strip()

def chunks(xs, n): return [xs[i:i + n] for i in range(0, len(xs), n)]

def video_stats(ids):
    out = {}
    for ch in chunks(ids, 50):
        for v in R.yt("videos", part="snippet,statistics,contentDetails", id=",".join(ch)).get("items", []):
            out[v["id"]] = {"title": v["snippet"]["title"], "channel_id": v["snippet"]["channelId"],
                            "channel": v["snippet"]["channelTitle"], "published": v["snippet"]["publishedAt"].replace("Z", "+00:00"),
                            "views": int(v["statistics"].get("viewCount", 0)), "seconds": dur(v["contentDetails"].get("duration")),
                            "desc": (v["snippet"].get("description") or "")[:300].replace("\n", " ")}
    return out

RSS = {"ok": 0, "fail": 0}

def uploads(cid, n):
    """Newest video ids of a channel: free RSS first, API (1 unit) if RSS fails.
    2026-12-22: RSS is skipped when radar's probe found it down (R.rss_down) or the first 5 tries here all failed,
    and a try waits 8 s at most (the 503 outage cost 20 s per channel)."""
    if n <= 15 and not R.rss_down() and not (RSS["fail"] >= 5 and not RSS["ok"]):
        try:
            r = requests.get(f"https://www.youtube.com/feeds/videos.xml?channel_id={cid}", headers=R.UA, timeout=8)
            ids = [x.get("yt_videoid") for x in feedparser.parse(r.content).entries if x.get("yt_videoid")] if r.status_code == 200 else []
            if ids: RSS["ok"] += 1; return ids
        except requests.RequestException:
            pass
        RSS["fail"] += 1
    items = R.yt("playlistItems", part="contentDetails", playlistId="UU" + cid[2:], maxResults=min(n, 50)).get("items", [])
    return [x["contentDetails"]["videoId"] for x in items]

def median_views(cid, cache):
    """Normal views of a long video on this channel (videos 3+ days old), cached 7 days."""
    c = cache.get(cid)
    if c and NOW - parse(c["at"]) < timedelta(days=7): return c["median"]
    st = video_stats(uploads(cid, 30))
    views = [v["views"] for v in st.values() if v["seconds"] >= 120 and NOW - parse(v["published"]) > timedelta(days=3)]
    med = statistics.median(views) if len(views) >= 4 else 0
    cache[cid] = {"median": med, "at": iso(NOW)}
    return med

def is_viral(v):
    """Outlier for its own channel, and big enough to matter."""
    if v["views"] < MIN_VIEWS or not v.get("median"): return False
    return v["ratio"] >= W.get("ratio", 2.5) or (v["hours"] <= 36 and v["ratio"] >= W.get("ratio_fast", 1.3))

MAP = """You help a US YouTube channel about maritime news and stories (ships, cruise ships, boats, superyachts,
shipwrecks, ocean incidents). Today is {today}. These competitor videos are getting far more views than normal.
For each video work out the REAL story it is about and return one JSON object:
- "id": the video id as given
- "story_key": stable short kebab-case name of the real story/event. Reuse a key from KNOWN STORIES only when it is
  truly the same event. Videos about the same event MUST share one key.
- "topic": 2-6 plain words naming the story
- "names": ship names and people central to it (exact spelling, max 4; empty if none)
- "kind": "fresh_news" (event in the last ~7 days), "follow_up" (new development on an older event),
  "past_story" (retelling of an old event), or "evergreen" (how-to, lists, buying advice, no specific event)
- "war_or_politics": true if tied in any way to an ongoing war/armed conflict, military strikes, sanctions,
  "shadow fleet", or it is only politics. Otherwise false.
- "maritime": false if the video is not about ships/boats/sea at all
- "one_line": one plain sentence: what the story is
- "search_terms": 3-6 distinctive words that would find news articles about this exact event
  (e.g. "French navy narco sub Martinique"). Empty for evergreen videos.
- "news_query": ONE generic Google News search that would catch fresh events of this same TYPE early. No ship,
  person or place names. Use OR groups, like: ("narco sub" OR "semi-submersible") (navy OR "coast guard")
  (seized OR intercepted). Return "" if the video is evergreen OR if one of the EXISTING SEARCHES below already
  covers this type of event.

EXISTING SEARCHES:
{searches}

KNOWN STORIES (key: topic):
{known}

VIDEOS:
{videos}

Return only a JSON array."""

def run(force=False):
    try: _run(force)
    except Exception as ex:  # the watch is a helper: a failure here must never stop the news alerts
        import traceback; traceback.print_exc(); print("ytwatch failed:", repr(ex))

def _run(force=False):
    chans = CFG.get("watch_channels") or []
    if not chans or not R.os.environ.get("YOUTUBE_API_KEY"): print("ytwatch: no channels or no key"); return
    st = load("ytwatch.json", {"last": None, "videos": {}})
    if not force and st["last"] and NOW - parse(st["last"]) < timedelta(minutes=W.get("every_minutes", 55)):
        print("ytwatch: not due"); return
    if R.past_deadline("ytwatch"): return  # 2026-12-22: the job's time is used; the next run does it (not marked as done)
    st["last"] = iso(NOW)
    save("ytwatch.json", st)  # mark the hour as used first, so a crash cannot make it retry every 10 minutes
    day = R.daily()
    cache = load("yt_medians.json", {})
    ids = []
    for c in chans:
        try: ids += uploads(c["id"], 15)
        except Exception as ex: print("ytwatch: uploads fail", c.get("name"), ex)
    ids = list(dict.fromkeys(ids + list(st["videos"])))
    try: stats = video_stats(ids)
    except Exception as ex: print("ytwatch: stats fail", ex); save("ytwatch.json", st); return
    watch_ids = {c["id"] for c in chans}
    for vid, v in stats.items():
        age = NOW - parse(v["published"])
        if v["seconds"] < 120 or age > timedelta(days=W.get("max_age_days", 7)) or v["channel_id"] not in watch_ids:
            if vid in st["videos"] and age > timedelta(days=10): st["videos"].pop(vid)
            if vid not in st["videos"]: continue
        try: med = median_views(v["channel_id"], cache)
        except Exception as ex: print("ytwatch: median fail", v["channel"], ex); med = 0
        rec = st["videos"].setdefault(vid, {"first": iso(NOW)})
        rec.update(title=v["title"], channel=v["channel"], published=v["published"], views=v["views"], median=med,
                   hours=max(1, int(age.total_seconds() // 3600)), ratio=round(v["views"] / med, 1) if med else 0,
                   desc=v["desc"])
        rec["viral"] = bool(rec.get("viral")) or is_viral(rec)
    save("yt_medians.json", cache)
    new = {vid: r for vid, r in st["videos"].items() if r["viral"] and "story" not in r}
    print(f"ytwatch: {len(stats)} videos checked, {sum(1 for r in st['videos'].values() if r['viral'])} viral, {len(new)} new")
    if new:
        stories, hot = load("stories.json", {}), load("hot_stories.json", {})
        known = R.known_stories(170)
        vtxt = "\n".join(R.json.dumps({"id": vid, "title": r["title"], "channel": r["channel"], "description": r["desc"]},
                                      ensure_ascii=False) for vid, r in list(new.items())[:25])
        try:
            res = R.gemini(MAP.format(today=R.local_today(), videos=vtxt,
                                      searches="\n".join(list(CFG["queries"]) + list(load("learned_queries.json", {}))),
                                      known="\n".join(f"{a}: {b}" for a, b in known.items()) or "(none)"), day)
        except R.AIError as ex:
            print("ytwatch: AI failed, retry next run:", ex); res = []
        for m in res if isinstance(res, list) else []:
            if not isinstance(m, dict) or not isinstance(m.get("id"), str): continue
            r = new.get(m["id"])
            m = R.clean(m)  # force types: names list of strings, story_key text, topic text
            if not r or not m["story_key"]: continue
            if m.get("kind") not in ("fresh_news", "follow_up", "past_story", "evergreen"): m["kind"] = "past_story"
            vtext = f'{r["title"]} {r.get("desc", "")}'
            known_st = stories.get(m["story_key"]) or hot.get(m["story_key"])
            if m["kind"] == "evergreen" or (known_st and not R.same_story(vtext, known_st, need=1)):
                # never file a video under a news story it does not match (the AI once put 8 unrelated videos into one): zero shared names or words = not the same story
                m["story_key"] = "yt-" + (R.slug(m["topic"]) or m["id"].lower())
            text = r["title"] + " " + r["desc"]
            blocked = m.get("war_or_politics") is not False or bool(R.CONFLICT.search(text)) or m.get("maritime") is False
            r["story"] = m["story_key"]; r["kind"] = m.get("kind", ""); r["blocked"] = blocked
            if blocked:
                if m.get("maritime") is not False:
                    day["blocked"].append({"title": "YouTube: " + r["title"], "reason": "war/politics (competitor video)", "conf": 80})
                continue
            try: apply_story(m, r, m["id"], stories, hot, day)
            except Exception as ex: print("ytwatch: story failed", r["title"][:50], repr(ex))
        save("stories.json", stories); save("hot_stories.json", hot)
    # keep the view numbers of known viral videos fresh inside their stories
    stories = load("stories.json", {})
    for vid, r in st["videos"].items():
        s = stories.get(r.get("story") or "")
        if s and not r.get("blocked"):
            ys = [y for y in s.get("yt", []) if y["id"] != vid] + [yt_rec(vid, r)]
            s["yt"] = sorted(ys, key=lambda y: -y["views"])[:4]
    save("stories.json", stories); save("ytwatch.json", st); R.save_daily(day)

def first_reporters(names, terms, published):
    """Reverse-engineer the source: which outlets reported this story first, and how long before the video?"""
    if not names and not terms: return [], None
    start = (parse(published) - timedelta(days=21 if names else 8)).date().isoformat()
    end = (parse(published) + timedelta(days=1)).date().isoformat()
    if names: q = "(" + " OR ".join(f'"{n}"' for n in names[:3]) + ") (ship OR yacht OR boat OR vessel OR ferry OR cruise OR wreck OR crew OR sea)"
    else: q = terms
    q += f" after:{start} before:{end}"
    url = "https://news.google.com/rss/search?q=" + R.urllib.parse.quote_plus(q) + "&hl=en-US&gl=US&ceid=US:en"
    try: ents = feedparser.parse(requests.get(url, headers=R.UA, timeout=25).content).entries
    except requests.RequestException: return [], None
    rows = []
    for en in ents:
        t = en.get("published_parsed"); src = en.get("source") or {}
        if not t or not src.get("href"): continue
        dom = re.sub(r"^https?://(www\.)?", "", src["href"]).strip("/")
        rows.append((R.datetime(*t[:6], tzinfo=R.timezone.utc), src.get("title") or dom, dom))
    rows.sort()
    firsts, seen = [], set()
    for t, name, dom in rows:
        if dom not in seen: seen.add(dom); firsts.append({"outlet": name, "domain": dom, "at": iso(t)})
        if len(firsts) == 3: break
    lead_h = round((parse(published) - rows[0][0]).total_seconds() / 3600) if rows else None
    return firsts, lead_h

def yt_rec(vid, r):
    return {"id": vid, "title": r["title"], "channel": r["channel"], "views": r["views"], "ratio": r["ratio"],
            "hours": r["hours"], "published": r["published"]}

def apply_story(m, r, vid, stories, hot, day):
    key = m["story_key"]
    was_known = key in stories or key in hot
    ysc = 90 if r["ratio"] >= 8 else 82 if r["ratio"] >= 4 else 74
    if m.get("kind") == "evergreen": ysc -= 25
    s = stories.setdefault(key, {"topic": m.get("topic") or key, "title": r["title"], "link": f"https://youtu.be/{vid}",
                                 "one_line": m.get("one_line", ""), "score": 0, "first_seen": iso(NOW), "sources": [],
                                 "names": [], "us": False, "breaking": False, "alerted": None, "big_sent": False,
                                 "headlines": [], "recent": [], "hot": None})
    s["score"] = max(s["score"], ysc)
    s["last_seen"] = iso(NOW)  # going viral now counts as a new development
    s["kind"] = m.get("kind", s.get("kind", ""))
    s["names"] = list(dict.fromkeys(R.str_names(s.get("names")) + m["names"]))[:6]
    s["yt"] = [y for y in s.get("yt", []) if y["id"] != vid] + [yt_rec(vid, r)]
    if m.get("kind") != "evergreen":
        h = hot.setdefault(s.get("hot") or key, {"topic": m.get("topic") or key, "names": [], "added": iso(NOW)})
        h["names"] = list(dict.fromkeys(R.str_names(h.get("names")) + m["names"]))[:8]
        h["last_seen"] = iso(NOW)
    # self-learning: a viral news story our searches did not have -> remember a search that would catch its type
    q = txt(m.get("news_query"))
    if q and len(q) < 160 and q.count(" OR ") <= 10 and not was_known and m.get("kind") in ("fresh_news", "follow_up") \
            and not R.CONFLICT.search(q):
        learned = load("learned_queries.json", {})
        if q not in learned and q not in CFG["queries"]:
            learned[q] = {"added": iso(NOW), "from": r["title"][:80]}
            learned = dict(sorted(learned.items(), key=lambda x: x[1]["added"])[-W.get("max_learned", 25):])
            save("learned_queries.json", learned)
            day.setdefault("misses", []).append({"title": r["title"], "learned": q})
    # reverse-engineer the source: who reported it first? outlets that are often first get followed (see radar.fetch)
    if m.get("kind") in ("fresh_news", "follow_up") and "lead_h" not in r:
        firsts, lead = first_reporters(m["names"], txt(m.get("search_terms"))[:120], r["published"])
        r["lead_h"] = lead; r["first_outlets"] = [f["outlet"] for f in firsts]
        src = load("learned_sources.json", {})
        for rank, f in enumerate(firsts):
            d = src.setdefault(f["domain"], {"outlet": f["outlet"], "points": 0, "stories": []})
            if key not in d["stories"]:
                d["stories"] = (d["stories"] + [key])[-20:]; d["points"] += 3 - rank; d["last"] = iso(NOW)
        save("learned_sources.json", src)
        day.setdefault("learned", []).append({"video": r["title"][:80], "story": key, "known_before_video": was_known,
                                              "first_outlets": r["first_outlets"], "news_lead_hours": lead})
    # one instant alert only for the very big ones
    big = r["ratio"] >= W.get("alert_ratio", 5) and r["views"] >= W.get("alert_views", 100000) and r["hours"] <= 72
    sent_today = sum(1 for a in day["alerts"] if a.get("yt"))
    recently = s["alerted"] and NOW - parse(s["alerted"]) < timedelta(days=3)
    if R.CFG.get("viral_alerts", True) and big and not recently and m.get("kind") != "evergreen" and sent_today < W.get("max_alerts_per_day", 2):
        ok = R.tg(f'{R.LABEL} · {e(s["topic"])}\n📺 VIRAL ON YOUTUBE\n<b><a href="https://youtu.be/{vid}">{e(r["title"])}</a></b>\n'
             f'{e(m.get("one_line"))}\n{k(r["views"])} views in {r["hours"]}h · {e(r["channel"])} · ×{r["ratio"]:.0f} their normal',
             preview=True)
        if ok:
            s["alerted"] = iso(NOW)
            day["alerts"].append({"title": r["title"], "link": f"https://youtu.be/{vid}", "story": key,
                                  "topic": s["topic"], "time": iso(NOW), "yt": True})

if __name__ == "__main__":
    run(force="--force" in sys.argv)
    if R.DEAD:
        print("::error::refused key(s):", ", ".join(sorted(R.DEAD))); sys.exit(1)

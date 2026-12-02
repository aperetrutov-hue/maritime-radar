#!/usr/bin/env python3
"""Backtest: would our generic news searches (no ship names) have caught the stories that went viral on competitor
channels, and how many hours before the competitor's video? Uses .research.json (viral videos with event dates)."""
import json, re, sys, time, urllib.parse
from datetime import datetime, timedelta, timezone
sys.path.insert(0, ".")
import feedparser, requests, radar as R
d = json.load(open(".research.json"))
now = R.NOW
stories = {}
for v in d["videos"]:
    if v.get("war_or_politics") or v["kind"] not in ("fresh_news", "follow_up") or not v.get("event_date") or not v.get("names"): continue
    try: ev = datetime.fromisoformat(v["event_date"]).replace(tzinfo=timezone.utc)
    except ValueError: continue
    if (now - ev).days > 60: continue
    s = stories.setdefault(v["story_key"], {"event": ev, "names": set(), "first_video_days_ago": 0, "views": 0, "title": v["title"]})
    s["names"] |= {n for n in v["names"] if len(n) > 4}; s["views"] += v["views"]
    s["first_video_days_ago"] = max(s["first_video_days_ago"], v["days_ago"])
caught = 0
rows = []
for key, s in sorted(stories.items(), key=lambda x: -x[1]["views"])[:18]:
    a = (s["event"] - timedelta(days=1)).date().isoformat(); b = (s["event"] + timedelta(days=5)).date().isoformat()
    pats = [re.compile(r"\b" + re.escape(n.lower()) + r"\b") for n in s["names"]]
    hits = []
    for q in R.CFG["queries"]:
        url = "https://news.google.com/rss/search?q=" + urllib.parse.quote_plus(f"{q} after:{a} before:{b}") + "&hl=en-US&gl=US&ceid=US:en"
        try: ents = feedparser.parse(requests.get(url, headers=R.UA, timeout=25).content).entries
        except Exception: continue
        for en in ents:
            if any(p.search(en.title.lower()) for p in pats) and en.get("published_parsed"):
                hits.append((datetime(*en.published_parsed[:6], tzinfo=timezone.utc), q[:40], en.title[:60]))
        time.sleep(0.3)
    video_at = now - timedelta(days=s["first_video_days_ago"])
    if hits:
        caught += 1; first = min(hits)
        rows.append((key, s["views"], len(hits), len({h[1] for h in hits}), round((video_at - first[0]).total_seconds() / 3600), first[2]))
    else: rows.append((key, s["views"], 0, 0, None, "MISSED: " + s["title"][:50] + " " + str(sorted(s["names"]))[:60]))
print(f"caught {caught} of {len(rows)}")
for r in rows: print(r)

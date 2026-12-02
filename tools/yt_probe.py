#!/usr/bin/env python3
"""Research helper. Usage:
  yt_probe.py --handle @name [...]      resolve handles to channel ids (1 quota unit each)
  yt_probe.py UCxxxx [UCyyyy ...]       last 50 uploads of each channel: views, age, outlier ratio vs channel median
Needs env YOUTUBE_API_KEY. Never use search.list here (expensive)."""
import json, os, re, statistics, sys
from datetime import datetime, timezone
import requests
KEY = os.environ["YOUTUBE_API_KEY"]
def yt(path, **p):
    p["key"] = KEY
    r = requests.get(f"https://www.googleapis.com/youtube/v3/{path}", params=p, timeout=30); r.raise_for_status(); return r.json()
def dur(s):
    m = re.match(r"PT(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?", s or ""); h, mi, se = (int(x or 0) for x in m.groups()) if m else (0, 0, 0)
    return h * 3600 + mi * 60 + se
args = sys.argv[1:]
if args and args[0] == "--handle":
    for h in args[1:]:
        it = yt("channels", part="snippet,statistics", forHandle=h).get("items", [])
        print(json.dumps({"handle": h, "id": it[0]["id"], "title": it[0]["snippet"]["title"], "subs": int(it[0]["statistics"].get("subscriberCount", 0))} if it else {"handle": h, "error": "not found"}))
    sys.exit()
now = datetime.now(timezone.utc)
for cid in args:
    try:
        ch = yt("channels", part="snippet,statistics,contentDetails", id=cid)["items"][0]
        ids = [x["contentDetails"]["videoId"] for x in yt("playlistItems", part="contentDetails", playlistId=ch["contentDetails"]["relatedPlaylists"]["uploads"], maxResults=50)["items"]]
        vids = yt("videos", part="snippet,statistics,contentDetails", id=",".join(ids))["items"]
        rows = []
        for v in vids:
            d = dur(v["contentDetails"].get("duration"))
            if d < 120: continue  # skip Shorts
            age = (now - datetime.fromisoformat(v["snippet"]["publishedAt"].replace("Z", "+00:00"))).days
            rows.append({"id": v["id"], "title": v["snippet"]["title"], "views": int(v["statistics"].get("viewCount", 0)), "days_ago": age, "minutes": d // 60})
        med = statistics.median([r["views"] for r in rows]) if rows else 0
        for r in rows: r["x_median"] = round(r["views"] / med, 1) if med else 0
        print(json.dumps({"channel_id": cid, "title": ch["snippet"]["title"], "subs": int(ch["statistics"].get("subscriberCount", 0)), "median_views": med,
                          "uploads_per_week": round(len([r for r in rows if r["days_ago"] <= 28]) / 4, 1), "videos": sorted(rows, key=lambda r: -r["x_median"])}, ensure_ascii=False))
    except Exception as ex:
        print(json.dumps({"channel_id": cid, "error": str(ex)}))

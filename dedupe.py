"""One development of one event reaches Telegram once (operator 2026-12-19: «the news already came… now all the
time NTSB report… something is wrong with the logic»).

What went wrong: the AI gives one event a new key for almost every new headline (the Florida Learjet crash lived under
68 watch keys), each key ran its own follow-up search, and the only brake was "same key + same kind within 24 h". So
the same NTSB report was sent 56 times in four days.

The rule here does not trust keys. A new development is compared with everything SENT in the last `days` days:
  R1  same key, same kind                                     -> already sent
  R2  another key that names the same thing (shared names),   -> already sent
      same kind
  R3  same niche, same kind, same place, and the words say    -> already sent
      the same (also against the wordings blocked before)
  R4  same event, another kind label, but the same words      -> already sent
  R5  same niche, same kind, nearly the same sentence         -> already sent
A new KIND on a known event (bodycam video after a report, a lawsuit, a verdict) still goes through once.

No network, no state of its own: radar.py keeps the list of sent developments in state/sent_dev.json.
Self-test on the real history: python dedupe.py state/followups.json
"""
import re
from datetime import datetime, timedelta

GEO = set("""florida texas california york jersey georgia carolina virginia ohio michigan illinois arizona nevada utah
colorado washington oregon alaska hawaii louisiana mississippi alabama tennessee kentucky missouri kansas oklahoma
arkansas iowa minnesota wisconsin indiana pennsylvania maryland massachusetts connecticut maine vermont hampshire
montana idaho wyoming dakota nebraska delaware rhode mexico canada china japan india russia ukraine france germany
spain italy brazil australia britain england scotland ireland israel iran turkey egypt nigeria kenya pakistan
indonesia philippines korea vietnam thailand serbia greece poland london paris miami houston dallas austin chicago
boston seattle denver atlanta orleans angeles francisco diego vegas phoenix philadelphia detroit baltimore tampa
orlando nashville memphis brooklyn manhattan queens bronx atlantic pacific gulf europe asia africa america american
british chinese russian indian japanese french german italian mexican canadian texan bengal
beach palm fort park county springs falls town village bay harbor valley hills heights creek saint san santa los las
mount point cape sound upper lower grand little long sunset downtown midtown""".split())
BRAND = set("""boeing airbus cessna piper beechcraft bombardier embraer gulfstream spacex nasa delta united southwest
jetblue ryanair easyjet lufthansa emirates qantas fedex amazon tesla ford toyota honda amtrak carnival royal
caribbean norwegian maersk google microsoft meta apple nvidia openai walmart disney netflix navy army marine marines
airlines airline airways""".split())
CAPSTOP = set("""the this that these those there here they their then when where what why who how new news report reports
ntsb faa fbi nhtsa atsb tsb osha epa csb noaa usgs nws police sheriff officials official authorities investigators
federal national state county city department board court judge governor president mayor senator congress house
senate government agency coast guard fire rescue emergency update breaking video footage bodycam dashcam cctv
monday tuesday wednesday thursday friday saturday sunday january february march april may june july august
september october november december north south east west northern southern eastern western central international
airport highway interstate river lake mountain island bridge tunnel plant mine factory building tower street road
plane jet aircraft flight helicopter ship boat vessel tanker ferry yacht cruise train truck bus car suv
crash collision explosion blast fire wildfire flood tornado hurricane storm earthquake collapse sinking derailment
landing shooting attack outbreak rockslide landslide avalanche eruption volcano spill leak outage
preliminary final investigation probe cause death toll dead killed injured missing survivors victims family
families father mother child children pilot pilots crew passengers captain driver worker workers student
people man woman boy girl americans one two three four five six seven eight nine ten dozens hundreds
thousands multiple several many some all both more most least high low massive major huge big small large
air express force media white black red blue green passenger passengers private public local world global
act bill law rule safety security traffic control controllers controller transportation authority port
explorers rescuers geologists scientists experts residents neighbors witnesses students teachers doctors
legal team attorneys lawyers prosecutors company companies firm group union school hospital church
nearly about over under after before during while amid following according""".split())
# words that carry no news in a one-sentence summary of a development
SOFT = set("""that this with from into over about after before during while when where which their there they them
have has had been being were was will would could should also still very more than most made make makes just only
released release releases revealed reveals revealing reveal detailing detailed details detail stating stated states
confirmed confirms confirm official officially officials investigators investigative announced announces announce
found shows showing showed show involved involving following prior shortly report reports reported reporting
ntsb preliminary final federal national board safety transportation new news update latest said says saying
according plane planes aircraft flight jet crash crashed crashes fatal deadly killed dead people family members
pilot pilots crew its the and for near amid""".split())


def ident(*texts, topic=False):
    """Names of things: capitalised words (not a sentence's first word, unless it is capitalised elsewhere too) and
    words with digits (MD-11, I-64, N722BD). A topic line is not a sentence, so its first word counts."""
    out = set()
    joined = " ".join(str(t or "") for t in texts)
    mid = {m.lower() for m in re.findall(r"(?<=[a-z0-9,;:] )([A-Z][A-Za-z0-9'-]{2,})", joined)}
    for t in texts:
        t = str(t or "")
        first = {m.lower() for m in re.findall(r"(?:^|[.!?] +)([A-Z][A-Za-z0-9'-]{2,})", t)}
        for w in re.findall(r"\b[A-Z][A-Za-z0-9'-]{2,}\b|\b[A-Za-z]+-?\d+[A-Za-z0-9-]*\b|\b\d+[A-Za-z]+[A-Za-z0-9-]*\b", t):
            lw = re.sub(r"[^a-z0-9]", "", w.lower())
            if lw.endswith("s") and len(lw) > 4 and not lw.endswith("ss") and lw[:-1] in CAPSTOP: lw = lw[:-1]
            if len(lw) < 3 or lw in CAPSTOP: continue
            if not topic and w.lower() in first and w.lower() not in mid and not re.search(r"\d", w): continue
            if re.fullmatch(r"\d+(st|nd|rd|th|ft|mph|fpm|kg|lb|am|pm|hr|min)?", lw): continue
            out.add(lw)
    return out


def strong(ws):
    """Names that point at one thing (not a state, a country or a big brand)."""
    return {w for w in ws if w not in GEO and w not in BRAND}


def news_words(text, drop=()):
    """The words that say what happened: 4+ letters or a number of 2+ digits, without filler and without names."""
    t = re.sub(r"(?<=\d),(?=\d)", "", str(text or "").lower())
    out = set()
    for w in re.findall(r"[a-z0-9]+", t):
        if w in SOFT or w in drop: continue
        if (len(w) >= 4 and not w.isdigit()) or (w.isdigit() and len(w) >= 2):
            if len(w) > 4 and w.endswith("s") and not w.endswith("ss"): w = w[:-1]
            if w not in SOFT and w not in drop: out.add(w)
    return out


# one document or one legal step = one message per event; a video or "other" may be a truly new thing
ONCE_KINDS = {"report", "lawsuit", "charges", "verdict", "arrest", "cause", "event", "update"}


def _sim(a, b):
    if not a or not b: return 0.0, 0
    sh = a & b
    return len(sh) / len(a | b), len(sh)


def make(key, niche, kind, what, topic="", one_line="", at=None):
    """A development as the rule sees it."""
    tid = ident(topic, topic=True)
    idn = ident(what, one_line) | tid
    return {"key": key, "niche": niche or "", "kind": kind or "other", "at": at, "what": str(what or "")[:240],
            "id": sorted(idn), "tid": sorted(tid), "tk": sorted(news_words(what, drop=idn)), "alts": []}


def same_event(a, b, strict=True):
    """Do two records name the same event? Same niche and shared names: two that point at one thing, or one such
    name plus a place. Not strict: one such name in both TOPIC lines is enough (used only for follow-ups)."""
    if a["niche"] != b["niche"]: return False
    sh = set(a["id"]) & set(b["id"])
    shs = strong(sh)
    if len(shs) >= 2 or (len(shs) >= 1 and len(sh) >= 2): return True
    return (not strict) and bool(strong(set(a["tid"]) & set(b["tid"])))


def find_dup(new, sent, now, days=7, strict=False):
    """Returns (reason, the sent development it repeats) or (None, None). `sent` is a list of make() records with "at"
    as an ISO string. A match also teaches the sent record the new wording (alts), so later re-tellings are caught.
    strict (first alerts): only "the same event was already sent"; never blocks on similar words alone."""
    nid, ntid, ntk = set(new["id"]), set(new["tid"]), set(new["tk"])
    for s in sent:
        try:
            if now - datetime.fromisoformat(s["at"]) > timedelta(days=days): continue
        except (TypeError, ValueError):
            continue
        sid, stid = set(s["id"]), set(s["tid"])
        sh = nid & sid
        shs = strong(sh)
        same_niche = s["niche"] == new["niche"]
        alias = same_event(new, s, strict=strict)
        same = s["key"] == new["key"] or alias
        j, n = _sim(ntk, set(s["tk"]))
        aj, an = j, n  # the best match against any wording this development was told in before
        for alt in s.get("alts") or []:
            xj, xn = _sim(ntk, set(alt))
            aj, an = max(aj, xj), max(an, xn)
        reason = None
        if strict:  # a first alert: blocked only when the same event was sent AND the words say the same news
            if same and (aj >= 0.3 or an >= 4): reason = "R2 same event, same news, already sent"
        elif same and s["kind"] == new["kind"] and (new["kind"] in ONCE_KINDS or aj >= 0.15 or an >= 2):
            reason = "R1 same event, same kind" if s["key"] == new["key"] else "R2 same event under another name"
        elif same and (aj >= 0.3 or an >= 4):
            reason = "R4 same event, same news under another label"
        elif same_niche and s["kind"] == new["kind"] and (sh & GEO):
            if aj >= 0.2 or an >= 3: reason = "R3 same place, same kind, same words"
        elif same_niche and s["kind"] == new["kind"] and (j >= 0.35 or n >= 5):
            reason = "R5 same kind, nearly the same sentence"
        if reason:
            if reason[:2] in ("R1", "R2", "R3"):
                s["id"] = sorted(sid | nid)
                if reason[:2] != "R3": s["tid"] = sorted(stid | ntid)
                if new["tk"] and new["tk"] not in s["alts"]: s["alts"] = (s["alts"] + [new["tk"]])[-40:]
            return reason, s
    return None, None


if __name__ == "__main__":  # replay the real history: how many follow-ups were sent, how many the rule would send
    import json, sys
    wl = json.load(open(sys.argv[1] if len(sys.argv) > 1 else "state/followups.json"))
    TG, MIN = {"FLIGHT", "ENG", "BOAT", "ROAD", "DISASTER", "SPACE"}, {"SPACE": 9, "DISASTER": 8, "ROAD": 8}
    waves = sorted([(w["at"], k, f, w) for k, f in wl.items() for w in f.get("waves", [])], key=lambda x: x[0])
    sent, out, why = [], [], {}
    for at, k, f, w in waves:
        n, size = f.get("niche"), w.get("size", 0)
        if not f.get("ours") and (n not in TG or size < MIN.get(n, 0)): continue
        if size < (5 if f.get("ours") else 7): continue
        d = make(k, n, w.get("kind"), w.get("what"), f.get("topic"), f.get("one_line"), at)
        r, _ = find_dup(d, sent, datetime.fromisoformat(at))
        if r: why[r] = why.get(r, 0) + 1; continue
        sent.append(d); out.append((at, k, n, w.get("kind"), size, w.get("what")))
    old = [w["at"] for f in wl.values() for w in f.get("waves", []) if w.get("tg")]
    per = lambda xs: {d: sum(1 for x in xs if x[:10] == d) for d in sorted({x[:10] for x in xs})}
    print("follow-ups really sent:", per(old), "total", len(old))
    print("the rule would send   :", per([o[0] for o in out]), "total", len(out))
    print("blocked:", why)
    if "-v" in sys.argv:
        for o in out: print(o[0][5:16], str(o[2])[:7].ljust(7), str(o[3])[:8].ljust(8), f"s{o[4]}", o[1][:36].ljust(36), "|", (o[5] or "")[:90])

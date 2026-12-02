# Maritime Radar
1. What it does: every 10 min it reads maritime news (Google News searches + 18 trade feeds), lets free Gemini judge it, blocks anything war-related, and sends real breaking news to Telegram (@SimpleScales_bot, labelled "⚓ BOAT NEWS"). An alert needs a trade source or 2+ outlets, so re-dated old stories do not get through.
2. Every day at 08:45 Vilnius it sends ONE morning message: up to 3 video picks, each with a YouTube check, plus yesterday's breaking news.
3. News is the catch, YouTube is the teacher. About once an hour `ytwatch.py` checks the competitor channels in `config.yaml`. A video far above that channel's normal = proof of demand: the story goes into memory (`state/hot_stories.json`, 12 months), the outlets that reported it first earn points (`state/learned_sources.json`), and a missed story type becomes a new search (`state/learned_queries.json`). Nobody edits keyword lists.
4. It runs free on GitHub Actions, so your computer can be off. Its memory is the `state/` folder, saved by the bot itself.
5. If messages stop: open the repo on GitHub → Actions. If you see "workflows disabled", click "Enable workflow" for both. A red run means a key was refused or the state could not be saved: open it and read the last error (usually an expired key → update it in Settings → Secrets).
6. To pause: Actions → pick a workflow → "..." → Disable workflow. To force a morning message: Actions → Morning message → Run workflow.
7. Local test without touching the live memory: `RADAR_STATE=/some/copy python radar.py alerts` (no Telegram keys set = it only prints).

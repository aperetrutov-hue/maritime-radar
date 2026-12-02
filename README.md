# Maritime Radar
1. What it does: every 10 min it reads maritime news (Google News + gCaptain, Maritime Executive, Cruise Hive, Cruise Industry News, Marine Insight), lets free Gemini judge it, blocks anything war-related, and sends real breaking news to Telegram (@SimpleScales_bot, labelled "⚓ BOAT NEWS").
2. Every day at 08:45 Vilnius it sends ONE morning message: up to 3 video picks, each with a YouTube check, plus yesterday's breaking news.
3. It runs free on GitHub Actions, so your computer can be off. Its memory is the `state/` folder, saved by the bot itself.
4. If messages stop: open the repo on GitHub → Actions. If you see "workflows disabled", click "Enable workflow" for both. If a run is red, open it and read the last error (usually an expired key → update it in Settings → Secrets).
5. To pause: Actions → pick a workflow → "..." → Disable workflow. To force a morning message: Actions → Morning message → Run workflow.

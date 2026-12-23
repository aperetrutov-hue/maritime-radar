#!/bin/bash
# Mac trigger for Maritime Radar (2026-12-02). GitHub's own timer did not start on this new repo, so every 10 min
# this Mac starts the alerts run, unless GitHub started one by itself in the last 30 min.
# It looks after itself: no human has to check anything.
#  - GitHub's timer works for 24 h in a row  -> one Telegram note, then this trigger removes itself.
#  - A run cannot be started 3 times in a row, or 3 runs in a row fail -> one Telegram note (once per problem).
REPO=aperetrutov-hue/maritime-radar
# 2026-12-23: is the radar still judging news? A silent radar can save to GitHub and end green, so the runs do not show it.
# Writes tools/guard/out/silence.json (and silence_log.txt); the night shift reads it. Never sends anything to Telegram.
/usr/bin/python3 -I "$(dirname "$0")/guard/radar_guard.py" silence 2>&1 | head -1
D="$HOME/Library/Application Support/maritime-radar-trigger"; mkdir -p "$D"
say() { /usr/bin/python3 "$HOME/Claude/3 Проекты/03 Telegram/tgsend.py" text "⚓ BOAT NEWS · system: $1" >/dev/null 2>&1; }
num() { cat "$D/$1" 2>/dev/null || echo 0; }
since=$(date -u -v-30M +%Y-%m-%dT%H:%M:%SZ)
n=$(/opt/homebrew/bin/gh run list -R $REPO -L 20 --json event,createdAt -q "[.[]|select(.event==\"schedule\" and .createdAt>\"$since\")]|length" 2>/dev/null)
if [ -z "$n" ]; then echo "$(date -u +%FT%TZ) github not reachable"; exit 0; fi
if [ "$n" != "0" ]; then
  ok=$(( $(num gh_ok) + 1 )); echo $ok > "$D/gh_ok"; echo "$(date -u +%FT%TZ) skip (github timer made $n runs; streak $ok)"
  if [ $ok -ge 144 ]; then
    say "GitHub's own timer has worked for 24 hours. The Mac trigger removed itself; the bot now runs with the Mac off."
    rm -f "$HOME/Library/LaunchAgents/com.andre.maritime-radar-trigger.plist"
    launchctl bootout gui/$(id -u)/com.andre.maritime-radar-trigger
  fi
  exit 0
fi
echo 0 > "$D/gh_ok"
# 2026-12-03: the repo now has its own timer (chain.yml restarts itself every 10 min). The Mac is only the watchdog:
# if any run started in the last 25 min the chain is alive; otherwise restart the chain (it starts the alerts run).
since2=$(date -u -v-25M +%Y-%m-%dT%H:%M:%SZ)
alive=$(/opt/homebrew/bin/gh run list -R $REPO -L 20 --json createdAt -q "[.[]|select(.createdAt>\"$since2\")]|length" 2>/dev/null)
if [ -n "$alive" ] && [ "$alive" != "0" ]; then echo 0 > "$D/start_fail"; echo "$(date -u +%FT%TZ) chain alive ($alive runs in 25 min)"; exit 0; fi
if /opt/homebrew/bin/gh workflow run chain.yml -R $REPO >/dev/null 2>&1; then echo 0 > "$D/start_fail"; echo "$(date -u +%FT%TZ) chain restarted"
else f=$(( $(num start_fail) + 1 )); echo $f > "$D/start_fail"; echo "$(date -u +%FT%TZ) could not start ($f)"
  [ $f -eq 3 ] && say "the Mac could not start 3 runs in a row (GitHub login or network). Tell Claude."
fi
bad=$(/opt/homebrew/bin/gh run list -R $REPO -L 3 --json conclusion,status -q '[.[]|select(.status=="completed" and .conclusion=="failure")]|length' 2>/dev/null)
if [ "$bad" = "3" ]; then [ "$(num red)" = "0" ] && say "the last 3 runs failed. Tell Claude."; echo 1 > "$D/red"; else echo 0 > "$D/red"; fi

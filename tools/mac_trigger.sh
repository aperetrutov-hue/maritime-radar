#!/bin/bash
# Stopgap (2026-12-02): GitHub's own timer did not start on this new repo. Every 10 min this Mac starts the alerts
# run, but only if GitHub has started no run by itself in the last 30 min. Remove when the timer works:
#   launchctl bootout gui/$(id -u)/com.andre.maritime-radar-trigger
REPO=aperetrutov-hue/maritime-radar
since=$(date -u -v-30M +%Y-%m-%dT%H:%M:%SZ)
n=$(/opt/homebrew/bin/gh run list -R $REPO -L 20 --json event,createdAt -q "[.[]|select(.event==\"schedule\" and .createdAt>\"$since\")]|length" 2>/dev/null)
if [ "$n" = "0" ]; then /opt/homebrew/bin/gh workflow run alerts.yml -R $REPO && echo "$(date -u +%FT%TZ) started"; else echo "$(date -u +%FT%TZ) skip (github timer: $n)"; fi

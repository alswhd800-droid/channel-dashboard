#!/bin/bash
# 15분마다(launchd com.minjong.studio-sync) 제작 현황·업로드 일정·AI 사용량을 갱신하고 바뀐 경우만 GitHub에 올린다.
set -u
export PATH="/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
cd "$(dirname "$0")" || exit 1
LOG="동기화.log"
say() { echo "$(date '+%Y-%m-%d %H:%M:%S') $*" >> "$LOG"; }
[ -f "$LOG" ] && [ "$(wc -l < "$LOG")" -gt 300 ] && tail -150 "$LOG" > "$LOG.tmp" && mv "$LOG.tmp" "$LOG"

if [ "${1:-}" != "--push-only" ]; then
  /usr/bin/python3 제작현황.py >> "$LOG" 2>&1 || say "! 제작현황 수집 실패"
  /usr/bin/python3 일정.py >/dev/null 2>>"$LOG" || say "! 일정 수집 실패"
  /usr/bin/python3 AI사용량.py >/dev/null 2>>"$LOG" || true
fi

git add production.json schedule.json ai_usage.json 2>/dev/null || true
if git diff --cached --quiet; then
  exit 0
fi

git -c user.name="dashboard-bot" -c user.email="dashboard-bot@users.noreply.github.com" \
    commit -q -m "스튜디오 현황 동기화 $(date '+%Y-%m-%d %H:%M')" 2>>"$LOG" || exit 0
if git pull --rebase --autostash -q 2>>"$LOG" && git push -q 2>>"$LOG"; then
  say "✔ 동기화 푸시 완료"
else
  say "✘ 푸시 실패 — 다음 주기에 재시도"
fi

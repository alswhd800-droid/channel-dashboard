#!/bin/bash
# 하루 2번(07·15시, ~/Library/LaunchAgents/com.minjong.sojae.plist) 돈다. 12-30부터 소재 추천은 멈추고 인스타 토큰 연장만 한다.
# 맥이 그 시각에 자고 있으면 깨어날 때 한 번 돈다. 기록은 같은 폴더의 소재추천.log
set -u
export PATH="/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
cd "$(dirname "$0")" || exit 1
LOG="소재추천.log"
say() { echo "$(date '+%Y-%m-%d %H:%M:%S') $*" >> "$LOG"; }
[ -f "$LOG" ] && [ "$(wc -l < "$LOG")" -gt 600 ] && tail -300 "$LOG" > "$LOG.tmp" && mv "$LOG.tmp" "$LOG"

# 2026-10-12: 9/30 schedule.json 충돌이 풀리지 않은 채 남아 12일 동안 옛 코드로 돌고 올리기도 실패했다 → 남은 충돌은 버리고 원격에 맞춘다
# (이 사본에서 바꾸는 건 topics/ 결과뿐 — calibration·scored·history 는 보관했다가 되돌린다)
git rebase --abort 2>/dev/null; git merge --abort 2>/dev/null
if ! git pull --rebase --autostash -q 2>>"$LOG"; then
  say "! pull 실패 — 원격에 맞춤(topics 상태는 보존)"
  T=$(mktemp -d); cp topics/history.jsonl topics/calibration.json topics/scored.json "$T"/ 2>/dev/null
  git rebase --abort 2>/dev/null; git fetch -q origin && git reset -q --hard origin/main
  cp "$T"/* topics/ 2>/dev/null; rm -rf "$T"
fi
# 10-22 인스타 토큰(60일짜리) 연장 — 7일 넘은 것만, 깃허브 비밀값 IG_OAUTH 도 같이 바꾼다
/usr/bin/python3 인스타_연결.py --refresh >> "$LOG" 2>&1 || say "! 인스타 토큰 연장 실패 — 60일 안에 다시 연결 필요할 수 있음"
# 2026-12-30 사용자 "소재추천은 이제 필요없어 하지마" — AI 소재 추천(소재추천.py)은 멈춤. 위의 인스타 토큰 연장만 계속 돈다.
say "소재 추천 멈춤 상태 — 인스타 토큰 연장만 확인"

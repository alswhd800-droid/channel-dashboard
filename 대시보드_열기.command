#!/bin/bash
export PATH="/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
cd "$(dirname "$0")" || exit 1
# 로컬 브릿지가 안 떠 있으면 바로 시작
if ! curl -sf --max-time 1 http://127.0.0.1:8787/health >/dev/null 2>&1; then
  nohup /usr/bin/python3 로컬브릿지.py > 로컬브릿지.log 2>&1 < /dev/null &
  sleep 1
fi
open "https://alswhd800-droid.github.io/channel-dashboard/#home"

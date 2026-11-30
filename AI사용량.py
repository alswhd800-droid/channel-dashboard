#!/usr/bin/env python3
"""🤖 AI 사용량(2026-11-30 사용자 "채널 대시보드에 Ai별 토큰 사용량을 100% 에서 몇프로남았는지.. 몇프로썻는지 그런걸 한눈에 볼수있는 메뉴")

맥에서만 읽히는 값(로그인 정보·키가 맥에 있음)을 모아 ai_usage.json 에 **숫자만** 적는다. 토큰·키는 절대 파일·화면에 안 쓴다.
  · 클로드(Claude Code 구독): 키체인 'Claude Code-credentials' → /api/oauth/usage (Claude Code /usage 와 같은 값) — 5시간·주간 한도 %
  · 제미나이: 앤티그래비티(제미나이 앱 허브, ~/.gemini/antigravity/daemon/hub_*.json 의 로컬 포트·CSRF)의 GetUserStatus — Gemini 모델 남은 한도
    (11-30 사용자 "제미나이는.. 없어 ?" — 제미나이 CLI 로그인은 이 계정에 권한 없음(403)이라 앤티그래비티 값을 쓴다)
  · 일레븐랩스: /v1/user/subscription — 이번 달 글자 사용량
  · 제미나이 웹·챗GPT 웹(그림): 남은 한도를 알려 주는 곳이 없음 → 실행기(gemini_sf·gem16_sf·gpt_sf)가 남긴
    ~/.channel-dashboard/ai_events.jsonl 로 오늘·7일 만든 장수와 마지막 한도 걸린 시각만
실행: python3 AI사용량.py          (보기)
      python3 AI사용량.py --push   (ai_usage.json 커밋·푸시 — launchd com.minjong.ai-usage 가 30분마다, ~/.sojae 사본에서)
"""
import json, os, subprocess, sys, urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent
KST = timezone(timedelta(hours=9))
HOME = Path.home() / ".channel-dashboard"
EVENTS = HOME / "ai_events.jsonl"
OUT = ROOT / "ai_usage.json"
UA = "channel-dashboard"


def now():
    return datetime.now(KST)


def kst(iso_or_unix):
    try:
        t = datetime.fromtimestamp(iso_or_unix, KST) if isinstance(iso_or_unix, (int, float)) else datetime.fromisoformat(str(iso_or_unix).replace("Z", "+00:00")).astimezone(KST)
        return (t + timedelta(seconds=30)).strftime("%Y-%m-%d %H:%M")   # 분 반올림 — 10:59:59.6 과 11:00:00 이 번갈아 와서 알림 키가 흔들림
    except (ValueError, OSError, TypeError):
        return None


def get_json(url, headers):
    req = urllib.request.Request(url, headers={"User-Agent": UA, **headers})
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.load(r)


def claude():
    """Claude Code 구독 한도. 토큰은 Claude Code 가 쓰면서 스스로 새로 고친다(여기선 새로 고치지 않음 — 키체인 값을 바꾸면 Claude Code 로그인이 꼬임)."""
    base = {"key": "claude", "name": "클로드", "app": "Claude Code"}
    try:
        raw = subprocess.run(["security", "find-generic-password", "-s", "Claude Code-credentials", "-w"],
                             capture_output=True, text=True, timeout=10).stdout.strip()
        o = json.loads(raw)["claudeAiOauth"]
    except Exception:
        return [base | {"err": "로그인 정보를 못 읽음(키체인)"}]
    plan = {"max": "Max", "pro": "Pro", "team": "Team"}.get(o.get("subscriptionType"), o.get("subscriptionType") or "")
    tier = o.get("rateLimitTier") or ""
    plan += " 20x" if "20x" in tier else " 5x" if "5x" in tier else ""
    try:
        d = get_json("https://api.anthropic.com/api/oauth/usage",
                     {"Authorization": "Bearer " + o["accessToken"], "anthropic-beta": "oauth-2025-04-20"})
    except Exception as e:
        why = "로그인 만료 — Claude Code 를 한 번 쓰면 다시 읽혀요" if "401" in str(e) else f"못 읽음({str(e)[:60]})"
        return [base | {"plan": plan, "err": why}]
    out = []
    for k, label in (("five_hour", "5시간 한도"), ("seven_day", "주간 한도 · 모든 모델"), ("seven_day_opus", "주간 한도 · Opus"),
                     ("seven_day_sonnet", "주간 한도 · Sonnet")):
        v = d.get(k)
        if isinstance(v, dict) and v.get("utilization") is not None:
            out.append(base | {"key": f"claude_{k}", "plan": plan, "label": label, "kind": "pct", "short": k == "five_hour",
                               "used": round(float(v["utilization"]), 1), "reset": kst(v.get("resets_at"))})
    return out or [base | {"plan": plan, "err": "한도 값이 비어 있음"}]


def gemini():
    """앤티그래비티 허브가 켜져 있을 때만 읽힌다(제미나이 앱이 켜져 있으면 허브가 뜬다). 한도는 몇 시간마다 다시 찬다 → short(알림 없음)."""
    base = {"key": "gemini_ag", "name": "제미나이", "app": "앤티그래비티", "label": "Gemini 모델 한도", "kind": "pct", "short": True}
    hubs = sorted((Path.home() / ".gemini" / "antigravity" / "daemon").glob("hub_*.json"), key=lambda f: f.stat().st_mtime, reverse=True)
    for h in hubs:
        try:
            d = json.loads(h.read_text(encoding="utf-8"))
            os.kill(int(d["pid"]), 0)
        except (OSError, ValueError, KeyError):
            continue
        req = urllib.request.Request(f"http://127.0.0.1:{d['httpPort']}/exa.language_server_pb.LanguageServerService/GetUserStatus", b"{}",
                                     {"Content-Type": "application/json", "Connect-Protocol-Version": "1", "X-Codeium-Csrf-Token": d.get("csrfToken", "")})
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                u = json.load(r).get("userStatus") or {}
        except Exception as e:
            return [base | {"err": f"못 읽음({str(e)[:60]})"}]
        plan = ((u.get("planStatus") or {}).get("planInfo") or {}).get("planName") or ""
        gm = [m["quotaInfo"] for m in (u.get("cascadeModelConfigData") or {}).get("clientModelConfigs", [])
              if str(m.get("label", "")).startswith("Gemini") and m.get("quotaInfo")]
        if not gm:
            return [base | {"plan": plan, "err": "한도 값이 비어 있음"}]
        q = min(gm, key=lambda x: float(x.get("remainingFraction", 0)))   # 다 쓰면 remainingFraction 이 빠져서 온다(=0)
        return [base | {"plan": plan, "used": round((1 - float(q.get("remainingFraction", 0))) * 100, 1), "reset": kst(q.get("resetTime"))}]
    return [base | {"err": "제미나이 앱(앤티그래비티)이 꺼져 있어 못 읽음"}]


def eleven_key():
    f = HOME / "elevenlabs.key"
    if f.exists():
        return f.read_text(encoding="utf-8").strip()
    for env in (ROOT.parent / "거대한비밀" / ".env", ROOT.parent / "거인의무덤" / ".env"):   # 맥 데스크톱에서 돌 때만(launchd 사본은 위 파일)
        try:
            for line in env.read_text(encoding="utf-8").splitlines():
                if line.startswith("ELEVENLABS_API_KEY="):
                    return line.split("=", 1)[1].strip().strip("\"'")
        except OSError:
            pass
    return None


def eleven():
    base = {"key": "elevenlabs", "name": "일레븐랩스", "app": "목소리", "label": "이번 달 글자", "kind": "pct"}
    k = eleven_key()
    if not k:
        return [base | {"err": "키 없음(~/.channel-dashboard/elevenlabs.key)"}]
    try:
        d = get_json("https://api.elevenlabs.io/v1/user/subscription", {"xi-api-key": k})
    except Exception as e:
        return [base | {"err": f"못 읽음({str(e)[:60]})"}]
    used, lim = d.get("character_count") or 0, d.get("character_limit") or 0
    return [base | {"plan": str(d.get("tier") or "").capitalize(), "used": round(used * 100 / lim, 1) if lim else None,
                    "n_used": used, "n_limit": lim, "unit": "자", "reset": kst(d.get("next_character_count_reset_unix"))}]


def images():
    """웹 그림 실행기 기록 — %는 없다(지어내지 않음)."""
    rows = []
    try:
        for line in EVENTS.read_text(encoding="utf-8").splitlines()[-20000:]:
            try:
                rows.append(json.loads(line))
            except ValueError:
                pass
    except OSError:
        pass
    t = now()
    today, week = t.strftime("%Y-%m-%d"), (t - timedelta(days=7)).strftime("%Y-%m-%d %H:%M:%S")
    out = []
    for ai, name in (("gemini", "제미나이"), ("chatgpt", "챗GPT")):
        r = [x for x in rows if x.get("ai") == ai]
        oks = [x for x in r if x.get("ev") == "ok"]
        lims = [x for x in r if x.get("ev") == "limit"]
        last_lim = lims[-1] if lims else None
        last_ok = oks[-1]["t"] if oks else None
        # 마지막 일이 한도였고 24시간 안이면 '지금 막힘'
        blocked = bool(last_lim and (not last_ok or last_lim["t"] > last_ok)
                       and last_lim["t"] >= (t - timedelta(hours=24)).strftime("%Y-%m-%d %H:%M:%S"))
        out.append({"key": ai, "name": name, "app": "그림(웹)", "label": "만든 그림", "kind": "count",
                    "today": sum(1 for x in oks if x["t"].startswith(today)), "week": sum(1 for x in oks if x["t"] >= week),
                    "lim_today": sum(1 for x in lims if x["t"].startswith(today)),
                    "last_ok": last_ok[:16] if last_ok else None, "last_limit": last_lim["t"][:16] if last_lim else None,
                    "limit_note": (last_lim or {}).get("note", "")[:80] if last_lim else "", "blocked": blocked,
                    "since": rows[0]["t"][:10] if rows else None})
    return out


def collect():
    items = []
    for f in (claude, gemini, eleven, images):
        try:
            items += f()
        except Exception as e:   # 하나가 깨져도 나머지는 그대로
            items.append({"key": f.__name__, "name": f.__name__, "err": str(e)[:80]})
    # 못 읽은 항목은 지난번 값을 '마지막 값'으로 남긴다(앱이 꺼졌거나 로그인 만료일 때 칸이 비지 않게)
    try:
        old = json.loads(OUT.read_text(encoding="utf-8")).get("items") or []
    except (OSError, ValueError):
        old = []
    fixed = []
    for i in items:
        prev = [o for o in old if not o.get("err") and (o.get("key") == i.get("key") or str(o.get("key", "")).startswith(str(i.get("key")) + "_"))] if i.get("err") else []
        fixed += [o | {"stale": i["err"], "stale_at": o.get("stale_at") or (json.loads(OUT.read_text(encoding="utf-8")).get("at") if OUT.exists() else None)} for o in prev] or [i]
    return {"at": now().strftime("%Y-%m-%d %H:%M"), "items": fixed}


def push(data):
    old = {}
    try:
        old = json.loads(OUT.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        pass
    strip = lambda d: [{k: v for k, v in i.items() if k not in ("last_ok",)} for i in d.get("items", [])]
    same = strip(old) == strip(data)
    OUT.write_text(json.dumps(data, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    if same and old.get("at", "")[:13] == data["at"][:13]:   # 값이 그대로면 한 시간에 한 번만 올린다
        print("바뀐 것 없음")
        return
    g = lambda *a: subprocess.run(["git", "-C", str(ROOT), *a], capture_output=True, text=True, timeout=120)
    g("add", OUT.name)
    if g("diff", "--cached", "--quiet").returncode == 0:
        print("바뀐 것 없음")
        return
    g("-c", "user.name=dashboard-bot", "-c", "user.email=dashboard-bot@users.noreply.github.com",
      "commit", "-q", "-m", f"AI 사용량 {data['at']}", "--", OUT.name)
    for _ in range(3):
        g("pull", "--rebase", "--autostash", "-q")
        if g("push", "-q").returncode == 0:
            print("✔ 올림")
            return
    print("✘ 올리기 실패 — 다음 차례에 다시")


if __name__ == "__main__":
    d = collect()
    for i in d["items"]:
        if i.get("err"):
            print(f"· {i['name']}: {i['err']}")
        elif i.get("kind") == "pct":
            print(f"· {i['name']} {i.get('label')}: {i['used']}% 씀 · {round(100 - i['used'], 1)}% 남음 · 초기화 {i.get('reset')}")
        else:
            print(f"· {i['name']}: 오늘 {i['today']}장 · 7일 {i['week']}장 · 마지막 한도 {i.get('last_limit') or '없음'}{' (지금 막힘)' if i.get('blocked') else ''}")
    if "--push" in sys.argv:
        push(d)

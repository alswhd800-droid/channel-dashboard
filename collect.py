#!/usr/bin/env python3
"""유튜브 채널 대시보드 수집기.

1시간마다 실행: 채널·영상 공개 통계를 받아 data/에 쌓고, docs/index.html(대시보드)을 새로 만든다.
  python3 collect.py            # 수집 + 알림 + 대시보드 생성
  python3 collect.py --check    # 채널 찾기만 확인(핸들 → 채널 이름·구독자)
  python3 collect.py --build    # 수집 없이 저장된 데이터로 대시보드만 다시 생성
키: 환경변수 YOUTUBE_API_KEY 또는 같은 폴더 .env (값은 절대 출력하지 않음)
    텔레그램 알림(선택): TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID

- 쇼츠 구분: 3분 이하 영상만 youtube.com/shorts/ID 주소가 열리는지로 판별(결과 캐시)
- 광고 수익 조건 진행률(팬 후원 단계는 안 봄): 공개 API로 알 수 없는 시청 시간은 '본편 조회수 × 영상 길이 × 평균 시청 비율'로 추정
- 알림: 급등(1시간 조회수가 평소의 3배 이상·50회 이상), 새 영상, 24시간 성적, 구독자·조회수 목표, 수익 조건
- 새 영상 성적: 올린 뒤 6·24·48시간 조회수를 같은 채널·같은 종류(쇼츠/본편) 영상의 중간값과 비교
- 벤치마크: benchmarks.json 채널의 최근 영상을 6시간마다 확인
"""
import json
import os
import re
import statistics
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent
DATA, DOCS = ROOT / "data", ROOT / "docs"
KST = timezone(timedelta(hours=9))
API = "https://www.googleapis.com/youtube/v3/"
DASHBOARD_URL = "https://alswhd800-droid.github.io/channel-dashboard/"
TOPIC_ALERTS = False   # 11-30 소재 추천 메뉴를 없애면서 끔
TOPIC_ALERT_MIN = 80   # 🎯 소재 추천 알림 기준 점수
TOPIC_ALERT_TOP = 3    # 채널마다 점수 높은 몇 개만 알림(2026-09-27 추천이 채널당 20개로 늘어서 — 텔레그램 4,000자 넘지 않게)
RETENTION = 0.35              # 본편 평균 시청 비율 가정(시청 시간 추정용)
EARLY_HOURS = (6, 24, 48)     # 새 영상 성적 확인 시점
SURGE_MIN_PER_HOUR = 50       # 급등: 1시간 조회수 최소
SURGE_RATIO = 3               # 급등: 평소 시간당 조회수의 몇 배
BENCH_EVERY_HOURS = 6
SUBS_GOALS = (10, 50, 100, 300, 500, 1000, 5000, 10000, 50000, 100000)
VIDEO_GOALS = (1000, 10000, 100000, 1000000)
CHANNEL_GOALS = (10000, 100000, 1000000, 10000000)

# 유튜브 파트너 프로그램 광고 수익 조건(유튜브 고객센터 72851, 2026-09 확인)
#   구독자 1,000명 + (최근 12개월 공개 본편 시청 시간 4,000시간 또는 최근 90일 공개 쇼츠 유효 조회수 1,000만 회)
#   11-15 사용자 "광고수익조건도 유효조회수 기준으로 되어야하는데" — 분석 API 가 연결된 채널은 유튜브가 세는 값(collect_engaged 의 ypp)을 쓴다
# 2027-02-01부터 새로 신청하는 채널은 시청 시간 8,000시간 또는 쇼츠 2,000만 회(유튜브 블로그 2026-08-10)
ADS = {"subs": 1000, "watch": 4000, "shorts90": 10_000_000}
ADS_NEW = {"date": "2027-02-01", "watch": 8000, "shorts90": 20_000_000}

# 유효 조회수(2026-10-05 사용자 요청): 공개 API엔 없어서 유튜브 분석 API를 채널 주인 OAuth(읽기 전용)로 받는다.
#   깃허브는 비밀값 YT_OAUTH = {"client_id","client_secret","tokens":{채널ID: refresh_token}}, 맥은 ~/.channel-dashboard/ 파일.
#   분석 수치는 하루 한두 번만 바뀌어서 3시간마다만 받는다(무료, 할당량 여유).
ENGAGED_EVERY_HOURS = 3
ENGAGED_VER = 2
ANALYTICS_API = "https://youtubeanalytics.googleapis.com/v2/reports"
BOOKED_EVERY_MIN = 30   # 예약 영상(같은 OAuth 의 youtube.readonly) — 채널당 2유닛, 30분마다
COMMENTS_EVERY_HOURS = 6
COMMENTS_VER = 2


def env_value(name):
    val = os.environ.get(name, "").strip()
    env = ROOT / ".env"
    if not val and env.exists():
        for line in env.read_text(encoding="utf-8").splitlines():
            if line.startswith(name + "="):
                val = line.split("=", 1)[1].strip()
    return val


KEY = None


def get(method, **params):
    url = API + method + "?" + urllib.parse.urlencode({**params, "key": KEY})
    for attempt in range(3):
        try:
            with urllib.request.urlopen(url, timeout=30) as r:
                return json.load(r)
        except urllib.error.HTTPError as e:
            body = e.read().decode("utf-8", "ignore")
            if e.code >= 500 and attempt < 2:
                time.sleep(3)
                continue
            try:
                err = json.loads(body)["error"]
                reason = err.get("details", [{}])[0].get("reason") or err["errors"][0].get("reason")
                msg = f"{err.get('code')} {reason}: {err.get('message', '')[:200]}"
            except Exception:
                msg = f"{e.code}"
            raise SystemExit(f"유튜브 API 오류 ({method}) {msg}")  # 주소(키 포함)는 출력하지 않음
        except urllib.error.URLError:
            if attempt < 2:
                time.sleep(3)
                continue
            raise


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def is_short(vid):
    """youtube.com/shorts/ID가 그대로 열리면(200) 쇼츠, 일반 영상 주소로 넘기면(303) 본편. 확인 실패 시 None"""
    req = urllib.request.Request(f"https://www.youtube.com/shorts/{vid}", method="HEAD",
                                 headers={"User-Agent": "Mozilla/5.0", "Accept-Language": "ko-KR"})
    try:
        with urllib.request.build_opener(_NoRedirect).open(req, timeout=15) as r:
            return r.status == 200
    except urllib.error.HTTPError as e:
        return False if 300 <= e.code < 400 else None
    except Exception:
        return None


def seconds(iso):
    m = re.match(r"P(?:(\d+)D)?T?(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?", iso or "")
    if not m:
        return 0
    d, h, mi, s = (int(x or 0) for x in m.groups())
    return ((d * 24 + h) * 60 + mi) * 60 + s


def parse_time(s):
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


def load(name, default):
    p = DATA / name
    return json.loads(p.read_text(encoding="utf-8")) if p.exists() else default


def save(name, obj):
    DATA.mkdir(exist_ok=True)
    (DATA / name).write_text(json.dumps(obj, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")


def fmt(n):
    n = float(n)
    if abs(n) >= 1e8:
        return f"{n / 1e8:,.1f}".rstrip("0").rstrip(".") + "억"
    if abs(n) >= 1e4:
        return f"{n / 1e4:,.1f}".rstrip("0").rstrip(".") + "만"
    return f"{int(round(n)):,}"


def fetch_uploads(uploads, limit=None):
    ids, token = [], None
    while True:
        params = {"part": "contentDetails", "playlistId": uploads, "maxResults": 50}
        if token:
            params["pageToken"] = token
        try:
            r = get("playlistItems", **params)
        except SystemExit as e:
            if "playlistNotFound" in str(e):  # 영상이 하나도 없는 채널
                return ids
            raise
        ids += [it["contentDetails"]["videoId"] for it in r.get("items", [])]
        token = r.get("nextPageToken")
        if not token or (limit and len(ids) >= limit):
            return ids[:limit] if limit else ids


def video_record(v, name, old):
    dur = seconds(v["contentDetails"].get("duration"))
    short = old.get("short")
    if short is None:
        short = is_short(v["id"]) if dur <= 180 else False
        if short is None:
            short = None if dur > 60 else True  # 확인 실패: 다음 실행 때 다시 확인
    thumbs = v["snippet"].get("thumbnails", {})
    st = v.get("statistics", {})
    return {"ch": name, "title": v["snippet"]["title"], "published": v["snippet"]["publishedAt"], "dur": dur, "short": short,
            "views": int(st.get("viewCount", 0)), "likes": int(st.get("likeCount", 0)), "comments": int(st.get("commentCount", 0)),
            "public": v.get("status", {}).get("privacyStatus", "public") == "public",
            "thumb": (thumbs.get("medium") or thumbs.get("default") or {}).get("url", "")}


# ---------------------------------------------------------------- 수익 창출

def rate(hist, name, key, days=7):
    """최근 며칠 하루 평균 증가량(기록이 2일 이상 있을 때)"""
    ds = [d for d in sorted(hist["daily"]) if name in hist["daily"][d]][-(days + 1):]
    if len(ds) < 2:
        return None
    first, last = hist["daily"][ds[0]][name][key], hist["daily"][ds[-1]][name][key]
    span = (datetime.fromisoformat(ds[-1]) - datetime.fromisoformat(ds[0])).days or 1
    return (last - first) / span


def monetization(now, name, snap, mine, hist, ypp=None):
    """광고 수익 조건 하나만: 구독자(필수) + 본편 시청 시간 또는 쇼츠 유효 조회수(둘 중 하나).
    ypp(분석 연결 채널, ypp_numbers) 가 있으면 유튜브가 세는 값 그대로, 없으면 공개 조회수로 추정(src='estimate' — 쇼츠는 유효 조회수가 아니라 실제보다 크게 나옴)."""
    in_days = lambda v, n: parse_time(v["published"]) >= now - timedelta(days=n)
    public = [v for v in mine if v.get("public", True)]
    longs = [v for v in public if not v["short"] and in_days(v, 365)]
    avg_long = (sum(v["dur"] for v in longs) / len(longs)) if longs else 0
    if ypp and ypp.get("upto"):
        src, per_view = "analytics", ypp.get("per_view_min")
        cur = {"subs": snap["subs"], "watch": ypp["watch_h"], "shorts90": ypp["shorts90"]}
        speed = {"subs": rate(hist, name, "subs"), "shorts90": ypp.get("sp_shorts"), "watch": ypp.get("sp_watch")}
    else:
        src, per_view = "estimate", (avg_long * RETENTION / 60 if avg_long else None)
        watch = sum(v["views"] * v["dur"] * RETENTION for v in longs) / 3600
        lr = rate(hist, name, "long_views")
        cur = {"subs": snap["subs"], "watch": round(watch, 1), "shorts90": sum(v["views"] for v in public if v["short"] and in_days(v, 90))}
        speed = {"subs": rate(hist, name, "subs"), "shorts90": rate(hist, name, "shorts_views"),
                 "watch": (lr * avg_long * RETENTION / 3600) if lr is not None else None}
    window = {"subs": None, "watch": 365, "shorts90": 90}   # 기간 안에 채워야 하는 조건(오래된 것은 빠져나감)
    deadline = datetime.fromisoformat(ADS_NEW["date"]).replace(tzinfo=KST)
    days_left = max(0, (deadline - now).days)
    items = []
    est = src == "estimate"
    for key, label, unit in (("subs", "구독자", "명"), ("watch", "본편 시청 시간 · 최근 12개월" + ("(추정)" if est else ""), "시간"),
                             ("shorts90", "쇼츠 조회수 · 최근 90일(추정 — 유효 조회수 아님)" if est else "쇼츠 유효 조회수 · 최근 90일", "회")):
        goal, sp = ADS[key], speed[key]
        left = max(0, goal - cur[key])
        eta = None if left == 0 else (round(left / sp) if sp and sp > 0 else None)
        stuck = bool(window[key] and left and sp and sp > 0 and sp * window[key] < goal)  # 지금 속도로는 기간 안에 못 채움
        if key == "shorts90":
            need = goal / 90 if days_left >= 90 else (left / days_left if days_left else None)
        else:
            need = left / days_left if days_left else None
        items.append({"key": key, "label": label, "unit": unit, "cur": cur[key], "goal": goal,
                      "pct": min(100.0, cur[key] / goal * 100), "left": left, "eta": eta, "speed": sp,
                      "stuck": stuck, "need_per_day": None if left == 0 or need is None else round(need, 1)})
    by = {i["key"]: i for i in items}
    path = max(by["watch"]["pct"], by["shorts90"]["pct"])  # 시청 시간 또는 쇼츠 조회수 중 하나만 채우면 됨
    overall = min(by["subs"]["pct"], path)
    # 남은 시청 시간을 본편 조회수로 환산(분석 연결 = 실제 본편 1회당 시청 분, 추정 = 영상 평균 길이 × 평균 시청 비율)
    views_left = round(by["watch"]["left"] * 60 / per_view) if per_view else None
    ads = {"key": "ads", "name": "광고 수익", "items": items, "overall": overall, "done": overall >= 100,
           "best_path": "watch" if by["watch"]["pct"] >= by["shorts90"]["pct"] else "shorts90",
           "block": "subs" if by["subs"]["pct"] <= path else ("watch" if by["watch"]["pct"] >= by["shorts90"]["pct"] else "shorts90"),
           "avg_long": round(avg_long), "views_left": views_left, "per_view_min": round(per_view, 1) if per_view else None,
           "src": src, "upto": ypp.get("upto") if not est else None}
    return {"tiers": [ads], "retention": RETENTION, "days_left": days_left, "new_rules": ADS_NEW}


# ---------------------------------------------------------------- 알림

def telegram(text):
    token, chat = env_value("TELEGRAM_BOT_TOKEN"), env_value("TELEGRAM_CHAT_ID")
    if not (token and chat):
        return False
    body = urllib.parse.urlencode({"chat_id": chat, "text": text[:4000], "disable_web_page_preview": "true"}).encode()
    try:
        with urllib.request.urlopen(f"https://api.telegram.org/bot{token}/sendMessage", body, timeout=20) as r:
            return r.status == 200
    except Exception as e:
        print(f"! 텔레그램 전송 실패: {type(e).__name__}")  # 토큰이 든 주소는 출력하지 않음
        return False


def thin(points, now, keep_hours=3, key=lambda p: p[0]):
    """10분마다 쌓이는 기록 줄이기: 최근 3시간은 전부, 그보다 오래된 건 1시간에 1개만"""
    out, last = [], None
    for p in points:
        t = datetime.fromisoformat(key(p))
        if now - t <= timedelta(hours=keep_hours):
            out.append(p)
            continue
        hour = t.strftime("%Y%m%d%H")
        if hour != last:
            out.append(p)
            last = hour
    return out


def views_near(points, when, tolerance):
    """시각 when 이전의 가장 가까운 기록 (시각, 조회수). tolerance보다 멀면 None"""
    best = None
    for t, n in points:
        dt = datetime.fromisoformat(t)
        if dt <= when + timedelta(minutes=5) and (best is None or dt > best[0]):
            best = (dt, n)
    return best if best and when - best[0] <= tolerance else None


def median_early(early, videos, ch, short, hour, exclude):
    vals = [e[str(hour)][1] for vid, e in early.items()
            if vid != exclude and str(hour) in e and vid in videos and videos[vid]["ch"] == ch and bool(videos[vid]["short"]) == bool(short)]
    return statistics.median(vals) if vals else None


def sync_live_channels(channels, by_id):
    """유튜브 API 에서 받은 실제 채널명·핸들이 channels.json 과 다르면 자동 동기화한다.
    기존 이름은 old_names 맨 앞에 보존해 과거 기록·링크·필터가 100% 끊기지 않게 잇는다."""
    changed = False
    for entry in channels:
        ch = by_id.get(entry.get("id"))
        if not ch:
            continue
        sn = ch.get("snippet") or {}
        live_title = (sn.get("title") or "").strip()
        live_handle = (sn.get("customUrl") or "").strip()
        if live_handle and not live_handle.startswith("@"):
            live_handle = "@" + live_handle
        # pin_name: 유튜브 이름 변경 한도(14일 2회)로 실제 이름이 아직 옛 이름일 때 새 이름을 먼저 보이게 고정.
        # 실제 이름이 pin_name 과 같아지면 고정을 스스로 푼다(12-19 머슬스캔 → 시국 zip, 유튜브 변경은 12-23 부터).
        pin = (entry.get("pin_name") or "").strip()
        if pin:
            if live_title == pin:
                entry.pop("pin_name", None)
                changed = True
            live_title = ""
        if live_title and live_title != entry.get("name"):
            old_n = entry.get("name")
            olds = [x for x in (entry.get("old_names") or []) if x and x != live_title]
            if old_n and old_n not in olds:
                olds.insert(0, old_n)
            entry["name"] = live_title
            if olds:
                entry["old_names"] = olds
            changed = True
            print(f"↻ 채널명 자동 동기화: {old_n} → {live_title}" + (f" ({live_handle})" if live_handle else ""))
        if live_handle:
            hs = list(entry.get("handles") or [])
            if not hs or hs[0].lower() != live_handle.lower():
                hs = [live_handle] + [h for h in hs if h.lower() != live_handle.lower()]
                entry["handles"] = hs
                changed = True
    if changed:
        try:
            lines = ["["] + [
                "  " + json.dumps(e, ensure_ascii=False) + ("," if idx < len(channels) - 1 else "")
                for idx, e in enumerate(channels)
            ] + ["]\n"]
            (ROOT / "channels.json").write_text("\n".join(lines), encoding="utf-8")
        except OSError:
            pass
    return changed


def migrate_aux_stores(channels):
    """engaged · audience · reach · comments · booked · bench 저장 파일의 옛 채널명 키를 새 이름으로 일괄 이관한다."""
    alias = {o: e["name"] for e in channels for o in e.get("old_names", [])}
    listed = {e["name"] for e in channels if e.get("name")}
    if not alias:
        return
    for fname, dict_keys, list_key in (
        ("engaged.json", ("channels", "ypp"), None),
        ("audience.json", ("channels",), None),
        ("reach.json", ("channels",), None),
        ("comments.json", ("channels",), None),
        ("booked.json", ("channels",), "items"),
    ):
        d = load(fname, None)
        if not isinstance(d, dict):
            continue
        dirty = False
        for dk in dict_keys:
            if isinstance(d.get(dk), dict):
                nd = _remap_dict(d[dk], alias, listed)
                if nd != d[dk]:
                    d[dk] = nd
                    dirty = True
        if list_key and isinstance(d.get(list_key), list):
            new_items = []
            for x in d[list_key]:
                if isinstance(x, dict):
                    nc = alias.get(x.get("ch"), x.get("ch"))
                    if nc in listed:
                        if nc != x.get("ch"):
                            dirty = True
                        new_items.append(dict(x, ch=nc))
                    else:
                        dirty = True
            if dirty:
                d[list_key] = new_items
        if dirty:
            save(fname, d)
    b = load("bench.json", None)
    if isinstance(b, dict) and isinstance(b.get("channels"), list):
        dirty = False
        for c in b["channels"]:
            if isinstance(c, dict) and c.get("for") in alias:
                c["for"] = alias[c["for"]]
                dirty = True
        if dirty:
            save("bench.json", b)


def rename_channels(channels, hist, money_hist, videos, alerts):
    """channels.json의 old_names(예전 표시 이름) 기록을 새 이름으로 옮긴다 — 채널 이름을 바꿔도 그래프·주간 기록이 이어진다.
    같은 채널을 두 이름으로 잠깐 같이 모은 때(2026-09-27 이유상자 = The Paradox Desk)는 새 이름 기록을 두고 옛 이름 쪽을 지운다(두 번 더해지지 않게)."""
    for entry in channels:
        new = entry["name"]
        q_new = urllib.parse.quote(new)
        for old in entry.get("old_names", []):
            q_old = urllib.parse.quote(old)
            for snap in list(hist["daily"].values()) + [h["ch"] for h in hist["hourly"]]:
                if old in snap:
                    snap.setdefault(new, snap.pop(old))
            for day in money_hist.values():
                if old in day:
                    day.setdefault(new, day.pop(old))
            for v in videos.values():
                if v.get("ch") == old:
                    v["ch"] = new
            for a in alerts["items"]:
                if a.get("ch") == old:
                    a["ch"] = new
                u = a.get("url") or ""
                if u and (f"/{old}" in u or f"/{q_old}" in u):
                    a["url"] = u.replace(f"/{q_old}", f"/{q_new}").replace(f"/{old}", f"/{new}")
            # 목표 알림 기록 키에도 채널 이름이 들어간다 → 같이 옮긴다. 안 옮기면 이름 바꾼 날 이미 지난 목표가 다시 뜬다
            # (11-09 거인의무덤→스튜디오 이면 5건·오름→플레이트미디어 1건). 이미 다시 뜬 것은 지운다
            seen, again = alerts["seen"], set()
            for i, k in enumerate(seen):
                for pre in ("subs", "chviews", "money"):
                    if k.startswith(f"{pre}:{old}:"):
                        seen[i] = f"{pre}:{new}:" + k[len(pre) + len(old) + 2:]
                        if seen[i] in seen[:i] + seen[i + 1:] and pre != "money":
                            goal = seen[i].rsplit(":", 1)[1]
                            again.add(f"구독자 {fmt(goal)}명 돌파 🎉" if pre == "subs" else f"채널 전체 조회수 {fmt(goal)}회 돌파 🎉")
            alerts["seen"] = list(dict.fromkeys(seen))
            if again:
                alerts["items"] = [a for a in alerts["items"] if not (a.get("type") == "goal" and a.get("ch") == new and a.get("title") in again)]


def name_alias():
    """channels.json old_names → 지금 이름. 맥 쪽 파일(제작비·소재 추천·업로드 일정)은 옛 이름을 그대로 쓸 수 있어서(11-09 채널 개편)"""
    try:
        chans = json.loads((ROOT / "channels.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return {o: e["name"] for e in chans for o in e.get("old_names", [])}


def listed_channels():
    """channels.json 에 있는 활성 채널 이름 목록(표시 순서 유지)."""
    try:
        return [e["name"] for e in json.loads((ROOT / "channels.json").read_text(encoding="utf-8")) if e.get("name")]
    except (OSError, ValueError):
        return []


def _remap_dict(d, alias, allow=None):
    """옛 채널 이름 키를 새 이름으로 옮기되, 새 이름이 이미 있으면 새 이름 값을 우선한다."""
    out = {}
    for k, v in (d or {}).items():
        nk = alias.get(k, k)
        if allow is not None and nk not in allow:
            continue
        if nk not in out or k == nk:
            out[nk] = v
    return out


# ---------------------------------------------------------------- 수집

# ---------------------------------------------------------------- 유효 조회수(유튜브 분석 API)
def engaged_auth():
    """유효 조회수용 OAuth 값. 없으면 None. 토큰·비밀값은 절대 출력하지 않는다"""
    raw = os.environ.get("YT_OAUTH", "").strip()
    if raw:
        try:
            return json.loads(raw)
        except ValueError:
            print("! YT_OAUTH 형식 오류 — 유효 조회수 건너뜀")
            return None
    d = Path.home() / ".channel-dashboard"
    try:
        cl = json.loads((d / "oauth_client.json").read_text(encoding="utf-8"))
        tok = json.loads((d / "yt_tokens.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return {"client_id": cl["client_id"], "client_secret": cl["client_secret"], "tokens": {k: v["refresh_token"] for k, v in tok.items()}}


_ACCESS = {}


def access_tokens(auth):
    """채널ID → 분석 API 접근 토큰(1시간짜리, 한 번 실행 안에서 다시 씀)"""
    if _ACCESS:
        return _ACCESS
    for key, rt in (auth.get("tokens") or {}).items():
        try:
            req = urllib.request.Request("https://oauth2.googleapis.com/token", method="POST", data=urllib.parse.urlencode(
                {"client_id": auth["client_id"], "client_secret": auth["client_secret"], "refresh_token": rt, "grant_type": "refresh_token"}).encode())
            with urllib.request.urlopen(req, timeout=30) as r:
                _ACCESS[key] = json.load(r)["access_token"]
        except (urllib.error.URLError, KeyError, ValueError) as e:
            print(f"! 유튜브 분석 연결 하나 실패({getattr(e, 'code', type(e).__name__)}) — 만료됐으면 다시 연결 필요")
    return _ACCESS


def _analytics(token, cid, start, end, metrics, **extra):
    url = ANALYTICS_API + "?" + urllib.parse.urlencode({"ids": f"channel=={cid}", "startDate": start, "endDate": end, "metrics": metrics, **extra})
    with urllib.request.urlopen(urllib.request.Request(url, headers={"Authorization": "Bearer " + token}), timeout=60) as r:
        return json.load(r)


def collect_engaged(now, info):
    """영상별 유효 조회수(engagedViews)·분석 조회수(views)·평균 시청 비율·시청 시간·좋아요·싫어요·구독 증감·공유·최근 7일 유효 조회수.
    채널마다 그 채널 토큰을 먼저 쓰고, 403이면 다른 토큰으로(관리자 권한이 있는 채널) 시도한다. 아무 토큰도 안 되면 '연결 안 됨'."""
    old = load("engaged.json", {})
    names = {c["name"] for c in info}
    auth = engaged_auth()
    if (old.get("ver") == ENGAGED_VER and old.get("at") and now - datetime.fromisoformat(old["at"]) < timedelta(hours=ENGAGED_EVERY_HOURS) and names <= set(old.get("channels", {}))
            and "ypp" in old and all(r.get("ok") or c["id"] not in ((auth or {}).get("tokens") or {}) for c in info for r in [old["channels"].get(c["name"], {})])):
        return   # 새로 연결한 채널이 '연결 안 됨'으로 남아 있으면 3시간을 기다리지 않는다
    if not auth:
        return
    access = access_tokens(auth)
    if not access:
        old.update(at=now.isoformat(timespec="minutes"), err="연결이 모두 만료됨 — 다시 연결 필요")
        save("engaged.json", old)
        return
    end, start7 = now.strftime("%Y-%m-%d"), (now - timedelta(days=7)).strftime("%Y-%m-%d")
    out = {"ver": ENGAGED_VER, "at": now.isoformat(timespec="minutes"), "err": None, "channels": {}, "videos": dict(old.get("videos") or {}),
           "ypp": {k: v for k, v in (old.get("ypp") or {}).items() if k in names}}
    for c in info:
        res = {"ok": False, "err": "연결 안 됨"}
        for key in ([c["id"]] if c["id"] in access else []) + [k for k in access if k != c["id"]]:
            full_m = True
            try:
                life = _analytics(access[key], c["id"], "2010-01-01", end,
                                  "engagedViews,views,averageViewPercentage,averageViewDuration,subscribersGained,subscribersLost,likes,dislikes,shares",
                                  dimensions="video", sort="-engagedViews", maxResults=200)
                week = _analytics(access[key], c["id"], start7, end, "engagedViews", dimensions="video", sort="-engagedViews", maxResults=200)
            except urllib.error.HTTPError as e:
                if e.code in (401, 403):
                    continue
                if e.code == 400:
                    full_m = False
                    try:
                        life = _analytics(access[key], c["id"], "2010-01-01", end, "engagedViews,views,averageViewPercentage,subscribersGained",
                                          dimensions="video", sort="-engagedViews", maxResults=200)
                        week = _analytics(access[key], c["id"], start7, end, "engagedViews", dimensions="video", sort="-engagedViews", maxResults=200)
                    except urllib.error.HTTPError as e2:
                        res = {"ok": False, "err": f"분석 API 오류 {e2.code}"}
                        break
                else:
                    res = {"ok": False, "err": f"분석 API 오류 {e.code}"}
                    break
            except urllib.error.URLError as e:
                res = {"ok": False, "err": f"분석 API 연결 실패 {type(e).__name__}"}
                break
            w = {r[0]: r[1] for r in week.get("rows") or []}
            tot_likes, tot_dis = 0, 0
            for row in life.get("rows") or []:
                if full_m:
                    vid, eng, views, avp, avd, subs, subs_lost, likes, dislikes, shares = row
                    rec = {"eng": int(eng), "views": int(views), "avp": round(float(avp), 1), "avd": int(round(float(avd))),
                           "subs": int(subs), "subs_lost": int(subs_lost), "likes": int(likes), "dislikes": int(dislikes),
                           "shares": int(shares), "eng7": int(w.get(vid, 0))}
                    tot_likes += int(likes)
                    tot_dis += int(dislikes)
                else:
                    vid, eng, views, avp, subs = row
                    rec = {"eng": int(eng), "views": int(views), "avp": round(float(avp), 1), "subs": int(subs), "eng7": int(w.get(vid, 0))}
                out["videos"][vid] = rec
            res = {"ok": True, "err": None, "n": len(life.get("rows") or []),
                   **({"likes": tot_likes, "dislikes": tot_dis} if full_m else {})}
            try:
                out["ypp"][c["name"]] = ypp_numbers(access[key], c["id"], now)
            except (urllib.error.HTTPError, urllib.error.URLError) as e:   # 못 받으면 지난 값 그대로(수익 조건 화면은 '언제 기준'을 같이 보여 줌)
                print(f"! 수익 조건 수치 실패: {c['name']} {getattr(e, 'code', type(e).__name__)}")
            break
        out["channels"][c["name"]] = res
    save("engaged.json", out)
    print("· 유효 조회수: " + ", ".join(f"{n} {str(r['n']) + '편' if r['ok'] else r['err']}" for n, r in out["channels"].items()))


def ypp_numbers(token, cid, now):
    """광고 수익 조건에 유튜브가 세는 값: 최근 90일 쇼츠 유효 조회수 · 최근 12개월 본편(일반+라이브) 시청 시간,
    하루 속도(분석 수치가 있는 마지막 7일 평균)와 본편 1회당 시청 분. 분석 수치는 2~3일 늦어서 upto(마지막 날)를 같이 둔다."""
    day = lambda n: (now - timedelta(days=n)).strftime("%Y-%m-%d")
    end, LONG = now.strftime("%Y-%m-%d"), ("videoOnDemand", "liveStream")
    rows = _analytics(token, cid, day(89), end, "engagedViews,estimatedMinutesWatched", dimensions="day,creatorContentType", sort="day").get("rows") or []
    year = _analytics(token, cid, day(364), end, "views,estimatedMinutesWatched", dimensions="creatorContentType").get("rows") or []
    sh, lg = {}, {}
    for d, kind, eng, mins in rows:
        if kind == "shorts":
            sh[d] = sh.get(d, 0) + int(eng)
        elif kind in LONG:
            lg[d] = lg.get(d, 0) + int(mins)
    upto = max((r[0] for r in rows), default=None)
    week = [(datetime.fromisoformat(upto) - timedelta(days=i)).strftime("%Y-%m-%d") for i in range(7)] if upto else []
    lviews, lmins = sum(int(r[1]) for r in year if r[0] in LONG), sum(int(r[2]) for r in year if r[0] in LONG)
    return {"shorts90": sum(sh.values()), "watch_h": round(lmins / 60, 1), "long_views": lviews, "upto": upto,
            "sp_shorts": round(sum(sh.get(d, 0) for d in week) / 7) if week else None,
            "sp_watch": round(sum(lg.get(d, 0) for d in week) / 7 / 60, 1) if week else None,
            "per_view_min": round(lmins / lviews, 2) if lviews else None}


def _data_api(token, method, **params):
    """데이터 API 를 채널 주인 OAuth 로(비공개·예약 영상까지 보임)"""
    url = API + method + "?" + urllib.parse.urlencode(params)
    with urllib.request.urlopen(urllib.request.Request(url, headers={"Authorization": "Bearer " + token}), timeout=60) as r:
        return json.load(r)


def collect_booked(now, info):
    """예약 영상(11-15 사용자 "채널 대시보드에 예약업로드 된거랑.. 우리 채널 추가된거 완벽하게.. 넣어줄래?"): API 키로는 비공개라 안 보여서
    업로드 기록 파일(일정.py → schedule.json)에만 기대던 것을, 분석 연결 채널은 그 채널 토큰(youtube.readonly)으로 업로드 목록 최근 50개에서
    공개 예약(publishAt)이 걸린 영상을 직접 읽는다 — 기록을 안 남긴 예약도 일정에 뜨고, 시각은 스튜디오 값이 이긴다."""
    old = load("booked.json", {})
    names = {c["name"] for c in info}
    if old.get("at") and now - datetime.fromisoformat(old["at"]) < timedelta(minutes=BOOKED_EVERY_MIN) and names <= set(old.get("channels", {})):
        return
    auth = engaged_auth()
    access = access_tokens(auth) if auth else {}
    if not access:
        return
    out = {"at": now.isoformat(timespec="minutes"), "channels": {}, "items": []}
    for c in info:
        tok = access.get(c["id"])
        if not tok:
            out["channels"][c["name"]] = {"ok": False, "err": "연결 안 됨"}
            continue
        try:
            pl = _data_api(tok, "playlistItems", part="contentDetails,status", playlistId="UU" + c["id"][2:], maxResults=50)
            ids = [i["contentDetails"]["videoId"] for i in pl.get("items", []) if (i.get("status") or {}).get("privacyStatus") != "public"]
            got = _data_api(tok, "videos", part="status,snippet,contentDetails", id=",".join(ids)).get("items", []) if ids else []
        except (urllib.error.HTTPError, urllib.error.URLError) as e:
            out["channels"][c["name"]] = {"ok": False, "err": f"오류 {getattr(e, 'code', type(e).__name__)}"}
            out["items"] += [x for x in old.get("items") or [] if x["ch"] == c["name"]]   # 이번에 못 읽으면 지난 목록 그대로
            continue
        mine = [{"id": v["id"], "ch": c["name"], "kind": "쇼츠" if seconds(v["contentDetails"].get("duration")) <= 180 else "본편",
                 "t": parse_time(v["status"]["publishAt"]).astimezone(KST).strftime("%Y-%m-%d %H:%M"), "ep": v["snippet"]["title"][:60]}
                for v in got if (v.get("status") or {}).get("publishAt")]
        out["items"] += mine
        out["channels"][c["name"]] = {"ok": True, "n": len(mine)}
    out["items"].sort(key=lambda x: x["t"])
    save("booked.json", out)
    print("· 예약 영상(스튜디오): " + ", ".join(f"{n} {r['n'] if r['ok'] else r['err']}" for n, r in out["channels"].items()))


# ---------------------------------------------------------------- 누가 보는지(유튜브 분석 API, 2026-10-22 개편)
AUDIENCE_EVERY_HOURS = 6
AUDIENCE_VER = 2


def collect_audience(now, info):
    """채널마다 시청자: 나이×성별(90일)·국가·유입 경로·검색어·기기·구독 여부·쇼츠/본편(28일) + 최근 90일 일별(조회·유효·시청 시간·구독 +/−·좋아요·공유·싫어요·댓글)
    + 수익(파트너 채널, 수익 읽기 권한이 있을 때만). 분석 수치는 하루 한두 번 바뀌어서 6시간마다만 받는다."""
    old = load("audience.json", {})
    names = {c["name"] for c in info}
    auth = engaged_auth()
    keys = sorted((auth or {}).get("tokens") or {})
    if (old.get("ver") == AUDIENCE_VER and old.get("at") and now - datetime.fromisoformat(old["at"]) < timedelta(hours=AUDIENCE_EVERY_HOURS) and names <= set(old.get("channels", {}))
            and old.get("keys") == keys):   # 새로 연결한 채널이 있으면 6시간을 기다리지 않는다
        return
    access = access_tokens(auth) if auth else {}
    if not access:
        return
    day = lambda n: (now - timedelta(days=n)).strftime("%Y-%m-%d")
    end, s28, s90 = now.strftime("%Y-%m-%d"), day(28), day(90)
    out = {"ver": AUDIENCE_VER, "at": now.isoformat(timespec="minutes"), "keys": keys, "channels": {}}
    for c in info:
        prev = (old.get("channels") or {}).get(c["name"]) or {}
        tok, res, has_dis = None, {"ok": False, "err": "연결 안 됨"}, True
        for key in ([c["id"]] if c["id"] in access else []) + [k for k in access if k != c["id"]]:
            try:
                daily = _analytics(access[key], c["id"], s90, end,
                                   "views,engagedViews,estimatedMinutesWatched,averageViewDuration,subscribersGained,subscribersLost,likes,shares,dislikes,comments",
                                   dimensions="day", sort="day")
                tok = access[key]
                break
            except urllib.error.HTTPError as e:
                if e.code in (401, 403):
                    continue
                if e.code == 400:
                    has_dis = False
                    try:
                        daily = _analytics(access[key], c["id"], s90, end,
                                           "views,engagedViews,estimatedMinutesWatched,averageViewDuration,subscribersGained,subscribersLost,likes,shares",
                                           dimensions="day", sort="day")
                        tok = access[key]
                        break
                    except urllib.error.HTTPError as e2:
                        res = {"ok": False, "err": f"분석 API 오류 {e2.code}"}
                        break
                res = {"ok": False, "err": f"분석 API 오류 {e.code}"}
                break
            except urllib.error.URLError as e:
                res = {"ok": False, "err": f"분석 API 연결 실패 {type(e).__name__}"}
                break
        if not tok:   # 잠깐 막힌 거면 지난 값은 두고 오류만 표시
            out["channels"][c["name"]] = {**prev, **res, **({"stale": True} if prev.get("ok") else {})}
            continue
        miss = []

        def q(start, metrics, **extra):
            try:
                return _analytics(tok, c["id"], start, end, metrics, **extra).get("rows") or []
            except urllib.error.HTTPError as e:
                miss.append(f"{extra.get('dimensions', metrics)} {e.code}")
            except urllib.error.URLError:
                miss.append(extra.get("dimensions", metrics))
            return None

        cols = ["day", "views", "engaged", "minutes", "avd", "gained", "lost", "likes", "shares"] + (["dislikes", "comments"] if has_dis else [])
        r = {"ok": True, "err": None, "daily": {"cols": cols,
                                                "rows": [[x[0]] + [round(v) if isinstance(v, float) else v for v in x[1:]] for x in daily.get("rows") or []]}}
        rows = q(s90, "viewerPercentage", dimensions="ageGroup,gender", sort="ageGroup")
        r["age_gender"] = [[a, g, round(v, 1)] for a, g, v in rows] if rows else []
        rows = q(s28, "views,estimatedMinutesWatched", dimensions="country", sort="-views", maxResults=12)
        r["country"] = [[k, int(v), int(m)] for k, v, m in rows] if rows else []
        rows = q(s28, "views,estimatedMinutesWatched", dimensions="insightTrafficSourceType", sort="-views")
        r["traffic"] = [[k, int(v), int(m)] for k, v, m in rows] if rows else []
        rows = q(s28, "views", dimensions="insightTrafficSourceDetail", filters="insightTrafficSourceType==YT_SEARCH", sort="-views", maxResults=15)
        r["search"] = [[k, int(v)] for k, v in rows] if rows else []
        rows = q(s28, "views,estimatedMinutesWatched", dimensions="deviceType", sort="-views")
        r["device"] = [[k, int(v), int(m)] for k, v, m in rows] if rows else []
        rows = q(s28, "views,averageViewDuration", dimensions="subscribedStatus")
        r["subscribed"] = [[k, int(v), int(d)] for k, v, d in rows] if rows else []
        rows = q(s28, "views,estimatedMinutesWatched", dimensions="creatorContentType", sort="-views")
        r["content"] = [[k, int(v), int(m)] for k, v, m in rows] if rows else []
        try:   # 수익: 수익 읽기 권한(10-22 추가)으로 다시 연결한 파트너 채널만 — 403 은 '권한 없음'
            rows = _analytics(tok, c["id"], s90, end, "estimatedRevenue", dimensions="day", sort="day", currency="KRW").get("rows") or []
            r["revenue"] = [[d, round(v)] for d, v in rows]   # 원
        except urllib.error.HTTPError as e:
            r["revenue"] = None
            if e.code not in (401, 403):
                miss.append(f"수익 {e.code}")
        except urllib.error.URLError:
            r["revenue"] = prev.get("revenue")
        if miss:
            r["miss"] = miss
        out["channels"][c["name"]] = r
    save("audience.json", out)
    print("· 시청자 분석: " + ", ".join(f"{n} {'✔' if r.get('ok') else r.get('err')}" for n, r in out["channels"].items()))


# ---------------------------------------------------------------- 썸네일 노출수·노출 클릭률(2026-11-09)
#   사용자 "클릭이 왜안나오고.. 썸네일 노출이 얼마고 이런거까지 왜 영상이안뜨는거까지 다분석해ㅓ대시보드 보이게해줘"
#   분석 API(질의형)에는 노출수가 없다(videoThumbnailImpressions 는 '지원 안 하는 질의', 11-09 시험) → 리포팅 API 도달 보고서.
#   채널마다 작업(job)을 한 번 만들면 유튜브가 만든 날 전 30일치 + 매일 하루치 CSV 를 쌓아 둔다(첫 보고서는 48시간 안).
#   basic = 날짜·영상별 노출·클릭률 · combined = 거기에 트래픽 소스(탐색·추천·검색·쇼츠…) → 소스별로만 합쳐 둔다.
#   작업은 그 채널 토큰으로만 만들 수 있다(관리자 토큰은 자기 채널 작업만) → 채널마다 유효조회수_연결.py 로 한 번 허용.
#   보고서가 아직 없는 채널은 스튜디오에서 읽어 둔 값(reach/studio_*.json, 브라우저 에이전트가 읽기만)으로 채운다.
REPORTING_API = "https://youtubereporting.googleapis.com/v1/"
REACH_TYPES = {"basic": "channel_reach_basic_a1", "combined": "channel_reach_combined_a1"}
REACH_EVERY_HOURS = 6
REACH_KEEP_DAYS = 60
# 리포팅 API traffic_source_type 숫자 → 화면 갈래(분석 API·스튜디오 글자 키도 같은 갈래로)
SRC_GROUP = {"3": "BROWSE", "7": "SUGGESTED", "20": "SUGGESTED", "5": "SEARCH", "4": "CHANNEL", "9": "EXTERNAL",
             "23": "SHORTS", "24": "SHORTS", "26": "SHORTS", "27": "SHORTS", "30": "SHORTS", "32": "SHORTS",
             "SUBSCRIBER": "BROWSE", "YT_BROWSE": "BROWSE", "BROWSE": "BROWSE", "RELATED_VIDEO": "SUGGESTED", "YT_RELATED": "SUGGESTED", "SUGGESTED": "SUGGESTED",
             "END_SCREEN": "SUGGESTED", "YT_SEARCH": "SEARCH", "SEARCH": "SEARCH", "SHORTS": "SHORTS", "HASHTAGS": "SHORTS",
             "SOUND_PAGE": "SHORTS", "VIDEO_REMIXES": "SHORTS", "SHORTS_CONTENT_LINKS": "SHORTS", "YT_CHANNEL": "CHANNEL",
             "CHANNEL": "CHANNEL", "EXT_URL": "EXTERNAL", "EXTERNAL": "EXTERNAL",
             "탐색 기능": "BROWSE", "추천 동영상": "SUGGESTED", "YouTube 검색": "SEARCH", "Shorts 피드": "SHORTS", "채널 페이지": "CHANNEL",
             "외부": "EXTERNAL", "최종 화면": "SUGGESTED"}


def src_group(key):
    return SRC_GROUP.get(str(key).strip(), "OTHER")


def _rep(token, path, method="GET", body=None, **params):
    url = REPORTING_API + path + ("?" + urllib.parse.urlencode(params) if params else "")
    head = {"Authorization": "Bearer " + token, **({"Content-Type": "application/json"} if body is not None else {})}
    req = urllib.request.Request(url, method=method, data=json.dumps(body).encode() if body is not None else None, headers=head)
    with urllib.request.urlopen(req, timeout=60) as r:
        return json.load(r)


def _rep_all(token, path, key, **params):
    out, page = [], None
    while True:
        r = _rep(token, path, **params, **({"pageToken": page} if page else {}))
        out += r.get(key) or []
        page = r.get("nextPageToken")
        if not page:
            return out


def _rep_csv(token, url):
    import csv, gzip, io
    with urllib.request.urlopen(urllib.request.Request(url, headers={"Authorization": "Bearer " + token}), timeout=180) as r:
        raw = r.read()
    if raw[:2] == b"\x1f\x8b":
        raw = gzip.decompress(raw)
    return list(csv.DictReader(io.StringIO(raw.decode("utf-8-sig"))))


def _clicks(imp, ctr):
    """CTR 칸은 '노출 중 클릭 비율' — 0~1 비율로 오면 그대로, 1 넘는 값(%)이면 100으로 나눠 클릭 수로"""
    ctr = float(ctr or 0)
    return imp * (ctr / 100 if ctr > 1 else ctr)


def collect_reach(now, info):
    old = load("reach.json", {})
    auth = engaged_auth()
    keys = sorted((auth or {}).get("tokens") or {})
    oc = old.get("channels") or {}
    for o, n in name_alias().items():   # 이름을 바꾼 채널은 옛 이름 기록을 잇는다 — 안 그러면 보고서를 처음부터 다시 받다가 429(11-15 널포인트·사각지대)
        if o in oc and n not in oc:
            oc[n] = oc.pop(o)
    # 토큰이 있는데 막혔거나(API 꺼짐 등) 첫 보고서를 기다리는 채널이 있으면 1시간마다, 다 받고 있으면 6시간마다
    wait = any(not (oc.get(c["name"]) or {}).get("ok") or not (oc.get(c["name"]) or {}).get("vd") for c in info if c["id"] in keys)
    if (old.get("at") and now - datetime.fromisoformat(old["at"]) < timedelta(hours=1 if wait else REACH_EVERY_HOURS) and old.get("keys") == keys
            and {c["name"] for c in info} <= set(oc)):
        return
    access = access_tokens(auth) if auth else {}
    if not access:
        return
    cut = (now - timedelta(days=REACH_KEEP_DAYS)).strftime("%Y-%m-%d")
    end, s28 = now.strftime("%Y-%m-%d"), (now - timedelta(days=28)).strftime("%Y-%m-%d")
    out = {"at": now.isoformat(timespec="minutes"), "keys": keys, "channels": {}}
    for c in info:
        prev = (old.get("channels") or {}).get(c["name"]) or {}
        r = {k: dict(prev.get(k) or {}) for k in ("jobs", "seen", "vd", "sd", "vs")}
        r.update(ok=False, err="연결 안 됨 — 이 채널로 한 번 허용 필요", since=prev.get("since"), v28=prev.get("v28") or {}, reports=prev.get("reports", 0))
        tok = access.get(c["id"])
        if tok:
            try:
                jobs = {j["reportTypeId"]: j for j in _rep_all(tok, "jobs", "jobs")}
                for k, t in REACH_TYPES.items():
                    if t not in jobs:
                        jobs[t] = _rep(tok, "jobs", "POST", {"reportTypeId": t, "name": f"channel-dashboard {k}"})
                        print(f"· 노출 보고서 작업 만듦: {c['name']} {k}")
                    r["jobs"][k] = jobs[t]["id"]
                r["since"] = min(jobs[t].get("createTime") or now.isoformat() for t in REACH_TYPES.values())
                for k in REACH_TYPES:
                    reps = _rep_all(tok, f"jobs/{r['jobs'][k]}/reports", "reports", **({"createdAfter": r["seen"][k]} if r["seen"].get(k) else {}))
                    for rep in sorted(reps, key=lambda x: x.get("createTime", "")):
                        rows = _rep_csv(tok, rep["downloadUrl"])
                        per_day = {}
                        for x in rows:
                            day = x.get("date", "")
                            day = f"{day[:4]}-{day[4:6]}-{day[6:8]}" if len(day) == 8 else rep["startTime"][:10]
                            imp = int(float(x.get("video_thumbnail_impressions") or 0))
                            if not imp:
                                continue
                            clk = _clicks(imp, x.get("video_thumbnail_impressions_ctr"))
                            d = per_day.setdefault(day, {})
                            if k == "basic":
                                a = d.setdefault(x.get("video_id", ""), [0, 0.0])
                                a[0] += imp; a[1] += clk
                            else:
                                g = src_group(x.get("traffic_source_type"))
                                a = d.setdefault("_ch", {}).setdefault(g, [0, 0.0])
                                a[0] += imp; a[1] += clk
                                b = d.setdefault(x.get("video_id", ""), {}).setdefault(g, [0, 0.0])
                                b[0] += imp; b[1] += clk
                        if not rows:   # 그날 노출 0 이어도 '받은 날'로 남긴다(다시 받지 않게)
                            per_day.setdefault(rep["startTime"][:10], {})
                        for day, d in per_day.items():   # 같은 날 보고서가 다시 오면(보정) 새 것으로 바꾼다
                            if k == "basic":
                                r["vd"][day] = {v: [a[0], round(a[1], 2)] for v, a in d.items()}
                            else:
                                r["sd"][day] = {g: [a[0], round(a[1], 2)] for g, a in (d.pop("_ch", {}) or {}).items()}
                                r["vs"][day] = {v: {g: [a[0], round(a[1], 2)] for g, a in gs.items()} for v, gs in d.items()}
                        r["seen"][k] = rep.get("createTime") or r["seen"].get(k)
                        r["reports"] = r.get("reports", 0) + 1
                r.update(ok=True, err=None)
            except urllib.error.HTTPError as e:
                body = e.read().decode("utf-8", "replace")[:400]
                r["err"] = ("리포팅 API 꺼짐 — 구글 클라우드에서 켜야 함" if "has not been used" in body or "disabled" in body
                            else "권한 없음 — 이 채널로 다시 허용 필요" if e.code in (401, 403) else f"리포팅 API 오류 {e.code}")
            except (urllib.error.URLError, KeyError, ValueError) as e:
                r["err"] = f"리포팅 API 연결 실패 {type(e).__name__}"
        for k in ("vd", "sd", "vs"):
            r[k] = {d: v for d, v in r[k].items() if d >= cut}
        # 노출과 같은 기간의 영상별 조회·평균 시청(분석 API — 관리자 토큰도 됨)
        for key in ([c["id"]] if c["id"] in access else []) + [k for k in access if k != c["id"]]:
            got = None
            for _ in range(2):   # 가끔 500·연결 끊김이 한 번씩 난다(11-09 몸리학) → 한 번 더
                try:
                    got = _analytics(access[key], c["id"], s28, end, "views,estimatedMinutesWatched,averageViewDuration,averageViewPercentage",
                                     dimensions="video", sort="-views", maxResults=200).get("rows") or []
                    break
                except urllib.error.HTTPError as e:
                    if e.code in (401, 403):
                        break
                    time.sleep(2)
                except urllib.error.URLError:
                    time.sleep(2)
            if got is not None:
                r["v28"] = {vid: [int(v), int(m), int(d), round(float(p), 1)] for vid, v, m, d, p in got}
                r["v28_from"] = s28
                break
        out["channels"][c["name"]] = r
    save("reach.json", out)
    print("· 노출 보고서: " + ", ".join(f"{n} {str(len(r['vd'])) + '일치' if r['ok'] else r['err'][:14]}" for n, r in out["channels"].items()))


# ---------------------------------------------------------------- 댓글 단점·시청자 반응 분석(2026-12-05)
#   유튜브 데이터 API commentThreads(영상당 1유닛)로 채널별 최근/주요 영상 댓글을 6시간마다 수집,
#   채널 주인 본인 댓글은 제외하고 '영상/채널 자체를 향한 단점 지적' 6개 유형 + '질문·소재 요청' + '칭찬' + '주제 토론'으로 정밀 분류한다.
CRIT_CATS = (
    ("fact", "정보 오류·팩트 지적", "사실표 1차 사료·연도·수치를 대본 단계에서 이중 교차검증하고, 논란 주제는 양쪽 근거를 균형 있게 제시하세요"),
    ("clickbait", "제목·썸네일 낚시/어그로", "썸네일·제목에서 약속한 핵심 답변을 첫 30초 안에 바로 보여 주고, 과도한 생략·과장 문구를 줄이세요"),
    ("voice", "나레이션·발음·AI 목소리", "TTS 전수 Whisper 검수·실청음으로 어색한 발음·더듬 구간을 핀셋 재녹음하고 말 속도와 톤을 자연스럽게 맞추세요"),
    ("edit", "자막·오타·편집·음향", "최종 인코딩 전 자막 오타·싱크·BGM 볼륨(-16 LUFS)·중복 컷 여부를 체크리스트로 사전 검수하세요"),
    ("depth", "내용 깊이·전개/길이 아쉬움", "서론을 15초 내로 압축하고 숫자·사례·결론 밀도를 높여 '뻔하다·지루하다' 반응을 줄이세요"),
    ("churn", "실망·구독 이탈 신호", "기존 시청자가 기대하는 핵심 포맷·품질을 점검하고, 거부감이 컸던 편과 잘 된 편의 차이를 바로 반영하세요"),
)
_CRIT_META = {k: (lab, fix) for k, lab, fix in CRIT_CATS}

_RE_PRAISE = re.compile(
    r"잘\s*봤|잘\s*보고|재밌|재미있|유익|최고|감사|응원|구독\s*(했|눌|하고|합|갑)|좋아요\s*눌|퀄리티\s*(좋|대박|미쳤|최고)|정리\s*잘|이해\s*(가\s*)?쏙|대박|화이팅|파이팅|꿀잼|레전드|명작|흥미롭|도움\s*(이\s*)?됐|인생\s*유튜버|좋은\s*(분석|영상|정보|내용)|잘\s*만드|잘만드|목소리\s*좋|성우\s*(좋|최고)|편집\s*(좋|잘)"
)
_RE_BUT = re.compile(r"근데|그런데|하지만|다만|아쉬|아쉽|하나만|오타|발음|틀렸|틀림|잘못|수정|정정|별로|불편|거슬|시끄|안\s*들|안\s*보")
_RE_REQ = re.compile(
    r"다음엔|다음에는|다뤄\s*주|다뤄주|만들어\s*주|만들어주|분석해\s*주|분석해주|비교해\s*주|비교해주|알려\s*주세|알려주세|궁금합니다|궁금해요|궁금하네|이것도\s*해|요청합|후속편|다음\s*편|2편\s*(도|은|좀|기대|만들)"
)
# 각 단점 유형: 영상/채널 제작 자체를 겨냥한 표현만 정밀 매칭 (뉴스 대상 비판 오탐 방지)
_RE_VOICE_ANCHOR = re.compile(r"목소리|성우|발음|말투|억양|음성|낭독|더빙|기계음|TTS|로봇\s*소리|AI\s*(목소리|음성|성우|나레)")
_RE_VOICE_NEG = re.compile(r"어색|이상|불편|거슬|답답|느려|느리|빨라|빠르|티\s*(가|나|남|난)|별로|싫|못\s*듣|듣기\s*(싫|힘|불편|거슬)|고쳐|바꿔|틀렸|틀림|더듬|짜증|힘들|졸려|딱딱|기계|로봇|어눌|웅얼|부자연|읽는\s*것\s*같|읽는\s*느낌")
_RE_VOICE_GOOD = re.compile(r"(목소리|성우|발음|말투|음성)[^\n.!?]{0,12}(좋|최고|편안|깔끔|차분|꿀|멋|잘)")

_RE_EDIT_ANCHOR = re.compile(r"자막|오타(?!니)|오역|편집|화면|화질|싱크|브금|BGM|배경음|배경음악|볼륨|소리\s*(가|만|좀|너무)|잡음|노이즈|자료화면|그래프|차트|글씨|폰트|가독성|사진이|그림이|이미지가|AI\s*(그림|영상|이미지|사진)")
_RE_EDIT_NEG = re.compile(r"오타(?!니)|오역|틀렸|틀림|잘못\s*(됐|되었|나왔|적|표기|넣)|이상\s*(하|해|함|한)|겹\s*(치|쳐|침)|안\s*맞|안맞|안\s*보|안\s*들|시끄|너무\s*(크|작|빠|느)|거슬|불편|별로|구려|조잡|어지|정신\s*없|고쳐|수정\s*(해|좀|바랍)|중복|반복\s*(되|돼|하)|깨짐|깨져|끊김|끊겨|엉뚱|어색|티\s*(가|나|남|난)|화질\s*구|싱크\s*안|잘렸|잘림")
_RE_TYPO_SOLO = re.compile(r"자막\s*오타|오타(?!니)\s*(가|있|났|네|입|많|수정|좀)|오역\s*(이|있|났|네)")

_RE_CLICKBAIT = re.compile(
    r"어그로|낚시\s*(성|영상|제목|썸네일|네|냐|임|다|질|하)|낚였|클릭베이트|제목\s*(장사|사기|어그로|낚시|이랑\s*다르|과\s*다르|만\s*보고)|썸네일\s*(사기|낚시|어그로|이랑\s*다르|만\s*보고)|본론\s*(이|은)?\s*언제|언제\s*나오|시간\s*(낭비|아깝)|알맹이\s*(가\s*)?없|내용이\s*없|질질\s*끌"
)
_RE_FACT_DIRECT = re.compile(
    r"영상\s*(이|의|에서|속)?\s*(잘못|틀렸|틀림|틀린|오류|왜곡|과장|주장|구라|거짓|사실과\s*다|편향|선동|억지|오해)|"
    r"(틀린|잘못된)\s*(정보|내용|사실|수치|통계|자료|설명)|"
    r"팩트\s*(가\s*틀|체크\s*좀|오류|가\s*아닌|와\s*다르)|사실과\s*다르|사실이\s*아닙|"
    r"(조사|공부|확인|검증)\s*좀\s*(하|해|하고)|정정\s*(해|부탁|바랍)|수정\s*(해\s*주|해주|바랍|부탁)|"
    r"공포\s*조장|뇌피셜|편파적|한쪽\s*(입장|측|면)만|근거\s*(가\s*)?없|렉카|억까"
)
_RE_FACT_ANCHOR = re.compile(r"유튜버|제작자|영상|설명|자료|정보|수치|통계|연도|날짜|계산|출처")
_RE_FACT_NEG = re.compile(r"틀렸|틀림|틀린|오류|잘못\s*(됐|되었|알|나왔|적|표기|설명|전달)|아닙니다|아니에요|아닌데요|다릅니다|왜곡|누락|빼먹|빠졌|부정확|과장이\s*심|과장됐|선동|편향|편파|거짓")

_RE_DEPTH = re.compile(
    r"지루\s*(하|해|함|했)|졸려|졸림|루즈\s*(하|해)|늘어지|서론\s*(이|만)\s*길|앞부분\s*(이|만)\s*길|영상\s*(이|만)\s*너무\s*길|핵심만\s*(말|좀|요약)|결론\s*(만|이\s*없|이\s*뭐)|"
    r"깊이\s*(가\s*)?(없|부족)|겉핥기|수박\s*겉|뻔한\s*(내용|얘기|이야기|소리)|다\s*아는\s*(내용|얘기|이야기)|대충\s*만들|성의\s*(가\s*)?없|복붙|짜깁기|챗지피티|GPT\s*(로|가)\s*쓴|"
    r"설명\s*(이\s*)?(부족|미흡|어렵|불친절)|영상\s*이해\s*(가\s*)?안|(영상|편집|설명|자막|목소리|내용|구성)[^\n.!?]{0,14}(아쉽|아쉬운|단점|보완|개선)"
)
_RE_CHURN = re.compile(
    r"구독\s*취소|구취|채널\s*차단|관심\s*없음\s*(눌|누르|체크|박)|다시는\s*안\s*봄|안\s*보겠|영상\s*실망|채널\s*실망|노잼|재미\s*없|싫어요\s*눌|비추\s*(눌|합|박)|퀄리티\s*(가\s*)?떨어|예전\s*(이|보다)\s*(나|못|떨어)|초심\s*(을\s*)?잃"
)


def classify_comment(text):
    """시청자 댓글을 (kind, cat)으로 분류한다.
    kind: 'crit'(영상/채널 단점 지적) | 'request'(질문·소재 요청) | 'praise'(칭찬·응원) | 'discuss'(주제 토론·일반 의견)
    cat:  crit 일 때 6대 단점 카테고리 키, 아니면 None"""
    t = re.sub(r"\s+", " ", (text or "").strip())
    if len(t) < 2:
        return "discuss", None
    praise = bool(_RE_PRAISE.search(t))
    has_but = bool(_RE_BUT.search(t))
    # 순수 칭찬(단점 전환어 없음)은 오탐 방지 위해 먼저 보호
    if praise and not has_but and not _RE_TYPO_SOLO.search(t) and not _RE_CLICKBAIT.search(t) and not _RE_CHURN.search(t):
        return ("request", None) if _RE_REQ.search(t) else ("praise", None)
    # 1) 구독 이탈/강한 거부감
    if _RE_CHURN.search(t):
        return "crit", "churn"
    # 2) 제목·썸네일 낚시/어그로
    if _RE_CLICKBAIT.search(t):
        return "crit", "clickbait"
    # 3) 나레이션·발음·AI 목소리
    if _RE_VOICE_ANCHOR.search(t) and _RE_VOICE_NEG.search(t) and not (_RE_VOICE_GOOD.search(t) and not has_but):
        return "crit", "voice"
    # 4) 자막·오타·편집·음향
    if _RE_TYPO_SOLO.search(t) or (_RE_EDIT_ANCHOR.search(t) and _RE_EDIT_NEG.search(t)):
        return "crit", "edit"
    # 5) 정보 오류·팩트 지적
    if _RE_FACT_DIRECT.search(t) or (_RE_FACT_ANCHOR.search(t) and _RE_FACT_NEG.search(t)):
        return "crit", "fact"
    # 6) 내용 깊이·전개/길이 아쉬움
    if _RE_DEPTH.search(t):
        return "crit", "depth"
    if _RE_REQ.search(t):
        return "request", None
    if praise:
        return "praise", None
    return "discuss", None


def _comment_threads(vid, limit=35):
    """commentThreads.list — 댓글 사용 중지(403)·삭제(404) 시 예외로 전체 수집이 멈추지 않게 조용히 [] 반환"""
    url = API + "commentThreads?" + urllib.parse.urlencode({
        "part": "snippet", "videoId": vid, "order": "relevance", "maxResults": limit, "textFormat": "plainText", "key": KEY,
    })
    try:
        with urllib.request.urlopen(url, timeout=20) as r:
            return json.load(r).get("items") or []
    except (urllib.error.HTTPError, urllib.error.URLError, ValueError):
        return []


def collect_comments(now, info, videos):
    """채널별 최근/주요 영상 댓글을 6시간마다 수집·분류해 data/comments.json에 저장(영상당 1유닛, 총 ~60유닛)."""
    old = load("comments.json", {})
    names = {c["name"] for c in info}
    if (old.get("ver") == COMMENTS_VER and old.get("at")
            and now - datetime.fromisoformat(old["at"]) < timedelta(hours=COMMENTS_EVERY_HOURS)
            and names <= set(old.get("channels", {}))):
        return
    if not KEY:
        return
    eng_v = (load("engaged.json", {}).get("videos") or {})
    out = {"ver": COMMENTS_VER, "at": now.isoformat(timespec="minutes"), "channels": {}}
    total_calls = 0
    for c in info:
        name, cid = c["name"], c["id"]
        mine = [(vid, v) for vid, v in videos.items() if v.get("ch") == name and v.get("public", True) and (v.get("comments") or 0) >= 1]
        if not mine:
            out["channels"][name] = {"ok": True, "sampled_vids": 0, "total": 0, "counts": {"crit": 0, "praise": 0, "request": 0, "discuss": 0},
                                     "cats": {k: 0 for k, _, _ in CRIT_CATS}, "crit_samples": [], "req_samples": [], "by_vid": {}}
            continue
        # 최근 45일 댓글 있는 영상 최대 5편 + 댓글 최다 3편 + 싫어요 최다 2편 (중복 제거, 채널당 최대 10편)
        recent = sorted([(vid, v) for vid, v in mine if (now - parse_time(v["published"])).total_seconds() <= 45 * 86400],
                        key=lambda x: (-x[1].get("comments", 0), x[1]["published"]))[:5]
        top_cm = sorted(mine, key=lambda x: -x[1].get("comments", 0))[:4]
        top_dis = sorted(mine, key=lambda x: -(eng_v.get(x[0], {}).get("dislikes") or 0))[:2]
        picked, seen_v = [], set()
        for vid, v in recent + top_cm + top_dis:
            if vid not in seen_v:
                seen_v.add(vid)
                picked.append((vid, v))
            if len(picked) >= 10:
                break
        counts = {"crit": 0, "praise": 0, "request": 0, "discuss": 0}
        cats = {k: 0 for k, _, _ in CRIT_CATS}
        crit_samples, req_samples, by_vid = [], [], {}
        for vid, v in picked:
            items = _comment_threads(vid, limit=50)
            total_calls += 1
            vc, vp, vr, vt = 0, 0, 0, 0
            vcats = {}
            vurl = f"https://www.youtube.com/{'shorts/' if v.get('short') else 'watch?v='}{vid}"
            for it in items:
                sn = (it.get("snippet") or {}).get("topLevelComment", {}).get("snippet") or {}
                if (sn.get("authorChannelId") or {}).get("value") == cid:
                    continue   # 채널 주인 본인 고정댓글·답변 제외
                txt = re.sub(r"\s+", " ", (sn.get("textDisplay") or "").strip())
                if not txt:
                    continue
                kind, cat = classify_comment(txt)
                counts[kind] += 1
                vt += 1
                lk = int(sn.get("likeCount") or 0)
                at = (sn.get("publishedAt") or "")[:10]
                author = (sn.get("authorDisplayName") or "")[:24]
                if kind == "crit":
                    vc += 1
                    cats[cat] = cats.get(cat, 0) + 1
                    vcats[cat] = vcats.get(cat, 0) + 1
                    crit_samples.append({"vid": vid, "title": v["title"][:60], "url": vurl, "cat": cat,
                                         "text": txt[:220], "likes": lk, "at": at, "author": author})
                elif kind == "request":
                    vr += 1
                    req_samples.append({"vid": vid, "title": v["title"][:60], "url": vurl,
                                        "text": txt[:200], "likes": lk, "at": at, "author": author})
                elif kind == "praise":
                    vp += 1
            if vt:
                top_cat = max(vcats.items(), key=lambda x: x[1])[0] if vcats else None
                by_vid[vid] = {"total": vt, "crit": vc, "praise": vp, "req": vr, "top_cat": top_cat}
        crit_samples.sort(key=lambda x: (-x["likes"], x["at"]))
        req_samples.sort(key=lambda x: (-x["likes"], x["at"]))
        # 카테고리 다양성 확보(각 카테고리 상위 3개 + 좋아요 상위 보충, 총 24건)
        kept, used = [], set()
        for k, _, _ in CRIT_CATS:
            for i, x in enumerate(crit_samples):
                if x["cat"] == k and i not in used and sum(1 for y in kept if y["cat"] == k) < 4:
                    kept.append(x)
                    used.add(i)
        for i, x in enumerate(crit_samples):
            if i not in used and len(kept) < 24:
                kept.append(x)
                used.add(i)
        kept.sort(key=lambda x: -x["likes"])
        tot = sum(counts.values())
        out["channels"][name] = {
            "ok": True, "sampled_vids": len(picked), "total": tot, "counts": counts, "cats": cats,
            "crit_rate": round(counts["crit"] / tot * 100, 1) if tot else 0.0,
            "praise_rate": round(counts["praise"] / tot * 100, 1) if tot else 0.0,
            "req_rate": round(counts["request"] / tot * 100, 1) if tot else 0.0,
            "crit_samples": kept, "req_samples": req_samples[:12], "by_vid": by_vid,
        }
    save("comments.json", out)
    print(f"· 댓글 분석({total_calls}유닛): " + ", ".join(
        f"{n} {r['total']}개(단점 {r['counts']['crit']})" for n, r in out["channels"].items() if r.get("total")))


# ---------------------------------------------------------------- 인스타(메타 공식 API, 2026-10-22)
#   인스타_연결.py 로 계정마다 한 번 허용 → 깃허브 비밀값 IG_OAUTH = {"tokens": {사용자이름: 60일 토큰}}(맥이 하루 한 번 연장), 맥은 ~/.channel-dashboard/ig_tokens.json
#   프로필(팔로워)은 매시간, 게시물 인사이트는 3시간, 일별 계정 인사이트는 하루치씩 채우고, 팔로워 나이·성별·지역은 하루 한 번.
IG_API = "https://graph.instagram.com/v23.0/"
IG_DAILY = "reach,views,accounts_engaged,total_interactions,likes,comments,shares,saves,profile_links_taps,follows_and_unfollows"


def insta_tokens():
    raw = os.environ.get("IG_OAUTH", "").strip()
    if raw:
        try:
            return json.loads(raw).get("tokens") or {}
        except ValueError:
            print("! IG_OAUTH 형식 오류 — 인스타 건너뜀")
            return {}
    try:
        tok = json.loads((Path.home() / ".channel-dashboard" / "ig_tokens.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return {v["username"]: v["token"] for v in tok.values()}


class IgError(Exception):
    pass


def _ig(path, token, **params):
    url = IG_API + path + "?" + urllib.parse.urlencode({**params, "access_token": token})
    try:
        with urllib.request.urlopen(url, timeout=30) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:   # 메타 오류 문구만(주소엔 토큰이 있어 출력하지 않음)
        try:
            err = json.load(e).get("error") or {}
            msg = f"{e.code} {err.get('code', '')} {str(err.get('message', ''))[:120]}"
        except ValueError:
            msg = str(e.code)
        raise IgError(msg) from None
    except urllib.error.URLError as e:
        raise IgError(type(e).__name__) from None


def _ig_values(res):
    """인사이트 응답 → {지표: 값}"""
    out = {}
    for it in res.get("data") or []:
        tv = it.get("total_value")
        if tv is not None:
            out[it["name"]] = tv.get("value")
        elif it.get("values"):
            out[it["name"]] = it["values"][-1].get("value")
    return out


def collect_insta(now):
    tokens = insta_tokens()
    if not tokens:
        return
    store = load("insta.json", {"accounts": {}})
    fresh = all((store.get("accounts") or {}).get(u, {}).get("profile") for u in tokens)   # 새로 연결한 계정은 바로
    if store.get("at") and now - datetime.fromisoformat(store["at"]) < timedelta(minutes=50) and fresh:
        return
    today = now.strftime("%Y-%m-%d")
    accts = store.setdefault("accounts", {})
    for user in [u for u in accts if u not in tokens]:   # 연결을 끊은 계정은 뺀다
        accts.pop(user)
    for user, tok in tokens.items():
        a = accts.setdefault(user, {})
        try:
            p = _ig("me", tok, fields="user_id,username,name,profile_picture_url,followers_count,follows_count,media_count,account_type,biography")
        except IgError as e:
            a["err"] = f"프로필 실패 {e}"
            print(f"! 인스타 @{user}: {a['err']}")
            continue
        a["err"] = None
        a["profile"] = {"username": p.get("username"), "name": p.get("name"), "pic": p.get("profile_picture_url"), "bio": (p.get("biography") or "")[:150],
                        "followers": p.get("followers_count", 0), "follows": p.get("follows_count", 0), "media": p.get("media_count", 0),
                        "type": p.get("account_type"), "url": f"https://www.instagram.com/{p.get('username')}/"}
        a.setdefault("hist", {})[today] = [p.get("followers_count", 0), p.get("media_count", 0)]
        a["hist"] = {d: v for d, v in a["hist"].items() if d >= (now - timedelta(days=400)).strftime("%Y-%m-%d")}
        a["hourly"] = thin([x for x in a.get("hourly", []) if x[0] >= (now - timedelta(days=14)).isoformat()] + [[now.isoformat(timespec="minutes"), p.get("followers_count", 0)]], now)
        # 게시물(최근 30개) + 게시물별 인사이트 — 3시간마다
        if not a.get("media_at") or now - datetime.fromisoformat(a["media_at"]) >= timedelta(hours=3):
            try:
                ms = _ig("me/media", tok, fields="id,caption,media_type,media_product_type,permalink,thumbnail_url,media_url,timestamp,like_count,comments_count", limit=30).get("data") or []
                old_m = {m["id"]: m for m in a.get("media", [])}
                media = []
                for m in ms:
                    reel = m.get("media_product_type") == "REELS"
                    rec = {"id": m["id"], "cap": (m.get("caption") or "").split("\n")[0][:90], "type": "릴스" if reel else ("여러 장" if m.get("media_type") == "CAROUSEL_ALBUM" else "사진" if m.get("media_type") == "IMAGE" else "영상"),
                           "url": m.get("permalink"), "thumb": m.get("thumbnail_url") or (m.get("media_url") if m.get("media_type") == "IMAGE" else None),
                           "t": parse_time(m["timestamp"].replace("+0000", "+00:00")).astimezone(KST).strftime("%Y-%m-%d %H:%M"),
                           "likes": m.get("like_count", 0), "comments": m.get("comments_count", 0)}
                    want = "reach,views,likes,comments,shares,saved,total_interactions" + (",ig_reels_avg_watch_time" if reel else "")
                    try:
                        v = _ig_values(_ig(f"{m['id']}/insights", tok, metric=want))
                    except IgError:
                        try:
                            v = _ig_values(_ig(f"{m['id']}/insights", tok, metric="reach,likes,comments,saved,shares"))
                        except IgError:
                            v = {k: old_m.get(m["id"], {}).get(k2) for k, k2 in (("reach", "reach"), ("views", "views"), ("shares", "shares"), ("saved", "saves"))}
                    rec.update(reach=v.get("reach"), views=v.get("views"), shares=v.get("shares"), saves=v.get("saved"), inter=v.get("total_interactions"),
                               avg_watch=round(v["ig_reels_avg_watch_time"] / 1000, 1) if v.get("ig_reels_avg_watch_time") else None)
                    vh = dict(old_m.get(m["id"], {}).get("vh") or {})   # 날짜별 조회수(어제 대비 증가용)
                    if rec["views"] is not None:
                        vh[today] = rec["views"]
                    rec["vh"] = {d: n for d, n in vh.items() if d >= (now - timedelta(days=30)).strftime("%Y-%m-%d")}
                    media.append(rec)
                a["media"], a["media_at"] = media, now.isoformat(timespec="minutes")
            except IgError as e:
                a["err"] = f"게시물 실패 {e}"
        # 일별 계정 인사이트: 빠진 날을 한 번에 최대 7일씩(처음엔 28일 채움)
        daily = a.setdefault("daily", {})
        todo = [(now - timedelta(days=k)).strftime("%Y-%m-%d") for k in range(1, 29)]
        todo = [d for d in todo if d not in daily or (d >= (now - timedelta(days=2)).strftime("%Y-%m-%d") and daily[d].get("_at", "") < today)][:7]
        for d in todo:
            t0 = int(datetime.fromisoformat(d).replace(tzinfo=KST).timestamp())
            try:
                v = _ig_values(_ig("me/insights", tok, metric=IG_DAILY, period="day", metric_type="total_value", since=t0, until=t0 + 86400))
            except IgError as e:
                a["err"] = f"일별 인사이트 실패 {e}"
                break
            daily[d] = {**v, "_at": today}
        a["daily"] = {d: v for d, v in daily.items() if d >= (now - timedelta(days=120)).strftime("%Y-%m-%d")}
        # 팔로워·반응한 사람 나이·성별·나라·도시 — 하루 한 번(팔로워 100명 미만이면 메타가 주지 않음)
        if not a.get("demo_at") or now - datetime.fromisoformat(a["demo_at"]) >= timedelta(hours=24):
            demo, why = {}, None
            for metric, key in (("follower_demographics", "follower"), ("engaged_audience_demographics", "engaged")):
                for bd in ("age", "gender", "country", "city"):
                    res = None
                    for extra in ({"timeframe": "this_month"}, {}):
                        try:
                            res = _ig("me/insights", tok, metric=metric, period="lifetime", metric_type="total_value", breakdown=bd, **extra)
                            break
                        except IgError as e:
                            why = str(e)
                    if not res:
                        continue
                    for it in res.get("data") or []:
                        for b in (it.get("total_value") or {}).get("breakdowns") or []:
                            rows = sorted(([x["dimension_values"][0], x["value"]] for x in b.get("results") or []), key=lambda x: -x[1])
                            demo.setdefault(key, {})[bd] = rows[:12]
            a["demo"] = {**demo, "at": now.isoformat(timespec="minutes"), **({} if demo else {"why": why})}
            a["demo_at"] = now.isoformat(timespec="minutes")
        print(f"· 인스타 @{user}: 팔로워 {a['profile']['followers']:,}" + (f" ! {a['err']}" if a.get("err") else ""))
    store["at"] = now.isoformat(timespec="minutes")
    save("insta.json", store)


def collect():
    now = datetime.now(KST)
    today = now.strftime("%Y-%m-%d")
    channels = json.loads((ROOT / "channels.json").read_text(encoding="utf-8"))
    videos = load("videos.json", {})
    vhist = load("video_views.json", {})          # 영상 → {날짜: 조회수}
    vhour = load("video_hourly.json", {})         # 영상 → [[시각, 조회수]] 최근 8일
    early = load("video_early.json", {})          # 영상 → {"6": [나이(시간), 조회수], "24": …, "48": …}
    hist = load("history.json", {"hourly": [], "daily": {}})
    money_hist = load("money_hist.json", {})
    alerts = load("alerts.json", None)
    first_run = alerts is None
    alerts = alerts or {"items": [], "seen": []}
    snap, info = {}, []
    # 10-22: 채널 ID 가 있으면 ID 로 한 번에(핸들이 바뀌어도 안 빠지고, 채널 수만큼 쓰던 할당량이 1로)
    by_id, want = {}, [e["id"] for e in channels if e.get("id")]
    for k in range(0, len(want), 50):
        for it in get("channels", part="snippet,statistics,contentDetails", id=",".join(want[k:k + 50])).get("items", []):
            by_id[it["id"]] = it
    # 12-09: 유튜브에서 바꾼 채널명·핸들을 자동 동기화한 뒤 모든 저장소(history·videos·alerts·engaged·audience·reach·comments·booked·bench) 일괄 이관
    sync_live_channels(channels, by_id)
    rename_channels(channels, hist, money_hist, videos, alerts)
    migrate_aux_stores(channels)
    seen = set(alerts["seen"])
    state = load("state.json", {})
    new_alerts = []
    quiet = set()   # 이번에 처음 들어온 채널(2026-10-05): 이미 있던 영상·지난 목표를 '새 영상'·'돌파' 알림으로 쏟아내지 않음

    def alert(kind, ch, title, detail="", url="", key=None):
        if key:
            if key in seen:
                return
            seen.add(key)
            if first_run:  # 처음 실행 때는 이미 지난 목표로 알림을 쏟아내지 않음
                return
        if ch in quiet:
            return
        item = {"t": now.isoformat(timespec="minutes"), "type": kind, "ch": ch, "title": title, "detail": detail, "url": url}
        alerts["items"].insert(0, item)
        new_alerts.append(item)

    for entry in channels:
        ch = by_id.get(entry.get("id"))
        handle = ch["snippet"].get("customUrl") or (entry.get("handles") or [""])[0] if ch else None
        if handle and not handle.startswith("@"):
            handle = "@" + handle
        for h in ([] if ch else entry.get("handles", [])):
            r = get("channels", part="snippet,statistics,contentDetails", forHandle=h)
            if r.get("items"):
                handle, ch = h, r["items"][0]
                break
        if not ch:
            print(f"! {entry['name']}: 채널을 찾지 못함 ({entry.get('id') or ', '.join(entry['handles'])})")
            continue
        name, st = entry["name"], ch["statistics"]
        if not any(name in day for day in hist["daily"].values()):
            quiet.add(name)
            print(f"· {name}: 처음 수집하는 채널 — 이번엔 알림 없이 기록만")
        ids = fetch_uploads(ch["contentDetails"]["relatedPlaylists"]["uploads"])
        idset = set(ids)
        for k in range(0, len(ids), 50):
            for v in get("videos", part="snippet,contentDetails,statistics,status", id=",".join(ids[k:k + 50])).get("items", []):
                is_new = v["id"] not in videos
                rec = video_record(v, name, videos.get(v["id"], {}))
                videos[v["id"]] = rec
                vid = v["id"]
                url = f"https://www.youtube.com/{'shorts/' if rec['short'] else 'watch?v='}{vid}"
                kind = "쇼츠" if rec["short"] else "본편"
                vhist.setdefault(vid, {})[today] = rec["views"]
                pts = vhour.setdefault(vid, [])
                pts.append([now.isoformat(timespec="minutes"), rec["views"]])
                if is_new and not first_run:
                    alert("upload", name, f"새 {kind}{'가' if kind == '쇼츠' else '이'} 올라왔어요", rec["title"], url)
                # 급등: 약 1시간 전 기록 대비 시간당 조회수가 평소(그 전 24시간)의 3배 이상 (10분마다 수집)
                ref = views_near(pts[:-1], now - timedelta(hours=1), timedelta(minutes=40))
                if ref:
                    gap_h = (now - ref[0]).total_seconds() / 3600
                    if 0.5 <= gap_h <= 2:
                        per_h = (rec["views"] - ref[1]) / gap_h
                        base = views_near(pts[:-1], now - timedelta(hours=25), timedelta(hours=3))
                        base_h = None
                        if base:
                            span = (ref[0] - base[0]).total_seconds() / 3600
                            base_h = (ref[1] - base[1]) / span if span > 1 else None
                        recent = [a for a in alerts["items"] if a["type"] == "surge" and a["url"] == url
                                  and now - datetime.fromisoformat(a["t"]) < timedelta(hours=12)]
                        if per_h >= SURGE_MIN_PER_HOUR and (base_h is None or per_h >= SURGE_RATIO * max(base_h, 5)) and not recent:
                            times = f" (평소의 {per_h / max(base_h, 1):.1f}배)" if base_h else ""
                            alert("surge", name, f"{kind} 급등! 1시간에 +{fmt(per_h)}회{times}", rec["title"], url)
                # 새 영상 성적: 6·24·48시간 시점 조회수 기록
                age_h = (now - parse_time(rec["published"])).total_seconds() / 3600
                e = early.setdefault(vid, {})
                for hour in EARLY_HOURS:
                    if str(hour) not in e and hour <= age_h <= hour + 6:
                        e[str(hour)] = [round(age_h, 1), rec["views"]]
                        if hour == 24 and not first_run:
                            med = median_early(early, videos, name, rec["short"], 24, vid)
                            comp = f" · 이 채널 {kind} 평소의 {rec['views'] / med:.1f}배" if med else ""
                            alert("early", name, f"새 {kind} 24시간 성적: {fmt(rec['views'])}회{comp}", rec["title"], url)
                for goal in VIDEO_GOALS:
                    if rec["views"] >= goal:
                        alert("goal", name, f"{kind} 조회수 {fmt(goal)}회 돌파 🎉", rec["title"], url, key=f"video:{vid}:{goal}")
        for vid in [vid for vid, v in videos.items() if v["ch"] == name and vid not in idset]:
            videos.pop(vid)  # 채널에서 지워진 영상
        mine = [v for v in videos.values() if v["ch"] == name]
        snap[name] = {
            "subs": int(st.get("subscriberCount", 0)), "hidden": bool(st.get("hiddenSubscriberCount")),
            "views": int(st.get("viewCount", 0)), "videos": int(st.get("videoCount", 0)),
            "shorts_views": sum(v["views"] for v in mine if v["short"]), "long_views": sum(v["views"] for v in mine if not v["short"]),
            "shorts_count": sum(1 for v in mine if v["short"]), "long_count": sum(1 for v in mine if not v["short"]),
        }
        info.append({"name": name, "handle": handle, "id": ch["id"], "title": ch["snippet"]["title"],
                     "thumb": ch["snippet"]["thumbnails"].get("default", {}).get("url", "")})
        chan_url = f"https://www.youtube.com/channel/{ch['id']}"
        for goal in SUBS_GOALS:
            if snap[name]["subs"] >= goal:
                alert("goal", name, f"구독자 {fmt(goal)}명 돌파 🎉", "", chan_url, key=f"subs:{name}:{goal}")
        for goal in CHANNEL_GOALS:
            if max(snap[name]["views"], snap[name]["shorts_views"] + snap[name]["long_views"]) >= goal:
                alert("goal", name, f"채널 전체 조회수 {fmt(goal)}회 돌파 🎉", "", chan_url, key=f"chviews:{name}:{goal}")
    if not snap:
        sys.exit("수집된 채널이 없습니다")
    # channels.json 에서 뺀 채널의 영상·알림은 지운다(화면 어디에도 남지 않게). 잠깐 못 찾은 채널은 목록에 있으니 그대로 둔다
    listed = {e["name"] for e in channels}
    for vid in [vid for vid, v in videos.items() if v["ch"] not in listed]:
        videos.pop(vid)
    alerts["items"] = [a for a in alerts["items"] if a.get("type") in ("ai", "weekly") or a.get("ch") in listed]

    hist["hourly"] = thin([h for h in hist["hourly"] if h["t"] >= (now - timedelta(days=14)).isoformat()] + [{"t": now.isoformat(), "ch": snap}],
                          now, key=lambda h: h["t"])
    hist["daily"][today] = snap
    money_today = {}
    ypp_all = load("engaged.json", {}).get("ypp") or {}
    for c in info:
        m = monetization(now, c["name"], snap[c["name"]], [v for v in videos.values() if v["ch"] == c["name"]], hist, ypp_all.get(c["name"]))
        money_today[c["name"]] = {t["key"]: round(t["overall"], 2) for t in m["tiers"]}
        for t in m["tiers"]:
            for p in (25, 50, 75):
                if t["key"] == "ads" and t["overall"] >= p:
                    alert("money", c["name"], f"광고 수익 조건 {p}% 달성", "수익창출 탭에서 남은 조건을 확인하세요", DASHBOARD_URL + "#money/" + urllib.parse.quote(c["name"]),
                          key=f"money:{c['name']}:ads:{p}")
            if t["done"]:
                alert("money", c["name"], "광고 수익 조건 달성! 🎉", "YouTube 스튜디오 → 수익 창출에서 신청하세요(2단계 인증·애드센스 필요)",
                      DASHBOARD_URL + "#money/" + urllib.parse.quote(c["name"]), key=f"money:{c['name']}:{t['key']}:done")
    money_hist[today] = money_today

    # 정리: 오래된 기록 줄이기
    cutoff = (now - timedelta(days=40)).strftime("%Y-%m-%d")
    for vid in list(vhist):
        vhist[vid] = {d: n for d, n in vhist[vid].items() if d >= cutoff}
        if vid not in videos:
            vhist.pop(vid)
    hour_cut = (now - timedelta(days=8)).isoformat()
    vhour = {vid: thin([p for p in pts if p[0] >= hour_cut], now) for vid, pts in vhour.items() if vid in videos}
    early = {vid: e for vid, e in early.items() if vid in videos and e}
    money_hist = {d: v for d, v in money_hist.items() if d >= (now - timedelta(days=120)).strftime("%Y-%m-%d")}

    bench = collect_bench(now, state)
    try:
        collect_engaged(now, info)
    except Exception as e:   # 유효 조회수가 막혀도 대시보드는 그대로 만든다(메시지에 토큰이 섞이지 않게 종류만 출력)
        print(f"! 유효 조회수 실패: {type(e).__name__}")
    try:
        collect_audience(now, info)
    except Exception as e:
        print(f"! 시청자 분석 실패: {type(e).__name__}")
    try:
        collect_booked(now, info)
    except Exception as e:
        print(f"! 예약 영상 실패: {type(e).__name__}")
    try:
        collect_reach(now, info)
    except Exception as e:
        print(f"! 노출 보고서 실패: {type(e).__name__}")
    try:
        collect_comments(now, info, videos)
    except Exception as e:
        print(f"! 댓글 분석 실패: {type(e).__name__}")
    try:
        collect_insta(now)
    except Exception as e:
        print(f"! 인스타 실패: {type(e).__name__}")

    # 주간 리포트: 월요일 오전 9시 이후 첫 실행에 한 번
    ctx = dict(now=now, info=info, videos=videos, vhist=vhist, vhour=vhour, hist=hist, early=early, money_hist=money_hist, alerts=alerts, bench=bench)
    data = build(ctx)
    # 매일 아침 9시 브리핑 (평일·주말 09:00 이후 1회): 어제 성과 + 오늘 예약 + 확인 대기 편 → 대시보드 직행 링크
    if now.hour >= 9 and state.get("daily_brief_sent") != today and data["channels"]:
        prod = data.get("production") or {}
        ps = prod.get("summary") or {}
        today_ups = [x for x in (data.get("schedule") or {}).get("items", []) if (x.get("t") or "").startswith(today) and x.get("st") in ("예약", "공개중")]
        tot = data.get("totals") or {}
        y_views = sum((v.get("gain") or 0) for v in data.get("videos") or [] if v.get("public", True))
        top_v = max([v for v in (data.get("videos") or []) if v.get("gain")], key=lambda v: v.get("gain") or 0, default=None)
        blines = [
            f"☀️ 오늘의 스튜디오 브리핑 ({today})",
            f"• 전체 구독 {fmt(tot.get('subs') or 0)}명 · 어제 영상 조회 +{fmt(y_views)}회",
            f"• 오늘 공개 예정: {len(today_ups)}편" + (f" (첫 공개 {today_ups[0]['t'][11:]} {today_ups[0]['ch']})" if today_ups else ""),
            f"• 제작 관제: 확인 대기 {ps.get('attention', 0)}건 · 진행 중 {ps.get('active', 0)}편",
        ]
        if top_v:
            blines.append(f"• 어제 최고 반응: [{top_v['ch']}] {top_v['title'][:26]} (+{fmt(top_v['gain'])})")
        if telegram("\n".join(blines) + f"\n\n🎬 관제실 바로 열기: {DASHBOARD_URL}#studio"):
            print("· 텔레그램 아침 브리핑 전송")
        state["daily_brief_sent"] = today
    if now.weekday() == 0 and now.hour >= 9 and state.get("weekly_sent") != today and data["weekly"]["days"] >= 2:
        w = data["weekly"]
        lines = [f"🗓️ 주간 리포트 (최근 {w['days']}일)", f"전체 조회수 +{fmt(w['total']['d_views'])} · 구독자 +{fmt(w['total']['d_subs'])}", ""]
        for c in w["channels"]:
            lines.append(f"• {c['name']}: 조회수 +{fmt(c['d_views'])} · 구독 +{fmt(c['d_subs'])}"
                         + (f" · 최고 '{c['best']['title'][:24]}' +{fmt(c['best']['gain'])}" if c.get("best") else ""))
        alert("weekly", "전체", f"주간 리포트: 조회수 +{fmt(w['total']['d_views'])} · 구독자 +{fmt(w['total']['d_subs'])}", "인사이트 → 주간 리포트에서 채널별로 보기", DASHBOARD_URL + "#insight/weekly")
        new_alerts[-1]["tg"] = "\n".join(lines)
        state["weekly_sent"] = today
        data = build(ctx)

    # 🎯 AI 소재 추천(맥 소재추천.py, 하루 2번): 새로 올라온 80점 이상 소재는 알림 + 텔레그램(2026-09-26 사용자 요청)
    # 11-30 사용자 "소재추천 메뉴는 없애줘" → 화면에서 뺐으니 소재 추천 알림도 끔(TOPIC_ALERTS)
    for ch, cv in (((load_topics() or {}).get("channels") or {}) if TOPIC_ALERTS else {}).items():
        for t in sorted(cv.get("topics", []), key=lambda t: -(t.get("총점") or 0))[:TOPIC_ALERT_TOP]:
            if (t.get("총점") or 0) < TOPIC_ALERT_MIN:
                continue
            before = len(new_alerts)
            alert("topic", ch, f"소재 추천 {t['총점']}점: {t.get('소재')}", t.get("제목") or "", DASHBOARD_URL + "#topics",
                  key=f"topic|{ch}|{t.get('소재')}|{cv.get('at')}")
            if len(new_alerts) > before:
                new_alerts[-1]["tg"] = f"🎯 [{ch}] 소재 추천 {t['총점']}점\n{t.get('제목')}\n{(t.get('왜_터질까') or '')[:160]}"

    # ⏰ 업로드 주기(2026-09-27): 평소 간격보다 늦어지기 시작하면 채널마다 한 번. 이미 오래 쉬는 채널(늦어진 지 이틀 넘음)은 조용히.
    for r in data["cadence"]["rows"]:
        if r["late"] and r["n"] >= 3 and r["late_by"] <= 2:
            alert("cadence", r["name"], f"업로드가 늦어요: 마지막 업로드 {r['since']:.0f}일 전", f"평소 {r['target']:g}일마다 올렸어요 · 업로드 일정에서 확인",
                  DASHBOARD_URL + "#schedule", key=f"late|{r['name']}|{r['last']}")

    # 🤖 AI 사용량(11-30): 남은 양이 20%·5% 아래로 떨어지면 그 초기화 주기에 한 번씩(5시간 한도는 자주 바뀌어서 뺌)
    for i in (read_json(ROOT / "ai_usage.json", {}).get("items") or []):
        if i.get("kind") == "pct" and i.get("used") is not None and not i.get("short") and not i.get("stale"):
            lvs = [lv for lv in (95, 80) if i["used"] >= lv]   # 한 번에 95%를 넘었으면 알림은 한 번만
            day = (i.get("reset") or "")[:10]   # 초기화 '날짜'로 묶는다(시각은 호출마다 1분씩 흔들림)
            if lvs and not any(k.startswith(f"ai|{i['key']}|{day}") and k.endswith(f"|{lvs[0]}") for k in seen):
                alert("ai", i["name"], f"{i['name']} {i.get('label', '')} {max(0, 100 - i['used']):.0f}% 남았어요", f"{i['used']:g}% 씀 · 초기화 {i.get('reset') or '?'}",
                      DASHBOARD_URL + "#ai", key=f"ai|{i['key']}|{day}|{lvs[0]}")
                seen.update(f"ai|{i['key']}|{day}|{lv}" for lv in lvs[1:])

    alerts["items"] = [a for a in alerts["items"] if a["t"] >= (now - timedelta(days=60)).isoformat()][:300]
    alerts["seen"] = sorted(seen)
    if new_alerts:
        msg = "\n\n".join(a.get("tg") or f"{a['title']}\n[{a['ch']}] {a['detail']}".rstrip() + (f"\n{a['url']}" if a["url"] else "") for a in reversed(new_alerts))
        if telegram(msg + f"\n\n📊 {DASHBOARD_URL}"):
            print(f"· 텔레그램 알림 {len(new_alerts)}건 전송")
    for a in alerts["items"]:
        a.pop("tg", None)

    save("videos.json", videos)
    save("video_views.json", vhist)
    save("video_hourly.json", vhour)
    save("video_early.json", early)
    save("history.json", hist)
    save("money_hist.json", money_hist)
    save("channels_info.json", info)
    save("alerts.json", alerts)
    save("state.json", state)
    write_page(data)
    print(f"✔ {data['updated']} 수집 완료 (새 알림 {len(new_alerts)}건): " + ", ".join(f"{c['name']} 구독 {c['subs']:,} · 조회 {c['views']:,}" for c in data["channels"]))


def collect_bench(now, state):
    bench = load("bench.json", {"at": None, "channels": [], "videos": {}})
    path = ROOT / "benchmarks.json"
    if not path.exists():
        return bench
    targets = json.loads(path.read_text(encoding="utf-8"))
    alias = name_alias()
    want_sigs = sorted((b.get("handle", "").lower(), alias.get(b.get("for", ""), b.get("for", ""))) for b in targets)
    have_sigs = sorted((c.get("handle", "").lower(), alias.get(c.get("for", ""), c.get("for", ""))) for c in (bench.get("channels") or []))
    if bench.get("at") and want_sigs == have_sigs and now - datetime.fromisoformat(bench["at"]) < timedelta(hours=BENCH_EVERY_HOURS):
        return bench
    old = bench.get("videos", {})
    chans, vids = [], {}
    for b in targets:
        r = get("channels", part="snippet,statistics,contentDetails", forHandle=b["handle"])
        if not r.get("items"):
            print(f"! 벤치마크 {b['name']}: 채널을 찾지 못함")
            continue
        ch = r["items"][0]
        chans.append({"name": b["name"], "for": b.get("for", ""), "handle": b["handle"], "url": f"https://www.youtube.com/channel/{ch['id']}",
                      "thumb": ch["snippet"]["thumbnails"].get("default", {}).get("url", ""),
                      "subs": int(ch["statistics"].get("subscriberCount", 0)), "videos": int(ch["statistics"].get("videoCount", 0))})
        ids = fetch_uploads(ch["contentDetails"]["relatedPlaylists"]["uploads"], limit=50)
        for k in range(0, len(ids), 50):
            for v in get("videos", part="snippet,contentDetails,statistics", id=",".join(ids[k:k + 50])).get("items", []):
                if parse_time(v["snippet"]["publishedAt"]) < now - timedelta(days=30):
                    continue
                vids[v["id"]] = video_record(v, b["name"], old.get(v["id"], {}))
    bench = {"at": now.isoformat(timespec="minutes"), "channels": chans, "videos": vids}
    save("bench.json", bench)
    return bench


# ---------------------------------------------------------------- 대시보드 데이터

def load_costs(chans):
    """맥에서 만든 costs.json(영상 1편당 제작비). 없으면 None — 대시보드는 안내만 띄운다.
    유튜브 채널 조회수와 이름으로 짝지어 '조회수 1,000회당 제작비'까지 계산한다."""
    p = ROOT / "costs.json"
    if not p.exists():
        return None
    try:
        c = json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return None
    import unicodedata
    nfc = lambda x: unicodedata.normalize("NFC", x)
    views = {nfc(x["name"]): (x["shorts_views"] + x["long_views"]) for x in chans}
    alias = name_alias()
    kept = {}
    for ch in c.get("채널", []):
        nm = alias.get(nfc(ch["name"]), nfc(ch["name"]))
        if views and nm not in views:
            continue
        if nm not in kept:
            kept[nm] = dict(ch, name=nm)
        else:
            for fk in ("편수", "합계krw", "그림", "사진", "기타이미지", "글자"):
                if fk in ch and isinstance(ch[fk], (int, float)):
                    kept[nm][fk] = (kept[nm].get(fk) or 0) + ch[fk]
    out_ch = []
    for ch in kept.values():
        v = views.get(ch["name"])
        ch["조회수"] = v
        ch["천회당krw"] = round(ch["합계krw"] / v * 1000) if v else None
        out_ch.append(ch)
    c["채널"] = out_ch
    c["집계일"] = c.get("생성")
    return c


def load_outliers():
    """발굴.py가 만든 outliers.json(떡상 후보). 없으면 None — 대시보드는 안내만 띄운다."""
    p = DATA / "outliers.json"
    if not p.exists():
        return None
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return None


def load_topics():
    """소재추천.py(맥, 하루 2번)가 main 브랜치 topics/latest.json 에 쓴 AI 소재 추천. 없으면 None.
    지난 추천(채널별 최근 6번, 이번 것 제외)도 같이 싣는다 — 새 추천으로 바뀌어도 좋은 소재를 다시 볼 수 있게(2026-09-27)."""
    p = ROOT / "topics" / "latest.json"
    if not p.exists():
        return None
    try:
        d = json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return None
    alias = name_alias()
    d["channels"] = {alias.get(k, k): v for k, v in (d.get("channels") or {}).items()}
    hist, hp = {}, ROOT / "topics" / "history.jsonl"
    if hp.exists():
        for line in hp.read_text(encoding="utf-8").splitlines():
            try:
                r = json.loads(line)
            except Exception:
                continue
            hist.setdefault(alias.get(r.get("channel"), r.get("channel")), []).append({"at": r.get("at"), "topics": [
                {k: t.get(k) for k in ("소재", "제목", "총점", "최신", "갈래") if t.get(k) is not None} for t in r.get("topics", [])]})
        for ch in list(hist):
            cur = ((d.get("channels") or {}).get(ch) or {}).get("at")
            hist[ch] = [h for h in hist[ch] if h["at"] != cur][-6:][::-1]
    d["history"] = hist
    return d


# ---------------------------------------------------------------- 제작 현황 · 채널 효율 · 업로드 주기 (2026-09-27 사용자: 대시보드 아이디어 1·2·3)

MATCH_STOP = {"어떻게", "이유", "했을까", "까지", "그리고", "지금", "우리", "shorts", "하는", "있는", "없는", "무엇", "누가", "정말",
              "the", "and", "why", "how", "what", "its", "with"}


def _mtoks(s):
    return {w for w in re.findall(r"[가-힣a-z0-9]{2,}", (s or "").lower()) if w not in MATCH_STOP}


def _mnorm(s):
    return re.sub(r"[\W_]+", "", (s or "").lower())


def topic_match(p, text):
    """고른 소재 ↔ 편 폴더 이름·영상 제목: 핵심 대상 이름이 들어 있거나, 소재·제목 낱말이 2개 이상 겹치면 같은 편으로 본다."""
    t = _mnorm(p.get("대상"))
    if len(t) >= 2 and t in _mnorm(text):
        return True
    return len(_mtoks(f"{p.get('소재') or ''} {p.get('제목') or ''}") & _mtoks(text)) >= 2


def read_json(path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8")) if path.exists() else default
    except Exception:
        return default


def views_on_day(vv, published, days=3):
    """올린 뒤 days 일째 조회수(일별 기록). 기록이 올린 날 뒤에 시작했거나 아직 days 일이 안 됐으면 None."""
    if not vv:
        return None
    pub = parse_time(published).astimezone(KST)
    if min(vv) > pub.strftime("%Y-%m-%d"):
        return None
    later = sorted(d for d in vv if d >= (pub + timedelta(days=days)).strftime("%Y-%m-%d"))
    return vv[later[0]] if later else None


def median3(videos, vhist, now):
    """채널·종류(쇼츠 s / 본편 l)별 '올린 뒤 3일 조회수' 중앙값 — 최근 60일 영상 3편 이상일 때."""
    groups = {}
    for vid, v in videos.items():
        if (now - parse_time(v["published"])).days > 60:
            continue
        x = views_on_day(vhist.get(vid), v["published"])
        if x is not None:
            groups.setdefault(f"{v['ch']}|{'s' if v['short'] else 'l'}", []).append(x)
    return {k: statistics.median(xs) for k, xs in groups.items() if len(xs) >= 3}


def pipeline(videos, vhist, med3, topics, now):
    """만들기로 한 소재(topics/picks.json, 맥에서 `소재추천.py --pick`)의 지금 상태:
    만들기로 함 → 제작 중(고른 뒤 새 편 폴더가 생김, 폴더 목록은 맥이 올리는 topics/done.json) → 업로드(채널에 올라감 + 3일 조회수).
    추천 적중 = 소재추천.py 가 맞춰 둔 hits(추천 뒤에 올라온, 추천과 제목이 겹치는 우리 영상)."""
    picks = read_json(ROOT / "topics" / "picks.json", {"items": []})
    done_raw = read_json(ROOT / "topics" / "done.json", {})
    alias = name_alias()
    done = {}
    for k, v in (done_raw or {}).items():
        nk = alias.get(k, k)
        done.setdefault(nk, []).extend(v or [])

    def vinfo(vid):
        v = videos[vid]
        v3 = views_on_day(vhist.get(vid), v["published"])
        base = med3.get(f"{v['ch']}|{'s' if v['short'] else 'l'}")
        return {"id": vid, "title": v["title"], "short": bool(v["short"]), "views": v["views"], "thumb": v.get("thumb", ""),
                "published": parse_time(v["published"]).astimezone(KST).strftime("%Y-%m-%d"),
                "age": round((now - parse_time(v["published"])).total_seconds() / 86400, 1),
                "v3": v3, "base": base, "ratio": round(v3 / base, 2) if v3 and base else None,
                "url": f"https://www.youtube.com/{'shorts/' if v['short'] else 'watch?v='}{vid}"}

    items = []
    for p in picks.get("items", []):
        ch = alias.get(p.get("ch"), p.get("ch"))
        try:
            picked = datetime.fromisoformat(str(p.get("picked_at")).replace(" ", "T")).replace(tzinfo=KST)
        except Exception:
            picked = now
        folder = p.get("folder")
        if not folder:
            known = set(p.get("known_folders") or [])
            folder = next((f for f in done.get(ch, []) if f not in known and topic_match(p, f)), None)
        vid = p.get("video") if p.get("video") in videos else None
        if not vid:
            cands = sorted((parse_time(v["published"]), k) for k, v in videos.items()
                           if v["ch"] == ch and parse_time(v["published"]) >= picked - timedelta(days=1) and topic_match(p, v["title"]))
            vid = cands[0][1] if cands else None
        row = {k: p.get(k) for k in ("id", "ch", "picked_at", "rec_at", "rank", "소재", "제목", "대상", "총점", "최신")}
        row.update(ch=ch, folder=folder, status="upload" if vid else ("making" if folder else "picked"), video=vinfo(vid) if vid else None)
        items.append(row)
    hits = []
    for ch, cv in ((topics or {}).get("channels") or {}).items():
        ch_cur = alias.get(ch, ch)
        for h in ((cv.get("calib") or {}).get("hits") or []):
            vid = re.split(r"[/=]", h.get("url") or "")[-1]
            if vid in videos:
                hits.append({"ch": ch_cur, "소재": h.get("소재"), "추천점수": h.get("추천점수"), "추천시각": h.get("추천시각"), "video": vinfo(vid)})
    hits.sort(key=lambda h: h["video"]["published"], reverse=True)
    rs = [h["video"]["ratio"] for h in hits if h["video"]["ratio"]]
    return {"items": items, "hits": hits[:30], "hit_n": len(hits), "hit_ratio": round(statistics.median(rs), 2) if rs else None,
            "counts": {s: sum(1 for x in items if x["status"] == s) for s in ("picked", "making", "upload")}}


def efficiency(chans, vids, hist, costs, weekly, now):
    """채널 효율판: 최근 30일 새 영상 1편당 평균 조회(쇼츠·본편 따로도), 7일 조회 증가와 지난주 대비, 1천 회당 구독, 1천 회당 제작비.
    '이번 주 집중할 채널' = 최근 30일에 2편 이상 올린 채널 중 편당 조회 1위(같으면 7일 증가율이 큰 쪽)."""
    days = sorted(hist["daily"])
    if not days:
        return {"rows": [], "focus": None}

    def snap(back):
        c = [d for d in days if d <= (now - timedelta(days=back)).strftime("%Y-%m-%d")]
        return hist["daily"][c[-1]] if c else None
    s0, s7, s14 = hist["daily"][days[-1]], snap(7), snap(14)
    cost = {c["name"]: c for c in ((costs or {}).get("채널") or [])}
    wk = {c["name"]: c for c in (weekly.get("channels") or [])}
    avg = lambda xs: round(sum(xs) / len(xs)) if xs else None
    rows = []
    for c in chans:
        n = c["name"]
        rec = [x for x in vids if x["ch"] == n and x["age"] <= 30]
        v = lambda s: ((s or {}).get(n) or {}).get("views")
        w7 = v(s0) - v(s7) if v(s0) is not None and v(s7) is not None else None
        p7 = v(s7) - v(s14) if v(s7) is not None and v(s14) is not None else None
        cc = cost.get(n) or {}
        best = max(rec, key=lambda x: x["views"], default=None)
        rows.append({"name": n, "uploads30": len(rec), "uploads14": sum(1 for x in rec if x["age"] <= 14),
                     "per_ep": avg([x["views"] for x in rec]),
                     "per_ep_s": avg([x["views"] for x in rec if x["short"]]), "per_ep_l": avg([x["views"] for x in rec if not x["short"]]),
                     "w7": w7, "p7": p7, "growth": round((w7 - p7) / p7 * 100) if w7 is not None and p7 else None,
                     "subs_per_1k": (wk.get(n) or {}).get("subs_per_1k"),
                     "cost_per_1k": cc.get("천회당krw"), "cost_per_ep": round(cc["합계krw"] / cc["편수"]) if cc.get("편수") else None,
                     "ads": next((t["overall"] for t in c["money"]["tiers"] if t["key"] == "ads"), None),
                     "best": {k: best[k] for k in ("title", "url", "views", "short")} if best else None})
    rows.sort(key=lambda r: -(r["per_ep"] or -1))
    cand = [r for r in rows if r["uploads30"] >= 2 and r["per_ep"]]
    focus = None
    if cand:
        top = max(cand, key=lambda r: (r["per_ep"], r["growth"] or 0))
        why = [f"최근 30일 새 영상 1편당 평균 {fmt(top['per_ep'])}회로 {len(cand)}개 채널 중 1위"]
        if top["w7"] is not None:
            why.append(f"최근 7일 조회 +{fmt(top['w7'])}" + (f"(지난주보다 {top['growth']:+d}%)" if top["growth"] is not None else ""))
        if top["cost_per_1k"]:
            why.append(f"조회 1천 회당 제작비 {top['cost_per_1k']:,}원")
        if top["subs_per_1k"] is not None:
            why.append(f"1천 회당 구독 {top['subs_per_1k']}명")
        second = next((r["name"] for r in sorted(cand, key=lambda r: (-r["per_ep"], -(r["growth"] or 0))) if r["name"] != top["name"]), None)
        focus = {"name": top["name"], "why": why, "next": second}
    return {"rows": rows, "focus": focus}


def schedule(videos, now):
    """📅 업로드 일정(2026-09-28): 일정.py(맥)가 편 폴더 업로드 기록에서 모은 schedule.json 중 아직 공개로 안 잡힌 것.
    예약 영상은 비공개라 API 키로는 안 보여서 기록을 쓴다. 공개된 영상은 화면이 videos 에서 바로 그린다.
    st: 예약(ID 있음·시각 전) · 공개중(시각이 막 지남 — 다음 수집 때 잡힘) · 계획(ID 없음 = 기록상 아직 안 올림) · 확인(시각이 지났는데 공개로 안 잡힘)"""
    S = read_json(ROOT / "schedule.json", {})
    alias = name_alias()
    listed = set(listed_channels())
    s_items = []
    for x in S.get("items") or []:
        y = dict(x, ch=alias.get(x.get("ch"), x.get("ch")))
        if not listed or y["ch"] in listed:
            s_items.append(y)
    # 11-15 분석 연결 채널은 스튜디오 예약(collect_booked)을 합친다: 같은 영상이면 스튜디오 시각·종류·제목이 이기고, 기록에 없던 예약은 새로 넣는다
    booked = {}
    for x in load("booked.json", {}).get("items") or []:
        y = dict(x, ch=alias.get(x.get("ch"), x.get("ch")))
        if not listed or y["ch"] in listed:
            booked[y["id"]] = y
    rows = []
    for x in s_items:
        b = booked.get(x.get("id") or "")
        if b:
            rows.append(dict(x, t=b["t"], kind=b["kind"], ep=b.get("ep") or x.get("ep", "")))
        else:
            rows.append(x)
    have = {x.get("id") for x in rows if x.get("id")}
    rows += [dict(b) for vid, b in booked.items() if vid not in have]
    pub = {}
    for v in videos.values():
        if v.get("public", True):
            pub.setdefault((v["ch"], bool(v["short"])), []).append(parse_time(v["published"]))
    for b in booked.values():   # 계획(ID 없음)이 스튜디오 예약과 같은 시각이면 이미 올린 것
        pub.setdefault((b["ch"], b["kind"] == "쇼츠"), []).append(datetime.strptime(b["t"], "%Y-%m-%d %H:%M").replace(tzinfo=KST))
    items = []
    for x in rows:
        try:
            t = datetime.strptime(x["t"], "%Y-%m-%d %H:%M").replace(tzinfo=KST)
        except (KeyError, ValueError):
            continue
        v = videos.get(x.get("id") or "")
        if v and v.get("public", True):
            continue                                   # 공개됨 → videos 쪽에 있다
        if not x.get("id") and any(abs((p - t).total_seconds()) <= 900 for p in pub.get((x["ch"], x.get("kind") == "쇼츠"), [])):
            continue                                   # 계획한 시각에 같은 종류 영상이 공개됨
        gone = (now - t).total_seconds() / 60
        if gone > 3 * 1440:
            continue                                   # 사흘 넘게 확인 안 된 기록은 접는다
        st = ("예약" if x.get("id") else "계획") if gone < 0 else "공개중" if x.get("id") and gone <= 40 else "확인"
        items.append({"ch": x["ch"], "t": x["t"], "kind": x.get("kind", "본편"), "ep": x.get("ep", ""), "id": x.get("id", ""), "st": st})
    items.sort(key=lambda x: (x["t"], x["ch"]))
    return {"at": S.get("at"), "items": items}


def cadence(videos, now, sched=None):
    """업로드 주기: 채널마다 평소 간격(올린 날짜끼리 최근 10번 간격의 중앙값 — channels.json 의 every_days 가 있으면 그 값),
    마지막 업로드, 늦어짐(평소의 1.5배 + 반나절을 넘김 — 공개 예약이 걸려 있으면 늦음 아님), 최근 28일 달력(날마다 [쇼츠, 본편] 편수),
    예약(next 가장 빠른 공개 예약 · until 가장 늦은 예약 · booked 개수)."""
    cfg = [e for e in read_json(ROOT / "channels.json", []) if e.get("name")]
    booked = {}
    for x in (sched or {}).get("items") or []:
        if x["st"] in ("예약", "공개중"):
            booked.setdefault(x["ch"], []).append(x["t"])
    dates = [(now - timedelta(days=27 - i)).astimezone(KST).strftime("%Y-%m-%d") for i in range(28)]
    by = {}
    for v in videos.values():
        if v.get("public", True):
            by.setdefault(v["ch"], []).append((parse_time(v["published"]), bool(v["short"])))
    rows = []
    for e in cfg:
        name = e["name"]
        vs = sorted(by.get(name, []))
        days_up = sorted({t.astimezone(KST).date() for t, _ in vs})
        gaps = [(b - a).days for a, b in zip(days_up, days_up[1:])][-10:]
        usual = round(statistics.median(gaps), 1) if len(gaps) >= 2 else None
        target = e.get("every_days") or usual
        last = vs[-1][0] if vs else None
        since = round((now - last).total_seconds() / 86400, 1) if last else None
        limit = round(target * 1.5 + 0.5, 1) if target else None
        nb = sorted(booked.get(name, []))
        late = bool(since is not None and limit and since > limit) and not nb
        count = {}
        for t, short in vs:
            d = t.astimezone(KST).strftime("%Y-%m-%d")
            if d >= dates[0]:
                count.setdefault(d, [0, 0])[0 if short else 1] += 1
        rows.append({"name": name, "n": len(vs), "usual": usual, "target": target, "set": bool(e.get("every_days")),
                     "last": last.astimezone(KST).strftime("%Y-%m-%d %H:%M") if last else None, "since": since, "limit": limit,
                     "late": late, "late_by": round(since - limit, 1) if late else 0,
                     "due": (last + timedelta(days=target)).astimezone(KST).strftime("%Y-%m-%d") if last and target else None,
                     "late_at": (last + timedelta(days=limit)).astimezone(KST).strftime("%Y-%m-%d %H:%M") if last and limit else None,
                     "n28": sum(sum(x) for x in count.values()), "cal": [count.get(d, [0, 0]) for d in dates],
                     "next": nb[0] if nb else None, "until": nb[-1] if nb else None, "booked": len(nb)})
    return {"dates": dates, "rows": rows}


# ---------------------------------------------------------------- 왜 안 뜨나(노출 → 클릭 → 시청 진단, 2026-11-09)
REACH_WINDOW = 28
SRC_ORDER = ("BROWSE", "SUGGESTED", "SEARCH", "SHORTS", "CHANNEL", "EXTERNAL", "OTHER")
CTR_LOW, CTR_MID, CTR_GOOD = 3.0, 4.0, 5.0   # 본편 노출 클릭률 %(유튜브 고객센터: 채널·영상 절반이 2~10%) — 3~4%는 '아래쪽'(warn)
SHORT_AVP_LOW, SHORT_AVP_GOOD = 60.0, 90.0
KEPT_LOW = 55.0                    # 쇼츠 '계속 시청함' %(스튜디오에서 읽은 값만 있음)
IMP_FEW = 300                      # 본편 한 편 28일 노출이 이보다 적으면 '노출 거의 없음'
CH_IMP_FEW = 3000                  # 채널 본편 28일 노출 합이 이보다 적으면 채널 전체가 '노출 거의 없음'
VERDICT = {   # 키: (꼬리표, 색)
    "ctr": ("썸네일·제목", "bad"), "drop": ("초반 이탈", "bad"), "no_imp": ("노출 거의 없음", "bad"), "few_imp": ("노출 적음", "warn"),
    "fading": ("노출 줄어듦", "warn"), "ctr_mid": ("클릭률 아래쪽", "warn"), "swipe": ("첫 1초 넘김", "bad"), "short_drop": ("끝까지 안 봄", "bad"),
    "few_feed": ("피드에 덜 뜸", "warn"), "good": ("잘 되는 중", "good"), "ok": ("보통", ""), "early": ("판단 이름", ""),
}
FIX = {
    "ctr": ["썸네일 두 줄에 누가·무엇이를 넣어 1초에 뜻이 통하게(영상 봐야 아는 생략 문구 금지)",
            "제목 앞쪽에 검색어(소재어·지명·숫자)", "A/B 3개 중 이긴 쪽 방식을 다음 편 기본으로"],
    "ctr_mid": ["썸네일 두 줄에 누가·무엇이를 넣어 1초에 뜻이 통하게", "제목 앞쪽에 검색어(소재어·지명·숫자)", "A/B 3개 중 이긴 쪽 방식을 다음 편 기본으로"],
    "drop": ["첫 30초에 결과·사건부터(쇼츠처럼), 인사·배경 설명은 뒤로", "훅 다음엔 맥락 먼저 — 누워서 들어도 따라오게",
             "스튜디오 '시청 지속 시간' 그래프에서 처음 크게 떨어지는 구간을 잘라 내기"],
    "no_imp": ["올린 뒤 첫 1~2시간 반응이 다음 노출을 정해요 — 시청자 많은 시간에 공개", "검색 수요 있는 소재(소재 추천 점수 높은 것)로",
               "쇼츠에 본편을 '관련 동영상'으로 묶어 끌어오기"],
    "few_imp": ["잘 된 편과 같은 갈래의 소재로 다음 편", "올린 시간·요일을 잘 된 편과 맞추기", "쇼츠에서 본편으로 끌어오기"],
    "fading": ["올리는 간격이 벌어졌는지 확인(업로드 일정)", "잘 된 편과 같은 갈래의 다음 소재", "예전 인기 편 제목·썸네일 새로 고치기"],
    "swipe": ["첫 1초에 움직임·결과(글자 설명은 그 뒤)", "첫 문장은 질문 말고 사건으로", "첫 화면 제목판에 무슨 일인지 한 줄"],
    "short_drop": ["중간 설명을 덜어 길이 줄이기", "끝에 반전·숫자 하나 남기기", "끝과 처음이 이어지게(다시 보기)"],
    "few_feed": ["첫 1초·첫 문장을 더 세게", "같은 갈래로 연달아 올려 피드 시험 늘리기", "잘 된 쇼츠의 첫 장면 방식 따라 하기"],
    "good": ["지금 방식 유지 — 잘 된 편의 썸네일·첫 문장을 다음 편 기준으로"],
    "ok": ["클릭률·시청률 중 낮은 쪽부터 손보기"],
}


def avp_band(dur):
    """본편 평균 조회율 기준(낮음, 좋음) — 길수록 끝까지 보는 비율이 낮은 게 보통"""
    return (25.0, 40.0) if dur >= 600 else (30.0, 45.0) if dur >= 240 else (40.0, 55.0)


def studio_snapshot():
    """브라우저 에이전트가 스튜디오에서 읽어 둔 노출·클릭률(모든 studio_*.json 을 최신순 병합). 리포팅 API 보고서가 없는 채널에만 쓴다"""
    files = sorted((ROOT / "reach").glob("studio_*.json"))
    merged = {"at": None, "period": None, "channels": {}}
    for f in files:
        try:
            d = json.loads(f.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if d.get("at"):
            merged["at"] = d["at"]
        if d.get("period"):
            merged["period"] = d["period"]
        for cid, x in (d.get("channels") or {}).items():
            if x.get("ok") and (x.get("videos") or x.get("total")):
                merged["channels"][cid] = dict(x, _at=d.get("at"), _period=d.get("period"))
    return merged if merged["channels"] else {}


def _pct(a, b, d=1):
    return round(a / b * 100, d) if b else None


def reach_view(now, info, videos, engaged):
    R, snap = load("reach.json", {}), studio_snapshot()
    alias = name_alias()
    r_ch = {}
    for k, v in (R.get("channels") or {}).items():
        nk = alias.get(k, k)
        if nk not in r_ch or k == nk:
            r_ch[nk] = v
    snap_ch = {}
    for cid, x in (snap.get("channels") or {}).items():
        nm = next((c["name"] for c in info if c["id"] == cid), None)
        if nm and x.get("ok") and (x.get("videos") or x.get("total")):
            snap_ch[nm] = x
    ev = engaged.get("videos") or {}
    out_ch, out_v = {}, []
    for c in info:
        name, r = c["name"], r_ch.get(c["name"]) or {}
        days = sorted(r.get("vd") or {})
        per, src = {}, {}
        if days:
            last = days[-1]
            start = (datetime.fromisoformat(last) - timedelta(days=REACH_WINDOW - 1)).strftime("%Y-%m-%d")
            d7 = (datetime.fromisoformat(last) - timedelta(days=6)).strftime("%Y-%m-%d")
            for d in days:
                if d < start:
                    continue
                for vid, (imp, clk) in r["vd"][d].items():
                    q = per.setdefault(vid, {"imp": 0, "clk": 0.0, "imp7": 0, "src": {}})
                    q["imp"] += imp
                    q["clk"] += clk
                    q["imp7"] += imp if d >= d7 else 0
            for d, vs in (r.get("vs") or {}).items():
                for vid, gs in (vs.items() if d >= start else []):
                    for g, (imp, clk) in gs.items():
                        a = per.setdefault(vid, {"imp": 0, "clk": 0.0, "imp7": 0, "src": {}})["src"].setdefault(g, [0, 0.0])
                        a[0] += imp
                        a[1] += clk
            for d, gs in (r.get("sd") or {}).items():
                for g, (imp, clk) in (gs.items() if d >= start else []):
                    a = src.setdefault(g, [0, 0.0])
                    a[0] += imp
                    a[1] += clk
            for vid, (views, mins, avd, avp) in (r.get("v28") or {}).items():
                q = per.setdefault(vid, {"imp": 0, "clk": 0.0, "imp7": 0, "src": {}})
                q.update(views=views, avd=avd, avp=avp)
            basis = {"kind": "api", "start": start, "end": last, "at": R.get("at")}
        elif name in snap_ch:
            x = snap_ch[name]
            for v in x.get("videos") or []:
                imp = v.get("impressions") or 0
                per[v["id"]] = {"imp": imp, "clk": imp * (v.get("ctr") or 0) / 100, "imp7": None, "src": {},
                                "views": v.get("views"), "avd": v.get("avd_sec"), "avp": v.get("avp"), "kept": v.get("shorts_kept_pct")}
            for t in x.get("traffic") or []:
                imp = t.get("impressions") or 0
                a = src.setdefault(src_group(t.get("key") or t.get("label")), [0, 0.0])
                a[0] += imp
                a[1] += imp * (t.get("ctr") or 0) / 100
            P = x.get("_period") or snap.get("period") or {}
            basis = {"kind": "studio", "start": P.get("start"), "end": P.get("end"), "at": x.get("_at") or snap.get("at")}
        else:
            out_ch[name] = {"ok": False, "why": r.get("err") if r.get("err") and not r.get("ok") else
                            "노출 보고서 준비 중 — 작업을 만든 뒤 48시간 안에 처음 나와요" if r.get("ok") else "아직 수집 전", "since": r.get("since")}
            continue
        recs = []
        for vid, q in per.items():
            v = videos.get(vid)
            if not v or v["ch"] != name:
                continue
            age = (now - parse_time(v["published"])).total_seconds() / 86400
            avp = q.get("avp")
            if avp is None and vid in ev:
                avp = ev[vid].get("avp")
            x = {"id": vid, "ch": name, "title": v["title"], "thumb": v["thumb"], "short": bool(v["short"]), "dur": v["dur"],
                 "published": parse_time(v["published"]).astimezone(KST).strftime("%Y-%m-%d"), "age": round(age, 1),
                 "imp": q["imp"], "clk": round(q["clk"], 1), "ctr": _pct(q["clk"], q["imp"], 2), "imp7": q.get("imp7"),
                 "views": q.get("views"), "avd": q.get("avd"), "avp": avp, "kept": q.get("kept"),
                 "top_src": max(q["src"].items(), key=lambda t: t[1][0])[0] if q["src"] else None,
                 "url": f"https://www.youtube.com/{'shorts/' if v['short'] else 'watch?v='}{vid}"}
            recs.append(x)
        longs = [x for x in recs if not x["short"]]
        shorts = [x for x in recs if x["short"]]
        med_imp = statistics.median([x["imp"] for x in longs if x["age"] >= 7]) if [x for x in longs if x["age"] >= 7] else None
        med_sv = statistics.median([x["views"] for x in shorts if x.get("views") is not None]) if [x for x in shorts if x.get("views") is not None] else None
        for x in recs:   # 영상 한 편마다 어디서 막혔나
            if x["short"]:
                k = ("swipe" if x["kept"] is not None and x["kept"] < KEPT_LOW else
                     "short_drop" if x["avp"] is not None and x["avp"] < SHORT_AVP_LOW else
                     "few_feed" if med_sv and x.get("views") is not None and x["views"] < 0.4 * med_sv and len(shorts) >= 4 else
                     "good" if x["avp"] is not None and x["avp"] >= SHORT_AVP_GOOD and (x["kept"] is None or x["kept"] >= 70) else "ok")
            else:
                lo, hi = avp_band(x["dur"])
                k = ("early" if x["age"] < 2 else "no_imp" if x["imp"] < IMP_FEW else
                     "ctr" if x["ctr"] is not None and x["ctr"] < CTR_LOW else
                     "drop" if x["avp"] is not None and x["avp"] < lo else
                     "few_imp" if med_imp and x["imp"] < 0.4 * med_imp and len(longs) >= 4 else
                     "good" if (x["ctr"] or 0) >= CTR_GOOD and (x["avp"] or 0) >= hi else "ok")
            x["v"] = k
        imp_l, clk_l = sum(x["imp"] for x in longs), sum(x["clk"] for x in longs)
        vw_l = [x for x in longs if x.get("views") and x["avp"] is not None]
        avp_l = round(sum(x["avp"] * x["views"] for x in vw_l) / sum(x["views"] for x in vw_l), 1) if vw_l else None
        vw_s = [x for x in shorts if x.get("views") and x["avp"] is not None]
        avp_s = round(sum(x["avp"] * x["views"] for x in vw_s) / sum(x["views"] for x in vw_s), 1) if vw_s else None
        kp = [x for x in shorts if x.get("views") and x["kept"] is not None]
        kept_s = round(sum(x["kept"] * x["views"] for x in kp) / sum(x["views"] for x in kp), 1) if kp else None
        views_l, views_s = sum(x.get("views") or 0 for x in longs), sum(x.get("views") or 0 for x in shorts)
        imp7 = sum(x["imp7"] or 0 for x in longs) if basis["kind"] == "api" else None
        ctr_l = _pct(clk_l, imp_l, 2)
        dur_l = statistics.median([x["dur"] for x in longs]) if longs else 600
        lo, hi = avp_band(dur_l)
        shorts_led = views_s > 2.5 * max(views_l, 1) and len(shorts) >= 3
        # 쇼츠: 최근 28일에 올린 쇼츠 조회 중간값이 채널 쇼츠 전체 중간값보다 한참 낮으면 '피드에 덜 뜸'
        all_s = [v["views"] for v in videos.values() if v["ch"] == name and v["short"] and v.get("public", True)]
        new_s = [v["views"] for v in videos.values() if v["ch"] == name and v["short"] and v.get("public", True)
                 and 2 <= (now - parse_time(v["published"])).total_seconds() / 86400 <= 28]
        s_ratio = round(statistics.median(new_s) / statistics.median(all_s), 2) if len(new_s) >= 3 and len(all_s) >= 6 and statistics.median(all_s) else None
        # 막힌 곳을 본편·쇼츠 둘 다 찾고, 심한 것(bad) → 주력 형식 → 깔때기 앞쪽 순으로 하나를 '막힌 곳', 나머지는 '그 밖'
        f = lambda n: fmt(n) if n is not None else "-"
        dom = "short" if shorts_led else "long"
        issues = []   # (bad=0·warn=1, 형식, 순서, 키, 이유)
        if longs:
            if imp_l < CH_IMP_FEW:
                issues.append((0, "long", 0, "no_imp", f"본편 노출이 {REACH_WINDOW}일 동안 {f(imp_l)}회뿐 — 유튜브가 아직 거의 안 보여 줘요"))
            if ctr_l is not None and ctr_l < CTR_LOW:
                issues.append((0, "long", 1, "ctr", f"본편 노출 {f(imp_l)}회 중 {ctr_l}%만 눌렀어요 — 썸네일·제목이 안 끌어요(보통 {CTR_LOW:g}~{CTR_GOOD:g}%)"))
            elif ctr_l is not None and ctr_l < CTR_MID:
                issues.append((1, "long", 1, "ctr_mid", f"본편 클릭률 {ctr_l}% — 보통({CTR_LOW:g}~{CTR_GOOD:g}%)의 아래쪽이라 노출이 크게 안 늘어요"))
            if avp_l is not None and avp_l < lo:
                issues.append((0, "long", 2, "drop", f"본편을 눌러도 평균 {avp_l}%만 보고 나가요 — 이 길이면 {lo:g}%는 넘어야 더 밀어 줘요"))
            if imp7 is not None and imp_l >= 28 and imp7 * 4 < 0.5 * imp_l:
                issues.append((1, "long", 5, "fading", f"최근 7일 본편 노출 {f(imp7)}회 — {REACH_WINDOW}일 평균 속도의 {round(imp7 * 4 / imp_l * 100)}%로 줄었어요"))
        if shorts and views_s:
            if kept_s is not None and kept_s < KEPT_LOW:
                issues.append((0, "short", 3, "swipe", f"쇼츠는 피드에서 {round(100 - kept_s)}%가 바로 넘겨요(계속 시청 {kept_s}%) — 첫 1초가 약해요"))
            elif avp_s is not None and avp_s < SHORT_AVP_LOW:
                issues.append((0, "short", 4, "short_drop", f"쇼츠를 평균 {avp_s}%만 보고 넘겨요 — 끝까지 보는 쇼츠가 더 밀려요"))
            if s_ratio is not None and s_ratio < 0.5:
                issues.append((1, "short", 6, "few_feed", f"최근 쇼츠 조회가 채널 쇼츠 보통의 {round(s_ratio * 100)}% — 피드가 덜 밀어 줘요"))
        issues.sort(key=lambda t: (t[0], t[1] != dom, t[2]))
        ok_long = f"본편은 클릭률 {ctr_l}% · 평균 시청 {avp_l}%로 괜찮아요" if longs and ctr_l is not None and avp_l is not None else None
        ok_short = f"쇼츠는 평균 시청 {avp_s}%" + (f" · 계속 시청 {kept_s}%" if kept_s is not None else "") + "로 괜찮아요" if shorts and avp_s is not None else None
        if not recs:
            main, why, also = None, "", []
        elif issues:
            main, why = issues[0][3], issues[0][4]
            also = [t[4] for t in issues[1:3]]
            fmts = {t[1] for t in issues}
            if "long" not in fmts and ok_long:
                also.append(ok_long)
            if "short" not in fmts and ok_short:
                also.append(ok_short)
        else:
            good = ((avp_s or 0) >= SHORT_AVP_GOOD) if shorts_led else ((ctr_l or 0) >= CTR_GOOD and (avp_l or 0) >= hi)
            main = "good" if good else "ok"
            why = ((f"쇼츠 평균 시청 {avp_s}%" + (f" · 계속 시청 {kept_s}%" if kept_s is not None else "")) if shorts_led
                   else f"본편 클릭률 {ctr_l}% · 평균 시청 {avp_l}%") + (" — 잘 되고 있어요" if good else " — 크게 막힌 곳은 없어요")
            also = [x for x in ((ok_long if shorts_led else ok_short),) if x]
        fix = list(FIX.get(main, []))
        if issues[1:] and issues[1][3] != main and FIX.get(issues[1][3]):
            fix.append(FIX[issues[1][3]][0])
        src_l = sorted(([g, a[0], _pct(a[1], a[0], 2)] for g, a in src.items() if a[0]), key=lambda t: SRC_ORDER.index(t[0]) if t[0] in SRC_ORDER else 99)
        pool = [x for x in longs if x["imp"] >= 1000 and x["ctr"] is not None]
        best = max(pool, key=lambda x: x["ctr"], default=None)
        worst = min(pool, key=lambda x: x["ctr"], default=None) if len(pool) >= 2 else None
        cnt = {}
        for x in recs:
            cnt[x["v"]] = cnt.get(x["v"], 0) + 1
        out_ch[name] = {"ok": True, "basis": basis, "main": main, "why": why, "also": also, "fix": fix, "shorts_led": shorts_led,
                        "imp": imp_l, "ctr": ctr_l, "imp7": imp7, "avp": avp_l, "views": views_l, "n_long": len(longs),
                        "views_s": views_s, "avp_s": avp_s, "kept_s": kept_s, "n_short": len(shorts), "s_ratio": s_ratio,
                        "src": src_l, "count": cnt,
                        "best": {k: best[k] for k in ("id", "title", "ctr", "imp", "thumb", "url")} if best else None,
                        "worst": {k: worst[k] for k in ("id", "title", "ctr", "imp", "thumb", "url")} if worst and worst is not best else None}
        out_v += recs
    out_v.sort(key=lambda x: -(x["imp"] or 0))
    return {"at": R.get("at"), "snap_at": snap.get("at"), "window": REACH_WINDOW, "channels": out_ch, "videos": out_v[:600],
            "verdict": VERDICT, "bands": {"ctr": [CTR_LOW, CTR_GOOD], "short_avp": [SHORT_AVP_LOW, SHORT_AVP_GOOD], "kept": KEPT_LOW}}


def build(ctx):
    now, info, videos, vhist, hist = ctx["now"], ctx["info"], ctx["videos"], ctx["vhist"], ctx["hist"]
    early, money_hist, alerts, bench = ctx["early"], ctx["money_hist"], ctx["alerts"], ctx["bench"]
    listed = listed_channels()
    listed_set = set(listed)
    alias = name_alias()
    ch_cfg = {e["name"]: e for e in read_json(ROOT / "channels.json", []) if e.get("name")}
    ch_cfg_by_id = {e["id"]: e for e in ch_cfg.values() if e.get("id")}
    if listed:
        order = {n: i for i, n in enumerate(listed)}
        seen_c = {}
        for c in info:
            cfg_e = ch_cfg_by_id.get(c.get("id"))
            nk = cfg_e["name"] if cfg_e else alias.get(c["name"], c["name"])
            if nk in listed_set and (nk not in seen_c or c["name"] == nk):
                cfg_h = ((cfg_e or ch_cfg.get(nk) or {}).get("handles") or [None])[0]
                seen_c[nk] = dict(c, name=nk, handle=(cfg_h if c["name"] != nk and cfg_h else c.get("handle") or cfg_h or ""))
        info = sorted(seen_c.values(), key=lambda c: order.get(c["name"], 999))
        videos = {k: dict(v, ch=alias.get(v["ch"], v["ch"])) for k, v in videos.items() if alias.get(v["ch"], v["ch"]) in listed_set}
        hist = {**hist, "daily": {d: _remap_dict(snap, alias, listed_set) for d, snap in hist["daily"].items()}}
        money_hist = {d: _remap_dict(m, alias, listed_set) for d, m in (money_hist or {}).items()}
    days = sorted(hist["daily"])
    today = now.strftime("%Y-%m-%d") if now.strftime("%Y-%m-%d") in hist["daily"] else days[-1]
    prev_day = max([d for d in days if d < today], default=None)
    cur, prev = hist["daily"][today], (hist["daily"][prev_day] if prev_day else None)

    def delta(name, key):
        if not prev or name not in prev or name not in cur:
            return None
        return cur[name][key] - prev[name][key]

    chans = []
    engaged_raw = load("engaged.json", {})
    ypp_all = _remap_dict(engaged_raw.get("ypp"), alias, listed_set if listed else None)
    for c in info:
        s = cur.get(c["name"])
        if not s:
            continue
        mine = [v for v in videos.values() if v["ch"] == c["name"]]
        olds = list((ch_cfg.get(c["name"]) or {}).get("old_names") or [])
        chans.append({**c, **s, "url": f"https://www.youtube.com/channel/{c['id']}",
                      **({"prev_name": olds[0], "old_names": olds} if olds else {}),
                      "d_subs": delta(c["name"], "subs"), "d_views": delta(c["name"], "views"),
                      "d_shorts": delta(c["name"], "shorts_views"), "d_long": delta(c["name"], "long_views"),
                      "likes": sum(v["likes"] for v in mine), "comments": sum(v["comments"] for v in mine),
                      "money": monetization(now, c["name"], s, mine, hist, ypp_all.get(c["name"]))})
    series_days = days[-61:]
    by_ch = {}
    for c in chans:
        rows = {"views": [], "shorts": [], "long": [], "subs": [], "subs_gain": []}
        for a, b in zip(series_days, series_days[1:]):
            A, B = hist["daily"][a].get(c["name"]), hist["daily"][b].get(c["name"])
            ok = A is not None and B is not None
            rows["views"].append(B["views"] - A["views"] if ok else None)
            rows["shorts"].append(B["shorts_views"] - A["shorts_views"] if ok else None)
            rows["long"].append(B["long_views"] - A["long_views"] if ok else None)
            rows["subs"].append(B["subs"] if B else None)
            # 날짜별 구독자 증가(2026-10-05 사용자 요청) — 그날 마지막 수집값 − 전날 마지막 수집값. 숨긴 채널은 0으로 와서 비운다
            rows["subs_gain"].append(B["subs"] - A["subs"] if ok and not (A.get("hidden") or B.get("hidden")) else None)
        by_ch[c["name"]] = rows

    week_start = max([d for d in days if d <= (datetime.fromisoformat(today) - timedelta(days=7)).strftime("%Y-%m-%d")], default=days[0])
    engaged = engaged_raw
    ev = engaged.get("videos") or {}
    vhour = ctx.get("vhour") or load("video_hourly.json", {})
    vids = []
    for vid, v in videos.items():
        h = vhist.get(vid, {})
        before = max([d for d in h if d < today], default=None)
        week = [d for d in h if week_start <= d < today]
        age = max(0.0, (now - parse_time(v["published"])).total_seconds() / 86400)
        e = early.get(vid, {})
        checks = {}
        for hour in EARLY_HOURS:
            if str(hour) in e:
                med = median_early(early, videos, v["ch"], v["short"], hour, vid)
                checks[str(hour)] = {"views": e[str(hour)][1], "ratio": round(e[str(hour)][1] / med, 2) if med else None, "median": med}
        # 최근 시간당 조회수(vph) 계산 (video_hourly.json 기준)
        vph = None
        pts = vhour.get(vid) or []
        if len(pts) >= 2:
            ref = views_near(pts[:-1], now - timedelta(hours=3), timedelta(hours=2.5))
            if ref:
                gh = (now - ref[0]).total_seconds() / 3600
                if gh >= 0.4:
                    dv = max(0, v["views"] - ref[1])
                    vph = round(dv / gh, 1)
        pub_kst = parse_time(v["published"]).astimezone(KST)
        vids.append({"id": vid, "ch": v["ch"], "title": v["title"], "short": bool(v["short"]), "views": v["views"],
                     "gain": (v["views"] - h[before]) if before else None,
                     "gain7": (v["views"] - h[min(week)]) if week else None,
                     **({"vph": vph} if vph is not None and vph > 0 else {}),
                     "per_day": round(v["views"] / max(1.0, age), 1), "age": round(age, 2),
                     "published": pub_kst.strftime("%Y-%m-%d"), "hm": pub_kst.strftime("%H:%M"), "pub_wd": pub_kst.weekday(), "pub_hour": pub_kst.hour,
                     "dur": v["dur"], "thumb": v["thumb"], "likes": v["likes"], "comments": v["comments"],
                     "like_rate": round(v["likes"] / v["views"] * 100, 2) if v["views"] else None,
                     "comment_rate": round(v["comments"] / v["views"] * 100, 2) if v["views"] else None,
                     "early": checks, "tracked": bool(e) or age <= 2, **({} if v.get("public", True) else {"public": False}),
                     # 유효 조회수(유튜브 분석): eng 유효 · eviews 분석 조회수(다시 보기 포함) · erate 유효 비율 · avp 평균 시청 비율 · esubs 구독 증가 · eng7 최근 7일 유효 · dislikes 싫어요
                     **({"eng": ev[vid]["eng"], "eviews": ev[vid]["views"], "erate": round(ev[vid]["eng"] / ev[vid]["views"] * 100, 1) if ev[vid]["views"] else None,
                         "avp": ev[vid]["avp"], "esubs": ev[vid]["subs"], "eng7": ev[vid]["eng7"],
                         **({"avd": ev[vid]["avd"]} if "avd" in ev[vid] else {}),
                         **({"subs_lost": ev[vid]["subs_lost"]} if "subs_lost" in ev[vid] else {}),
                         **({"alikes": ev[vid]["likes"], "dislikes": ev[vid]["dislikes"],
                             "approval": round(ev[vid]["likes"] / (ev[vid]["likes"] + ev[vid]["dislikes"]) * 100, 1)
                             if (ev[vid]["likes"] + ev[vid]["dislikes"]) > 0 else None} if "dislikes" in ev[vid] else {}),
                         **({"shares": ev[vid]["shares"]} if "shares" in ev[vid] else {})} if vid in ev else {}),
                     "url": f"https://www.youtube.com/{'shorts/' if v['short'] else 'watch?v='}{vid}"})

    # 주간 리포트
    span = (datetime.fromisoformat(today) - datetime.fromisoformat(week_start)).days
    wchans = []
    for c in chans:
        A, B = hist["daily"][week_start].get(c["name"]), cur.get(c["name"])
        if not A or not B:
            continue
        mine = [x for x in vids if x["ch"] == c["name"] and x["gain7"]]
        best = max(mine, key=lambda x: x["gain7"], default=None)
        mh_before = money_hist.get(week_start, {}).get(c["name"], {})
        dv = B["views"] - A["views"]
        ds = B["subs"] - A["subs"]
        wchans.append({"name": c["name"], "thumb": c["thumb"], "d_views": dv, "d_subs": ds,
                       "d_shorts": B["shorts_views"] - A["shorts_views"], "d_long": B["long_views"] - A["long_views"],
                       "subs_per_1k": round(ds / dv * 1000, 1) if dv > 0 else None,
                       "uploads": sum(1 for x in vids if x["ch"] == c["name"] and x["published"] > week_start),
                       "best": {k: best[k] for k in ("title", "url", "thumb", "short")} | {"gain": best["gain7"]} if best else None,
                       "ads_now": next(t["overall"] for t in c["money"]["tiers"] if t["key"] == "ads"),
                       "ads_before": mh_before.get("ads")})
    weekly = {"days": span, "from": week_start, "to": today, "channels": wchans,
              "total": {k: sum(x[k] for x in wchans) for k in ("d_views", "d_subs", "d_shorts", "d_long")}}

    # 업로드 시간(요일·시간대별 평균 성적)
    def bucket_stats(key_fn, labels):
        out = []
        for i, lab in enumerate(labels):
            group = [x for x in vids if key_fn(x) == i and x["views"] > 0 and x["age"] >= 1]
            vals24 = [x["early"]["24"]["views"] for x in group if "24" in x["early"]]
            vals = vals24 if len(vals24) >= 3 else [x["per_day"] for x in group]
            out.append({"label": lab, "n": len(group), "avg": round(sum(vals) / len(vals), 1) if vals else None})
        return out
    slots = ["새벽 0~6시", "오전 6~12시", "오후 12~18시", "저녁 18~24시"]
    timing = {"weekday": bucket_stats(lambda x: x["pub_wd"], ["월", "화", "수", "목", "금", "토", "일"]),
              "slot": bucket_stats(lambda x: x["pub_hour"] // 6, slots), "n": sum(1 for x in vids if x["age"] >= 1)}

    # 벤치마크
    bvids = []
    for vid, v in (bench.get("videos") or {}).items():
        age = max(1 / 24, (now - parse_time(v["published"])).total_seconds() / 86400)
        if age > 14:
            continue
        bvids.append({"id": vid, "ch": v["ch"], "title": v["title"], "short": bool(v["short"]), "views": v["views"],
                      "per_day": round(v["views"] / max(1.0, age), 1), "age": round(age, 1), "thumb": v["thumb"],
                      "published": parse_time(v["published"]).astimezone(KST).strftime("%Y-%m-%d"),
                      "url": f"https://www.youtube.com/{'shorts/' if v['short'] else 'watch?v='}{vid}"})
    bvids.sort(key=lambda x: -x["per_day"])

    def total(key):
        vals = [c[key] for c in chans]
        return None if any(x is None for x in vals) else sum(vals)

    costs, topics = load_costs(chans), load_topics()
    med3 = median3(videos, vhist, now)
    sched = schedule(videos, now)
    filtered_alerts = []
    for a in alerts["items"]:
        ch_n = alias.get(a.get("ch"), a.get("ch"))
        if a.get("type") in ("ai", "weekly") or not listed_set or ch_n in listed_set:
            filtered_alerts.append(dict(a, ch=ch_n))
        if len(filtered_alerts) >= 120:
            break
    eng_ch = _remap_dict(engaged.get("channels"), alias, listed_set if listed else None)
    bench_chans = [dict(b, **{"for": alias.get(b.get("for"), b.get("for"))}) for b in (bench.get("channels") or [])]
    data = {"updated": now.strftime("%Y-%m-%d %H:%M"), "prev_day": prev_day, "channels": chans, "aliases": alias,
            "totals": {k: total(k) for k in ("subs", "views", "shorts_views", "long_views", "d_subs", "d_views", "d_shorts", "d_long")},
            "series": {"dates": series_days[1:], "by_channel": by_ch,
                       # 기록이 빠진 날이 있으면 그 칸의 증가는 며칠치가 합쳐져 있다 → 화면에 'N일치'로 표시
                       "span": [(datetime.fromisoformat(b) - datetime.fromisoformat(a)).days for a, b in zip(series_days, series_days[1:])]},
            "videos": vids,
            "alerts": filtered_alerts, "weekly": weekly, "timing": timing,
            "bench": {"at": bench.get("at"), "channels": bench_chans, "videos": bvids[:40]},
            "costs": costs, "outliers": load_outliers(), "topics": topics,
            "pipeline": pipeline(videos, vhist, med3, topics, now), "efficiency": efficiency(chans, vids, hist, costs, weekly, now),
            "schedule": sched, "cadence": cadence(videos, now, sched),
            "production": read_json(ROOT / "production.json", {}),
            "ai": read_json(ROOT / "ai_usage.json", {}),   # 🤖 AI 사용량(11-30, 맥 AI사용량.py 가 올림)
            "engaged": {"at": engaged.get("at"), "err": engaged.get("err"), "channels": eng_ch},
            "telegram": bool(env_value("TELEGRAM_BOT_TOKEN") and env_value("TELEGRAM_CHAT_ID")) or bool(os.environ.get("TELEGRAM_ON")),
            "settings": {"surge_min": SURGE_MIN_PER_HOUR, "surge_ratio": SURGE_RATIO, "retention": RETENTION}}
    # 10-22 개편: 누가 보는지(유튜브 분석) · 인스타. 회의실(직원 그림)은 화면에서 뺐다
    aud = load("audience.json", {})
    aud_ch = _remap_dict(aud.get("channels"), alias, listed_set if listed else None)
    data["audience"] = {"at": aud.get("at"), "channels": aud_ch}
    data["insta"] = insta_view(load("insta.json", {}), now)
    try:
        data["reach"] = reach_view(now, info, videos, engaged)
    except Exception as e:   # 진단이 깨져도 나머지 화면은 그대로
        print(f"! 노출 진단 실패: {type(e).__name__}: {e}")
        data["reach"] = None
    try:
        cm_raw = load("comments.json", {})
        cm_ch = _remap_dict(cm_raw.get("channels"), alias, listed_set if listed else None)
        data["diagnosis"] = build_diagnosis(now, chans, vids, engaged, aud_ch, data["reach"], {"at": cm_raw.get("at"), "channels": cm_ch}, data["cadence"])
    except Exception as e:
        print(f"! 종합 진단 생성 실패: {type(e).__name__}: {e}")
        data["diagnosis"] = None
    return data


# ---------------------------------------------------------------- 채널별 종합 진단 엔진(2026-12-05)
#   조회수가 안 나온 이유 · 당장 뭘 바꿔야 하나 · 영상 시청자(연령/성별/유입/검색어) · 썸네일 클릭률(CTR) 심층 · 싫어요/호감도 · 댓글 단점 분석
_SRC_DIAG_LABEL = {
    "BROWSE": "탐색(홈·구독 피드)", "SUGGESTED": "추천 동영상(옆·끝)", "SEARCH": "유튜브 검색",
    "SHORTS": "쇼츠 피드", "CHANNEL": "채널 페이지", "EXTERNAL": "외부 유입", "OTHER": "기타",
}
_AGE_KR = {"age13-17": "13~17세", "age18-24": "18~24세", "age25-34": "25~34세", "age35-44": "35~44세",
           "age45-54": "45~54세", "age55-64": "55~64세", "age65-": "65세+"}
_GEN_KR = {"male": "남성", "female": "여성", "user_specified": "기타"}
_WD_KR = ("월", "화", "수", "목", "금", "토", "일")


def _title_features(items):
    if not items:
        return {}
    n = len(items)
    return {
        "n": n,
        "len": round(sum(len(x["title"]) for x in items) / n, 1),
        "num": round(sum(1 for x in items if re.search(r"\d", x["title"])) / n * 100),
        "qmark": round(sum(1 for x in items if "?" in x["title"]) / n * 100),
        "quote": round(sum(1 for x in items if re.search(r"['\"“”‘’]", x["title"])) / n * 100),
        "dur": round(sum(x["dur"] for x in items) / n),
        "ctr": round(sum(x["ctr"] for x in items if x.get("ctr") is not None) / max(1, sum(1 for x in items if x.get("ctr") is not None)), 2),
    }


def build_diagnosis(now, chans, vids, engaged, aud_ch, reach, comments, cadence_data):
    r_ch = (reach or {}).get("channels") or {}
    r_vids = {v["id"]: v for v in ((reach or {}).get("videos") or [])}
    ev = (engaged or {}).get("videos") or {}
    cm_all = (comments or {}).get("channels") or {}
    cad_by = {r["name"]: r for r in ((cadence_data or {}).get("rows") or [])}
    out_ch = {}

    for c in chans:
        name = c["name"]
        mine = [v for v in vids if v["ch"] == name and v.get("public", True)]
        rc = r_ch.get(name) or {}
        A = aud_ch.get(name) if isinstance(aud_ch.get(name), dict) and aud_ch[name].get("ok") else None
        cm = cm_all.get(name) or {}
        cad = cad_by.get(name) or {}
        by_vid_cm = cm.get("by_vid") or {}

        # ── 1) 통합 영상별 지표 리스트
        merged_v = []
        for v in mine:
            vid = v["id"]
            rv = r_vids.get(vid) or {}
            e1 = ev.get(vid) or {}
            c1 = by_vid_cm.get(vid) or {}
            alikes = e1.get("likes") if "likes" in e1 else v.get("likes")
            dis = e1.get("dislikes") if "dislikes" in e1 else None
            appr = round(alikes / (alikes + dis) * 100, 1) if (dis is not None and alikes is not None and (alikes + dis) > 0) else None
            dis_rate = round(dis / (alikes + dis) * 100, 1) if (dis is not None and alikes is not None and (alikes + dis) > 0) else None
            avp = rv.get("avp") if rv.get("avp") is not None else v.get("avp")
            avd = rv.get("avd") if rv.get("avd") is not None else v.get("avd")
            e24 = (v.get("early") or {}).get("24") or {}
            merged_v.append({
                "id": vid, "title": v["title"], "thumb": v["thumb"], "url": v["url"], "short": bool(v["short"]),
                "dur": v["dur"], "published": v["published"], "age": v["age"], "views": v["views"], "gain7": v.get("gain7"),
                "imp": rv.get("imp"), "ctr": rv.get("ctr"), "avp": avp, "avd": avd, "kept": rv.get("kept"),
                "top_src": rv.get("top_src"), "v": rv.get("v"),
                "likes": alikes, "dislikes": dis, "approval": appr, "dis_rate": dis_rate,
                "comments": v.get("comments", 0), "crit": c1.get("crit", 0), "cm_n": c1.get("total", 0), "top_cat": c1.get("top_cat"),
                "e24_ratio": e24.get("ratio"), "e24_views": e24.get("views"),
            })

        longs = [x for x in merged_v if not x["short"]]
        shorts = [x for x in merged_v if x["short"]]
        shorts_led = bool(rc.get("shorts_led")) if rc.get("ok") else (c.get("shorts_views", 0) > 2.5 * max(c.get("long_views", 0), 1) and len(shorts) >= 3)

        # ── 2) 시청자 페르소나 분석
        aud_sum = {"ok": bool(A)}
        if A:
            ag = A.get("age_gender") or []
            top_cells = sorted(ag, key=lambda x: -x[2])[:3]
            male_pct = round(sum(x[2] for x in ag if x[1] == "male"), 1)
            female_pct = round(sum(x[2] for x in ag if x[1] == "female"), 1)
            tot_mf = male_pct + female_pct
            sb = A.get("subscribed") or []
            sb_tot = sum(x[1] for x in sb) or 1
            unsub = next((x for x in sb if x[0] == "UNSUBSCRIBED"), None)
            sub_row = next((x for x in sb if x[0] == "SUBSCRIBED"), None)
            tr = A.get("traffic") or []
            tr_tot = sum(x[1] for x in tr) or 1
            co = A.get("country") or []
            co_tot = sum(x[1] for x in co) or 1
            dv = A.get("device") or []
            dv_tot = sum(x[1] for x in dv) or 1
            aud_sum.update({
                "top_cells": [[_AGE_KR.get(a, a), _GEN_KR.get(g, g), round(p, 1)] for a, g, p in top_cells],
                "top_label": f"{_AGE_KR.get(top_cells[0][0], top_cells[0][0])} {_GEN_KR.get(top_cells[0][1], '')} ({top_cells[0][2]:.1f}%)" if top_cells else None,
                "male_pct": round(male_pct / tot_mf * 100, 1) if tot_mf else None,
                "female_pct": round(female_pct / tot_mf * 100, 1) if tot_mf else None,
                "age_gender": ag,
                "traffic": [[k, v, m, round(v / tr_tot * 100, 1)] for k, v, m in tr[:8]],
                "search": (A.get("search") or [])[:15],
                "country": [[k, v, round(v / co_tot * 100, 1)] for k, v, _ in co[:8]],
                "device": [[k, v, round(v / dv_tot * 100, 1)] for k, v, _ in dv],
                "subscribed": sb,
                "unsub_pct": round(unsub[1] / sb_tot * 100, 1) if unsub else None,
                "sub_avd": sub_row[2] if sub_row else None,
                "unsub_avd": unsub[2] if unsub else None,
                "content": A.get("content") or [],
            })
        # 요일별 최고 성적 계산
        wd_base = [v for v in mine if v["views"] > 0 and v["age"] >= 1]
        best_wd = None
        if len(wd_base) >= 5:
            wd_meds = []
            for k in range(7):
                grp = [v for v in wd_base if v["pub_wd"] == k]
                if len(grp) >= 2:
                    vals = sorted([(v.get("early") or {}).get("24", {}).get("views") or v["per_day"] for v in grp])
                    wd_meds.append((_WD_KR[k], len(grp), vals[len(vals) // 2]))
            if wd_meds:
                bw = max(wd_meds, key=lambda x: x[2])
                best_wd = {"day": bw[0], "n": bw[1], "med": round(bw[2])}
        aud_sum["best_weekday"] = best_wd

        # ── 3) 썸네일 클릭률(CTR) 심층 분석
        ctr_diag = {"ok": bool(rc.get("ok"))}
        if rc.get("ok"):
            imp_l, ctr_l, imp7 = rc.get("imp") or 0, rc.get("ctr"), rc.get("imp7")
            pace_pct = round(imp7 * 4 / imp_l * 100) if (imp7 is not None and imp_l >= 28) else None
            src_rows = []
            src_tot_imp = sum(x[1] for x in (rc.get("src") or [])) or 1
            for g, simp, sctr in (rc.get("src") or []):
                sh = round(simp / src_tot_imp * 100, 1)
                st = ""
                note = ""
                if g != "SHORTS" and sctr is not None:
                    if g == "BROWSE":
                        st = "bad" if sctr < 3.0 else "warn" if sctr < 4.5 else "good"
                        note = "홈 피드 썸네일 첫인상 약함 — 문구·시선집중 개선" if st == "bad" else "보통 수준 — A/B 테스트로 상단 돌파 여지" if st == "warn" else "홈 피드 썸네일 경쟁력 양호"
                    elif g == "SUGGESTED":
                        st = "bad" if sctr < 2.0 else "warn" if sctr < 3.2 else "good"
                        note = "연관 영상 옆에서 썸네일 존재감 부족 — 대비·핵심어 강화" if st == "bad" else "추천 영역 클릭 보통" if st == "warn" else "추천 피드 유입 양호"
                    elif g == "SEARCH":
                        st = "bad" if sctr < 3.5 else "warn" if sctr < 5.0 else "good"
                        note = "검색어와 제목·썸네일 직결성 보강 필요" if st == "bad" else "검색 클릭 보통" if st == "warn" else "검색 의도 적중 양호"
                src_rows.append({"key": g, "label": _SRC_DIAG_LABEL.get(g, g), "imp": simp, "ctr": sctr, "share": sh, "status": st, "note": note})
            long_ctr_pool = [x for x in longs if (x.get("imp") or 0) >= 300 and x.get("ctr") is not None]
            if len(long_ctr_pool) < 2:
                long_ctr_pool = [x for x in longs if (x.get("imp") or 0) >= 50 and x.get("ctr") is not None]
            long_ctr_pool.sort(key=lambda x: -x["ctr"])
            best3 = [{k: x[k] for k in ("id", "title", "thumb", "url", "ctr", "imp", "views", "avp", "published")} for x in long_ctr_pool[:3]]
            worst3 = [{k: x[k] for k in ("id", "title", "thumb", "url", "ctr", "imp", "views", "avp", "published")} for x in reversed(long_ctr_pool[-3:])] if len(long_ctr_pool) >= 4 else []
            # 잘 눌린 편 vs 안 눌린 편 자동 패턴 비교
            patterns = []
            if len(long_ctr_pool) >= 6:
                half = len(long_ctr_pool) // 2
                hi_f = _title_features(long_ctr_pool[:half])
                lo_f = _title_features(long_ctr_pool[-half:])
                patterns = [
                    {"label": "평균 제목 길이", "hi": f"{hi_f['len']}자", "lo": f"{lo_f['len']}자",
                     "note": "짧고 직관적인 제목이 유리" if hi_f["len"] + 4 < lo_f["len"] else "구체적 맥락을 담은 제목이 유리" if hi_f["len"] > lo_f["len"] + 4 else "길이 영향 적음"},
                    {"label": "숫자·금액 포함 비율", "hi": f"{hi_f['num']}%", "lo": f"{lo_f['num']}%",
                     "note": "구체적 숫자가 들어간 편이 잘 눌림" if hi_f["num"] >= lo_f["num"] + 15 else "숫자 유무 차이 적음"},
                    {"label": "의문형(?) 사용 비율", "hi": f"{hi_f['qmark']}%", "lo": f"{lo_f['qmark']}%",
                     "note": "질문형 제목이 클릭을 끌어올림" if hi_f["qmark"] >= lo_f["qmark"] + 15 else "단정·사건형 제목이 더 잘 눌림" if lo_f["qmark"] >= hi_f["qmark"] + 15 else "비슷함"},
                    {"label": "따옴표 인용 비율", "hi": f"{hi_f['quote']}%", "lo": f"{lo_f['quote']}%",
                     "note": "발언·키워드 인용이 클릭에 효과적" if hi_f["quote"] >= lo_f["quote"] + 15 else "비슷함"},
                ]
            ctr_issues = []
            if longs:
                if imp_l < CH_IMP_FEW:
                    ctr_issues.append(f"최근 28일 본편 노출이 {fmt(imp_l)}회로 적어 썸네일이 테스트될 기회 자체가 부족합니다.")
                if ctr_l is not None and ctr_l < CTR_LOW:
                    ctr_issues.append(f"본편 평균 클릭률 {ctr_l}%로 위험 구간({CTR_LOW:g}% 미만) — 썸네일 시인성·카피를 즉시 개편해야 합니다.")
                elif ctr_l is not None and ctr_l < CTR_MID:
                    ctr_issues.append(f"본편 클릭률 {ctr_l}%로 보통 하단({CTR_LOW:g}~{CTR_GOOD:g}%) — 상위권 썸네일 문법으로 통일하면 노출이 배로 늡니다.")
                browse = next((s for s in src_rows if s["key"] == "BROWSE"), None)
                sugg = next((s for s in src_rows if s["key"] == "SUGGESTED"), None)
                if browse and browse["ctr"] is not None and browse["ctr"] < 3.5:
                    ctr_issues.append(f"탐색(홈 피드) 클릭률이 {browse['ctr']}%로 낮음 — 첫 1초에 주제가 읽히도록 썸네일 문구를 2줄 8자 이내로 압축하세요.")
                if sugg and sugg["ctr"] is not None and sugg["ctr"] < 2.2 and sugg["share"] >= 20:
                    ctr_issues.append(f"추천 영역 노출 비중은 {sugg['share']}%인데 클릭률이 {sugg['ctr']}% — 작은 모바일 썸네일에서도 대비가 살아나게 인물·숫자를 키우세요.")
                if best3 and worst3 and (best3[0]["ctr"] - worst3[0]["ctr"]) >= 2.5:
                    ctr_issues.append(f"최고({best3[0]['ctr']}%)와 최저({worst3[0]['ctr']}%) 클릭률 격차가 {best3[0]['ctr'] - worst3[0]['ctr']:.1f}%p로 큼 — 잘 눌린 상위 3편의 레이아웃을 표준 템플릿으로 고정하세요.")
            ctr_diag.update({"ctr": ctr_l, "imp": imp_l, "imp7": imp7, "pace_pct": pace_pct, "src": src_rows,
                             "best3": best3, "worst3": worst3, "patterns": patterns, "issues": ctr_issues,
                             "basis": rc.get("basis"), "avp": rc.get("avp"), "avp_s": rc.get("avp_s"), "kept_s": rc.get("kept_s")})

        # ── 4) 싫어요 & 호감도 분석 (YouTube Analytics API 공식 수치)
        dis_vids = [x for x in merged_v if x.get("dislikes") is not None]
        eng_c = ((engaged or {}).get("channels") or {}).get(name) or {}
        has_dis = bool(dis_vids) or ("dislikes" in eng_c)
        dis_diag = {"ok": has_dis}
        if has_dis:
            tot_l = sum(x["likes"] or 0 for x in dis_vids) if dis_vids else int(eng_c.get("likes") or 0)
            tot_d = sum(x["dislikes"] or 0 for x in dis_vids) if dis_vids else int(eng_c.get("dislikes") or 0)
            appr_all = round(tot_l / (tot_l + tot_d) * 100, 1) if (tot_l + tot_d) > 0 else 100.0
            dis_rate_all = round(tot_d / (tot_l + tot_d) * 100, 2) if (tot_l + tot_d) > 0 else 0.0
            d28_l, d28_d, daily_dis = None, None, []
            if A and A.get("daily") and len(A["daily"].get("cols") or []) >= 10:
                rows_a = A["daily"]["rows"]
                r28_a = rows_a[-28:]
                d28_l = sum(r[7] for r in r28_a if len(r) > 7)
                d28_d = sum(r[9] for r in r28_a if len(r) > 9)
                daily_dis = [[r[0], r[7], r[9]] for r in rows_a[-60:] if len(r) > 9]
            d28_appr = round(d28_l / (d28_l + d28_d) * 100, 1) if (d28_l is not None and d28_d is not None and (d28_l + d28_d) > 0) else None
            top_dis = sorted([x for x in dis_vids if (x["dislikes"] or 0) > 0], key=lambda x: (-x["dislikes"], x["approval"] if x["approval"] is not None else 100))[:10]
            low_appr = [x for x in dis_vids if (x["dislikes"] or 0) >= 3 and (x["approval"] is not None and x["approval"] < 90.0)]
            dis_diag.update({
                "total_likes": tot_l, "total_dislikes": tot_d, "approval": appr_all, "dislike_rate": dis_rate_all,
                "d28_likes": d28_l, "d28_dislikes": d28_d, "d28_approval": d28_appr, "daily": daily_dis,
                "spike_count": len(low_appr),
                "top_disliked": [{k: x[k] for k in ("id", "title", "thumb", "url", "short", "published", "views", "likes", "dislikes", "approval", "dis_rate", "avp", "crit")} for x in top_dis],
            })

        # ── 5) 댓글 단점 분석
        cm_tot = cm.get("total") or 0
        cm_counts = cm.get("counts") or {"crit": 0, "praise": 0, "request": 0, "discuss": 0}
        cm_cats_raw = cm.get("cats") or {}
        cm_crit_n = cm_counts.get("crit") or 0
        cm_cats = []
        for k, lab, fix in CRIT_CATS:
            cnt = cm_cats_raw.get(k, 0)
            if cnt > 0:
                cm_cats.append({"key": k, "label": lab, "count": cnt, "pct": round(cnt / max(1, cm_crit_n) * 100, 1), "fix": fix})
        cm_cats.sort(key=lambda x: -x["count"])
        worst_cm_vids = sorted([x for x in merged_v if (x.get("crit") or 0) > 0], key=lambda x: (-x["crit"], -(x["dislikes"] or 0)))[:5]
        cm_diag = {
            "ok": cm_tot > 0, "sampled_vids": cm.get("sampled_vids", 0), "total": cm_tot,
            "counts": cm_counts, "crit_rate": cm.get("crit_rate", 0.0), "praise_rate": cm.get("praise_rate", 0.0),
            "req_rate": cm.get("req_rate", 0.0), "cats": cm_cats,
            "crit_samples": (cm.get("crit_samples") or [])[:20],
            "req_samples": (cm.get("req_samples") or [])[:10],
            "worst_vids": [{k: x[k] for k in ("id", "title", "thumb", "url", "views", "comments", "crit", "cm_n", "top_cat", "dislikes", "approval")} for x in worst_cm_vids],
        }

        # ── 6) 종합 원인 진단(조회수가 안 나온 이유) & 실행 처방(뭘 바꿔야 하나)
        causes, actions = [], []
        dur_l = statistics.median([x["dur"] for x in longs]) if longs else 600
        lo_avp, hi_avp = avp_band(dur_l)
        avp_l = rc.get("avp") if rc.get("ok") else (round(statistics.mean([x["avp"] for x in longs if x.get("avp") is not None]), 1) if [x for x in longs if x.get("avp") is not None] else None)
        avp_s = rc.get("avp_s") if rc.get("ok") else (round(statistics.mean([x["avp"] for x in shorts if x.get("avp") is not None]), 1) if [x for x in shorts if x.get("avp") is not None] else None)
        kept_s = rc.get("kept_s") if rc.get("ok") else None
        ctr_l = rc.get("ctr") if rc.get("ok") else None
        imp_l = rc.get("imp") if rc.get("ok") else None

        # (a) 노출 / 알고리즘
        if rc.get("ok") and longs and imp_l is not None and imp_l < CH_IMP_FEW:
            causes.append({"sev": "bad", "area": "노출 부족", "title": f"28일 본편 노출 {fmt(imp_l)}회로 알고리즘 노출 미흡",
                           "detail": "썸네일이 홈·추천 피드에 충분히 배포되지 못해 조회수 천장이 낮게 막혀 있습니다."})
            actions.append({"pri": "P0", "area": "노출 돌파", "what": "초반 2시간 반응 집중 + 검색 수요 높은 검증 소재 배치",
                            "how": f"{'성적이 가장 좋은 ' + best_wd['day'] + '요일에 맞춰 ' if best_wd else ''}업로드 직후 초기 클릭을 확보하고, 쇼츠의 관련 동영상으로 본편을 연결하세요.",
                            "evidence": f"28일 본편 노출 {fmt(imp_l)}회"})
        elif rc.get("ok") and ctr_diag.get("pace_pct") is not None and ctr_diag["pace_pct"] < 55:
            causes.append({"sev": "warn", "area": "노출 감소", "title": f"최근 7일 본편 노출이 28일 평균 대비 {ctr_diag['pace_pct']}%로 하락",
                           "detail": "최근 업로드 반응 약화 또는 발행 간격 벌어짐으로 피드 추천이 식고 있습니다."})
            actions.append({"pri": "P1", "area": "노출 회복", "what": "기존 고성과 갈래 후속작 투입 + 업로드 리듬 복구",
                            "how": f"{'잘 눌린 ' + repr(ctr_diag['best3'][0]['title'][:26]) + ' 계열 소재를 연타하고 ' if ctr_diag.get('best3') else ''}발행 간격을 일정하게 유지하세요.",
                            "evidence": f"7일 노출 속도 {ctr_diag['pace_pct']}%"})

        # (b) 썸네일 클릭률(CTR)
        if ctr_l is not None and longs:
            if ctr_l < CTR_LOW:
                causes.append({"sev": "bad", "area": "썸네일·제목(CTR)", "title": f"본편 클릭률 {ctr_l}% — 평균({CTR_LOW:g}~{CTR_GOOD:g}%) 미달",
                               "detail": f"노출 {fmt(imp_l)}회 중 클릭 전환이 낮아 알고리즘이 추가 노출을 중단하는 핵심 병목입니다."})
                best_ref = f"최고 CTR 편({ctr_diag['best3'][0]['ctr']}% · '{ctr_diag['best3'][0]['title'][:24]}')" if ctr_diag.get("best3") else "A/B 테스트 승자안"
                actions.append({"pri": "P0", "area": "썸네일·제목", "what": "썸네일 1초 가독성 개편 + A/B 3안 필수 운영",
                                "how": f"{best_ref}의 대비·문구 구조를 기본 포맷으로 통일하고, 제목 첫 15자에 핵심 키워드·숫자를 전진 배치하세요.",
                                "evidence": f"본편 CTR {ctr_l}%"})
            elif ctr_l < CTR_MID:
                causes.append({"sev": "warn", "area": "썸네일·제목(CTR)", "title": f"본편 클릭률 {ctr_l}% — 보통 하단 구간",
                               "detail": "대형 노출(5만+)로 도약하려면 CTR 4.5~5% 이상으로 끌어올려야 합니다."})
                actions.append({"pri": "P1", "area": "썸네일·제목", "what": "제목↔썸네일 역할 이원화 및 호기심 갭 강화",
                                "how": "썸네일에는 2줄 짧은 충격 문구, 제목에는 구체적 숫자·인물·사건을 넣어 중복 없이 클릭 이유를 만드세요.",
                                "evidence": f"본편 CTR {ctr_l}%"})

        # (c) 시청 지속률(AVP) & 쇼츠 계속시청률
        if avp_l is not None and longs and avp_l < lo_avp:
            causes.append({"sev": "bad", "area": "초반 이탈·시청유지", "title": f"본편 평균 시청률 {avp_l}% (기준 {lo_avp:g}% 미만)",
                           "detail": "클릭 후 초반 30초~1분 사이 이탈이 커서 추천 알고리즘 확장이 멈추고 있습니다."})
            actions.append({"pri": "P0", "area": "초반 훅·편집", "what": "첫 30초 결론·갈등 선제시 + 중반 정보 밀도 강화",
                            "how": "인사·배경 설명을 덜어내고 첫 15초에 '왜 지금 봐야 하는지' 결과를 먼저 보여 준 뒤, 1~2분마다 시각 전환(차트·사례)을 넣으세요.",
                            "evidence": f"본편 평균 시청 {avp_l}% (기준 {lo_avp:g}%)"})
        if kept_s is not None and kept_s < KEPT_LOW:
            causes.append({"sev": "bad", "area": "쇼츠 첫 1초 이탈", "title": f"쇼츠 계속 시청률 {kept_s}% ({round(100 - kept_s)}% 즉시 스와이프)",
                           "detail": "피드에서 1~2초 안에 시선을 잡지 못해 쇼츠 조회수 확장이 막혀 있습니다."})
            actions.append({"pri": "P0", "area": "쇼츠 도입부", "what": "첫 프레임 움직임·결과 장면 + 직관적 1줄 자막 고정",
                            "how": "질문형 서론 대신 가장 강렬한 시각 장면과 핵심 숫자를 0.5초 만에 띄우세요.",
                            "evidence": f"쇼츠 계속 시청 {kept_s}%"})
        elif avp_s is not None and shorts and avp_s < SHORT_AVP_LOW:
            causes.append({"sev": "bad", "area": "쇼츠 완주율 부족", "title": f"쇼츠 평균 시청률 {avp_s}% (기준 {SHORT_AVP_LOW:g}% 미만)",
                           "detail": "중반 이후 이탈이 많아 피드 재배포가 약합니다."})
            actions.append({"pri": "P1", "area": "쇼츠 길이·결말", "what": "불필요한 설명 컷 삭제해 길이 단축 + 결말 반전 강화",
                            "how": "군더더기 문장을 잘라 35~50초로 압축하고, 마지막 3초에 핵심 결론·반전을 배치해 완주율을 90%대로 끌어올리세요.",
                            "evidence": f"쇼츠 평균 시청 {avp_s}%"})

        # (d) 싫어요 / 호감도 경고
        if has_dis:
            appr = dis_diag["approval"]
            if appr < 90.0 or dis_diag["spike_count"] >= 2:
                top_d = dis_diag["top_disliked"][0] if dis_diag["top_disliked"] else None
                causes.append({"sev": "bad" if appr < 88.0 else "warn", "area": "싫어요·호감도",
                               "title": f"호감도 {appr}% (누적 싫어요 {dis_diag['total_dislikes']:,}개 · 주의 영상 {dis_diag['spike_count']}편)",
                               "detail": (f"특히 '{top_d['title'][:28]}'에서 싫어요 {top_d['dislikes']}개(호감도 {top_d['approval']}%)가 집중되어 알고리즘 신뢰도에 악영향을 줍니다."
                                          if top_d else "좋아요 대비 싫어요 비중이 높아 추천 노출에 제동이 걸릴 수 있습니다.")})
                actions.append({"pri": "P0" if appr < 88.0 else "P1", "area": "싫어요 해소",
                                "what": "싫어요 집중 영상의 댓글·내용 원인 점검 및 톤 보정",
                                "how": (f"'{top_d['title'][:26]}'(싫어요 {top_d['dislikes']}개)처럼 과장·편향·낚시로 오해받을 제목/표현을 줄이고 1차 근거 제시를 강화하세요."
                                        if top_d else "과장·자극 표현을 완화하고 시청자 기대와 본문 일치도를 높이세요."),
                                "evidence": f"호감도 {appr}% · 싫어요 {dis_diag['total_dislikes']}개"})

        # (e) 댓글 단점 집중
        if cm_diag["ok"] and cm_cats:
            top_c = cm_cats[0]
            if cm_diag["crit_rate"] >= 8.0 or top_c["count"] >= 3:
                causes.append({"sev": "bad" if cm_diag["crit_rate"] >= 15.0 else "warn", "area": "시청자 댓글 지적",
                               "title": f"댓글 단점 1위 '{top_c['label']}' ({top_c['count']}건 · 전체 단점률 {cm_diag['crit_rate']}%)",
                               "detail": f"분석 댓글 {cm_tot}개 중 {cm_crit_n}건이 제작 품질·내용 약점을 직접 지적했습니다."})
                actions.append({"pri": "P1", "area": f"댓글 개선({top_c['label']})", "what": f"시청자 반복 지적 '{top_c['label']}' 즉시 해결",
                                "how": top_c["fix"], "evidence": f"'{top_c['label']}' {top_c['count']}건"})

        # (f) 업로드 주기 지연
        if cad.get("late"):
            causes.append({"sev": "warn", "area": "업로드 주기", "title": f"마지막 공개 {cad['since']:.0f}일 경과 (평소 {cad['target']:g}일 주기)",
                           "detail": "발행 공백이 길어지면 기존 구독자 알림·홈 피드 노출 가중치가 급격히 떨어집니다."})
            actions.append({"pri": "P1", "area": "업로드 리듬", "what": f"{cad['target']:g}일 주기로 예약 발행 재개",
                            "how": f"{'성적이 높은 ' + best_wd['day'] + '요일 중심으로 ' if best_wd else ''}최소 2편 이상 예약 대기열을 유지하세요.",
                            "evidence": f"공백 {cad['since']:.0f}일"})

        # (g) 시청자 타겟 최적화 처방 (항상 1개 이상 구체적 제안)
        if aud_sum.get("top_label") and len(actions) < 4:
            top_q = (aud_sum.get("search") or [[""]])[0][0]
            actions.append({"pri": "P2", "area": "타겟·유입 최적화",
                            "what": f"핵심 시청층 '{aud_sum['top_label']}' 맞춤 소재·키워드 확장",
                            "how": (f"유입 검색어 1위 '{top_q}'와 연관된 후속 주제를 제목 앞쪽에 배치해 비구독자({aud_sum.get('unsub_pct') or '-'}%) 유입을 넓히세요."
                                    if top_q else "핵심 시청층의 관심사·어휘에 맞춰 썸네일 문구와 오프닝 예시를 설계하세요."),
                            "evidence": f"주 시청자 {aud_sum['top_label']}"})
        if not causes and not rc.get("ok") and not A:
            causes.append({"sev": "info", "area": "분석 연동 필요", "title": "유튜브 분석 OAuth / 도달 데이터 미연동",
                           "detail": "노출·클릭률·시청자·싫어요를 보려면 채널 주인 계정으로 한 번 OAuth 허용이 필요합니다."})
            actions.append({"pri": "P1", "area": "데이터 연결", "what": "유효조회수_연결.py로 채널 OAuth 연결",
                            "how": "채널 주인 구글 계정으로 1회 허용하면 노출·CTR·시청자·싫어요가 자동 수집됩니다.", "evidence": "미연동"})
        if not actions:
            actions.append({"pri": "P2", "area": "성장 가속", "what": "상위 성과 포맷 반복 + A/B 테스트 지속",
                            "how": "현재 지표가 양호합니다. 잘 눌린 썸네일·도입부 공식을 유지하면서 인접 검색어로 시장을 넓히세요.",
                            "evidence": "전반 양호"})

        # ── 7) 종합 건강 점수 (0~100) & 등급
        def _clamp(v):
            return max(0, min(100, round(v)))
        sub_reach = (85 if (imp_l or 0) >= 30000 else 72 if (imp_l or 0) >= 10000 else 55 if (imp_l or 0) >= 3000 else 30 if (imp_l or 0) >= 500 else 15) if rc.get("ok") and not shorts_led else (80 if (rc.get("views_s") or 0) >= 50000 else 65 if (rc.get("views_s") or 0) >= 10000 else 40 if rc.get("ok") else None)
        sub_ctr = _clamp(20 + (ctr_l / 6.0) * 80) if (ctr_l is not None and longs) else (_clamp(kept_s * 1.15) if kept_s is not None else None)
        sub_ret = _clamp((avp_l / hi_avp) * 85) if (avp_l is not None and not shorts_led) else (_clamp((avp_s / SHORT_AVP_GOOD) * 85) if avp_s is not None else None)
        sub_react = _clamp(100 - max(0, (98.5 - dis_diag["approval"]) * 5.5)) if has_dis else None
        sub_cm = _clamp(100 - cm_diag["crit_rate"] * 3.5) if cm_diag["ok"] else None
        parts = [(sub_reach, 0.20), (sub_ctr, 0.28), (sub_ret, 0.27), (sub_react, 0.15), (sub_cm, 0.10)]
        avail = [(v, w) for v, w in parts if v is not None]
        has_core = (sub_ctr is not None or sub_ret is not None)
        raw_score = sum(v * w for v, w in avail) / sum(w for _, w in avail) if (has_core and len(avail) >= 2) else None
        bad_n = sum(1 for x in causes if x["sev"] == "bad")
        warn_n = sum(1 for x in causes if x["sev"] == "warn")
        score = _clamp(raw_score - bad_n * 9 - warn_n * 3) if raw_score is not None else None
        if score is not None and bad_n >= 2:
            score = min(score, 58)   # 핵심 병목 2개 이상이면 B 이상 부여 금지
        grade = None if score is None else ("S" if score >= 85 else "A" if score >= 74 else "B" if score >= 60 else "C" if score >= 45 else "D")

        headline = (causes[0]["title"] if causes else
                    f"전반 지표 양호 (클릭률 {ctr_l}% · 시청률 {avp_l}%)" if (ctr_l and avp_l) else "정상 운영 중")
        # 최근/중요 영상 정렬 (문제 영상 포함 최대 60편)
        merged_v.sort(key=lambda x: (-(x["imp"] or 0), -x["views"]))
        out_ch[name] = {
            "name": name, "score": score, "grade": grade, "headline": headline, "shorts_led": shorts_led,
            "subscores": {"reach": sub_reach, "ctr": sub_ctr, "retention": sub_ret, "reaction": sub_react, "comments": sub_cm},
            "causes": causes, "actions": actions,
            "funnel": {"imp": imp_l, "ctr": ctr_l, "views28": rc.get("views") if rc.get("ok") else None,
                       "views_s": rc.get("views_s") if rc.get("ok") else None, "avp": avp_l, "avp_s": avp_s,
                       "kept_s": kept_s, "approval": dis_diag.get("approval"), "dislikes": dis_diag.get("total_dislikes"),
                       "crit_rate": cm_diag["crit_rate"] if cm_diag["ok"] else None, "basis": rc.get("basis")},
            "audience": aud_sum, "ctr_diag": ctr_diag, "dislike_diag": dis_diag, "comment_diag": cm_diag,
            "videos": merged_v[:60],
        }
    return {"at": now.strftime("%Y-%m-%d %H:%M"), "comments_at": (comments or {}).get("at"), "channels": out_ch,
            "crit_cats": [{"key": k, "label": lab} for k, lab, _ in CRIT_CATS]}


def insta_view(store, now):
    """화면용 인스타: 시간별 기록은 빼고, 게시물은 어제 대비 조회 증가만 붙인다"""
    today = now.strftime("%Y-%m-%d")
    out = []
    for user, a in (store.get("accounts") or {}).items():
        if not a.get("profile"):
            out.append({"user": user, "err": a.get("err") or "아직 수집 전"})
            continue
        media = []
        for m in a.get("media") or []:
            vh = m.get("vh") or {}
            before = max([d for d in vh if d < today], default=None)
            media.append({k: v for k, v in m.items() if k != "vh"} | {"gain": (m["views"] - vh[before]) if before and m.get("views") is not None else None})
        out.append({"user": user, "err": a.get("err"), "profile": a["profile"], "hist": a.get("hist") or {},
                    "daily": {d: {k: v for k, v in x.items() if k != "_at"} for d, x in (a.get("daily") or {}).items()},
                    "demo": a.get("demo") or {}, "media": media, "media_at": a.get("media_at")})
    return {"at": store.get("at"), "accounts": out}


def write_page(data):
    html = (ROOT / "template.html").read_text(encoding="utf-8")
    html = html.replace("/*__DATA__*/null", json.dumps(data, ensure_ascii=False).replace("</", "<\\/"))
    DOCS.mkdir(exist_ok=True)
    (DOCS / "index.html").write_text(html, encoding="utf-8")


def rebuild():
    hist = load("history.json", None)
    if not hist:
        sys.exit("저장된 데이터가 없습니다. 먼저 collect.py를 실행하세요")
    ctx = dict(now=datetime.now(KST), info=load("channels_info.json", []), videos=load("videos.json", {}), vhist=load("video_views.json", {}),
               vhour=load("video_hourly.json", {}), hist=hist, early=load("video_early.json", {}), money_hist=load("money_hist.json", {}),
               alerts=load("alerts.json", {"items": [], "seen": []}), bench=load("bench.json", {}))
    data = build(ctx)
    write_page(data)
    print(f"✔ {data['updated']} 대시보드 다시 만듦")


def check():
    for entry in json.loads((ROOT / "channels.json").read_text(encoding="utf-8")):
        for h in entry.get("handles", []):
            r = get("channels", part="snippet,statistics", forHandle=h)
            if r.get("items"):
                it = r["items"][0]
                print(f"{entry['name']:<6} {h:<14} → '{it['snippet']['title']}' 구독 {int(it['statistics'].get('subscriberCount', 0)):,}"
                      f" · 영상 {it['statistics'].get('videoCount')} · {it['snippet'].get('customUrl', '')}")
            else:
                print(f"{entry['name']:<6} {h:<14} → 없음")


if __name__ == "__main__":
    if "--build" in sys.argv:
        rebuild()
    else:
        KEY = env_value("YOUTUBE_API_KEY")
        if not KEY:
            sys.exit("YOUTUBE_API_KEY가 없습니다 (.env 또는 환경변수)")
        check() if "--check" in sys.argv else collect()

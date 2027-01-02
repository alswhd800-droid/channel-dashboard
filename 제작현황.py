#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""실시간 제작 관제 수집기 — 유튜브 채널 폴더의 체크포인트·산출물·진행 상태를 모아 production.json 으로 저장.

공개 저장소(GitHub Pages) 안전 규칙:
  - 유튜브 콘텐츠 채널 폴더만 스캔 (업체별·회계·계약·개인 경로·드라이브 비공개 링크·토큰은 절대 넣지 않음)
  - 경로는 유튜브 폴더 기준 상대경로만 기록

실행:
  python3 제작현황.py          production.json 생성 + 요약 출력
  python3 제작현황.py --push   내용이 바뀐 경우에만 커밋·푸시
"""
import json
import os
import re
import subprocess
import sys
import time
import unicodedata
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent          # 채널대시보드
BASE = ROOT.parent                              # 유튜브 4채널
OUT = ROOT / "production.json"
KST = timezone(timedelta(hours=9))

# 유튜브 제작 폴더 → 대시보드 채널명 (channels.json name 기준, 개설 전 채널은 준비중 표시)
CH_MAP = {
    "거대한비밀": ("거대한비밀", True),
    "시국zip": ("시국 zip", True),
    "파이트컷": ("파이트컷", True),
    "더그아웃리포트": ("더그아웃 리포트", True),
    "축구채널": ("피치리포트", True),
    "근력과학": ("몸리학", True),
    "스튜디오K": ("스튜디오K", True),
    "이차왜이래": ("이 차 왜 이래", True),
    "사건기록": ("깨진 알리바이", True),
    "커뮤썰": ("커뮤썰", False),
    "플레이트미디어": ("플레이트미디어", True),
    "오름": ("플레이트미디어", True),
}

SKIP_DIRS = {
    ".git", "node_modules", "__pycache__", "그림", "소리", "veo", "원본", "보기", "확대",
    "자막", "썸네일", "재료", "보관", "프로그램", "program", "assets", "_본편검수",
    "_검수장면", "frames", "media", "안쓰는파일", "venv", ".venv",
}
FIELDS = [
    ("상태", "상태"), ("갱신", "갱신"), ("누가", "누가"), ("단계", "단계"),
    ("다음 할 일", "다음"), ("이어서 칠 명령", "명령"), ("돌고 있는 것", "돌고"),
    ("막힌 것", "막힘"), ("확인 명령", "확인"),
]
MAX_KEEP_DAYS = 18
FMT = "%Y-%m-%d %H:%M"

# 공개 저장소 민감정보 마스킹
SENSITIVE_RE = [
    (re.compile(r"https?://drive\.google\.com/\S+"), "[드라이브 링크]"),
    (re.compile(r"/Users/[^/\s]+/Desktop/유튜브\s*4채널/"), ""),
    (re.compile(r"/Users/[^/\s]+/\S+"), "[로컬경로]"),
    (re.compile(r"\b\d{3}-\d{2}-\d{5}\b"), "[비공개]"),
    (re.compile(r"\b01[016789]-?\d{3,4}-?\d{4}\b"), "[비공개]"),
    (re.compile(r"(?:AIza|sk-|ghp_|gho_|xoxb-)[A-Za-z0-9_\-]{10,}"), "[키숨김]"),
]

ATTN_RE = re.compile(
    r"(?:사장님|사용자)\s*(?:확인|답|결정|의견|선택|지시|보고)|사장님께|교체\s*여부|"
    r"시사\s*확인|승인\s*후|의견\s*듣|답\s*기다|결정\s*대기|보류\s*여부|선택\s*대기|공개\s*보류|휴대폰으로\s*보고"
)
DONE_SCHED_RE = re.compile(
    r"예약\s*완료|예약\s*업로드|예약\s*공개|공개\s*완료|즉시\s*공개|풀세팅\s*완료|완주\s*완료|예약\s*20\d\d-"
)
DISCARD_RE = re.compile(r"편\s*폐기|폐기:|완성\s*영상·렌더\s*조각\s*삭제")
YT_ID_RE = re.compile(
    r"(?:youtu\.be/|youtube\.com/(?:watch\?v=|shorts/)|studio\.youtube\.com/video/|"
    r"\bvid=|예약\s+완료\s+|새\s*판\s+|본편\(|쇼츠\s*S\d+\s*\(|v\d+\()([A-Za-z0-9_-]{11})(?![A-Za-z0-9_-])"
)
# 괄호 안의 11자 ID 보조 추출 (예: 096(5h0L1yPRX8E), S01(WlVLh5mNz98))
YT_PAREN_RE = re.compile(r"\(([A-Za-z0-9_-]{11})\)")


def nfc(s):
    return unicodedata.normalize("NFC", s or "")


def sanitize(text, limit=240):
    s = nfc(text).strip()
    for rx, rep in SENSITIVE_RE:
        s = rx.sub(rep, s)
    s = re.sub(r"\s+", " ", s).strip()
    return s[:limit] + ("…" if len(s) > limit else "")


def parse_cp(path):
    d = {"기록": []}
    try:
        lines = path.read_text(encoding="utf-8", errors="ignore").splitlines()
    except OSError:
        return d
    sec = None
    for line in lines:
        if line.startswith("## "):
            sec = line[3:].strip()
            continue
        if sec is None:
            for lab, key in FIELDS:
                if line.startswith(lab + ":"):
                    d[key] = line[len(lab) + 1:].strip()
                    break
        elif sec.startswith("기록") and line.startswith("- "):
            d["기록"].append(line[2:].strip())
    return d


def parse_ts(s):
    try:
        dt = datetime.strptime(s.strip(), FMT).replace(tzinfo=KST)
        return dt.timestamp()
    except Exception:
        return 0.0


def norm_who(raw):
    s = nfc(raw or "")
    if "클로드" in s or "claude" in s.lower():
        return "클로드"
    if "제미나이" in s or "gemini" in s.lower() or "antigravity" in s.lower():
        return "제미나이"
    if "코덱스" in s or "codex" in s.lower():
        return "코덱스"
    return "세션"


def extract_yt_ids(text):
    seen, out = set(), []
    for rx in (YT_ID_RE, YT_PAREN_RE):
        for m in rx.finditer(text or ""):
            vid = m.group(1)
            # 숫자만 있거나 영문단어만 있는 오탐 방지
            if vid in seen or vid.isdigit() or vid.isalpha():
                continue
            if not re.search(r"[A-Za-z]", vid) or not re.search(r"[0-9_-]", vid):
                continue
            seen.add(vid)
            out.append(vid)
    return out[:4]


def pid_alive(pid):
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def scan_artifacts(ep_dir):
    has_video = has_script = has_thumb = False
    try:
        for p in ep_dir.iterdir():
            name = nfc(p.name).lower()
            if p.is_file():
                if name.endswith(".mp4") and not name.startswith("._"):
                    has_video = True
                elif ("대본" in name or "script" in name) and name.endswith((".md", ".txt", ".json")):
                    has_script = True
                elif ("썸네일" in name or "thumb" in name) and name.endswith((".png", ".jpg", ".jpeg", ".webp")):
                    has_thumb = True
            elif p.is_dir():
                if name in ("1_대본", "대본", "script"):
                    has_script = True
                elif name in ("썸네일", "thumbnails", "thumb"):
                    has_thumb = True
                elif name in ("6_완성", "완성", "본편", "out", "output", "결과"):
                    try:
                        if any(f.suffix.lower() == ".mp4" for f in p.iterdir() if f.is_file()):
                            has_video = True
                    except OSError:
                        pass
    except OSError:
        pass
    return {"video": has_video, "script": has_script, "thumb": has_thumb}


def collect():
    now_dt = datetime.now(KST)
    now_ts = now_dt.timestamp()
    episodes = []
    ch_stats = {}

    for folder, (ch_name, is_yt) in CH_MAP.items():
        ch_dir = BASE / folder
        if not ch_dir.is_dir():
            continue
        ch_stats.setdefault(ch_name, {
            "name": ch_name, "folder": folder, "is_yt": is_yt,
            "active": 0, "attention": 0, "running": 0, "scheduled": 0,
            "latest_at": "", "latest_ep": "",
        })
        for dp, dirs, files in os.walk(ch_dir):
            dirs[:] = [
                d for d in dirs
                if d not in SKIP_DIRS
                and not d.startswith((".", "이전판", "_폐기", "폐기", "_시험"))
            ]
            if "체크포인트.md" not in files:
                continue
            cp_path = Path(dp) / "체크포인트.md"
            ep_dir = Path(dp)
            d = parse_cp(cp_path)
            if not d.get("단계") and not d.get("다음"):
                continue
            if d.get("상태") == "끝":
                continue
            raw_stage = nfc(d.get("단계", ""))
            raw_next = nfc(d.get("다음", ""))
            raw_blocker = nfc(d.get("막힘", ""))
            if DISCARD_RE.search(raw_stage):
                continue

            ts = parse_ts(d.get("갱신", "")) or cp_path.stat().st_mtime
            age_min = max(0, int((now_ts - ts) // 60))
            age_days = (now_ts - ts) / 86400.0
            if age_days > MAX_KEEP_DAYS:
                continue

            rel = nfc(str(ep_dir.relative_to(BASE)))
            ep_name = nfc(ep_dir.name)
            if ep_dir == ch_dir:
                ep_name = f"{ch_name} (채널 공통)"

            raw_pids = [int(x) for x in re.findall(r"PID\s*(\d+)", d.get("돌고", ""))]
            # 2일 넘은 체크포인트의 PID는 OS PID 재사용 오탐 방지를 위해 살아있음 체크 제외
            alive = [p for p in raw_pids if age_days <= 2 and pid_alive(p)]
            yt_ids = extract_yt_ids(raw_stage + " " + raw_next)

            # 사장님 확인/결정 대기 자동 감지
            attn_reason = ""
            if raw_blocker and age_days <= 8:
                if not (age_days > 3 and re.fullmatch(r"[A-Za-z0-9_.\- ]*rc=\d+", raw_blocker.strip())):
                    attn_reason = sanitize(raw_blocker, 110)
            if not attn_reason and age_days <= 7:
                m = ATTN_RE.search(raw_next) or ATTN_RE.search(raw_stage)
                if m:
                    attn_reason = sanitize(raw_next or raw_stage, 110)

            is_sched = bool(DONE_SCHED_RE.search(raw_stage)) and bool(yt_ids)
            if alive:
                status = "실행중"
            elif attn_reason:
                status = "확인대기"
            elif is_sched and age_days <= 7:
                status = "예약완료"
            elif age_days <= 3:
                status = "진행중"
            else:
                status = "오래됨"

            who = norm_who(d.get("누가", ""))
            updated_str = d.get("갱신") or datetime.fromtimestamp(ts, KST).strftime(FMT)
            stage_s = sanitize(raw_stage, 220)
            next_s = sanitize(raw_next, 200)
            blocker_s = sanitize(raw_blocker, 140)
            artifacts = scan_artifacts(ep_dir)
            hist_recent = [sanitize(x, 120) for x in d.get("기록", [])[-3:]][::-1]

            ep_item = {
                "id": rel,
                "ch": ch_name,
                "folder": folder,
                "is_yt": is_yt,
                "ep": ep_name,
                "rel": rel,
                "status": status,
                "attention": bool(attn_reason),
                "attention_reason": attn_reason,
                "who": who,
                "stage": stage_s,
                "next": next_s,
                "blocker": blocker_s,
                "updated": updated_str,
                "ts": int(ts),
                "age_min": age_min,
                "alive_pids": alive,
                "yt_ids": yt_ids,
                "artifacts": artifacts,
                "resume_prompt": f"{rel} 이어서 진행해줘. 먼저 체크포인트.md 확인하고 다음 할 일부터 바로 진행해줘.",
                "recent": hist_recent,
            }
            episodes.append(ep_item)

            st = ch_stats[ch_name]
            if status in ("실행중", "확인대기", "진행중"):
                st["active"] += 1
            if ep_item["attention"]:
                st["attention"] += 1
            if alive:
                st["running"] += 1
            if status == "예약완료":
                st["scheduled"] += 1
            if updated_str > st["latest_at"]:
                st["latest_at"] = updated_str
                st["latest_ep"] = ep_name

    # 우선순위 정렬: 실행중/확인대기 우선, 같은 그룹 내 최신순
    episodes.sort(key=lambda x: -x["ts"])

    summary = {
        "total": len(episodes),
        "attention": sum(1 for e in episodes if e["attention"]),
        "running": sum(1 for e in episodes if e["status"] == "실행중"),
        "active": sum(1 for e in episodes if e["status"] in ("실행중", "확인대기", "진행중")),
        "scheduled": sum(1 for e in episodes if e["status"] == "예약완료"),
        "stale": sum(1 for e in episodes if e["status"] == "오래됨"),
    }
    channels_out = sorted(
        ch_stats.values(),
        key=lambda c: (-c["attention"], -c["running"], -c["active"], -(1 if c["latest_at"] else 0), c["name"]),
    )
    return {
        "at": now_dt.strftime(FMT),
        "summary": summary,
        "channels": channels_out,
        "episodes": episodes[:80],
    }


def main():
    data = collect()
    text = json.dumps(data, ensure_ascii=False, indent=1) + "\n"
    prev = OUT.read_text(encoding="utf-8") if OUT.exists() else ""
    # 'at' 과 'age_min' 만 바뀐 경우 불필요한 git 커밋 방지
    def strip_vol(raw):
        try:
            obj = json.loads(raw)
        except Exception:
            return raw
        obj.pop("at", None)
        for e in obj.get("episodes") or []:
            e.pop("age_min", None)
        return json.dumps(obj, ensure_ascii=False, sort_keys=True)

    changed = strip_vol(text) != strip_vol(prev)
    if changed or not OUT.exists():
        OUT.write_text(text, encoding="utf-8")

    s = data["summary"]
    print(f"✔ 제작현황 {data['at']} — 총 {s['total']}편 (확인대기 {s['attention']} · 실행중 {s['running']} · 진행중 {s['active']} · 예약완료 {s['scheduled']} · 오래됨 {s['stale']})" + ("" if changed else " [변경없음]"))
    for e in data["episodes"][:8]:
        mark = "🚨" if e["attention"] else ("⚡" if e["status"] == "실행중" else "·")
        print(f"  {mark} [{e['status']}] {e['ch']} / {e['ep']} ({e['who']} · {e['updated']})")

    if "--push" in sys.argv and changed:
        subprocess.run(["git", "-C", str(ROOT), "add", "production.json"], check=False)
        st = subprocess.run(["git", "-C", str(ROOT), "diff", "--cached", "--quiet"])
        if st.returncode != 0:
            msg = f"제작 현황 갱신 {data['at']}"
            subprocess.run(["git", "-C", str(ROOT), "-c", "user.name=dashboard-bot", "-c", "user.email=dashboard-bot@users.noreply.github.com", "commit", "-q", "-m", msg], check=False)
            subprocess.run(["git", "-C", str(ROOT), "pull", "--rebase", "--autostash", "-q"], check=False)
            subprocess.run(["git", "-C", str(ROOT), "push", "-q"], check=False)
            print("✔ git push 완료")


if __name__ == "__main__":
    main()

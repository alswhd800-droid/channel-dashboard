#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""채널 대시보드 맥 로컬 브릿지 (127.0.0.1:8787 전용 — 외부 네트워크 차단).

기능:
  - GET  /                 로컬 최신 docs/index.html 직접 서빙
  - GET  /health           대시보드에서 맥 연결 여부 감지
  - GET  /local-extra      비공개 로컬 전용 데이터 (업체별·AI 팀원·기타 체크포인트 — GitHub 미업로드)
  - GET  /open?root=&path= 맥 파인더로 해당 채널/편/업체 폴더 바로 열기 (허용 루트 밖 차단)
  - POST /sync             제작현황·일정·AI사용량 즉시 재수집 + 로컬 빌드 + 백그라운드 git push
"""
import json
import os
import re
import subprocess
import sys
import threading
import unicodedata
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

ROOT = Path(__file__).resolve().parent                # 유튜브 4채널/채널대시보드
YT_ROOT = ROOT.parent.resolve()                       # 유튜브 4채널
CLIENT_ROOT = (YT_ROOT.parent / "업체별.").resolve()   # Desktop/업체별.
KST = timezone(timedelta(hours=9))
HOST = "127.0.0.1"
PORT = 8787

ALLOWED_ORIGINS = {
    "https://alswhd800-droid.github.io",
    "http://127.0.0.1:8787",
    "http://localhost:8787",
    "null",
}
SYNC_LOCK = threading.Lock()


def nfc(s):
    return unicodedata.normalize("NFC", s or "")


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


def safe_resolve(base: Path, rel: str):
    target = (base / (rel or "")).resolve()
    try:
        target.relative_to(base)
    except ValueError:
        return None
    return target


def read_local_extra():
    # 1) 업체별 현황
    clients = {"updated": "", "alive_pids": [], "next_items": [], "folders": []}
    if CLIENT_ROOT.is_dir():
        st_file = CLIENT_ROOT / "_진행상태.md"
        if st_file.is_file():
            txt = st_file.read_text(encoding="utf-8", errors="ignore")
            clients["updated"] = datetime.fromtimestamp(st_file.stat().st_mtime, KST).strftime("%Y-%m-%d %H:%M")
            pids = [int(x) for x in re.findall(r"PID[:`*\s]+(\d+)", txt)]
            clients["alive_pids"] = [p for p in pids if pid_alive(p)]
            sec = ""
            for line in txt.splitlines():
                if line.startswith("## "):
                    sec = line[3:].strip()
                elif "다음" in sec and line.lstrip().startswith("- "):
                    clients["next_items"].append(nfc(line.lstrip()[2:].strip())[:140])
        for p in sorted(CLIENT_ROOT.iterdir()):
            if not p.is_dir() or p.name.startswith("."):
                continue
            clients["folders"].append({
                "name": nfc(p.name),
                "updated": datetime.fromtimestamp(p.stat().st_mtime, KST).strftime("%Y-%m-%d %H:%M"),
            })

    # 2) 오르카 AI 팀원 (역할만 안전하게 파싱 — 민감정보/비번 줄은 제외)
    staff = []
    roster = YT_ROOT / "공통" / "오르카_AI팀원" / "팀원목록.md"
    if roster.is_file():
        for line in roster.read_text(encoding="utf-8", errors="ignore").splitlines():
            m = re.match(r"^\|\s*(\d+)\s*\|\s*([^|]+)\|\s*([^|]+)\|", line)
            if m:
                staff.append({
                    "no": int(m.group(1)),
                    "name": nfc(m.group(2).strip()),
                    "role": nfc(m.group(3).strip())[:160],
                })

    # 3) 유튜브 외 기타 체크포인트 (공통 / UGC중개플랫폼)
    extra_eps = []
    for folder in ("공통", "UGC중개플랫폼"):
        base = YT_ROOT / folder
        if not base.is_dir():
            continue
        for dp, dirs, files in os.walk(base):
            dirs[:] = [d for d in dirs if not d.startswith(".") and d not in ("node_modules", "__pycache__", "보관")]
            if "체크포인트.md" not in files:
                continue
            cp = Path(dp) / "체크포인트.md"
            stage = ""
            done = False
            for l in cp.read_text(encoding="utf-8", errors="ignore").splitlines():
                if l.startswith("상태:") and "끝" in l:
                    done = True
                elif l.startswith("단계:"):
                    stage = nfc(l[3:].strip())[:140]
            if not done and stage:
                extra_eps.append({
                    "rel": nfc(str(Path(dp).relative_to(YT_ROOT))),
                    "stage": stage,
                })

    return {
        "at": datetime.now(KST).strftime("%Y-%m-%d %H:%M"),
        "clients": clients,
        "staff": staff,
        "extra_checkpoints": extra_eps[:15],
    }


def run_sync_now():
    with SYNC_LOCK:
        py = sys.executable or "/usr/bin/python3"
        for script in ("제작현황.py", "일정.py", "AI사용량.py"):
            sp = ROOT / script
            if sp.exists():
                subprocess.run([py, str(sp)], cwd=str(ROOT), capture_output=True, timeout=60)
        # 로컬 docs/index.html 즉시 재빌드
        if (ROOT / "data" / "history.json").exists():
            subprocess.run([py, str(ROOT / "collect.py"), "--build"], cwd=str(ROOT), capture_output=True, timeout=60)
        # 백그라운드로 git push (동기화.sh)
        sh = ROOT / "동기화.sh"
        if sh.exists():
            subprocess.Popen(["/bin/bash", str(sh), "--push-only"], cwd=str(ROOT),
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
    return {"ok": True, "at": datetime.now(KST).strftime("%Y-%m-%d %H:%M")}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass

    def _cors(self):
        origin = self.headers.get("Origin", "")
        if origin in ALLOWED_ORIGINS or origin.startswith("http://127.0.0.1:") or origin.startswith("http://localhost:"):
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Vary", "Origin")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Content-Type")

    def _json(self, code, obj):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self._cors()
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_OPTIONS(self):
        self.send_response(204)
        self._cors()
        self.end_headers()

    def do_GET(self):
        u = urlparse(self.path)
        if u.path == "/health":
            return self._json(200, {"ok": True, "at": datetime.now(KST).strftime("%Y-%m-%d %H:%M")})
        if u.path == "/local-extra":
            return self._json(200, read_local_extra())
        if u.path == "/open":
            qs = parse_qs(u.query)
            root_k = (qs.get("root") or ["yt"])[0]
            rel = (qs.get("path") or [""])[0]
            base = CLIENT_ROOT if root_k == "client" else YT_ROOT
            target = safe_resolve(base, rel)
            if not target or not target.exists():
                return self._json(404, {"ok": False, "err": "폴더를 찾을 수 없어요"})
            subprocess.Popen(["open", str(target)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return self._json(200, {"ok": True, "opened": nfc(rel)})
        if u.path in ("/", "/index.html"):
            idx = ROOT / "docs" / "index.html"
            if not idx.exists():
                return self._json(404, {"ok": False, "err": "docs/index.html 없음"})
            body = idx.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if u.path == "/manifest.webmanifest":
            mf = ROOT / "manifest.webmanifest"
            if mf.exists():
                body = mf.read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", "application/manifest+json; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
        return self._json(404, {"ok": False, "err": "not found"})

    def do_POST(self):
        u = urlparse(self.path)
        if u.path == "/sync":
            try:
                return self._json(200, run_sync_now())
            except Exception as e:
                return self._json(500, {"ok": False, "err": str(e)[:120]})
        return self._json(404, {"ok": False, "err": "not found"})


def _auto_sync_loop():
    import time as _t
    while True:
        _t.sleep(900)
        try:
            sh = ROOT / "동기화.sh"
            if sh.exists():
                subprocess.run(["/bin/bash", str(sh)], cwd=str(ROOT), capture_output=True, timeout=120)
        except Exception:
            pass


def main():
    threading.Thread(target=_auto_sync_loop, daemon=True).start()
    srv = ThreadingHTTPServer((HOST, PORT), Handler)
    print(f"✔ 채널 대시보드 로컬 브릿지 시작: http://{HOST}:{PORT}/ (15분 자동 동기화 포함)", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()

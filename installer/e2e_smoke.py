"""번들(또는 설치된) voc-masker.exe 를 실제로 띄워 엑셀 하나를 끝까지 처리해 본다.

  python installer/e2e_smoke.py --exe backend/dist/voc-masker/voc-masker.exe --allow-dummy
  python installer/e2e_smoke.py --exe "C:\\...\\voc-masker.exe" --require-model --out e2e.json

하는 일
  1) 가짜 개인정보로 만든 엑셀을 임시 폴더에 만든다(실제 데이터는 쓰지 않는다)
  2) exe 를 --no-browser 로 띄우고 /api/health 가 열릴 때까지 기다린다
  3) 화면 파일(index.html 과 거기서 부르는 js/css)이 번들에서 서빙되는지 확인한다
  4) 열 판정 → 작업 실행 → 완료 대기 → 검증 → 개별·ZIP 다운로드
  5) 결과 엑셀에 가짜 전화번호·이메일이 남아 있지 않은지, 마스킹 표기가 생겼는지, 원본 파일이 그대로인지 확인한다

종료 코드: 0 통과, 1 실패. 표준 라이브러리와 openpyxl 만 쓴다.
모델 팀 코드와 가중치는 건드리지 않는다. 서버는 127.0.0.1 로만 연다.
"""
from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import re
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import uuid
import zipfile
from pathlib import Path

from openpyxl import Workbook, load_workbook

# 가짜 값. 실제 사람·번호가 아니다.
PHONES = ["010-1234-5678", "010-2222-3333", "010-9876-5432"]
EMAILS = ["hong.gildong@example.com", "kim.cheolsu@example.com"]
NAMES = ["홍길동", "김철수", "이영희"]
ADDRESS = "서울특별시 강남구 테헤란로 123"

HEADER = ["접수번호", "제목", "질문", "성명", "연락처"]
ROWS = [
    ["A-001", "열차 지연 문의", f"{NAMES[0]}입니다. 어제 열차가 늦어서 환불 문의드립니다. 연락처는 {PHONES[0]} 입니다.", NAMES[0], PHONES[0]],
    ["A-002", "시설 불편 신고", f"역 승강기가 고장 났습니다. 답변은 {EMAILS[0]} 로 보내 주세요.", NAMES[1], PHONES[1]],
    ["A-003", "분실물 문의", f"{NAMES[2]}이고 {ADDRESS} 에 살고 있습니다. 가방을 잃어버렸습니다. 전화 {PHONES[2]}", NAMES[2], PHONES[2]],
    ["A-004", "요금 문의", f"환불 계좌 문의입니다. 메일 {EMAILS[1]} 로 회신 바랍니다.", NAMES[0], PHONES[1]],
    ["A-005", "예매 취소", "예매 취소 수수료가 어떻게 되는지 알고 싶습니다. 개인정보는 없습니다.", NAMES[1], PHONES[0]],
]
FORBIDDEN = PHONES + EMAILS  # 결과 어디에도 있으면 안 되는 값


def log(*a) -> None:
    print(*a, flush=True)


class Fail(Exception):
    pass


def check(cond: bool, label: str, detail: str = "") -> None:
    log(("  통과 " if cond else "  실패 ") + label + (f" — {detail}" if detail else ""))
    if not cond:
        raise Fail(label)


def make_fixture(path: Path) -> None:
    wb = Workbook()
    ws = wb.active
    ws.title = "접수현황"
    ws.append(HEADER)
    for row in ROWS:
        ws.append(row)
    wb.save(path)


def multipart(fields: dict, files: list) -> tuple[bytes, str]:
    boundary = uuid.uuid4().hex
    out = []
    for k, v in fields.items():
        out.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode())
    for k, name, data in files:
        out.append((f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"; filename="{name}"\r\n'
                    'Content-Type: application/octet-stream\r\n\r\n').encode() + data + b"\r\n")
    out.append(f"--{boundary}--\r\n".encode())
    return b"".join(out), f"multipart/form-data; boundary={boundary}"


class Client:
    def __init__(self, base: str) -> None:
        self.base = base

    def call(self, path: str, *, post: bool = False, fields: dict | None = None, files: list | None = None,
             raw: bool = False, timeout: int = 600):
        data, headers = None, {}
        if post or fields is not None or files:
            data, ctype = multipart(fields or {}, files or [])
            headers["Content-Type"] = ctype
        req = urllib.request.Request(self.base + path, data, headers, method="POST" if data is not None else "GET")
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                body = resp.read()
        except urllib.error.HTTPError as exc:
            body = exc.read()
            raise Fail(f"HTTP {exc.code} {path}: {body[:300].decode('utf-8', 'replace')}") from None
        return body if raw else json.loads(body.decode("utf-8"))


def wait_health(client: Client, proc: subprocess.Popen, timeout: float) -> dict:
    deadline = time.monotonic() + timeout
    last = ""
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            raise Fail(f"서버가 시작하지 못하고 종료했습니다 (종료 코드 {proc.returncode})")
        try:
            return client.call("/api/health", timeout=10)
        except (Fail, urllib.error.URLError, ConnectionError, TimeoutError, OSError) as exc:
            last = str(exc)
        time.sleep(1)
    raise Fail(f"{timeout:.0f}초 안에 서버가 열리지 않았습니다: {last}")


def all_text(xlsx: bytes) -> list[tuple[str, str, str]]:
    wb = load_workbook(io.BytesIO(xlsx))
    out = []
    for ws in wb.worksheets:
        for row in ws.iter_rows():
            for cell in row:
                if cell.value is not None:
                    out.append((ws.title, cell.coordinate, str(cell.value)))
    return out


def launch(exe: Path, args: argparse.Namespace, port: int = 0) -> tuple[subprocess.Popen, int]:
    """exe 를 --no-browser 로 띄운다. 앱은 지정한 포트가 막혀 있으면 조용히 다른 포트로 옮겨 가므로
    비어 있는 포트를 먼저 골라 쓴다. --data-dir / --localappdata 로 데이터 위치를 바꿀 수 있다."""
    env = os.environ.copy()
    env.pop("VOCMASK_MODELS_DIR", None)
    if getattr(args, "data_dir", ""):
        env["VOCMASK_DATA_DIR"] = str(Path(args.data_dir).resolve())
    if getattr(args, "localappdata", ""):
        # 한글·공백이 든 사용자 폴더를 흉내 낸다. 앱은 %LOCALAPPDATA%\voc-masker 에 데이터와 로그를 둔다
        Path(args.localappdata).mkdir(parents=True, exist_ok=True)
        env["LOCALAPPDATA"] = str(Path(args.localappdata).resolve())
    port = port or args.port
    if not port:
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
    proc = subprocess.Popen([str(exe), "--no-browser", "--port", str(port)], env=env,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, cwd=str(exe.parent))
    return proc, port


def run(args: argparse.Namespace) -> dict:
    report: dict = {"steps": []}
    exe = Path(args.exe).resolve()
    check(exe.is_file(), "exe 가 있다", str(exe))
    work = Path(tempfile.mkdtemp(prefix="voc-e2e-"))
    src = work / "접수현황_샘플.xlsx"
    make_fixture(src)
    src_hash = hashlib.sha256(src.read_bytes()).hexdigest()

    proc, port = launch(exe, args)
    try:
        client = Client(f"http://127.0.0.1:{port}")
        log("[1] 서버 시작")
        t0 = time.monotonic()
        health = wait_health(client, proc, args.start_timeout)
        report["start_seconds"] = round(time.monotonic() - t0, 1)
        engine = health.get("engine", {})
        report["engine"] = engine
        check(health.get("ok") is True, "health ok", f"v{health.get('version')} 시작 {report['start_seconds']}초")
        check(not health.get("problems"), "시작 문제 없음", str(health.get("problems")))
        is_dummy = engine.get("name") == "regex-dummy"
        if args.require_model:
            check(not is_dummy and not engine.get("error"), "실제 모델이 잡혔다", f"{engine.get('name')} {engine.get('error') or ''}")
        elif is_dummy:
            check(args.allow_dummy, "더미 엔진으로 도는 것을 허용했다")

        log("[2] 화면 파일")
        index = client.call("/", raw=True).decode("utf-8", "replace")
        check("<html" in index.lower() and 'id="root"' in index, "index.html 이 서빙된다")
        assets = re.findall(r'(?:src|href)="\.?(/assets/[^"]+)"', index)
        check(len(assets) >= 2, "js/css 를 부른다", str(assets))
        for a in assets:
            body = client.call(a, raw=True)
            check(len(body) > 1000, f"{a} 가 내려온다", f"{len(body)} bytes")

        log("[3] 열 판정")
        plan = client.call("/api/plans", fields={}, files=[("files", src.name, src.read_bytes())])
        check(all(f.get("ok") for f in plan["files"]), "파일을 읽었다", str([(f["name"], f.get("error")) for f in plan["files"]]))
        check(len(plan["groups"]) >= 1, "열 묶음이 있다")
        actions = []
        for g in plan["groups"]:
            for m in g["members"]:
                for c in g["columns"]:
                    actions.append(dict(group=g["gid"], file_idx=m["file_idx"], sheet=m["sheet"], col_key=c["col_key"],
                                        mode=c["recommended_mode"], pii_type=c.get("pii_type") or "name"))
        modes = {a["col_key"]: a["mode"] for a in actions}
        report["modes"] = modes
        log("  추천 모드:", modes)
        check(any(m in ("partial", "full") for m in modes.values()), "마스킹할 열이 추천된다")

        log("[4] 작업 실행")
        job = client.call("/api/jobs", fields={"plan_id": plan["plan_id"], "engine": "", "mask_style": "token",
                                               "overrides": "[]", "column_actions": json.dumps(actions)})
        jid = job["job"]["id"] if "job" in job else job["id"]
        t1 = time.monotonic()
        status = ""
        while time.monotonic() - t1 < args.job_timeout:
            snap = client.call(f"/api/jobs/{jid}")
            status = snap.get("status", "")
            if status in ("done", "failed", "cancelled"):
                break
            time.sleep(2)
        report["job_seconds"] = round(time.monotonic() - t1, 1)
        check(status == "done", "작업이 정상 완료됐다", f"{status} {report['job_seconds']}초 {snap.get('error') or ''}")

        log("[5] 검증과 다운로드")
        verdict = client.call(f"/api/jobs/{jid}/validate", post=True)
        report["validation"] = {k: verdict.get(k) for k in ("validation_status", "blockers", "can_download", "required", "remaining", "blocked")}
        check(verdict.get("validation_status") == "passed" and verdict.get("can_download"), "산출물 검증을 통과했다",
              json.dumps(report["validation"], ensure_ascii=False))
        one = client.call(f"/api/jobs/{jid}/download/file/0", raw=True)
        check(len(one) > 1000, "개별 엑셀이 내려온다", f"{len(one)} bytes")
        zbytes = client.call(f"/api/jobs/{jid}/download", raw=True)
        names = zipfile.ZipFile(io.BytesIO(zbytes)).namelist()
        check(len(names) >= 1, "ZIP 이 내려온다", str(names))

        log("[6] 결과 내용")
        cells = all_text(one)
        leaked = [(s, c, v) for s, c, v in cells for bad in FORBIDDEN if bad in v]
        check(not leaked, "가짜 전화번호·이메일이 남아 있지 않다", str(leaked[:3]))
        wb = load_workbook(io.BytesIO(one))
        ws = wb["접수현황"]
        check([c.value for c in ws[1]] == HEADER, "머리글이 그대로다")
        check(ws.max_row == len(ROWS) + 1, "행 수가 그대로다", str(ws.max_row))
        check(any("[" in v and "]" in v for _s, _c, v in cells), "마스킹 표기가 생겼다")
        left_names = [(c, v) for s, c, v in cells for n in NAMES if n in v and c[0] in "CD"]
        report["names_left_in_text_or_name_columns"] = len(left_names)
        log(f"  참고: 질문·성명 열에 이름이 남은 칸 {len(left_names)}개")
        check(src_hash == hashlib.sha256(src.read_bytes()).hexdigest(), "원본 파일이 변하지 않았다")
        report["ok"] = True
    except Fail as exc:
        report["ok"] = False
        report["error"] = str(exc)
        log(f"[실패] {exc}")
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=20)
        except subprocess.TimeoutExpired:
            proc.kill()
    return report


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass
    ap = argparse.ArgumentParser(description="번들 실행 종단 점검")
    ap.add_argument("--exe", required=True)
    ap.add_argument("--port", type=int, default=0, help="0 이면 비어 있는 포트를 고른다")
    ap.add_argument("--data-dir", default="")
    ap.add_argument("--localappdata", default="", help="자식 프로세스의 LOCALAPPDATA 를 이 폴더로 바꾼다(한글·공백 경로 시험)")
    ap.add_argument("--require-model", action="store_true", help="더미가 아니라 실제 모델이 잡혀야 한다")
    ap.add_argument("--allow-dummy", action="store_true", help="모델 없는 번들이면 더미 엔진으로 도는 것을 허용")
    ap.add_argument("--start-timeout", type=float, default=300)
    ap.add_argument("--job-timeout", type=float, default=900)
    ap.add_argument("--out", default="")
    args = ap.parse_args()
    report = run(args)
    if args.out:
        Path(args.out).write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    log("\n결과:", "통과" if report.get("ok") else "실패")
    return 0 if report.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())

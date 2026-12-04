"""설치된(또는 번들) 프로그램을 띄우고, 실제 브라우저로 화면을 조작해 본다.

  python installer/e2e_ui.py --exe "...\\voc-masker.exe" --browser msedge --shots shots
  python installer/e2e_ui.py --url http://127.0.0.1:8777 --browser chrome     (이미 떠 있는 서버)

하는 일 (가짜 개인정보 엑셀만 쓴다)
  1) 파일 올리기 → 열 선택 → 마스킹 시작 → 검토 화면까지 간다
  2) 열 경계선을 끌어 너비가 옆 칸과 주고받아지는지(표 전체 너비는 그대로인지) 확인한다
  3) 칸 아래 가장자리를 끌어 행 높이가 바뀌는지 확인한다
  4) '표 크기 초기화'로 원래 크기로 돌아오는지 확인한다
  5) 다운로드 창에서 결과 엑셀을 받아 전화번호·이메일이 남지 않았는지 확인한다
  6) 브라우저가 127.0.0.1 밖으로 요청을 보내지 않았는지, 화면 오류가 없었는지 확인한다
  7) 헤더의 종료 버튼(아이콘만, 마우스를 올리면 '프로그램 종료')이 있는지, 이미 켜진 상태에서 한 번 더 실행하면
     새 서버 없이 끝나는지, 버튼을 누르면 서버가 스스로 종료되는지 확인한다
  8) 단계마다 화면 캡처를 남긴다

종료 코드: 0 통과, 1 실패. playwright 가 필요하다(pip install playwright). 브라우저는 시스템에 있는 것을 쓴다.
"""
from __future__ import annotations

import argparse
import io
import json
import sys
import time
from pathlib import Path
from urllib.parse import urlparse

sys.path.insert(0, str(Path(__file__).resolve().parent))
import e2e_smoke as smoke  # noqa: E402
from e2e_smoke import Client, Fail, check, log  # noqa: E402

LOCAL_HOSTS = {"127.0.0.1", "localhost", "[::1]", "::1"}


def smoke_alive(base: str) -> bool:
    """base 주소의 서버가 아직 응답하는지(소켓만 연다)."""
    import socket
    u = urlparse(base)
    try:
        with socket.create_connection((u.hostname, u.port), timeout=2):
            return True
    except OSError:
        return False


def widths(page) -> list[int]:
    """오른쪽 경계 손잡이마다 그 칸의 너비(aria-valuenow)."""
    return page.eval_on_selector_all(
        ".column-resizer.right", "els => els.map(e => Number(e.getAttribute('aria-valuenow')))")


def table_width(page) -> float:
    return page.eval_on_selector(".sheet-scroll table", "t => t.getBoundingClientRect().width")


def drag(page, handle, dx: float = 0, dy: float = 0) -> None:
    box = handle.bounding_box()
    check(box is not None, "손잡이가 화면에 보인다")
    x, y = box["x"] + box["width"] / 2, box["y"] + box["height"] / 2
    page.mouse.move(x, y)
    page.mouse.down()
    steps = 8
    for i in range(1, steps + 1):
        page.mouse.move(x + dx * i / steps, y + dy * i / steps)
    page.mouse.up()
    page.wait_for_timeout(250)


def run(args: argparse.Namespace) -> dict:
    from playwright.sync_api import sync_playwright

    report: dict = {}
    shots = Path(args.shots).resolve() if args.shots else None
    if shots:
        shots.mkdir(parents=True, exist_ok=True)
    work = Path(args.work or ".").resolve() / "voc-ui"
    work.mkdir(parents=True, exist_ok=True)
    src = work / "접수현황_샘플.xlsx"
    smoke.make_fixture(src)

    proc = None
    if args.url:
        base = args.url.rstrip("/")
    else:
        exe = Path(args.exe).resolve()
        check(exe.is_file(), "exe 가 있다", str(exe))
        proc, port = smoke.launch(exe, args)
        base = f"http://127.0.0.1:{port}"
    try:
        health = smoke.wait_health(Client(base), proc, args.start_timeout) if proc else Client(base).call("/api/health")
        engine = health.get("engine", {})
        report["engine"] = engine
        check(health.get("ok") is True, "서버가 열렸다", f"엔진 {engine.get('name')}")
        if args.require_model:
            check(engine.get("name") != "regex-dummy" and not engine.get("error"), "실제 모델이 잡혔다")

        external: list[str] = []
        problems: list[str] = []
        with sync_playwright() as p:
            browser = p.chromium.launch(channel=args.browser, headless=True)
            page = browser.new_page(viewport={"width": 1400, "height": 900}, accept_downloads=True)

            def on_request(req) -> None:
                host = urlparse(req.url).hostname or ""
                if req.url.startswith(("data:", "blob:")) or host in LOCAL_HOSTS:
                    return
                external.append(req.url)

            page.on("request", on_request)
            page.on("pageerror", lambda e: problems.append(f"pageerror: {e}"))
            bad_responses: list[str] = []
            page.on("response", lambda r: bad_responses.append(f"{r.status} {r.url}") if r.status >= 400 else None)
            # 'Failed to load resource' 는 아래 bad_responses 가 주소와 함께 따로 잡는다
            page.on("console", lambda m: problems.append(f"console.error: {m.text}")
                    if m.type == "error" and "Failed to load resource" not in m.text else None)

            def shot(name: str) -> None:
                if shots:
                    page.screenshot(path=str(shots / f"{name}.png"))

            log("[1] 업로드 → 열 선택 → 마스킹")
            page.goto(base + "/")
            page.wait_for_selector("section.upload-panel", timeout=30000)
            shot("1-upload")
            page.set_input_files("input[type=file]", str(src))
            page.wait_for_selector(".upload-file", timeout=10000)
            check(True, "파일이 목록에 올라왔다")
            page.click("text=열 선택으로")
            page.wait_for_selector("section.column-select-panel", timeout=30000)
            shot("2-columns")
            check(page.locator("section.column-select-panel").inner_text() != "", "열 선택 화면이 보인다")
            page.click("text=마스킹 시작")
            page.wait_for_selector(".sheet-scroll table", timeout=args.job_timeout * 1000)
            page.wait_for_selector(".column-resizer.right", timeout=30000)
            shot("3-review")
            rows = page.locator(".sheet-scroll tbody tr").count()
            check(rows >= 5, "검토 표에 행이 보인다", f"{rows}행")

            log("[2] 열 경계선 끌기")
            base_widths = widths(page)
            base_table = table_width(page)
            report["widths_before"] = base_widths
            handles = page.query_selector_all(".column-resizer.right")
            # 줄어들 옆 칸이 최소 너비에 닿지 않도록 두 칸 모두 넉넉한 곳을 고른다
            k = next((i for i in range(len(base_widths) - 1) if base_widths[i] >= 150 and base_widths[i + 1] >= 200), None)
            check(k is not None, "끌어 볼 경계선이 있다", str(base_widths))
            drag(page, handles[k], dx=60)
            after = widths(page)
            grew, shrank = after[k] - base_widths[k], base_widths[k + 1] - after[k + 1]
            check(35 <= grew <= 75, "끈 칸이 늘어난다", f"+{grew}px")
            check(abs(grew - shrank) <= 6, "옆 칸이 같은 만큼 줄어든다", f"-{shrank}px")
            check(abs(table_width(page) - base_table) <= 4, "표 전체 너비는 그대로다",
                  f"{base_table:.0f} → {table_width(page):.0f}")
            others = [i for i in range(len(after)) if i not in (k, k + 1)]
            check(all(abs(after[i] - base_widths[i]) <= 1 for i in others), "다른 칸은 바뀌지 않는다")
            shot("4-column-resized")
            # 왼쪽으로 되돌리는 방향도 확인한다
            drag(page, page.query_selector_all(".column-resizer.right")[k], dx=-60)
            back = widths(page)
            check(abs(back[k] - base_widths[k]) <= 6, "왼쪽으로 끌면 원래 너비로 돌아온다", f"{back[k]} / {base_widths[k]}")

            log("[3] 행 높이 끌기")
            row = page.locator(".sheet-scroll tbody tr").nth(1)
            h0 = row.bounding_box()["height"]
            drag(page, page.locator(".sheet-scroll tbody tr").nth(1).locator(".row-resizer").first.element_handle(), dy=45)
            h1 = page.locator(".sheet-scroll tbody tr").nth(1).bounding_box()["height"]
            check(h1 - h0 >= 25, "행이 높아진다", f"{h0:.0f} → {h1:.0f}px")
            check(page.locator("textarea, [contenteditable=true]").count() == 0, "끄는 중에 편집창이 열리지 않는다")
            shot("5-row-resized")

            log("[4] 표 크기 초기화")
            page.click('button[aria-label="표 크기 초기화"]')
            page.wait_for_timeout(400)
            reset = widths(page)
            h2 = page.locator(".sheet-scroll tbody tr").nth(1).bounding_box()["height"]
            check(all(abs(a - b) <= 2 for a, b in zip(reset, base_widths)), "열 너비가 처음으로 돌아간다", f"{reset}")
            check(abs(h2 - h0) <= 3, "행 높이가 처음으로 돌아간다", f"{h2:.0f} / {h0:.0f}")
            shot("6-reset")

            log("[5] 다운로드")
            page.click("button:has-text('다운로드')")
            page.wait_for_selector("[role=dialog]", timeout=30000)
            shot("7-download-dialog")
            btn = page.locator("[role=dialog] button.primary")
            btn.wait_for(timeout=60000)
            page.wait_for_function(
                "() => { const b = document.querySelector('[role=dialog] button.primary'); return b && !b.disabled; }",
                timeout=60000)
            with page.expect_download(timeout=60000) as dl:
                btn.click()
            path = work / "받은파일"
            saved = dl.value.path()
            data = Path(saved).read_bytes() if saved else b""
            path.write_bytes(data)
            check(len(data) > 1000, "파일이 내려받아졌다", f"{dl.value.suggested_filename} {len(data)} bytes")
            if data[:2] == b"PK" and dl.value.suggested_filename.lower().endswith(".zip"):
                import zipfile
                z = zipfile.ZipFile(io.BytesIO(data))
                inner = [n for n in z.namelist() if n.lower().endswith(".xlsx")]
                check(bool(inner), "ZIP 안에 엑셀이 있다", str(z.namelist()))
                data = z.read(inner[0])
            cells = smoke.all_text(data)
            leaked = [(s, c, v) for s, c, v in cells for bad in smoke.FORBIDDEN if bad in v]
            check(not leaked, "받은 엑셀에 가짜 전화번호·이메일이 남아 있지 않다", str(leaked[:3]))
            check(any("[" in v and "]" in v for _s, _c, v in cells), "받은 엑셀에 마스킹 표기가 있다")

            log("[6] 외부 요청과 화면 오류")
            report["external_requests"] = sorted(set(external))
            check(not external, "브라우저가 127.0.0.1 밖으로 요청하지 않았다", str(sorted(set(external))[:5]))
            # 아이콘(favicon)이 없어서 나는 404 는 화면 동작과 무관하므로 기록만 한다
            real_bad = [b for b in bad_responses if "favicon" not in b]
            report["bad_responses"] = bad_responses
            check(not real_bad, "화면이 부른 주소 중 실패한 것이 없다", "; ".join(real_bad[:3]))
            report["page_problems"] = problems
            check(not problems, "화면 오류(콘솔 error, 예외)가 없다", "; ".join(problems[:3]))

            log("[7] 프로그램 종료 버튼과 다시 실행")
            # 다운로드 창이 열려 있으면 헤더 버튼이 가려진다. 사람이 하듯 먼저 닫는다
            page.keyboard.press("Escape")
            page.wait_for_selector("[role=dialog]", state="detached", timeout=10000)
            quit_btn = page.locator("button[aria-label='프로그램 종료']")
            check(quit_btn.count() == 1, "헤더에 종료 버튼이 하나 있다")
            check(quit_btn.get_attribute("title") == "프로그램 종료", "마우스를 올리면 '프로그램 종료'가 뜬다(title)")
            check(quit_btn.inner_text().strip() == "", "버튼에는 글자 없이 아이콘만 있다")
            if proc is not None:
                # 이미 켜져 있을 때 한 번 더 실행하면 서버를 새로 띄우지 않고 바로 끝나야 한다
                proc2, _ = smoke.launch(Path(args.exe).resolve(), args, port=port)
                try:
                    code2 = proc2.wait(timeout=60)
                except Exception:  # noqa: BLE001
                    proc2.kill()
                    code2 = None
                check(code2 == 0, "두 번째 실행은 새 서버 없이 바로 끝난다", f"종료 코드 {code2}")
                check(proc.poll() is None, "먼저 켠 서버는 계속 켜져 있다")
            quit_btn.click()
            page.wait_for_selector("[role=dialog] button.primary", timeout=10000)
            shot("07-종료-확인")
            page.locator("[role=dialog] button.primary").click()
            page.wait_for_selector("text=프로그램이 종료되었습니다", timeout=20000)
            shot("08-종료됨")
            check(True, "종료 안내 화면이 나온다")
            if proc is not None:
                try:
                    code = proc.wait(timeout=30)
                except Exception:  # noqa: BLE001
                    code = None
                check(code == 0, "서버가 스스로 종료됐다", f"종료 코드 {code}")
            else:
                time.sleep(2)
                check(not smoke_alive(base), "서버가 더 이상 응답하지 않는다")
            browser.close()
        report["ok"] = True
    except Fail as exc:
        report["ok"] = False
        report["error"] = str(exc)
        log(f"[실패] {exc}")
    except Exception as exc:  # noqa: BLE001 - 어떤 예외든 보고서에 남기고 실패로 끝낸다
        report["ok"] = False
        report["error"] = f"{type(exc).__name__}: {exc}"
        log(f"[실패] {report['error']}")
    finally:
        if proc is not None:
            proc.terminate()
            try:
                proc.wait(timeout=20)
            except Exception:  # noqa: BLE001
                proc.kill()
    return report


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass
    ap = argparse.ArgumentParser(description="화면 자동 조작 점검")
    ap.add_argument("--exe", default="")
    ap.add_argument("--url", default="", help="이미 떠 있는 서버 주소(있으면 exe 를 띄우지 않는다)")
    ap.add_argument("--browser", default="msedge", help="playwright channel: msedge, chrome")
    ap.add_argument("--port", type=int, default=0)
    ap.add_argument("--data-dir", default="")
    ap.add_argument("--localappdata", default="")
    ap.add_argument("--require-model", action="store_true")
    ap.add_argument("--start-timeout", type=float, default=300)
    ap.add_argument("--job-timeout", type=int, default=900)
    ap.add_argument("--shots", default="", help="화면 캡처를 저장할 폴더")
    ap.add_argument("--work", default="", help="임시 파일 폴더")
    ap.add_argument("--out", default="")
    args = ap.parse_args()
    if not args.exe and not args.url:
        ap.error("--exe 또는 --url 이 필요합니다")
    report = run(args)
    if args.out:
        Path(args.out).write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    log("\n결과:", "통과" if report.get("ok") else "실패")
    return 0 if report.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())

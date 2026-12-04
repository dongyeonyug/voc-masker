"""진입점. 서버를 띄우고 브라우저를 연다.

오프라인 원칙
 - 외부 네트워크 호출 없음
 - 127.0.0.1 에만 바인딩한다. 사내망 다른 PC에서 접근할 수 없게 한다
"""
from __future__ import annotations

import argparse
import logging
import socket
import sys
import threading
import webbrowser

from fastapi import FastAPI
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles

from . import config, logging_setup
from .api.routes import router
from .engines.registry import Registry
from .jobs import retention
from .jobs.plans import PlanStore
from .jobs.review import ReviewService
from .jobs.runner import JobRunner, normalize_interrupted_jobs
from .store import models

log = logging.getLogger(__name__)

PLACEHOLDER = """<!doctype html>
<html lang="ko"><head><meta charset="utf-8"><title>민원 개인정보 마스킹</title>
<style>
 body{font-family:system-ui,sans-serif;background:#F4F4F2;color:#1A1A18;
      display:flex;align-items:center;justify-content:center;height:100vh;margin:0}
 div{max-width:460px;line-height:1.7;font-size:14px}
 code{background:#E6E6E1;padding:2px 6px;border-radius:4px;font-size:13px}
</style></head><body><div>
<h1 style="font-size:18px">화면이 아직 빌드되지 않았습니다</h1>
<p>프론트엔드를 빌드하면 이 자리에 화면이 나옵니다.</p>
<p><code>cd frontend &amp;&amp; npm install &amp;&amp; npm run build</code></p>
<p>백엔드는 정상입니다 — <a href="/api/health">/api/health</a></p>
</div></body></html>
"""


def create_app() -> FastAPI:
    paths = config.PATHS
    if getattr(paths, "logs", None) is not None:
        log_dir = paths.logs
    elif paths.data == config.data_dir():
        log_dir = config.log_dir()
    else:
        log_dir = config.log_dir(paths.data)
    paths.log_file = logging_setup.configure(paths, log_dir)
    logging_setup.event(log, "app_started", version=config.APP_VERSION)

    problems = paths.check()
    for p in problems:
        log.error(p)

    app = FastAPI(title=config.APP_NAME, version=config.APP_VERSION, docs_url="/api/docs")

    @app.middleware('http')
    async def prevent_stale_ui(request, call_next):
        response = await call_next(request)
        # The HTML entry point and private review responses must not remain in browser caches.
        if request.url.path == '/' or request.url.path.startswith('/api/'):
            response.headers['Cache-Control'] = 'no-store'
        return response

    app.state.paths = paths
    app.state.startup_problems = problems
    try:
        app.state.session_factory = models.make_session_factory(paths.app_db_url)
        app_db_writable = True
    except (models.FutureSchemaError, models.MigrationError) as exc:
        # 스키마 문제는 화면에 알리고 app.db 쓰기를 거부한다(읽기 전용으로 연다).
        log.error("app.db 를 열 수 없습니다: %s", exc, extra={"code": exc.code})
        problems.append(f"{exc.code}: {exc}")
        app.state.session_factory = models.make_readonly_session_factory(paths.app_db_url)
        app_db_writable = False
    app.state.registry = Registry(paths.models)

    entries = app.state.registry.scan()
    if app_db_writable:
        _sync_engines(app.state.session_factory, entries)
        # 처리 도중 꺼진 작업을 첫 요청보다 먼저 정리한다(동기, app.db 만 쓴다).
        # warmup 스레드에서 하면 첫 요청이 running 을 보고 이어하기·삭제를 거부한다.
        try:
            normalize_interrupted_jobs(app.state.session_factory)
        except Exception as exc:
            log.error("중단 작업 정리 실패: %s", exc.__class__.__name__)
            problems.append(f"중단 작업 정리 실패: {exc.__class__.__name__}")

    def engine_getter(name: str | None):
        return app.state.registry.get(name).load()

    app.state.plans = PlanStore()
    app.state.runner = JobRunner(paths, app.state.session_factory, engine_getter)
    app.state.review = ReviewService(paths, app.state.runner)
    app.include_router(router)

    if paths.frontend.is_dir() and (paths.frontend / "index.html").is_file():
        app.mount("/", StaticFiles(directory=paths.frontend, html=True), name="web")
    else:
        @app.get("/", response_class=HTMLResponse)
        def placeholder() -> str:
            return PLACEHOLDER

    app.state.sweep_stop = None
    app.state.request_exit = None  # main() 이 서버를 끄는 함수로 바꾼다

    @app.on_event("startup")
    def warmup() -> None:
        # 보관 정책에 따라 시작할 때 한 번, 그 뒤 VOCMASK_SWEEP_INTERVAL 초마다 정리한다.
        # 개인정보는 목적 달성 후 신속히 파기해야 한다. sweep 은 app.db 만 조회한다.
        if app_db_writable:
            app.state.sweep_stop = retention.start_sweeper(
                config.sweep_interval(), paths=paths, session_factory=app.state.session_factory,
                runner=app.state.runner, plans=app.state.plans,
            )

        def task() -> None:
            # 엔진을 미리 올려둔다. 큰 모델은 적재에 5~15초가 걸려서
            # 사용자가 켤 때마다 기다리면 안 된다.
            try:
                entry = app.state.registry.get(None)
                entry.load().warmup()
                log.info("엔진 준비 완료: %s", entry.name)
            except Exception as exc:
                log.warning("엔진 준비 실패: %s", exc.__class__.__name__,
                            extra={"code": getattr(exc, "code", "E_ENGINE_LOAD")})

        threading.Thread(target=task, daemon=True, name="startup").start()

    @app.on_event("shutdown")
    def stop_sweeper() -> None:
        if app.state.sweep_stop is not None:
            app.state.sweep_stop.set()

    return app


def _sync_engines(session_factory, entries) -> None:
    import json

    with session_factory() as s:
        for e in entries:
            rec = s.query(models.EngineRecord).filter_by(name=e.name).one_or_none()
            if rec is None:
                rec = models.EngineRecord(name=e.name)
                s.add(rec)
            rec.version = e.version
            rec.adapter = e.adapter
            rec.path = str(e.path or "")
            rec.types_json = json.dumps(list(e.types), ensure_ascii=False)
            rec.available = e.ok
            rec.error = e.error
        s.commit()


def _free_port(preferred: int) -> int:
    with socket.socket() as sock:
        if sys.platform != "win32":
            # 방금 끈 서버의 포트가 잠시 TIME_WAIT 로 남아 있어도 같은 포트를 다시 쓴다
            # (uvicorn 은 같은 설정으로 바인딩한다). Windows 에서는 이 옵션이 뜻이 달라 쓰지 않는다.
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            sock.bind(("127.0.0.1", preferred))
            return preferred
        except OSError:
            pass
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def running_instance(port: int, timeout: float = 1.0) -> bool:
    """이 PC 의 port 에서 이미 이 프로그램이 돌고 있는지(/api/health 로 확인).

    외부 통신 모듈(urllib 등)을 쓰지 않고 127.0.0.1 로만 소켓을 연다.
    """
    import json

    try:
        with socket.create_connection(("127.0.0.1", port), timeout=timeout) as sock:
            sock.settimeout(timeout)
            sock.sendall(b"GET /api/health HTTP/1.0\r\nHost: 127.0.0.1\r\nConnection: close\r\n\r\n")
            data = b""
            while len(data) < 65536:
                chunk = sock.recv(8192)
                if not chunk:
                    break
                data += chunk
        _, _, body = data.partition(b"\r\n\r\n")
        return json.loads(body or b"{}").get("app") == config.APP_NAME
    except Exception:
        return False


def main() -> None:
    parser = argparse.ArgumentParser(description=config.APP_NAME)
    parser.add_argument("--port", type=int, default=8777)
    parser.add_argument("--no-browser", action="store_true")
    parser.add_argument("--reload", action="store_true", help="개발용")
    args = parser.parse_args()

    import uvicorn

    # 이미 켜져 있으면 두 번째 서버를 띄우지 않고 그 화면만 연다(시작 메뉴를 또 눌렀을 때).
    if not args.reload and running_instance(args.port):
        url = f"http://127.0.0.1:{args.port}/"
        log.info("이미 실행 중입니다 — %s", url)
        if not args.no_browser:
            webbrowser.open(url)
        return

    port = _free_port(args.port)
    url = f"http://127.0.0.1:{port}/"

    if not args.no_browser:
        threading.Timer(1.2, lambda: webbrowser.open(url)).start()

    log.info("%s %s — %s", config.APP_NAME, config.APP_VERSION, url)
    if args.reload:
        uvicorn.run("app.main:create_app", factory=True, host="127.0.0.1", port=port, reload=True)
    else:
        # uvicorn 이 자체 핸들러(sys.stderr)를 붙이지 않게 하고 WARNING 이상만 받는다(F17, I7)
        app = create_app()
        server = uvicorn.Server(uvicorn.Config(
            app, host="127.0.0.1", port=port, log_level="warning", log_config=None))
        # 화면의 '프로그램 종료' 버튼(POST /api/shutdown)이 서버를 정상 종료시킨다.
        app.state.request_exit = lambda: setattr(server, "should_exit", True)
        server.run()


if __name__ == "__main__":
    main()

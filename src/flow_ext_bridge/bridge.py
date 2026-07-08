"""Bridge between Veo3 Client pipeline and Chrome extension running in user's
real Chrome on Windows.

Архитектура:
  bot.py /generate → enqueue (queue.db, step='pending')
  worker.py picks job → если USE_EXTENSION=1 → request via bridge:
      bridge.request_image_gen(job_id, prompt, cover_path) → blocks → returns start_frame_path
      bridge.request_video_gen(job_id, prompt, start_frame_path) → blocks → returns video_path
  orchestrator.py продолжает (Drive upload, TG notify) как обычно.

Bridge endpoints:
  GET  /                       — health check
  GET  /cover/<job_id>.png     — extension скачивает cover для image_gen
  GET  /startframe/<job_id>.png — extension скачивает start_frame для video_gen
  POST /result/<job_id>/image  — extension загружает start_frame.png (multipart)
  POST /result/<job_id>/video  — extension загружает video.mp4 (multipart)
  POST /error/<job_id>         — extension сообщает об ошибке (json)
  WS   /ws                     — extension WebSocket для получения jobs

Запуск: systemctl start flow-ext-bridge
"""
from __future__ import annotations

import asyncio
import datetime
import json
import logging
import os
import time
from pathlib import Path
from typing import Optional

from aiohttp import web, WSMsgType

logging.basicConfig(level=logging.INFO,
                    format="%(asctime)s %(levelname)s ext-bridge: %(message)s")
log = logging.getLogger("ext-bridge")

PORT = int(os.getenv("EXT_BRIDGE_PORT", "8770"))
GENERATED_ROOT = Path(os.getenv("EXT_BRIDGE_GEN_ROOT",
                                  "./generated"))
SHARED_TOKEN = os.getenv("EXT_BRIDGE_TOKEN", "")
PUBLIC_BASE = os.getenv("EXT_BRIDGE_PUBLIC_BASE",
                          "")
EXT_LOG_FILE = Path(os.getenv("EXT_BRIDGE_EXT_LOG",
                                "./logs/ext.log"))
EXT_LOG_FILE.parent.mkdir(parents=True, exist_ok=True)

# In-memory state
_extension_ws: Optional[web.WebSocketResponse] = None
_pending_jobs: dict[int, asyncio.Future] = {}  # job_id → future awaiting result
_jobs_meta: dict[int, dict] = {}                # job_id → {step, slug, ...}


def _check_auth(request: web.Request) -> bool:
    return request.query.get("token") == SHARED_TOKEN or \
           request.headers.get("X-Token") == SHARED_TOKEN


# --------------------------------------------------------------------- HTTP


async def health(request: web.Request) -> web.Response:
    connected = _extension_ws is not None and not _extension_ws.closed
    return web.json_response({
        "status": "ok",
        "extension_connected": connected,
        "pending_jobs": list(_pending_jobs.keys()),
    })


async def serve_cover(request: web.Request) -> web.Response:
    if not _check_auth(request):
        return web.Response(status=401, text="unauthorized")
    job_id = int(request.match_info["job_id"])
    meta = _jobs_meta.get(job_id)
    if not meta:
        return web.Response(status=404, text="job not found")
    cover = GENERATED_ROOT / meta["slug"] / "cover.png"
    if not cover.exists():
        return web.Response(status=404, text=f"no cover at {cover}")
    return web.FileResponse(cover)


async def serve_startframe(request: web.Request) -> web.Response:
    if not _check_auth(request):
        return web.Response(status=401, text="unauthorized")
    job_id = int(request.match_info["job_id"])
    meta = _jobs_meta.get(job_id)
    if not meta:
        return web.Response(status=404, text="job not found")
    sf = GENERATED_ROOT / meta["slug"] / "start_frame.png"
    if not sf.exists():
        return web.Response(status=404, text=f"no start_frame at {sf}")
    return web.FileResponse(sf)


async def upload_image_result(request: web.Request) -> web.Response:
    if not _check_auth(request):
        return web.Response(status=401, text="unauthorized")
    job_id = int(request.match_info["job_id"])
    meta = _jobs_meta.get(job_id)
    if not meta:
        return web.Response(status=404, text="job not found")

    reader = await request.multipart()
    out_path = GENERATED_ROOT / meta["slug"] / "start_frame.png"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    async for field in reader:
        if field.name == "file":
            with open(out_path, "wb") as f:
                while True:
                    chunk = await field.read_chunk()
                    if not chunk:
                        break
                    f.write(chunk)
            break

    log.info("job %s image result uploaded → %s (%d bytes)",
              job_id, out_path, out_path.stat().st_size)
    fut = _pending_jobs.pop(job_id, None)
    if fut and not fut.done():
        fut.set_result({"status": "ok", "path": str(out_path)})
    return web.json_response({"ok": True})


async def upload_video_result(request: web.Request) -> web.Response:
    if not _check_auth(request):
        return web.Response(status=401, text="unauthorized")
    job_id = int(request.match_info["job_id"])
    meta = _jobs_meta.get(job_id)
    if not meta:
        return web.Response(status=404, text="job not found")

    reader = await request.multipart()
    out_path = GENERATED_ROOT / meta["slug"] / "video.mp4"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    async for field in reader:
        if field.name == "file":
            with open(out_path, "wb") as f:
                while True:
                    chunk = await field.read_chunk()
                    if not chunk:
                        break
                    f.write(chunk)
            break

    log.info("job %s video result uploaded → %s (%d bytes)",
              job_id, out_path, out_path.stat().st_size)
    fut = _pending_jobs.pop(job_id, None)
    if fut and not fut.done():
        fut.set_result({"status": "ok", "path": str(out_path)})
    return web.json_response({"ok": True})


async def report_error(request: web.Request) -> web.Response:
    if not _check_auth(request):
        return web.Response(status=401, text="unauthorized")
    job_id = int(request.match_info["job_id"])
    body = await request.json()
    log.warning("job %s extension reported error: %s", job_id, body)
    fut = _pending_jobs.pop(job_id, None)
    if fut and not fut.done():
        fut.set_result({"status": "error", "error": body.get("error", "unknown")})
    return web.json_response({"ok": True})


# --------------------------------------------------------------------- WS


async def ws_handler(request: web.Request) -> web.WebSocketResponse:
    global _extension_ws
    if not _check_auth(request):
        return web.Response(status=401, text="unauthorized")

    ws = web.WebSocketResponse(heartbeat=30, max_msg_size=2 * 1024 * 1024)
    await ws.prepare(request)
    _extension_ws = ws
    log.info("extension connected from %s", request.remote)

    try:
        await ws.send_json({"type": "hello", "server_time": time.time()})
        async for msg in ws:
            if msg.type == WSMsgType.TEXT:
                try:
                    data = json.loads(msg.data)
                    if data.get("type") == "log":
                        ts_ms = data.get("ts") or int(time.time() * 1000)
                        ts = datetime.datetime.fromtimestamp(
                            ts_ms / 1000, tz=datetime.UTC).isoformat()
                        source = data.get("source", "?")
                        level = data.get("level", "log")
                        text = str(data.get("text", ""))[:4000]
                        try:
                            with open(EXT_LOG_FILE, "a", encoding="utf-8") as f:
                                f.write(f"{ts} [{source}/{level}] {text}\n")
                        except Exception as e:
                            log.warning("ext.log write failed: %s", e)
                    else:
                        log.info("← extension: %s", str(data)[:200])
                    if data.get("type") == "ping":
                        await ws.send_json({"type": "pong", "t": time.time()})
                except Exception as e:
                    log.warning("ws parse error: %s", e)
            elif msg.type == WSMsgType.ERROR:
                log.warning("ws error: %s", ws.exception())
    finally:
        log.info("extension disconnected")
        if _extension_ws is ws:
            _extension_ws = None
    return ws


# --------------------------------------------------------------------- API
# (called from worker.py via HTTP localhost — keeps worker code sync-friendly)


async def request_job(request: web.Request) -> web.Response:
    """Worker.py calls this localhost endpoint to push a job to extension.

    Body JSON: {job_id, step ('image'|'video'), slug, prompt, [extra...]}
    Returns when extension uploads result OR error OR timeout.
    """
    body = await request.json()
    job_id = int(body["job_id"])
    step = body["step"]   # 'image' | 'video'
    slug = body["slug"]
    prompt = body["prompt"]
    timeout = int(body.get("timeout_sec", 600))

    if _extension_ws is None or _extension_ws.closed:
        return web.json_response({"status": "error",
                                    "error": "extension not connected"}, status=503)

    _jobs_meta[job_id] = {"step": step, "slug": slug, "started": time.time()}

    payload = {
        "type": "job",
        "job_id": job_id,
        "step": step,
        "slug": slug,
        "prompt": prompt,
        "cover_url":      f"{PUBLIC_BASE}/cover/{job_id}.png?token={SHARED_TOKEN}",
        "startframe_url": f"{PUBLIC_BASE}/startframe/{job_id}.png?token={SHARED_TOKEN}",
        "result_image_url": f"{PUBLIC_BASE}/result/{job_id}/image?token={SHARED_TOKEN}",
        "result_video_url": f"{PUBLIC_BASE}/result/{job_id}/video?token={SHARED_TOKEN}",
        "error_url":      f"{PUBLIC_BASE}/error/{job_id}?token={SHARED_TOKEN}",
    }
    fut: asyncio.Future = asyncio.get_event_loop().create_future()
    _pending_jobs[job_id] = fut

    try:
        await _extension_ws.send_json(payload)
        log.info("→ extension: job %s step=%s slug=%s", job_id, step, slug)
    except Exception as e:
        _pending_jobs.pop(job_id, None)
        return web.json_response({"status": "error",
                                    "error": f"send failed: {e}"}, status=500)

    try:
        result = await asyncio.wait_for(fut, timeout=timeout)
        return web.json_response(result)
    except asyncio.TimeoutError:
        _pending_jobs.pop(job_id, None)
        return web.json_response({"status": "timeout",
                                    "error": f"extension did not return in {timeout}s"},
                                  status=504)


# --------------------------------------------------------------------- Gemini


_gemini_pending: dict[str, asyncio.Future] = {}
_gemini_meta: dict[str, dict] = {}  # gem_id → {image_path, instruction}


async def serve_gemini_image(request: web.Request) -> web.Response:
    if not _check_auth(request):
        return web.Response(status=401, text="unauthorized")
    gem_id = request.match_info["gem_id"]
    meta = _gemini_meta.get(gem_id)
    if not meta:
        return web.Response(status=404, text="gemini job not found")
    p = Path(meta["image_path"])
    if not p.exists():
        return web.Response(status=404, text=f"no image at {p}")
    return web.FileResponse(p)


async def upload_gemini_response(request: web.Request) -> web.Response:
    if not _check_auth(request):
        return web.Response(status=401, text="unauthorized")
    gem_id = request.match_info["gem_id"]
    body = await request.json()
    text = body.get("text", "")
    log.info("gemini response %s: %d chars", gem_id, len(text))
    fut = _gemini_pending.pop(gem_id, None)
    _gemini_meta.pop(gem_id, None)
    if fut and not fut.done():
        fut.set_result({"status": "ok", "text": text})
    return web.json_response({"ok": True})


async def gemini_error(request: web.Request) -> web.Response:
    if not _check_auth(request):
        return web.Response(status=401, text="unauthorized")
    gem_id = request.match_info["gem_id"]
    body = await request.json()
    log.warning("gemini error %s: %s", gem_id, body)
    fut = _gemini_pending.pop(gem_id, None)
    _gemini_meta.pop(gem_id, None)
    if fut and not fut.done():
        fut.set_result({"status": "error", "error": body.get("error", "unknown")})
    return web.json_response({"ok": True})


async def request_human_break(request: web.Request) -> web.Response:
    """Fire-and-forget: send {type:'idle_human', duration_ms} к extension через WS.
    Расширение делает рандомные действия (Gemini tab switch, scroll) в течение
    duration_ms. Orchestrator параллельно sleep'ит ту же длительность.

    Body: {duration_sec: int}. Returns immediately, не ждёт ответа.
    """
    body = await request.json()
    duration_sec = int(body.get("duration_sec", 240))
    duration_ms = max(60, min(600, duration_sec)) * 1000
    if _extension_ws is None or _extension_ws.closed:
        return web.json_response({"status": "error",
                                    "error": "extension not connected"}, status=503)
    try:
        await _extension_ws.send_json({
            "type": "idle_human",
            "duration_ms": duration_ms,
        })
        log.info("→ extension: idle_human %dms", duration_ms)
        return web.json_response({"status": "ok", "duration_ms": duration_ms})
    except Exception as e:
        return web.json_response({"status": "error", "error": str(e)}, status=500)


async def request_gemini(request: web.Request) -> web.Response:
    """Worker.py calls this to send Gemini query through user's Chrome extension.

    Body: {image_path: abs path, instruction: text, [timeout_sec]}
    Returns: {status: ok, text: response} | {status: error, error}
    """
    body = await request.json()
    image_path = body["image_path"]
    instruction = body["instruction"]
    timeout = int(body.get("timeout_sec", 120))

    if _extension_ws is None or _extension_ws.closed:
        return web.json_response({"status": "error",
                                    "error": "extension not connected"}, status=503)

    import uuid as _uuid
    gem_id = _uuid.uuid4().hex[:12]
    _gemini_meta[gem_id] = {"image_path": image_path, "instruction": instruction,
                              "started": time.time()}

    payload = {
        "type": "gemini_job",
        "gem_id": gem_id,
        "instruction": instruction,
        "image_url": f"{PUBLIC_BASE}/gemini-image/{gem_id}?token={SHARED_TOKEN}",
        "result_url": f"{PUBLIC_BASE}/gemini-result/{gem_id}?token={SHARED_TOKEN}",
        "error_url": f"{PUBLIC_BASE}/gemini-error/{gem_id}?token={SHARED_TOKEN}",
    }
    fut: asyncio.Future = asyncio.get_event_loop().create_future()
    _gemini_pending[gem_id] = fut

    try:
        await _extension_ws.send_json(payload)
        log.info("→ extension: gemini %s instr=%dch image=%s",
                  gem_id, len(instruction), Path(image_path).name)
    except Exception as e:
        _gemini_pending.pop(gem_id, None)
        _gemini_meta.pop(gem_id, None)
        return web.json_response({"status": "error",
                                    "error": f"send failed: {e}"}, status=500)

    try:
        result = await asyncio.wait_for(fut, timeout=timeout)
        return web.json_response(result)
    except asyncio.TimeoutError:
        _gemini_pending.pop(gem_id, None)
        _gemini_meta.pop(gem_id, None)
        return web.json_response({"status": "timeout",
                                    "error": f"extension did not return in {timeout}s"},
                                  status=504)


# --------------------------------------------------------------------- main


async def serve_extension_zip(request: web.Request) -> web.Response:
    # Path can be /ext.zip (latest) or /ext/<name>.zip (specific version)
    name = request.match_info.get("name", "flow-ext-chrome-v2")
    p = Path(f"./cdn/{name}.zip")
    if not p.exists():
        return web.Response(status=404, text=f"zip {name}.zip not built")
    return web.FileResponse(p, headers={
        "Content-Disposition": f"attachment; filename={name}.zip",
        "Cache-Control": "no-store",
    })


async def serve_cdn_file(request: web.Request) -> web.Response:
    # Public serve any file we manually placed in ./cdn/.
    # No auth — only files put here by maintainer are exposed.
    name = request.match_info["name"]
    if "/" in name or ".." in name:
        return web.Response(status=400, text="bad name")
    p = Path("./cdn") / name
    if not p.exists() or not p.is_file():
        return web.Response(status=404, text=f"{name} not found")
    return web.FileResponse(p, headers={"Cache-Control": "no-store"})


@web.middleware
async def cors_middleware(request, handler):
    if request.method == "OPTIONS":
        return web.Response(headers={
            "Access-Control-Allow-Origin": "*",
            "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
            "Access-Control-Allow-Headers": "Content-Type, X-Token",
            "Access-Control-Max-Age": "600",
        })
    resp = await handler(request)
    resp.headers["Access-Control-Allow-Origin"] = "*"
    resp.headers["Access-Control-Allow-Headers"] = "Content-Type, X-Token"
    resp.headers["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS"
    return resp


def make_app() -> web.Application:
    app = web.Application(client_max_size=200 * 1024 * 1024,
                           middlewares=[cors_middleware])
    app.router.add_get("/", health)
    app.router.add_get("/health", health)
    app.router.add_get("/ext.zip", serve_extension_zip)
    app.router.add_get("/ext/{name}.zip", serve_extension_zip)
    app.router.add_get("/cdn/{name}", serve_cdn_file)
    app.router.add_get("/cover/{job_id}.png", serve_cover)
    app.router.add_get("/startframe/{job_id}.png", serve_startframe)
    app.router.add_post("/result/{job_id}/image", upload_image_result)
    app.router.add_post("/result/{job_id}/video", upload_video_result)
    app.router.add_post("/error/{job_id}", report_error)
    app.router.add_get("/ws", ws_handler)
    # Gemini routing through extension
    app.router.add_get("/gemini-image/{gem_id}", serve_gemini_image)
    app.router.add_post("/gemini-result/{gem_id}", upload_gemini_response)
    app.router.add_post("/gemini-error/{gem_id}", gemini_error)
    # Internal (localhost only, called from worker.py)
    app.router.add_post("/_request_job", request_job)
    app.router.add_post("/_request_gemini", request_gemini)
    app.router.add_post("/_human_break", request_human_break)
    return app


def main() -> None:
    app = make_app()
    log.info("starting bridge on :%d (public=%s)", PORT, PUBLIC_BASE)
    web.run_app(app, host="0.0.0.0", port=PORT, access_log=None)


if __name__ == "__main__":
    main()

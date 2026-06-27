"""WebSocket primary real-time transport.

Push-driven, sub-100ms tick → DOM latency. Auth piggybacks on the
same session cookie /api/stream uses. The wire protocol + handlers
live in `project003.ws`; this module just hosts the FastAPI route.

The route stays attached to the main `app` object (not an APIRouter)
because FastAPI's WebSocket support on APIRouters has historically
been finicky — keeping `@app.websocket` here is the safe choice.
Mount via `register(app)` at startup.
"""
from __future__ import annotations

import traceback

from fastapi import FastAPI, WebSocket, WebSocketDisconnect


def register(app: FastAPI) -> None:
    """Attach the /ws endpoint to the given FastAPI instance."""

    @app.websocket("/ws")
    async def ws_endpoint(websocket: WebSocket):
        from project003.auth import is_authenticated
        from project003 import ws as _ws

        # WebSocket protocol doesn't run our HTTP middleware; re-check
        # the session cookie manually.
        class _CookieRequestShim:
            def __init__(self, ws):
                self.cookies = ws.cookies

        # F37 fix (2026-05-14 audit): validate the Origin header to
        # prevent cross-site WebSocket hijacking. The session cookie
        # is sent on every WS upgrade regardless of SameSite, so an
        # attacker page can open a /ws connection from a logged-in
        # operator's browser if we don't reject foreign origins.
        # Allow same-origin and a small explicit allowlist.
        origin = websocket.headers.get("origin", "") or ""
        host = websocket.headers.get("host", "") or ""
        if origin:
            import os as _os
            allowlist = {
                f"https://{host}", f"http://{host}",
                "http://localhost", "http://127.0.0.1",
            }
            extra = _os.getenv("MH_WS_ORIGIN_ALLOWLIST", "")
            if extra:
                allowlist.update(p.strip() for p in extra.split(",") if p.strip())
            origin_root = origin.split("/")[0] + "//" + origin.split("/")[2] \
                if "://" in origin else origin
            if not any(origin_root.startswith(a) for a in allowlist):
                await websocket.close(code=4403)
                return

        if not is_authenticated(_CookieRequestShim(websocket)):
            await websocket.close(code=4401)
            return
        await websocket.accept()
        try:
            # F36 fix (2026-05-14 audit): periodic re-auth inside the
            # serve loop so a logout terminates the active socket. We
            # do this by wrapping `_ws.serve` with a task that races a
            # 60-second re-auth poll against the serve coroutine.
            await _serve_with_periodic_reauth(
                websocket, _ws, _CookieRequestShim, is_authenticated,
            )
        except WebSocketDisconnect:
            pass
        except Exception:
            traceback.print_exc()

    async def _serve_with_periodic_reauth(
        websocket, _ws, shim_cls, is_auth_fn,
    ):
        """F36: split serve into 60s segments, re-validating auth
        between each. If the session cookie has expired or been
        revoked, close the socket cleanly."""
        import asyncio as _asyncio
        serve_task = _asyncio.create_task(_ws.serve(websocket))
        try:
            while not serve_task.done():
                done, _ = await _asyncio.wait(
                    {serve_task}, timeout=60.0,
                )
                if serve_task in done:
                    return
                # Re-validate auth.
                if not is_auth_fn(shim_cls(websocket)):
                    serve_task.cancel()
                    try:
                        await websocket.close(code=4401)
                    except Exception:
                        pass
                    return
        finally:
            if not serve_task.done():
                serve_task.cancel()

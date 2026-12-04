"""Local HTTP entry point for the exchange backend.

Pure standard-library server (``http.server`` + ``ThreadingHTTPServer``).
Every mutating route requires a request id — accepted either as the
``X-Request-Id`` header or the ``request_id`` JSON field — and delegates to
the idempotent service boundary, so concurrent posts behave as some serial
order and a repeated request returns the original answer.

Run locally::

    python3 -m exchange.http --data-dir ./exchange-data --port 8080

Reads are GET requests; writes are POST requests with a JSON body.  See
``docs/exchange.md`` for the full route table and curl examples.
"""

from __future__ import annotations

import argparse
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable
from urllib.parse import urlparse

from .service import ExchangeError, ExchangeService


def _write_json(handler: BaseHTTPRequestHandler, status: int, payload: dict[str, Any]) -> None:
    data = json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
    handler.send_response(status)
    handler.send_header("Content-Type", "application/json; charset=utf-8")
    handler.send_header("Content-Length", str(len(data)))
    handler.end_headers()
    handler.wfile.write(data)


class ExchangeHandler(BaseHTTPRequestHandler):
    server_version = "StickerExchange/1.0"

    # The service is shared by every worker thread and serializes writes.
    @property
    def service(self) -> ExchangeService:
        return self.server.service  # type: ignore[attr-defined]

    def log_message(self, fmt: str, *args: Any) -> None:  # quieter logs
        if getattr(self.server, "verbose", False):
            super().log_message(fmt, *args)

    # -- helpers -------------------------------------------------------
    def _read_json(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0:
            raise ExchangeError("bad_request", "request body must be a JSON object", 400)
        raw = self.rfile.read(length)
        try:
            body = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ExchangeError("bad_request", f"invalid JSON body: {exc}", 400)
        if not isinstance(body, dict):
            raise ExchangeError("bad_request", "request body must be a JSON object", 400)
        return body

    def _request_id(self, body: dict[str, Any]) -> str:
        request_id = self.headers.get("X-Request-Id") or body.get("request_id")
        if not isinstance(request_id, str) or not request_id:
            raise ExchangeError(
                "bad_request",
                "write calls require a request id (X-Request-Id header or request_id field)",
                400,
            )
        return request_id

    def _handle_write(self, action: Callable[[str, dict[str, Any]], dict[str, Any]]) -> None:
        try:
            body = self._read_json()
            request_id = self._request_id(body)
            payload = action(request_id, body)
            _write_json(self, 200, payload)
        except ExchangeError as exc:
            _write_json(self, exc.http, exc.to_dict())
        except Exception as exc:  # pragma: no cover - defensive transport boundary
            _write_json(self, 500, {"error": "internal", "message": str(exc)})

    # -- routing -------------------------------------------------------
    def do_GET(self) -> None:  # noqa: N802 - http.server naming
        path = urlparse(self.path).path.rstrip("/") or "/"
        try:
            if path == "/health":
                _write_json(self, 200, {"status": "ok", "canvas": self.service.canvas})
            elif path == "/snapshot":
                _write_json(self, 200, self.service.snapshot())
            elif path == "/stickers":
                _write_json(self, 200, self.service.list_stickers())
            elif path.startswith("/stickers/"):
                _write_json(self, 200, self.service.get_sticker(path.rsplit("/", 1)[1]))
            elif path == "/sessions":
                _write_json(self, 200, self.service.list_sessions())
            elif path.startswith("/sessions/"):
                _write_json(self, 200, self.service.get_session(path.rsplit("/", 1)[1]))
            elif path == "/orders":
                _write_json(self, 200, self.service.list_orders())
            elif path.startswith("/orders/"):
                _write_json(self, 200, self.service.get_order(path.rsplit("/", 1)[1]))
            elif path.startswith("/circles/"):
                _write_json(self, 200, self.service.get_circle(path.rsplit("/", 1)[1]))
            elif path == "/receipts":
                _write_json(self, 200, self.service.list_receipts())
            elif path.startswith("/receipts/"):
                _write_json(self, 200, self.service.get_receipt(path.rsplit("/", 1)[1]))
            else:
                _write_json(self, 404, {"error": "not_found", "message": f"no route {path}"})
        except ExchangeError as exc:
            _write_json(self, exc.http, exc.to_dict())
        except Exception as exc:  # pragma: no cover - defensive transport boundary
            _write_json(self, 500, {"error": "internal", "message": str(exc)})

    def do_POST(self) -> None:  # noqa: N802 - http.server naming
        path = urlparse(self.path).path.rstrip("/")
        routes = {
            "/bundles": self._post_bundle,
            "/stickers": self._post_deposit,
            "/sessions": self._post_session,
            "/entries": self._post_enter,
            "/entries/replace": self._post_replace,
            "/entries/withdraw": self._post_withdraw,
            "/orders": self._post_order,
            "/circles/confirm": self._post_confirm,
            "/circles/reject": self._post_reject,
            "/claims": self._post_claim,
        }
        action = routes.get(path)
        if action is None:
            _write_json(self, 404, {"error": "not_found", "message": f"no route {path}"})
            return
        # _handle_write owns the full response, including error envelopes.
        self._handle_write(action)

    # -- write adapters ------------------------------------------------
    def _post_bundle(self, request_id: str, body: dict[str, Any]) -> dict[str, Any]:
        return self.service.ingest_bundle(request_id, body["bundle"])

    def _post_deposit(self, request_id: str, body: dict[str, Any]) -> dict[str, Any]:
        return self.service.deposit_sticker(
            request_id,
            sticker_id=body["sticker_id"],
            work_id=body["work_id"],
            owner=body["owner"],
            counter=body["counter"],
        )

    def _post_session(self, request_id: str, body: dict[str, Any]) -> dict[str, Any]:
        return self.service.create_session(request_id, name=body["name"])

    def _post_enter(self, request_id: str, body: dict[str, Any]) -> dict[str, Any]:
        return self.service.enter_session(
            request_id,
            session_id=body["session_id"],
            student=body["student"],
            sticker_id=body["sticker_id"],
            prefs=body["prefs"],
        )

    def _post_replace(self, request_id: str, body: dict[str, Any]) -> dict[str, Any]:
        return self.service.replace_entry(
            request_id,
            session_id=body["session_id"],
            student=body["student"],
            sticker_id=body["sticker_id"],
            prefs=body["prefs"],
        )

    def _post_withdraw(self, request_id: str, body: dict[str, Any]) -> dict[str, Any]:
        return self.service.withdraw_entry(
            request_id,
            session_id=body["session_id"],
            student=body["student"],
        )

    def _post_order(self, request_id: str, body: dict[str, Any]) -> dict[str, Any]:
        return self.service.open_order(request_id, session_id=body["session_id"])

    def _post_confirm(self, request_id: str, body: dict[str, Any]) -> dict[str, Any]:
        return self.service.confirm_circle(
            request_id,
            circle_id=body["circle_id"],
            student=body["student"],
        )

    def _post_reject(self, request_id: str, body: dict[str, Any]) -> dict[str, Any]:
        return self.service.reject_circle(
            request_id,
            circle_id=body["circle_id"],
            student=body["student"],
            reason=body.get("reason", ""),
        )

    def _post_claim(self, request_id: str, body: dict[str, Any]) -> dict[str, Any]:
        return self.service.claim_sticker(
            request_id,
            sticker_id=body["sticker_id"],
            student=body["student"],
            counter=body["counter"],
        )


def build_server(data_dir: str, *, host: str = "127.0.0.1", port: int = 8080,
                 canvas: str = "canvas-1", verbose: bool = False) -> ThreadingHTTPServer:
    service = ExchangeService(data_dir, canvas=canvas)
    server = ThreadingHTTPServer((host, port), ExchangeHandler)
    server.service = service  # type: ignore[attr-defined]
    server.verbose = verbose  # type: ignore[attr-defined]
    server.allow_reuse_address = True
    return server


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Animal sticker exchange backend")
    parser.add_argument("--data-dir", default="./exchange-data", help="journal directory")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8080)
    parser.add_argument("--canvas", default="canvas-1")
    parser.add_argument("--verbose", action="store_true")
    args = parser.parse_args(argv)
    server = build_server(
        args.data_dir, host=args.host, port=args.port, canvas=args.canvas, verbose=args.verbose
    )

    def shutdown(*_: Any) -> None:
        threading.Thread(target=server.shutdown, daemon=True).start()

    import signal

    signal.signal(signal.SIGINT, shutdown)
    signal.signal(signal.SIGTERM, shutdown)
    print(f"exchange backend listening on http://{args.host}:{args.port} (data: {args.data_dir})")
    try:
        server.serve_forever()
    finally:
        server.service.close()  # type: ignore[attr-defined]
        server.server_close()


if __name__ == "__main__":
    main()

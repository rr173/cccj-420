"""Local HTTP entry points for the shuttle-transfer backend.

The shuttle routes are implemented as path-dispatch functions
(:func:`shuttle_get` / :func:`shuttle_post`) so they can be mounted in two
servers without duplication:

* the **combined** print-shop + exchange server (``python3 -m printshop.http``)
  calls them from ``CombinedHandler`` — this is the recommended local API and
  covers manually deposited *and* print-shop delivered stickers;
* the standalone ``python3 -m shuttle.http`` server uses
  :class:`ShuttleOnlyHandler`, which inherits every existing exchange route
  (``/stickers``, ``/claims``, ``/entries`` ...) and adds the ``/shuttle/*``
  routes.

All mutating shuttle routes require a request id (``X-Request-Id`` header or
``request_id`` JSON field) and use the same idempotent boundary as the other
backends.  ``POST /shuttle/route-plan`` is a read-only preview and needs no
request id.
"""

from __future__ import annotations

import argparse
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable
from urllib.parse import urlparse

from exchange.http import ExchangeHandler, _write_json
from exchange.service import ExchangeError

from .bootstrap import open_shuttle_only
from .service import ShuttleError, ShuttleService


def _path(handler: BaseHTTPRequestHandler) -> str:
    return urlparse(handler.path).path.rstrip("/") or "/"


def _read_json(handler: BaseHTTPRequestHandler) -> dict[str, Any]:
    length = int(handler.headers.get("Content-Length") or 0)
    if length <= 0:
        raise ShuttleError("bad_request", "request body must be a JSON object", 400)
    raw = handler.rfile.read(length)
    try:
        body = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ShuttleError("bad_request", f"invalid JSON body: {exc}", 400)
    if not isinstance(body, dict):
        raise ShuttleError("bad_request", "request body must be a JSON object", 400)
    return body


def _request_id(handler: BaseHTTPRequestHandler, body: dict[str, Any]) -> str:
    request_id = handler.headers.get("X-Request-Id") or body.get("request_id")
    if not isinstance(request_id, str) or not request_id:
        raise ShuttleError(
            "bad_request",
            "write calls require a request id (X-Request-Id header or request_id field)",
            400,
        )
    return request_id


def _handle_write(
    handler: BaseHTTPRequestHandler, action: Callable[[str, dict[str, Any]], dict[str, Any]]
) -> None:
    try:
        body = _read_json(handler)
        request_id = _request_id(handler, body)
        payload = action(request_id, body)
        _write_json(handler, 200, payload)
    except (ShuttleError, ExchangeError) as exc:
        _write_json(handler, exc.http, exc.to_dict())
    except Exception as exc:  # pragma: no cover - defensive transport boundary
        _write_json(handler, 500, {"error": "internal", "message": str(exc)})


def _handle_compute(
    handler: BaseHTTPRequestHandler, action: Callable[[dict[str, Any]], dict[str, Any]]
) -> None:
    try:
        body = _read_json(handler)
        _write_json(handler, 200, action(body))
    except (ShuttleError, ExchangeError) as exc:
        _write_json(handler, exc.http, exc.to_dict())
    except Exception as exc:  # pragma: no cover
        _write_json(handler, 500, {"error": "internal", "message": str(exc)})


# ---------------------------------------------------------------------------
# Route dispatch (returns True when the path was a shuttle route)
# ---------------------------------------------------------------------------
def shuttle_get(handler: BaseHTTPRequestHandler, path: str | None = None) -> bool:
    path = path or _path(handler)
    service: ShuttleService = handler.server.shuttle  # type: ignore[attr-defined]
    try:
        if path == "/shuttle/clock":
            _write_json(handler, 200, service.get_clock())
        elif path == "/shuttle/snapshot":
            _write_json(handler, 200, service.snapshot())
        elif path == "/shuttle/trips":
            _write_json(handler, 200, service.list_trips())
        elif path.startswith("/shuttle/trips/"):
            _write_json(handler, 200, service.get_trip(path.rsplit("/", 1)[1]))
        elif path == "/shuttle/transfers":
            _write_json(handler, 200, service.list_transfers())
        elif path.startswith("/shuttle/transfers/"):
            _write_json(handler, 200, service.get_transfer(path.rsplit("/", 1)[1]))
        elif path == "/shuttle/in-transit":
            _write_json(handler, 200, service.list_in_transit())
        elif path.startswith("/shuttle/stickers/") and path.endswith("/location"):
            sticker_id = path[len("/shuttle/stickers/"):-len("/location")]
            _write_json(handler, 200, service.get_sticker_location(sticker_id))
        else:
            return False
        return True
    except (ShuttleError, ExchangeError) as exc:
        _write_json(handler, exc.http, exc.to_dict())
        return True
    except Exception as exc:  # pragma: no cover - defensive transport boundary
        _write_json(handler, 500, {"error": "internal", "message": str(exc)})
        return True


def shuttle_post(handler: BaseHTTPRequestHandler, path: str | None = None) -> bool:
    path = path or _path(handler)
    service: ShuttleService = handler.server.shuttle  # type: ignore[attr-defined]

    if path == "/shuttle/route-plan":
        _handle_compute(handler, lambda body: service.route_preview(
            target_counter=body["target_counter"],
            latest_arrive_minute=body["latest_arrive_minute"],
            from_counter=body.get("from_counter"),
            sticker_id=body.get("sticker_id"),
        ))
        return True

    routes: dict[str, Callable[[str, dict[str, Any]], dict[str, Any]]] = {
        "/shuttle/trips": lambda rid, b: service.register_trip(
            rid,
            trip_id=b["trip_id"],
            from_counter=b["from_counter"],
            to_counter=b["to_counter"],
            depart_minute=b["depart_minute"],
            arrive_minute=b["arrive_minute"],
            capacity=b["capacity"],
        ),
        "/shuttle/clock/advance": lambda rid, b: service.advance_clock(
            rid, minute=b["minute"]
        ),
        "/shuttle/trips/depart": lambda rid, b: service.depart_trip(
            rid, trip_id=b["trip_id"]
        ),
        "/shuttle/trips/stop": lambda rid, b: service.stop_trip(
            rid, trip_id=b["trip_id"], reason=b.get("reason", "")
        ),
        "/shuttle/signoffs": lambda rid, b: service.sign_off(
            rid,
            trip_id=b["trip_id"],
            sticker_id=b["sticker_id"],
            counter=b.get("counter"),
        ),
        "/shuttle/transfers": lambda rid, b: service.apply_transfer(
            rid,
            sticker_id=b["sticker_id"],
            target_counter=b["target_counter"],
            latest_arrive_minute=b["latest_arrive_minute"],
            student=b.get("student"),
        ),
        "/shuttle/transfers/reroute": lambda rid, b: service.reroute_transfer(
            rid, transfer_id=b["transfer_id"]
        ),
        "/shuttle/transfers/cancel": lambda rid, b: service.cancel_transfer(
            rid, transfer_id=b["transfer_id"], student=b.get("student")
        ),
    }
    action = routes.get(path)
    if action is None:
        return False
    _handle_write(handler, action)
    return True


# ---------------------------------------------------------------------------
# Standalone server: exchange routes + shuttle routes (no print-shop)
# ---------------------------------------------------------------------------
class ShuttleOnlyHandler(ExchangeHandler):
    server_version = "StickerShuttle+Exchange/1.0"

    @property
    def shuttle(self) -> ShuttleService:
        return self.server.shuttle  # type: ignore[attr-defined]

    def do_GET(self) -> None:  # noqa: N802
        path = _path(self)
        if shuttle_get(self, path):
            return
        super().do_GET()

    def do_POST(self) -> None:  # noqa: N802
        path = _path(self)
        if shuttle_post(self, path):
            return
        super().do_POST()


def build_shuttle_server(
    data_dir: str,
    *,
    host: str = "127.0.0.1",
    port: int = 8092,
    canvas: str = "canvas-1",
    verbose: bool = False,
) -> ThreadingHTTPServer:
    exchange, shuttle = open_shuttle_only(data_dir, canvas=canvas)
    server = ThreadingHTTPServer((host, port), ShuttleOnlyHandler)
    server.service = exchange  # type: ignore[attr-defined]
    server.shuttle = shuttle  # type: ignore[attr-defined]
    server.verbose = verbose  # type: ignore[attr-defined]
    server.allow_reuse_address = True
    return server


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="School shuttle-transfer backend (exchange + shuttle)")
    parser.add_argument("--data-dir", default="./shuttle-data", help="journal directory")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8092)
    parser.add_argument("--canvas", default="canvas-1")
    parser.add_argument("--verbose", action="store_true")
    args = parser.parse_args(argv)
    server = build_shuttle_server(
        args.data_dir, host=args.host, port=args.port, canvas=args.canvas, verbose=args.verbose
    )

    def shutdown(*_: Any) -> None:
        threading.Thread(target=server.shutdown, daemon=True).start()

    import signal

    signal.signal(signal.SIGINT, shutdown)
    signal.signal(signal.SIGTERM, shutdown)
    print(f"shuttle + exchange backend listening on http://{args.host}:{args.port} "
          f"(data: {args.data_dir})")
    print("shuttle routes: /shuttle/trips /shuttle/clock/advance /shuttle/trips/depart "
          "/shuttle/trips/stop /shuttle/signoffs /shuttle/transfers ...")
    print("existing exchange routes unchanged: /stickers /claims /sessions /entries ...")
    try:
        server.serve_forever()
    finally:
        server.shuttle.close()  # type: ignore[attr-defined]
        server.service.close()  # type: ignore[attr-defined]
        server.server_close()


if __name__ == "__main__":
    main()

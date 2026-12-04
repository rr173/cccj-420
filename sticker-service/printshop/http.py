"""Local HTTP entry points for the print-shop backend.

Two servers are provided:

* :func:`build_combined_server` (default ``python3 -m printshop.http``) runs the
  print-shop routes and the **existing exchange routes on one port**, sharing
  one lock and one stamped-work authority.  Delivered print-shop packages are
  projected into the exchange consignment counter, so students keep using the
  unchanged ``/claims`` pickup and exchange entries.  Manual ``/stickers``
  registration of print-shop generated item ids is refused.
* :func:`build_printshop_server` (``--printshop-only``) runs just the
  print-shop routes with a private stamped-work server and the in-memory
  recording counter; useful for isolated print-shop tests/demos.

All mutating print-shop routes require a request id (``X-Request-Id`` header
or ``request_id`` field) and delegate to the idempotent service boundary,
exactly like ``exchange.http``.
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

from shuttle.http import shuttle_get, shuttle_post

from .counter import open_combined
from .service import PrintShopError, PrintShopService


def _read_json(handler: BaseHTTPRequestHandler) -> dict[str, Any]:
    length = int(handler.headers.get("Content-Length") or 0)
    if length <= 0:
        raise PrintShopError("bad_request", "request body must be a JSON object", 400)
    raw = handler.rfile.read(length)
    try:
        body = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise PrintShopError("bad_request", f"invalid JSON body: {exc}", 400)
    if not isinstance(body, dict):
        raise PrintShopError("bad_request", "request body must be a JSON object", 400)
    return body


def _request_id(handler: BaseHTTPRequestHandler, body: dict[str, Any]) -> str:
    request_id = handler.headers.get("X-Request-Id") or body.get("request_id")
    if not isinstance(request_id, str) or not request_id:
        raise PrintShopError(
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
    except (PrintShopError, ExchangeError) as exc:
        _write_json(handler, exc.http, exc.to_dict())
    except Exception as exc:  # pragma: no cover - defensive transport boundary
        _write_json(handler, 500, {"error": "internal", "message": str(exc)})


def _handle_compute(handler: BaseHTTPRequestHandler, action: Callable[[dict[str, Any]], dict[str, Any]]) -> None:
    try:
        body = _read_json(handler)
        _write_json(handler, 200, action(body))
    except (PrintShopError, ExchangeError) as exc:
        _write_json(handler, exc.http, exc.to_dict())
    except Exception as exc:  # pragma: no cover
        _write_json(handler, 500, {"error": "internal", "message": str(exc)})


def _path(handler: BaseHTTPRequestHandler) -> str:
    return urlparse(handler.path).path.rstrip("/") or "/"


# ---------------------------------------------------------------------------
# Print-shop only handler
# ---------------------------------------------------------------------------
class PrintShopHandler(BaseHTTPRequestHandler):
    server_version = "StickerPrintShop/1.0"

    @property
    def ps(self) -> PrintShopService:
        return self.server.printshop  # type: ignore[attr-defined]

    def log_message(self, fmt: str, *args: Any) -> None:
        if getattr(self.server, "verbose", False):
            super().log_message(fmt, *args)

    def do_GET(self) -> None:  # noqa: N802
        path = _path(self)
        try:
            if path == "/health":
                _write_json(self, 200, {"status": "ok", "canvas": self.ps.canvas, "backend": "printshop"})
            elif path == "/printshop/snapshot":
                _write_json(self, 200, self.ps.snapshot())
            elif path == "/shortage":
                _write_json(self, 200, self.ps.shortage())
            elif path == "/reservations":
                _write_json(self, 200, self.ps.list_reservations())
            elif path.startswith("/reservations/"):
                _write_json(self, 200, self.ps.get_reservation(path.rsplit("/", 1)[1]))
            elif path == "/print-orders":
                _write_json(self, 200, self.ps.list_orders())
            elif path.startswith("/print-orders/"):
                _write_json(self, 200, self.ps.get_order(path.rsplit("/", 1)[1]))
            elif path == "/items":
                _write_json(self, 200, self.ps.list_items())
            elif path.startswith("/items/"):
                _write_json(self, 200, self.ps.get_item(path.rsplit("/", 1)[1]))
            elif path == "/deliveries":
                _write_json(self, 200, self.ps.list_deliveries())
            elif path.startswith("/deliveries/"):
                _write_json(self, 200, self.ps.get_delivery(path.rsplit("/", 1)[1]))
            else:
                _write_json(self, 404, {"error": "not_found", "message": f"no route {path}"})
        except PrintShopError as exc:
            _write_json(self, exc.http, exc.to_dict())
        except Exception as exc:  # pragma: no cover
            _write_json(self, 500, {"error": "internal", "message": str(exc)})

    def do_POST(self) -> None:  # noqa: N802
        path = _path(self)
        routes = {
            "/bundles": self._post_bundle,
            "/reservations": self._post_register,
            "/reservations/cancel": self._post_cancel,
            "/reservations/deliver": self._post_deliver,
            "/print-plan": self._post_preview,
            "/print-orders": self._post_create_order,
            "/print-orders/accept": self._post_accept,
            "/print-orders/stop": self._post_stop,
        }
        if path not in routes:
            _write_json(self, 404, {"error": "not_found", "message": f"no route {path}"})
            return
        action = routes[path]
        if path == "/print-plan":
            _handle_compute(self, action)
        else:
            _handle_write(self, action)

    # -- adapters -------------------------------------------------------
    def _post_bundle(self, request_id: str, body: dict[str, Any]) -> dict[str, Any]:
        return self.ps.ingest_bundle(request_id, body["bundle"])

    def _post_register(self, request_id: str, body: dict[str, Any]) -> dict[str, Any]:
        return self.ps.register_reservation(
            request_id, student=body["student"], items=body["items"]
        )

    def _post_cancel(self, request_id: str, body: dict[str, Any]) -> dict[str, Any]:
        return self.ps.cancel_reservation(request_id, reservation_id=body["reservation_id"])

    def _post_deliver(self, request_id: str, body: dict[str, Any]) -> dict[str, Any]:
        return self.ps.deliver_reservation(
            request_id,
            reservation_id=body["reservation_id"],
            counter=body.get("counter"),
        )

    def _post_preview(self, body: dict[str, Any]) -> dict[str, Any]:
        return self.ps.preview_plan(layouts=body["layouts"])

    def _post_create_order(self, request_id: str, body: dict[str, Any]) -> dict[str, Any]:
        return self.ps.create_print_order(request_id, layouts=body["layouts"])

    def _post_accept(self, request_id: str, body: dict[str, Any]) -> dict[str, Any]:
        return self.ps.accept_cells(
            request_id, order_id=body["order_id"], reports=body["reports"]
        )

    def _post_stop(self, request_id: str, body: dict[str, Any]) -> dict[str, Any]:
        return self.ps.stop_order(
            request_id, order_id=body["order_id"], reason=body.get("reason", "")
        )


# ---------------------------------------------------------------------------
# Combined handler: print-shop routes + unchanged exchange routes
# ---------------------------------------------------------------------------
class CombinedHandler(ExchangeHandler):
    server_version = "StickerPrintShop+Exchange/1.0"

    @property
    def ps(self) -> PrintShopService:
        return self.server.printshop  # type: ignore[attr-defined]

    # The inherited writer only knows ExchangeError; print-shop domain errors
    # carry the same envelope shape and status codes.
    def _handle_write(self, action: Callable[[str, dict[str, Any]], dict[str, Any]]) -> None:  # type: ignore[override]
        _handle_write(self, action)

    def do_GET(self) -> None:  # noqa: N802
        path = _path(self)
        if shuttle_get(self, path):
            return
        ps_get_exact = {
            "/health": self._combined_health,
            "/printshop/snapshot": lambda: _write_json(self, 200, self.ps.snapshot()),
            "/shortage": lambda: _write_json(self, 200, self.ps.shortage()),
            "/reservations": lambda: _write_json(self, 200, self.ps.list_reservations()),
            "/print-orders": lambda: _write_json(self, 200, self.ps.list_orders()),
            "/items": lambda: _write_json(self, 200, self.ps.list_items()),
            "/deliveries": lambda: _write_json(self, 200, self.ps.list_deliveries()),
        }
        if path in ps_get_exact:
            try:
                ps_get_exact[path]()
            except PrintShopError as exc:
                _write_json(self, exc.http, exc.to_dict())
            return
        if path.startswith("/reservations/"):
            self._ps_get(lambda: self.ps.get_reservation(path.rsplit("/", 1)[1]))
            return
        if path.startswith("/print-orders/"):
            self._ps_get(lambda: self.ps.get_order(path.rsplit("/", 1)[1]))
            return
        if path.startswith("/items/"):
            self._ps_get(lambda: self.ps.get_item(path.rsplit("/", 1)[1]))
            return
        if path.startswith("/deliveries/"):
            self._ps_get(lambda: self.ps.get_delivery(path.rsplit("/", 1)[1]))
            return
        # Everything else (exchange routes, /snapshot, /stickers, ...) uses
        # the existing handler unchanged.
        super().do_GET()

    def _ps_get(self, action: Callable[[], dict[str, Any]]) -> None:
        try:
            _write_json(self, 200, action())
        except PrintShopError as exc:
            _write_json(self, exc.http, exc.to_dict())

    def _combined_health(self) -> None:
        _write_json(self, 200, {
            "status": "ok",
            "canvas": self.service.canvas,
            "backends": ["printshop", "exchange-counter", "shuttle"],
        })

    def do_POST(self) -> None:  # noqa: N802
        path = _path(self)
        if shuttle_post(self, path):
            return
        ps_routes = {
            "/reservations": self._post_register,
            "/reservations/cancel": self._post_cancel,
            "/reservations/deliver": self._post_deliver,
            "/print-orders": self._post_create_order,
            "/print-orders/accept": self._post_accept,
            "/print-orders/stop": self._post_stop,
        }
        if path in ps_routes:
            _handle_write(self, ps_routes[path])
            return
        if path == "/print-plan":
            _handle_compute(self, self._post_preview)
            return
        # Existing exchange routes (including /bundles and /stickers) keep
        # their original routing and behaviour.
        super().do_POST()

    # -- print-shop adapters (same bodies as PrintShopHandler) ------------
    def _post_register(self, request_id: str, body: dict[str, Any]) -> dict[str, Any]:
        return self.ps.register_reservation(request_id, student=body["student"], items=body["items"])

    def _post_cancel(self, request_id: str, body: dict[str, Any]) -> dict[str, Any]:
        return self.ps.cancel_reservation(request_id, reservation_id=body["reservation_id"])

    def _post_deliver(self, request_id: str, body: dict[str, Any]) -> dict[str, Any]:
        return self.ps.deliver_reservation(
            request_id, reservation_id=body["reservation_id"], counter=body.get("counter")
        )

    def _post_preview(self, body: dict[str, Any]) -> dict[str, Any]:
        return self.ps.preview_plan(layouts=body["layouts"])

    def _post_create_order(self, request_id: str, body: dict[str, Any]) -> dict[str, Any]:
        return self.ps.create_print_order(request_id, layouts=body["layouts"])

    def _post_accept(self, request_id: str, body: dict[str, Any]) -> dict[str, Any]:
        return self.ps.accept_cells(
            request_id, order_id=body["order_id"], reports=body["reports"]
        )

    def _post_stop(self, request_id: str, body: dict[str, Any]) -> dict[str, Any]:
        return self.ps.stop_order(
            request_id, order_id=body["order_id"], reason=body.get("reason", "")
        )


# ---------------------------------------------------------------------------
# Server builders
# ---------------------------------------------------------------------------
def build_printshop_server(
    data_dir: str, *, host: str = "127.0.0.1", port: int = 8090,
    canvas: str = "canvas-1", verbose: bool = False,
) -> ThreadingHTTPServer:
    ps = PrintShopService(data_dir, canvas=canvas)
    server = ThreadingHTTPServer((host, port), PrintShopHandler)
    server.printshop = ps  # type: ignore[attr-defined]
    server.verbose = verbose  # type: ignore[attr-defined]
    server.allow_reuse_address = True
    return server


def build_combined_server(
    data_dir: str, *, host: str = "127.0.0.1", port: int = 8090,
    canvas: str = "canvas-1", verbose: bool = False,
) -> ThreadingHTTPServer:
    """One process serving print-shop + exchange + shuttle transfer routes."""
    from shuttle.bootstrap import attach_shuttle

    exchange, ps = open_combined(data_dir, canvas=canvas)
    shuttle = attach_shuttle(exchange, data_dir, canvas=canvas)

    server = ThreadingHTTPServer((host, port), CombinedHandler)
    server.service = exchange  # type: ignore[attr-defined]
    server.printshop = ps  # type: ignore[attr-defined]
    server.shuttle = shuttle  # type: ignore[attr-defined]
    server.verbose = verbose  # type: ignore[attr-defined]
    server.allow_reuse_address = True
    return server


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="School print-shop backend")
    parser.add_argument("--data-dir", default="./printshop-data", help="journal directory")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8090)
    parser.add_argument("--canvas", default="canvas-1")
    parser.add_argument("--printshop-only", action="store_true",
                        help="serve only print-shop routes (no exchange counter)")
    parser.add_argument("--verbose", action="store_true")
    args = parser.parse_args(argv)

    if args.printshop_only:
        server = build_printshop_server(
            args.data_dir, host=args.host, port=args.port,
            canvas=args.canvas, verbose=args.verbose,
        )
        print(f"print-shop backend listening on http://{args.host}:{args.port} "
              f"(data: {args.data_dir}, standalone mode)")
    else:
        server = build_combined_server(
            args.data_dir, host=args.host, port=args.port,
            canvas=args.canvas, verbose=args.verbose,
        )
        print(f"print-shop + exchange counter + shuttle listening on http://{args.host}:{args.port} "
              f"(data: {args.data_dir})")
        print("print-shop routes: /reservations /shortage /print-plan /print-orders "
              "/print-orders/accept /print-orders/stop /reservations/deliver /items /deliveries")
        print("shuttle routes: /shuttle/trips /shuttle/clock/advance /shuttle/trips/depart "
              "/shuttle/trips/stop /shuttle/signoffs /shuttle/transfers ...")
        print("existing entries unchanged: /bundles /stickers /claims /sessions /entries ...")

    def shutdown(*_: Any) -> None:
        threading.Thread(target=server.shutdown, daemon=True).start()

    import signal

    signal.signal(signal.SIGINT, shutdown)
    signal.signal(signal.SIGTERM, shutdown)
    try:
        server.serve_forever()
    finally:
        if hasattr(server, "shuttle"):
            server.shuttle.close()  # type: ignore[attr-defined]
        if hasattr(server, "printshop"):
            server.printshop.close()  # type: ignore[attr-defined]
        if hasattr(server, "service"):
            server.service.close()  # type: ignore[attr-defined]
        server.server_close()


if __name__ == "__main__":
    main()

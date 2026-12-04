"""Durable append-only event journal for the shuttle-transfer service.

Identical durability contract to ``exchange.journal`` /
``printshop.journal``: one JSON envelope per committed change, contiguous
sequence numbers and a sha256 checksum; every append is a single write
followed by flush and fsync.  A truncated/corrupt final line is detected at
startup and refuses boot rather than being silently repaired.  Replay
rebuilds domain state and the request-id idempotency table.
"""

from __future__ import annotations

import hashlib
import json
import os
from typing import Any, Mapping

JOURNAL_NAME = "shuttle.journal"
JOURNAL_VERSION = 1


class JournalError(RuntimeError):
    pass


def envelope(event: Mapping[str, Any], seq: int) -> dict[str, Any]:
    body = {"version": JOURNAL_VERSION, "seq": seq, "event": dict(event)}
    body["checksum"] = hashlib.sha256(
        json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    ).hexdigest()
    return body


def verify_envelope(raw: Mapping[str, Any]) -> None:
    if not isinstance(raw, dict) or "event" not in raw or "checksum" not in raw:
        raise JournalError("malformed journal line")
    body = {k: raw[k] for k in raw if k != "checksum"}
    expected = hashlib.sha256(
        json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    ).hexdigest()
    if expected != raw["checksum"]:
        raise JournalError("journal line checksum mismatch (corrupt or truncated)")


class Journal:
    def __init__(self, path: str) -> None:
        self.path = path
        self.seq = 0
        os.makedirs(os.path.dirname(os.path.abspath(path)) or ".", exist_ok=True)
        self._fh = open(path, "a+", encoding="utf-8")
        self._fh.seek(0)
        for line in self._fh:
            line = line.strip()
            if not line:
                continue
            try:
                raw = json.loads(line)
            except json.JSONDecodeError as exc:
                raise JournalError(f"journal line is not valid JSON: {exc}") from exc
            verify_envelope(raw)
            if raw.get("seq") != self.seq + 1 or raw.get("version") != JOURNAL_VERSION:
                raise JournalError("journal sequence/version is not contiguous")
            self.seq += 1
        self._fh.seek(0, os.SEEK_END)

    def append(self, event: Mapping[str, Any]) -> dict[str, Any]:
        self.seq += 1
        env = envelope(event, self.seq)
        line = json.dumps(env, ensure_ascii=False, sort_keys=True)
        self._fh.write(line + "\n")
        self._fh.flush()
        os.fsync(self._fh.fileno())
        return env

    def read_all(self) -> list[dict[str, Any]]:
        events: list[dict[str, Any]] = []
        with open(self.path, "r", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if line:
                    events.append(json.loads(line)["event"])
        return events

    def close(self) -> None:
        if self._fh.closed:
            return
        try:
            self._fh.flush()
            os.fsync(self._fh.fileno())
        finally:
            self._fh.close()

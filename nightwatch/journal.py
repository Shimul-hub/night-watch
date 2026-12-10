"""Write-ahead journal for crash recovery.

Every event the sequencer applies (and every seq it gives up) is appended as one
JSON line *before* the answer leaves the process.  On start-up the journal is
replayed in order through the same deterministic pipeline, rebuilding ledgers,
history, holds, freezes and live rulesets, while the recorded answers are
restored verbatim (so duplicates after a restart still get the original answer).

Enabled when NW_JOURNAL_PATH is set (point it at a persistent disk in production).
"""
from __future__ import annotations

import json
import logging
import os
from pathlib import Path
from typing import Iterator

log = logging.getLogger("nightwatch.journal")


class Journal:
    def __init__(self, path: str | os.PathLike | None):
        self.path = Path(path) if path else None
        self._fh = None
        if self.path:
            self.path.parent.mkdir(parents=True, exist_ok=True)

    @property
    def enabled(self) -> bool:
        return self.path is not None

    def _open(self):
        if self._fh is None and self.path:
            torn = False
            if self.path.exists() and self.path.stat().st_size > 0:
                with open(self.path, "rb") as fh:
                    fh.seek(-1, os.SEEK_END)
                    torn = fh.read(1) != b"\n"
            self._fh = open(self.path, "a", encoding="utf-8", buffering=1)  # line-buffered
            if torn:  # a crash cut the last record: never glue the next one onto it
                self._fh.write("\n")
        return self._fh

    def _write(self, rec: dict) -> None:
        if not self.path:
            return
        try:
            fh = self._open()
            fh.write(json.dumps(rec, ensure_ascii=False, separators=(",", ":")) + "\n")
            fh.flush()
        except Exception:  # journaling must never break answering
            log.exception("journal write failed")

    def applied(self, sid: str, seq: int, identity: str, event: dict, status: int, body: dict) -> None:
        self._write({"k": "a", "sid": sid, "seq": seq, "id": identity, "ev": event, "st": status, "b": body})

    def given_up(self, sid: str, seqs: list[int]) -> None:
        self._write({"k": "g", "sid": sid, "seqs": seqs})

    def records(self) -> Iterator[dict]:
        if not self.path or not self.path.exists():
            return
        with open(self.path, encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    yield json.loads(line)
                except ValueError:
                    log.warning("skipping torn journal line")  # e.g. crash mid-write

    def close(self) -> None:
        if self._fh:
            self._fh.close()
            self._fh = None

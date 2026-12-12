"""Acervo analysis runs: ffprobe (local or rclone sample) of the chosen files, in the background."""
from __future__ import annotations

import copy
import os
import threading
import uuid
from typing import Callable

from acervo import analysis_summary

KEEP_RUNS = 10


class AnalysisRuns:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._runs: dict[str, dict] = {}
        self._cancel: dict[str, threading.Event] = {}

    def start(self, files: list[dict], analyze_local: Callable[[str], dict],
              analyze_remote: Callable[[str, str], dict] | None,
              remote_for: Callable[[str], str | None]) -> str:
        run_id = uuid.uuid4().hex[:12]
        state = {"id": run_id, "status": "running", "total": len(files), "done": 0,
                 "items": [dict(f, mode=None, reason=None, error=None, via=None) for f in files]}
        stop = threading.Event()
        with self._lock:
            for other in self._cancel.values():  # one analysis at a time: the new one supersedes the rest
                other.set()
            self._runs[run_id] = state
            self._cancel[run_id] = stop
            self._evict()
        threading.Thread(target=self._work, args=(state, stop, analyze_local, analyze_remote, remote_for),
                         daemon=True, name=f"acervo-{run_id}").start()
        return run_id

    def _evict(self) -> None:
        """Keep the last KEEP_RUNS runs; a run still going is never dropped (it could not be cancelled)."""
        finished = [rid for rid, st in self._runs.items() if st["status"] != "running"]
        for old in finished[:max(0, len(self._runs) - KEEP_RUNS)]:
            self._runs.pop(old, None)
            self._cancel.pop(old, None)

    def _work(self, state, stop, analyze_local, analyze_remote, remote_for) -> None:
        for item in state["items"]:
            if stop.is_set():
                break
            fields = self._analyze_one(item, analyze_local, analyze_remote, remote_for)
            with self._lock:
                item.update(fields)
                state["done"] += 1
        with self._lock:
            state["status"] = "cancelled" if stop.is_set() else "done"

    @staticmethod
    def _analyze_one(item, analyze_local, analyze_remote, remote_for) -> dict:
        path = str(item.get("local_path") or "")
        try:
            if path and os.path.isfile(path):
                via, result = "local", analyze_local(path)
            else:
                remote = remote_for(path) if analyze_remote else None
                if not remote:
                    return {"error": "arquivo não encontrado no Y: nem no Drive"}
                via, result = "rclone", analyze_remote(path, remote)
            if not isinstance(result, dict):
                raise TypeError(f"resposta inesperada ({type(result).__name__})")
            summary = analysis_summary(result)
        except Exception as exc:  # noqa: BLE001 - one bad file never stops the run
            return {"error": f"análise falhou: {exc}"}
        mode = result.get("recommended_mode") or "full"
        return {"mode": mode, "via": via, "reason": result.get("skip_reason") if mode == "skip" else None,
                "summary": summary}

    def get(self, run_id: str) -> dict | None:
        with self._lock:
            state = self._runs.get(run_id)
            return copy.deepcopy(state) if state else None

    def cancel(self, run_id: str) -> bool:
        with self._lock:
            stop = self._cancel.get(run_id)
        if not stop:
            return False
        stop.set()
        return True


class SearchRuns:
    """Acervo searches in the background: the page polls, so a phone that suspends the page (and kills
    its open request) picks the result up when it comes back."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._runs: dict[str, dict] = {}

    def start(self, search: Callable[[], "tuple[int, dict]"]) -> str:
        run_id = uuid.uuid4().hex[:12]
        state = {"id": run_id, "status": "running", "result": None, "error": None}
        with self._lock:
            self._runs[run_id] = state
            finished = [rid for rid, st in self._runs.items() if st["status"] != "running"]
            for old in finished[:max(0, len(self._runs) - KEEP_RUNS)]:
                self._runs.pop(old, None)
        threading.Thread(target=self._work, args=(state, search), daemon=True, name=f"busca-{run_id}").start()
        return run_id

    def _work(self, state: dict, search) -> None:
        try:
            code, body = search()
            fields = {"status": "done", "result": body} if code < 400 else \
                {"status": "error", "error": (body or {}).get("error") or f"erro {code}"}
        except Exception as exc:  # noqa: BLE001 - reported to the page
            fields = {"status": "error", "error": f"busca falhou: {exc}"}
        with self._lock:
            state.update(fields)

    def get(self, run_id: str) -> dict | None:
        with self._lock:
            state = self._runs.get(run_id)
            return copy.deepcopy(state) if state else None


"""SMA updates for the panel: periodic check against upstream and a guarded "update now".

The work is done by sickbeard/sma_manager.py (patches + overlay + smoke test + rollback);
this module only schedules it, keeps the state for /api/sma/* and blocks new conversions
while an update runs (app._start_job asks busy()).
"""
from __future__ import annotations

import importlib.util
import threading
import time
from pathlib import Path
from typing import Callable

CHECK_EVERY_S = 6 * 3600
FIRST_CHECK_DELAY_S = 60
MAX_LOG = 200


class SmaUpdates:
    def __init__(self, manager_path: Path):
        self._manager_path = Path(manager_path)
        self._manager = None
        self._lock = threading.RLock()
        self._status: dict | None = None
        self._checking = False
        self._updating = False
        self._log: list[str] = []
        self._result: dict | None = None

    # The manager is loaded lazily from its file (sickbeard/ is not a package).
    def manager(self):
        if self._manager is None:
            spec = importlib.util.spec_from_file_location("mm_sma_manager", self._manager_path)
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            self._manager = module
        return self._manager

    def busy(self) -> bool:
        return self._updating

    def snapshot(self) -> dict:
        with self._lock:
            return {
                "status": self._status,
                "checking": self._checking,
                "updating": self._updating,
                "log": list(self._log),
                "result": self._result,
            }

    def check(self) -> dict | None:
        with self._lock:
            if self._checking or self._updating:
                return self._status
            self._checking = True
        try:
            status = self.manager().status(fetch=True)
        except Exception as exc:  # noqa: BLE001 - a failed check must not break the panel
            status = {"error": str(exc), "behind": 0, "commits": [], "checked_at": time.time()}
        with self._lock:
            self._status = status
            self._checking = False
        return status

    def check_async(self) -> None:
        threading.Thread(target=self.check, daemon=True, name="sma-check").start()

    def start_update(self, can_start: Callable[[], bool]) -> str | None:
        """Start the update in background. Returns an error text, or None when started.

        `can_start` runs under the caller's job lock and says whether no conversion is running;
        from then on busy() is True, so no conversion can start until the update ends."""
        with self._lock:
            if self._updating:
                return "a atualização já está em andamento"
            if not can_start():
                return "há uma conversão em andamento; atualize quando ela terminar"
            self._updating = True
            self._log = []
            self._result = None
        threading.Thread(target=self._run_update, daemon=True, name="sma-update").start()
        return None

    def _append(self, line: str) -> None:
        with self._lock:
            self._log.append(f"{time.strftime('%H:%M:%S')} {line}")
            del self._log[:-MAX_LOG]

    def _run_update(self) -> None:
        try:
            result = self.manager().update(log=self._append)
        except Exception as exc:  # noqa: BLE001
            self._append(f"erro: {exc}")
            result = {"ok": False, "error": str(exc), "rolled_back": False}
        with self._lock:
            self._result = result
            self._updating = False
        self.check()

    def loop(self, stop: threading.Event) -> None:
        if stop.wait(FIRST_CHECK_DELAY_S):
            return
        while True:
            self.check()
            if stop.wait(CHECK_EVERY_S):
                return

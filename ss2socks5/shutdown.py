from __future__ import annotations

import asyncio
import logging
import signal
from types import FrameType
from typing import Any


LOG = logging.getLogger(__name__)


class StopSignalHandlers:
    def __init__(
        self,
        stop: asyncio.Event,
        *,
        logger: logging.Logger | None = None,
    ):
        self.stop = stop
        self.loop = asyncio.get_running_loop()
        self.logger = logger if logger is not None else LOG
        self._loop_signals: list[signal.Signals] = []
        self._previous_handlers: dict[signal.Signals, Any] = {}
        self._requested = False

    def install(self) -> None:
        signals = (signal.SIGINT, signal.SIGTERM)
        if hasattr(signal, "SIGBREAK"):
            signals += (signal.SIGBREAK,)
        for sig in signals:
            try:
                self.loop.add_signal_handler(sig, self._request_stop, sig)
                self._loop_signals.append(sig)
            except (NotImplementedError, RuntimeError):
                self._install_sync_signal_handler(sig)

    def close(self) -> None:
        for sig in self._loop_signals:
            try:
                self.loop.remove_signal_handler(sig)
            except (RuntimeError, ValueError):
                pass
        self._loop_signals.clear()

        for sig, previous_handler in self._previous_handlers.items():
            try:
                signal.signal(sig, previous_handler)
            except (OSError, ValueError):
                pass
        self._previous_handlers.clear()

    def _install_sync_signal_handler(self, sig: signal.Signals) -> None:
        try:
            self._previous_handlers[sig] = signal.getsignal(sig)
            signal.signal(sig, self._sync_request_stop)
        except (OSError, ValueError):
            pass

    def _sync_request_stop(
        self,
        signum: int,
        _frame: FrameType | None,
    ) -> None:
        try:
            sig = signal.Signals(signum)
        except ValueError:
            sig = signum
        self._request_stop(sig)

    def _request_stop(self, sig: signal.Signals | int) -> None:
        if not self._requested:
            self._requested = True
            self.logger.info("shutdown requested by %s", signal_name(sig))
        self.loop.call_soon_threadsafe(self.stop.set)


def signal_name(sig: signal.Signals | int) -> str:
    if isinstance(sig, signal.Signals):
        return sig.name
    try:
        return signal.Signals(sig).name
    except ValueError:
        return str(sig)

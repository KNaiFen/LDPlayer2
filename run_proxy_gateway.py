import argparse
import asyncio
from copy import copy
import logging
from logging.handlers import QueueHandler, QueueListener, RotatingFileHandler
import os
from pathlib import Path
import queue
from threading import Lock
import time

from ss2socks5.gateway import ProxyGateway, RESTART_EXIT_CODE, send_gateway_control_request


class NonBlockingQueueHandler(QueueHandler):
    def __init__(self, records: queue.Queue):
        super().__init__(records)
        self._dropped = 0
        self._drop_lock = Lock()

    def prepare(self, record: logging.LogRecord) -> logging.LogRecord:
        # Only the listener formats messages and exceptions.
        return copy(record)

    def enqueue(self, record: logging.LogRecord) -> None:
        if self._closed:
            return
        try:
            self.queue.put_nowait(record)
            return
        except queue.Full:
            if record.levelno >= logging.ERROR:
                self.discard_oldest()
                try:
                    self.queue.put_nowait(record)
                    return
                except queue.Full:
                    pass
        self._count_drop()

    def discard_oldest(self) -> None:
        try:
            self.queue.get_nowait()
        except queue.Empty:
            return
        self.queue.task_done()
        self._count_drop()

    def _count_drop(self) -> None:
        with self._drop_lock:
            self._dropped += 1

    def take_dropped(self) -> int:
        with self._drop_lock:
            dropped, self._dropped = self._dropped, 0
        return dropped


class _GatewayLogListener(QueueListener):
    def __init__(self, producer: NonBlockingQueueHandler, *handlers: logging.Handler):
        super().__init__(producer.queue, *handlers)
        self.producer = producer
        self._next_summary = 0.0

    def dequeue(self, block):
        record = super().dequeue(block)
        now = time.monotonic()
        if record is self._sentinel or self.queue.empty() or now >= self._next_summary:
            dropped = self.producer.take_dropped()
            if dropped:
                super().handle(logging.LogRecord(
                    "ss2socks5.logging", logging.WARNING, __file__, 0,
                    "Dropped %s gateway log records (queue full)", (dropped,), None,
                ))
                self._next_summary = now + 5.0
        return record

    def enqueue_sentinel(self) -> None:
        try:
            super().enqueue_sentinel()
        except queue.Full:
            self.producer.discard_oldest()
            super().enqueue_sentinel()

    def _monitor(self) -> None:
        try:
            super()._monitor()
        finally:
            for handler in self.handlers:
                handler.close()

    def close(self) -> bool:
        logging.getLogger().removeHandler(self.producer)
        thread = self._thread
        if thread is None:
            return True
        with self.producer.lock:
            if not self.producer._closed:
                self.producer.close()
                self.enqueue_sentinel()
        thread.join(timeout=2.0)
        if thread.is_alive():
            return False
        self._thread = None
        return True


def setup_async_logging(log_file: Path | None, log_level: str) -> _GatewayLogListener:
    handlers = [logging.StreamHandler()]
    if log_file is not None:
        log_file.parent.mkdir(parents=True, exist_ok=True)
        handlers.append(RotatingFileHandler(log_file, maxBytes=20 * 1024 * 1024, backupCount=5, encoding="utf-8"))
    formatter = logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s")
    for handler in handlers:
        handler.setFormatter(formatter)
    producer = NonBlockingQueueHandler(queue.Queue(maxsize=4096))
    listener = _GatewayLogListener(producer, *handlers)
    root = logging.getLogger()
    root.setLevel(log_level)
    root.addHandler(producer)
    listener.start()
    return listener


def main() -> int:
    parser = argparse.ArgumentParser(description="Run the per-Core Shadowsocks proxy gateway.")
    parser.add_argument("--core-id", required=True)
    parser.add_argument("--data-dir", type=Path)
    parser.add_argument("--log-file", type=Path)
    parser.add_argument("--log-level", type=str.upper, choices=("DEBUG", "INFO", "WARNING", "ERROR"), default="INFO")
    args = parser.parse_args()
    if args.data_dir is None and (
        args.core_id in ("", ".", "..") or any(c in args.core_id for c in "/\\:")
    ):
        parser.error("--core-id must be a directory name when --data-dir is omitted")
    listener = setup_async_logging(args.log_file, args.log_level)
    exit_code = 1
    try:
        gateway = ProxyGateway(args.core_id, args.data_dir or Path("data/proxy") / args.core_id)
        exit_code = asyncio.run(gateway.run())
        return exit_code
    finally:
        if not listener.close() and __name__ == "__main__":
            # Interpreter shutdown would try to flush the same blocked output again.
            os._exit(exit_code)


if __name__ == "__main__":
    raise SystemExit(main())

from __future__ import annotations

from contextlib import contextmanager, suppress
import logging
from pathlib import Path
import sys
from traceback import format_exception

from loguru import logger

from .diagnostics import DiagnosticLogHandler, Redactor, TRACEBACK_LIMIT, utc_text


_console_redactor = Redactor()


def _safe_record_text(record, redact: Redactor) -> str:
    exception = record["exception"]
    message = redact.text(record["message"])
    if exception:
        trace = redact.text("".join(format_exception(*exception)))
        message += "\n" + trace.encode("utf-8", errors="replace")[:TRACEBACK_LIMIT].decode("utf-8", errors="ignore")
    return message


def setup_logger():
    def format_console(record):
        record["extra"]["safe_text"] = _safe_record_text(record, _console_redactor)
        return "<green>{time:YYYY-MM-DD HH:mm:ss}</green> <level>{extra[safe_text]}</level>\n"

    logger.remove()
    logger.add(
        sys.stdout,
        colorize=True,
        format=format_console,
        backtrace=False,
        diagnose=False,
    )
    return logger


log = setup_logger()


@contextmanager
def diagnostic_logging(emit, redact: Redactor, *, backend_log: Path | None = None,
                       stdlib_logger: logging.Logger | None = None):
    global _console_redactor
    def report_adapter_failure() -> None:
        with suppress(OSError, ValueError):
            print("diagnostic logging adapter failed", file=sys.stderr)

    def sink(message):
        record = message.record
        extra = record["extra"]
        if extra.get("local_only"):
            return
        exception = record["exception"]
        try:
            emit({
                "timestamp_utc": utc_text(record["time"]),
                "level": "CRITICAL" if record["level"].no >= 50 else "ERROR" if record["level"].no >= 40 else "WARNING",
                "subsystem": extra.get("subsystem", record["name"]), "message": record["message"],
                "exception_type": exception.type.__name__ if exception else None,
                "traceback": "".join(format_exception(*exception)) if exception else None,
                **{key: extra[key] for key in ("core_id", "node_id", "job_id", "item_id", "error_code", "request_id") if key in extra},
            })
        except Exception:
            report_adapter_failure()

    def format_local(record):
        record["extra"]["safe_text"] = _safe_record_text(record, redact)
        return "{time:YYYY-MM-DD HH:mm:ss} | {level} | {extra[safe_text]}\n"

    handler = DiagnosticLogHandler(emit)
    stdlib_logger = stdlib_logger or logging.getLogger()
    diagnostic_sink = log.add(sink, level="WARNING", catch=True, diagnose=False, backtrace=False,
                              format="{message}\n")
    file_sink = None
    if backend_log is not None:
        try:
            file_sink = log.add(backend_log, rotation="20 MB", retention=10, encoding="utf-8",
                                format=format_local, catch=True, diagnose=False, backtrace=False)
        except OSError as error:
            with suppress(OSError, ValueError):
                print(f"backend log unavailable: {type(error).__name__}", file=sys.stderr)
    stdlib_logger.addHandler(handler)
    previous_redactor, _console_redactor = _console_redactor, redact
    try:
        yield
    finally:
        _console_redactor = previous_redactor
        stdlib_logger.removeHandler(handler)
        handler.close()
        log.remove(diagnostic_sink)
        if file_sink is not None:
            log.remove(file_sink)

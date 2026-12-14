from __future__ import annotations

import sys

from loguru import logger


def setup_logger():
    logger.remove()
    logger.add(
        sys.stdout,
        colorize=True,
        format="<green>{time:YYYY-MM-DD HH:mm:ss}</green> <level>{message}</level>",
        backtrace=True,
        diagnose=False,
    )
    return logger


log = setup_logger()

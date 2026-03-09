# -*- coding: utf-8 -*-
"""Minimal logger for hivecore_core (no AgentScope dependency)."""
import logging

_DEFAULT_FORMAT = (
    "%(asctime)s | %(levelname)-7s | "
    "%(module)s:%(funcName)s:%(lineno)s - %(message)s"
)

logger = logging.getLogger("hivecore")


def setup_logger(
    level: str = "INFO",
    filepath: str | None = None,
) -> None:
    """Set up the hivecore logger.

    Args:
        level (`str`):
            The logging level.
        filepath (`str | None`, optional):
            Path to write log file.
    """
    logger.handlers.clear()
    logger.setLevel(level)
    handler = logging.StreamHandler()
    handler.setFormatter(logging.Formatter(_DEFAULT_FORMAT))
    logger.addHandler(handler)

    if filepath:
        fh = logging.FileHandler(filepath)
        fh.setFormatter(logging.Formatter(_DEFAULT_FORMAT))
        logger.addHandler(fh)

    logger.propagate = False


setup_logger("INFO")

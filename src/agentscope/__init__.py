# -*- coding: utf-8 -*-
"""The agentscope serialization module — lazy-loading edition.

Submodules are loaded on first access to avoid pulling in heavy
dependencies (agent, model, pipeline, tool, …) when only lightweight
modules like ``aa`` or ``ones`` are needed.
"""
import importlib
import os

import requests

from ._logging import (
    logger,
    setup_logger,
)
from ._version import __version__

# Modules that are always loaded eagerly (lightweight, no heavy deps)
from . import exception
from . import module
from . import message
from . import aa
from . import ones

# All other modules are loaded lazily via __getattr__
# agent, pipeline, tool — deleted in A2A migration
_LAZY_MODULES = {
    "model", "formatter", "memory", "session",
    "embedding", "token", "evaluate", "tracing", "rag",
}


def __getattr__(name: str):
    if name in _LAZY_MODULES:
        mod = importlib.import_module(f".{name}", __name__)
        globals()[name] = mod
        return mod
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def init(
    project: str | None = None,
    name: str | None = None,
    logging_path: str | None = None,
    logging_level: str = "INFO",
    studio_url: str | None = None,
    tracing_url: str | None = None,
) -> None:
    """Initialize the agentscope library.

    Args:
        project (`str | None`, optional):
            The project name.
        name (`str | None`, optional):
            The name of the run.
        logging_path (`str | None`, optional):
            The path to saving the log file. If not provided, logs will not be
            saved.
        logging_level (`str | None`, optional):
            The logging level. Defaults to "INFO".
        studio_url (`str | None`, optional):
            The URL of the AgentScope Studio to connect to.
        tracing_url (`str | None`, optional):
            The URL of the tracing endpoint, which can connect to third-party
            OpenTelemetry tracing platforms like Arize-Phoenix and Langfuse.
            If not provided and `studio_url` is provided, it will send traces
            to the AgentScope Studio's tracing endpoint.
    """

    from . import _config

    if project:
        _config.project = project

    if name:
        _config.name = name

    setup_logger(logging_level, logging_path)

    if studio_url:
        # Register the run
        data = {
            "id": _config.run_id,
            "project": _config.project,
            "name": _config.name,
            "timestamp": _config.created_at,
            "pid": os.getpid(),
            "status": "running",
            # Deprecated fields
            "run_dir": "",
        }
        response = requests.post(
            url=f"{studio_url}/trpc/registerRun",
            json=data,
        )
        response.raise_for_status()

        from .agent import UserAgent, StudioUserInput

        UserAgent.override_class_input_method(
            StudioUserInput(
                studio_url=studio_url,
                run_id=_config.run_id,
                max_retries=3,
            ),
        )

        from .hooks import _equip_as_studio_hooks
        _equip_as_studio_hooks(studio_url)  # noqa: F811

    if tracing_url:
        endpoint = tracing_url
    else:
        endpoint = studio_url.strip("/") + "/v1/traces" if studio_url else None

    if endpoint:
        from .tracing import setup_tracing

        setup_tracing(endpoint=endpoint)


__all__ = [
    # modules (eager)
    "exception",
    "module",
    "message",
    "aa",
    "ones",
    # modules (lazy)
    "model",
    "formatter",
    "memory",
    "session",
    "embedding",
    "token",
    "evaluate",
    "tracing",
    "rag",
    # functions
    "logger",
    "init",
    "setup_logger",
    "__version__",
]

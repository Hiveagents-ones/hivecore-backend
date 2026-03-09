# -*- coding: utf-8 -*-
"""The tracing decorators for agent, formatter, toolkit, chat and embedding
models."""
from __future__ import annotations

import inspect
from functools import wraps
from typing import (
    Generator,
    AsyncGenerator,
    Callable,
    Any,
    Coroutine,
    TypeVar,
    TYPE_CHECKING,
)

import aioitertools

from ._attributes import _serialize_to_str
from .. import _config
from .._logging import logger
from ._types import SpanKind, SpanAttributes

if TYPE_CHECKING:
    from ..embedding._embedding_base import EmbeddingModelBase
    from ..model._model_base import ChatModelBase
    from ..agent import AgentBase
    from ..formatter import FormatterBase
    from ..tool import (
        Toolkit,
        ToolResponse,
    )
    from ..message import (
        Msg,
        ToolUseBlock,
    )
    from ..embedding import EmbeddingResponse
    from ..model import ChatResponse
    from opentelemetry.trace import Span
else:
    Toolkit = "Toolkit"
    ToolResponse = "ToolResponse"
    Msg = "Msg"
    ToolUseBlock = "ToolUseBlock"
    EmbeddingResponse = "EmbeddingResponse"
    ChatResponse = "ChatResponse"
    Span = "Span"


T = TypeVar("T")


def _check_tracing_enabled() -> bool:
    """Check if the OpenTelemetry tracer is initialized in AgentScope with an
    endpoint.

    TODO: We expect an OpenTelemetry official interface to check if the
     tracer is initialized. Leaving this function here as a temporary
     solution.
    """
    return _config.trace_enabled


def _collect_usage_to_hub(
    usage: Any,
    model_name: str,
    agent_id: str,
    agent_name: str,
) -> None:
    """Collect usage metrics to ObservabilityHub.

    This is a best-effort operation that should not affect the main flow.

    Args:
        usage:
            The ChatUsage object.
        model_name (`str`):
            The model name.
        agent_id (`str`):
            The agent ID.
        agent_name (`str`):
            The agent name.
    """
    try:
        from ..observability import UsageCollector

        project_id = getattr(_config, "current_project_id", None)
        logger.info(
            f"[Tracing] Collecting usage to hub: "
            f"model={model_name}, project_id={project_id}, "
            f"input_tokens={getattr(usage, 'input_tokens', 'N/A')}, "
            f"output_tokens={getattr(usage, 'output_tokens', 'N/A')}"
        )

        collector = UsageCollector()
        collector.collect_from_chat_usage(
            usage=usage,
            agent_id=agent_id,
            agent_name=agent_name,
            model_name=model_name,
            project_id=project_id,
        )
        logger.info("[Tracing] Usage collected successfully")
    except Exception as e:
        # Observability should not affect main flow - but log as warning for debugging
        logger.warning("Failed to collect usage to ObservabilityHub: %s", e)


def _trace_sync_generator_wrapper(
    res: Generator[T, None, None],
    span: Span,
) -> Generator[T, None, None]:
    """Trace the sync generator output with OpenTelemetry."""

    import opentelemetry

    has_error = False

    try:
        last_chunk = None
        for chunk in res:
            last_chunk = chunk
            yield chunk
    except Exception as e:
        has_error = True
        span.set_status(opentelemetry.trace.StatusCode.ERROR, str(e))
        span.record_exception(e)
        raise e from None

    finally:
        if not has_error:
            # Set the last chunk as output
            span.set_attributes(
                {
                    SpanAttributes.OUTPUT: _serialize_to_str(last_chunk),
                },
            )
            span.set_status(opentelemetry.trace.StatusCode.OK)
        span.end()


async def _trace_async_generator_wrapper(
    res: AsyncGenerator[T, None],
    span: Span,
    model_info: dict | None = None,
) -> AsyncGenerator[T, None]:
    """Trace the async generator output with OpenTelemetry.

    Args:
        res (`AsyncGenerator[T, None]`):
            The generator or async generator to be traced.
        span (`Span`):
            The OpenTelemetry span to be used for tracing.
        model_info (`dict | None`, optional):
            Model info for usage collection: {model_name, agent_id, agent_name}.

    Yields:
        `T`:
            The output of the async generator.
    """
    import opentelemetry

    has_error = False

    try:
        last_chunk = None
        async for chunk in aioitertools.iter(res):
            last_chunk = chunk
            yield chunk

    except Exception as e:
        has_error = True
        span.set_status(opentelemetry.trace.StatusCode.ERROR, str(e))
        span.record_exception(e)
        raise e from None

    finally:
        if not has_error:
            output_attrs = {
                SpanAttributes.OUTPUT: _serialize_to_str(last_chunk),
            }

            # Add usage metrics from last chunk if available
            if (
                last_chunk is not None
                and hasattr(last_chunk, "usage")
                and last_chunk.usage is not None
            ):
                output_attrs.update({
                    SpanAttributes.USAGE_TOKENS_INPUT: last_chunk.usage.input_tokens,
                    SpanAttributes.USAGE_TOKENS_OUTPUT: last_chunk.usage.output_tokens,
                    SpanAttributes.USAGE_TOKENS_TOTAL: (
                        last_chunk.usage.input_tokens + last_chunk.usage.output_tokens
                    ),
                    SpanAttributes.USAGE_DURATION_MS: last_chunk.usage.time * 1000,
                })

                # Collect to ObservabilityHub if model_info is provided
                if model_info:
                    _collect_usage_to_hub(
                        usage=last_chunk.usage,
                        model_name=model_info.get("model_name", "unknown"),
                        agent_id=model_info.get("agent_id", "unknown"),
                        agent_name=model_info.get("agent_name", "unknown"),
                    )

            span.set_attributes(output_attrs)
            span.set_status(opentelemetry.trace.StatusCode.OK)
        span.end()


def trace(
    name: str,
) -> Callable:
    """A generic tracing decorator for synchronous and asynchronous functions.

    Args:
        name (`str`):
            The name of the span to be created.

    Returns:
        `Callable`:
            Returns a decorator that wraps the given function with
            OpenTelemetry tracing.
    """

    def decorator(
        func: Callable,
    ) -> Callable:
        """A decorator that wraps the given function with OpenTelemetry tracing

        Args:
            func (`Callable`):
                The function to be traced, which can be sync or async function,
                and returns an object or a generator.

        Returns:
            `Callable`:
                A wrapper function that traces the function call and handles
                input/output and exceptions.
        """
        # Async function
        if inspect.iscoroutinefunction(func):

            @wraps(func)
            async def wrapper(
                *args: Any,
                **kwargs: Any,
            ) -> Any:
                """The wrapper function for tracing the sync function call."""
                if not _check_tracing_enabled():
                    return await func(*args, **kwargs)

                import opentelemetry

                tracer = opentelemetry.trace.get_tracer(__name__)

                attributes = {
                    SpanAttributes.SPAN_KIND: SpanKind.COMMON,
                    SpanAttributes.PROJECT_RUN_ID: _serialize_to_str(
                        _config.run_id,
                    ),
                    SpanAttributes.INPUT: _serialize_to_str(
                        {
                            "args": args,
                            "kwargs": kwargs,
                        },
                    ),
                    SpanAttributes.META: _serialize_to_str({}),
                }

                with tracer.start_as_current_span(
                    name=name,
                    attributes=attributes,
                    end_on_exit=False,
                ) as span:
                    try:
                        res = await func(*args, **kwargs)

                        # If generator or async generator
                        if isinstance(res, AsyncGenerator):
                            return _trace_async_generator_wrapper(res, span)
                        if isinstance(res, Generator):
                            return _trace_sync_generator_wrapper(res, span)

                        # non-generator result
                        span.set_attributes(
                            {SpanAttributes.OUTPUT: _serialize_to_str(res)},
                        )
                        span.set_status(opentelemetry.trace.StatusCode.OK)
                        span.end()
                        return res

                    except Exception as e:
                        span.set_status(
                            opentelemetry.trace.StatusCode.ERROR,
                            str(e),
                        )
                        span.record_exception(e)
                        span.end()
                        raise e from None

            return wrapper

        # Sync function
        @wraps(func)
        def sync_wrapper(
            *args: Any,
            **kwargs: Any,
        ) -> Any:
            """The wrapper function for tracing the sync function call."""
            if not _check_tracing_enabled():
                return func(*args, **kwargs)

            import opentelemetry

            tracer = opentelemetry.trace.get_tracer(__name__)

            attributes = {
                SpanAttributes.SPAN_KIND: SpanKind.COMMON,
                SpanAttributes.PROJECT_RUN_ID: _serialize_to_str(
                    _config.run_id,
                ),
                SpanAttributes.INPUT: _serialize_to_str(
                    {
                        "args": args,
                        "kwargs": kwargs,
                    },
                ),
                SpanAttributes.META: _serialize_to_str({}),
            }

            with tracer.start_as_current_span(
                name=name,
                attributes=attributes,
                end_on_exit=False,
            ) as span:
                try:
                    res = func(*args, **kwargs)

                    # If generator or async generator
                    if isinstance(res, AsyncGenerator):
                        return _trace_async_generator_wrapper(res, span)
                    if isinstance(res, Generator):
                        return _trace_sync_generator_wrapper(res, span)

                    # non-generator result
                    span.set_attributes(
                        {SpanAttributes.OUTPUT: _serialize_to_str(res)},
                    )
                    span.set_status(opentelemetry.trace.StatusCode.OK)
                    span.end()
                    return res

                except Exception as e:
                    span.set_status(
                        opentelemetry.trace.StatusCode.ERROR,
                        str(e),
                    )
                    span.record_exception(e)
                    span.end()
                    raise e from None

        return sync_wrapper

    return decorator


def trace_toolkit(
    func: Callable[
        ...,
        Coroutine[Any, Any, AsyncGenerator[ToolResponse, None]],
    ],
) -> Callable[..., Coroutine[Any, Any, AsyncGenerator[ToolResponse, None]]]:
    """Trace the toolkit `call_tool_function` method with OpenTelemetry."""

    @wraps(func)
    async def wrapper(
        self: Toolkit,
        tool_call: ToolUseBlock,
    ) -> AsyncGenerator[ToolResponse, None]:
        """The wrapper function for tracing the toolkit call_tool_function
        method."""
        if not _check_tracing_enabled():
            return await func(self, tool_call=tool_call)

        import opentelemetry

        tracer = opentelemetry.trace.get_tracer(__name__)

        # Prepare the attributes for the span
        attributes = {
            SpanAttributes.SPAN_KIND: _serialize_to_str(SpanKind.TOOL),
            SpanAttributes.PROJECT_RUN_ID: _serialize_to_str(_config.run_id),
            SpanAttributes.INPUT: _serialize_to_str(
                {
                    "tool_call": tool_call,
                },
            ),
            SpanAttributes.META: _serialize_to_str(
                {
                    **tool_call,
                },
            ),
        }

        with tracer.start_as_current_span(
            f"{func.__name__}",
            attributes=attributes,
            end_on_exit=False,
        ) as span:
            try:
                # Call the toolkit function
                res = await func(self, tool_call=tool_call)

                # The result must be an AsyncGenerator of ToolResponse objects
                return _trace_async_generator_wrapper(res, span)

            except Exception as e:
                span.set_status(
                    opentelemetry.trace.StatusCode.ERROR,
                    str(e),
                )
                span.record_exception(e)
                span.end()
                raise e from None

    return wrapper


def trace_reply(
    func: Callable[..., Coroutine[Any, Any, Msg]],
) -> Callable[..., Coroutine[Any, Any, Msg]]:
    """Trace the agent reply call with OpenTelemetry.

    Args:
        func (`Callable[..., Coroutine[Any, Any, Msg]]`):
            The agent async reply function to be traced.

    Returns:
        `Callable[..., Coroutine[Any, Any, Msg]]`:
            A wrapper function that traces the agent reply call and handles
            input/output and exceptions.
    """

    @wraps(func)
    async def wrapper(
        self: "AgentBase",
        *args: Any,
        **kwargs: Any,
    ) -> Msg:
        """The wrapper function for tracing the agent reply function call."""
        if not _check_tracing_enabled():
            return await func(self, *args, **kwargs)

        from ..agent import AgentBase

        if not isinstance(self, AgentBase):
            logger.warning(
                "Skipping tracing for %s as the first argument"
                "is not an instance of AgentBase, but %s",
                func.__name__,
                type(self),
            )
            return await func(self, *args, **kwargs)

        import opentelemetry

        tracer = opentelemetry.trace.get_tracer(__name__)

        # Prepare the attributes for the span
        agent_name = self.name if hasattr(self, "name") else None
        attributes = {
            SpanAttributes.SPAN_KIND: _serialize_to_str(SpanKind.AGENT),
            SpanAttributes.PROJECT_RUN_ID: _serialize_to_str(_config.run_id),
            SpanAttributes.INPUT: _serialize_to_str(
                {
                    "args": args,
                    "kwargs": kwargs,
                },
            ),
            SpanAttributes.META: _serialize_to_str(
                {
                    "id": self.id,
                    "name": agent_name,
                },
            ),
        }

        with tracer.start_as_current_span(
            f"{self.__class__.__name__}.{func.__name__}",
            attributes=attributes,
            end_on_exit=False,
        ) as span:
            try:
                # Call the agent reply function
                res = await func(self, *args, **kwargs)

                # Set the output attribute
                span.set_attributes(
                    {SpanAttributes.OUTPUT: _serialize_to_str(res)},
                )
                span.set_status(opentelemetry.trace.StatusCode.OK)
                span.end()
                return res

            except Exception as e:
                span.set_status(
                    opentelemetry.trace.StatusCode.ERROR,
                    str(e),
                )
                span.record_exception(e)
                span.end()
                raise e from None

    return wrapper


def trace_embedding(
    func: Callable[..., Coroutine[Any, Any, EmbeddingResponse]],
) -> Callable[..., Coroutine[Any, Any, EmbeddingResponse]]:
    """Trace the embedding call with OpenTelemetry."""

    @wraps(func)
    async def wrapper(
        self: EmbeddingModelBase,
        *args: Any,
        **kwargs: Any,
    ) -> EmbeddingResponse:
        """The wrapper function for tracing the embedding call."""
        if not _check_tracing_enabled():
            return await func(self, *args, **kwargs)

        from ..embedding._embedding_base import EmbeddingModelBase as _EMB
        if not isinstance(self, _EMB):
            logger.warning(
                "Skipping tracing for %s as the first argument"
                "is not an instance of EmbeddingModelBase, but %s",
                func.__name__,
                type(self),
            )
            return await func(self, *args, **kwargs)

        import opentelemetry

        tracer = opentelemetry.trace.get_tracer(__name__)

        # Prepare the attributes for the span
        attributes = {
            SpanAttributes.SPAN_KIND: _serialize_to_str(SpanKind.EMBEDDING),
            SpanAttributes.PROJECT_RUN_ID: _serialize_to_str(_config.run_id),
            SpanAttributes.INPUT: _serialize_to_str(
                {
                    "args": args,
                    "kwargs": kwargs,
                },
            ),
            SpanAttributes.META: _serialize_to_str(
                {
                    "model_name": self.model_name,
                },
            ),
        }

        with tracer.start_as_current_span(
            f"{self.__class__.__name__}.{func.__name__}",
            attributes=attributes,
            end_on_exit=False,
        ) as span:
            try:
                # Call the embedding function
                res = await func(self, *args, **kwargs)

                # Set the output attribute
                span.set_attributes(
                    {SpanAttributes.OUTPUT: _serialize_to_str(res)},
                )
                span.set_status(opentelemetry.trace.StatusCode.OK)
                span.end()
                return res

            except Exception as e:
                span.set_status(
                    opentelemetry.trace.StatusCode.ERROR,
                    str(e),
                )
                span.record_exception(e)
                span.end()
                raise e from None

    return wrapper


def trace_format(
    func: Callable[..., Coroutine[Any, Any, list[dict]]],
) -> Callable[..., Coroutine[Any, Any, list[dict]]]:
    """Trace the format function of the formatter with OpenTelemetry.

    Args:
        func (`Callable[..., Coroutine[Any, Any, list[dict]]]`):
            The async format function to be traced.

    Returns:
        `Callable[..., Coroutine[Any, Any, list[dict]]]`:
            An async wrapper function that traces the format call and handles
            input/output and exceptions.
    """

    @wraps(func)
    async def wrapper(
        self: "FormatterBase",
        *args: Any,
        **kwargs: Any,
    ) -> list[dict]:
        """Wrap the formatter __call__ method with OpenTelemetry tracing."""
        if not _check_tracing_enabled():
            return await func(self, *args, **kwargs)

        from ..formatter import FormatterBase

        if not isinstance(self, FormatterBase):
            logger.warning(
                "Skipping tracing for %s as the first argument"
                "is not an instance of FormatterBase, but %s",
                func.__name__,
                type(self),
            )
            return await func(self, *args, **kwargs)

        import opentelemetry

        tracer = opentelemetry.trace.get_tracer(__name__)

        # Prepare the attributes for the span
        attributes = {
            SpanAttributes.SPAN_KIND: _serialize_to_str(SpanKind.FORMATTER),
            SpanAttributes.PROJECT_RUN_ID: _serialize_to_str(_config.run_id),
            SpanAttributes.INPUT: _serialize_to_str(
                {
                    "args": args,
                    "kwargs": kwargs,
                },
            ),
            SpanAttributes.META: _serialize_to_str({}),
        }

        with tracer.start_as_current_span(
            f"{self.__class__.__name__}.{func.__name__}",
            attributes=attributes,
            end_on_exit=False,
        ) as span:
            try:
                # Call the formatter function
                res = await func(self, *args, **kwargs)

                # Set the output attribute
                span.set_attributes(
                    {SpanAttributes.OUTPUT: _serialize_to_str(res)},
                )
                span.set_status(opentelemetry.trace.StatusCode.OK)
                span.end()
                return res

            except Exception as e:
                span.set_status(
                    opentelemetry.trace.StatusCode.ERROR,
                    str(e),
                )
                span.record_exception(e)
                span.end()
                raise e from None

    return wrapper


def trace_llm(
    func: Callable[
        ...,
        Coroutine[
            Any,
            Any,
            ChatResponse | AsyncGenerator[ChatResponse, None],
        ],
    ],
) -> Callable[
    ...,
    Coroutine[Any, Any, ChatResponse | AsyncGenerator[ChatResponse, None]],
]:
    """Trace the LLM call with OpenTelemetry.

    Args:
        func (`Callable`):
            The function to be traced, which should be a coroutine that
            returns either a `ChatResponse` or an `AsyncGenerator`
            of `ChatResponse`.

    Returns:
        `Callable`:
            A wrapper function that traces the LLM call and handles
            input/output and exceptions.
    """

    @wraps(func)
    async def async_wrapper(
        self: ChatModelBase,
        *args: Any,
        **kwargs: Any,
    ) -> ChatResponse | AsyncGenerator[ChatResponse, None]:
        """The wrapper function for tracing the LLM call."""
        if not _check_tracing_enabled():
            return await func(self, *args, **kwargs)

        from ..model._model_base import ChatModelBase as _CMB
        if not isinstance(self, _CMB):
            logger.warning(
                "Skipping tracing for %s as the first argument"
                "is not an instance of ChatModelBase, but %s",
                func.__name__,
                type(self),
            )
            return await func(self, *args, **kwargs)

        import opentelemetry

        tracer = opentelemetry.trace.get_tracer(__name__)

        # Prepare the attributes for the span
        attributes = {
            SpanAttributes.SPAN_KIND: _serialize_to_str(SpanKind.LLM),
            SpanAttributes.PROJECT_RUN_ID: _serialize_to_str(_config.run_id),
            SpanAttributes.INPUT: _serialize_to_str(
                {
                    "args": args,
                    "kwargs": kwargs,
                },
            ),
            SpanAttributes.META: _serialize_to_str(
                {
                    "model_name": self.model_name,
                    "stream": self.stream,
                },
            ),
        }

        # Begin the llm call span
        with tracer.start_as_current_span(
            f"{self.__class__.__name__}.__call__",
            attributes=attributes,
            end_on_exit=False,
        ) as span:
            try:
                # Must be an async calling
                res = await func(self, *args, **kwargs)

                # If the result is a AsyncGenerator
                if isinstance(res, AsyncGenerator):
                    model_info = {
                        "model_name": self.model_name,
                        "agent_id": getattr(self, "id", "unknown"),
                        "agent_name": getattr(self, "name", self.model_name),
                    }
                    return _trace_async_generator_wrapper(res, span, model_info)

                # non-generator result
                output_attrs = {SpanAttributes.OUTPUT: _serialize_to_str(res)}

                # Add usage metrics to span if available
                if hasattr(res, "usage") and res.usage is not None:
                    output_attrs.update({
                        SpanAttributes.USAGE_TOKENS_INPUT: res.usage.input_tokens,
                        SpanAttributes.USAGE_TOKENS_OUTPUT: res.usage.output_tokens,
                        SpanAttributes.USAGE_TOKENS_TOTAL: (
                            res.usage.input_tokens + res.usage.output_tokens
                        ),
                        SpanAttributes.USAGE_DURATION_MS: res.usage.time * 1000,
                        SpanAttributes.MODEL_NAME: self.model_name,
                    })

                    # Collect to ObservabilityHub
                    _collect_usage_to_hub(
                        usage=res.usage,
                        model_name=self.model_name,
                        agent_id=getattr(self, "id", "unknown"),
                        agent_name=getattr(self, "name", self.model_name),
                    )

                span.set_attributes(output_attrs)
                span.set_status(opentelemetry.trace.StatusCode.OK)
                span.end()
                return res

            except Exception as e:
                span.set_status(
                    opentelemetry.trace.StatusCode.ERROR,
                    str(e),
                )
                span.record_exception(e)
                span.end()
                raise e from None

    return async_wrapper

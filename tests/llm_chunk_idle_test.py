# -*- coding: utf-8 -*-
"""v105 P1.5: chunk-idle detection around async iteration."""
import asyncio


async def _slow_chunks(n: int, delay: float):
    """Generator that yields n chunks, delay seconds apart."""
    for i in range(n):
        await asyncio.sleep(delay)
        yield f"chunk-{i}"


def test_chunk_idle_guard_completes_when_chunks_fast():
    from orchestration._acceptance import _iter_with_chunk_idle_guard

    async def _main():
        chunks = []
        async for c in _iter_with_chunk_idle_guard(
            _slow_chunks(3, 0.05), idle_limit=2.0,
        ):
            chunks.append(c)
        return chunks

    result = asyncio.run(_main())
    assert result == ["chunk-0", "chunk-1", "chunk-2"]


def test_chunk_idle_guard_raises_when_gap_exceeds_limit():
    import pytest
    from orchestration._acceptance import (
        _iter_with_chunk_idle_guard, LLMStreamStalled,
    )

    async def _main():
        async for _ in _iter_with_chunk_idle_guard(
            _slow_chunks(3, 1.0), idle_limit=0.2,
        ):
            pass

    with pytest.raises(LLMStreamStalled):
        asyncio.run(_main())


def test_chunk_idle_guard_empty_iterator_ok():
    from orchestration._acceptance import _iter_with_chunk_idle_guard

    async def _empty():
        if False:
            yield None

    async def _main():
        return [x async for x in _iter_with_chunk_idle_guard(
            _empty(), idle_limit=1.0,
        )]

    result = asyncio.run(_main())
    assert result == []


def test_chunk_idle_guard_single_chunk_under_limit():
    from orchestration._acceptance import _iter_with_chunk_idle_guard

    async def _one():
        yield "only-chunk"

    async def _main():
        return [x async for x in _iter_with_chunk_idle_guard(
            _one(), idle_limit=1.0,
        )]

    result = asyncio.run(_main())
    assert result == ["only-chunk"]


def test_llm_stream_stalled_is_exception_class():
    from orchestration._acceptance import LLMStreamStalled
    assert issubclass(LLMStreamStalled, Exception)

# -*- coding: utf-8 -*-
"""The retrieval-augmented generation (RAG) module in AgentScope.

KnowledgeBase and SimpleKnowledge are loaded lazily to avoid pulling in
the deleted ``tool`` package.
"""

from ._document import (
    DocMetadata,
    Document,
)
from ._reader import (
    ReaderBase,
    TextReader,
    PDFReader,
    ImageReader,
    WordReader,
)
from ._store import (
    VDBStoreBase,
    QdrantStore,
    MilvusLiteStore,
)


def __getattr__(name: str):
    if name == "KnowledgeBase":
        from ._knowledge_base import KnowledgeBase
        return KnowledgeBase
    if name == "SimpleKnowledge":
        from ._simple_knowledge import SimpleKnowledge
        return SimpleKnowledge
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


__all__ = [
    "ReaderBase",
    "TextReader",
    "PDFReader",
    "ImageReader",
    "WordReader",
    "DocMetadata",
    "Document",
    "VDBStoreBase",
    "QdrantStore",
    "MilvusLiteStore",
    "KnowledgeBase",
    "SimpleKnowledge",
]

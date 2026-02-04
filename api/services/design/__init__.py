# -*- coding: utf-8 -*-
"""Design services for Pencil prototype generation.

This module provides:
- DesignStateManager: Manages design state and operations
- PencilGenerator: Generates EPGZ files from design state
- DesignSSEView: SSE endpoint for streaming design updates
- design_prototype_tool: Tool for LLM to generate/modify designs
"""

from .state_manager import DesignStateManager
from .pencil_generator import PencilGenerator

__all__ = [
    "DesignStateManager",
    "PencilGenerator",
]

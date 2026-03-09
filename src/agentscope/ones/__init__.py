# -*- coding: utf-8 -*-
"""Compatibility re-export layer — real code lives in hivecore_core.ones.

Submodule imports like ``from agentscope.ones.intent import ...`` are
redirected to ``hivecore_core.ones.intent`` via __path__ aliasing.
"""
import hivecore_core.ones as _real

# Redirect submodule lookups to hivecore_core.ones
__path__ = _real.__path__

from hivecore_core.ones import *  # noqa: F401,F403,E402
from hivecore_core.ones import (  # noqa: F401,E402
    __all__,
    BUILTIN_AGENTS_DIR,
    load_builtin_agent_manifests,
)

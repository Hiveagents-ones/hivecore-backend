# -*- coding: utf-8 -*-
"""Compatibility re-export layer — real code lives in hivecore_core.aa.

Submodule imports like ``from agentscope.aa._types import ...`` are
redirected to ``hivecore_core.aa._types`` via __path__ aliasing.
"""
import hivecore_core.aa as _real

# Redirect submodule lookups to hivecore_core.aa
__path__ = _real.__path__

from hivecore_core.aa import *  # noqa: F401,F403,E402
from hivecore_core.aa import __all__  # noqa: F401,E402

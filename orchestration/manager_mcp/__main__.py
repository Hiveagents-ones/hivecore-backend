"""Entry point: python3 -m orchestration.manager_mcp"""
from .server import mcp

mcp.run(transport="stdio")

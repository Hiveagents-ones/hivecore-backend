"""Cross-domain coordinator unit tests."""
from __future__ import annotations
import pytest
from hivecore_core.ones._blueprint_types import Blueprint, Fragment, CrossDomainEdge
from hivecore_core.ones._cross_domain import CrossDomainCoordinator

def test_detects_design_to_code_dependency():
    design_bp = Blueprint(domain="design",
        fragments=[Fragment("d-1", "logo", "make logo", "designer", "SVG")],
        integration="export",
        cross_domain_outputs=["品牌规范文档（色值、字体、logo 使用规范）"])
    code_bp = Blueprint(domain="code",
        fragments=[Fragment("c-1", "frontend", "build", "dev", "runs")],
        integration="git",
        cross_domain_inputs=["品牌色值（来自 design）"])
    edges = CrossDomainCoordinator().resolve({"design": design_bp, "code": code_bp})
    assert len(edges) >= 1
    assert any(e.from_domain == "design" and e.to_domain == "code" for e in edges)

def test_no_edges_for_single_domain():
    bp = Blueprint(domain="code", fragments=[Fragment("c-1", "api", "build", "dev", "ok")], integration="git")
    assert CrossDomainCoordinator().resolve({"code": bp}) == []

def test_no_self_edges():
    bp = Blueprint(domain="code", fragments=[Fragment("c-1", "api", "build", "dev", "ok")],
        integration="git",
        cross_domain_inputs=["数据 from code"],
        cross_domain_outputs=["数据 from code"])
    edges = CrossDomainCoordinator().resolve({"code": bp})
    assert all(e.from_domain != e.to_domain for e in edges)

def test_deduplicates_edges():
    design_bp = Blueprint(domain="design",
        fragments=[Fragment("d-1", "logo", "brand", "designer", "SVG")],
        integration="export",
        cross_domain_outputs=["品牌 logo 文件", "品牌色值规范"])
    code_bp = Blueprint(domain="code",
        fragments=[Fragment("c-1", "web", "site", "dev", "runs")],
        integration="git",
        cross_domain_inputs=["品牌 logo（from design）", "品牌色值（from design）"])
    edges = CrossDomainCoordinator().resolve({"design": design_bp, "code": code_bp})
    # Should deduplicate to one edge per (from_domain, to_domain) pair
    pairs = [(e.from_domain, e.to_domain) for e in edges]
    assert len(pairs) == len(set(pairs))

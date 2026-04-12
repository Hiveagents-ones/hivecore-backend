"""Tests for Requirement.domain field."""
from hivecore_core.aa._types import Requirement


def test_requirement_has_domain_field():
    """domain defaults to None and can be set after creation."""
    req = Requirement()
    assert req.domain is None

    req.domain = "code"
    assert req.domain == "code"


def test_requirement_domain_set_on_init():
    """domain can be provided at construction time."""
    req = Requirement(domain="code")
    assert req.domain == "code"

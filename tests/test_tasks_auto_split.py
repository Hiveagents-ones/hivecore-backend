"""Tests for _build_dept_config helper in orchestration/tasks.py."""
import sys
import os

# Ensure backend root is on the path
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from orchestration.tasks import _build_dept_config


def test_build_dept_config_from_split():
    """2-department input: verify structure, IDs, and preserved fields."""
    split_result = {
        "departments": [
            {
                "name": "Frontend",
                "requirements": ["Build UI components", "Implement routing"],
                "agents": ["frontend-dev", "ux-designer"],
            },
            {
                "name": "Backend",
                "requirements": ["Design REST API", "Setup database"],
                "agents": ["backend-dev", "dba"],
            },
        ],
        "cross_domain_deps": [
            {"from": "Frontend", "to": "Backend", "reason": "API contract"}
        ],
    }

    result = _build_dept_config(split_result)

    # Correct number of departments
    assert len(result["departments"]) == 2

    # Each department has auto-generated IDs
    for dept in result["departments"]:
        assert "dept_manager_id" in dept
        assert "qa_agent_id" in dept
        assert dept["dept_manager_id"].startswith("dept-mgr-")
        assert dept["qa_agent_id"].startswith("qa-dept-")

    # Check specific dept names were used for IDs
    frontend_dept = result["departments"][0]
    assert frontend_dept["dept_manager_id"] == "dept-mgr-frontend"
    assert frontend_dept["qa_agent_id"] == "qa-dept-frontend"

    backend_dept = result["departments"][1]
    assert backend_dept["dept_manager_id"] == "dept-mgr-backend"
    assert backend_dept["qa_agent_id"] == "qa-dept-backend"

    # cross_domain_deps preserved
    assert result["cross_domain_deps"] == split_result["cross_domain_deps"]

    # total_qa_agent_id present
    assert result["total_qa_agent_id"] == "qa-total"

    # Original department fields preserved
    assert frontend_dept["name"] == "Frontend"
    assert frontend_dept["requirements"] == split_result["departments"][0]["requirements"]


def test_build_dept_config_single_dept():
    """1-department input: verify same structure is produced."""
    split_result = {
        "departments": [
            {
                "name": "Full Stack",
                "requirements": ["Build everything"],
                "agents": ["fullstack-dev"],
            }
        ],
        "cross_domain_deps": [],
    }

    result = _build_dept_config(split_result)

    assert len(result["departments"]) == 1

    dept = result["departments"][0]
    assert "dept_manager_id" in dept
    assert "qa_agent_id" in dept
    # "Full Stack" → safe_name "full-stack"
    assert dept["dept_manager_id"] == "dept-mgr-full-stack"
    assert dept["qa_agent_id"] == "qa-dept-full-stack"

    assert result["cross_domain_deps"] == []
    assert result["total_qa_agent_id"] == "qa-total"

    # Original fields preserved
    assert dept["name"] == "Full Stack"
    assert dept["agents"] == ["fullstack-dev"]

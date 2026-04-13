"""Tests for persist_departments — DB integration of domain_splitter."""

import django
import os
import sys

# Ensure backend is on path and Django settings are configured
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "backend.settings_test")
django.setup()

from django.test import TestCase

from api.models import Agent, Conversation, Department, Project, Requirement, TeamMember
from orchestration.domain_splitter import persist_departments


def _make_project(name="Test Project"):
    """Helper: create a minimal Project."""
    return Project.objects.create(name=name)


def _make_conversation():
    """Helper: create a minimal Conversation."""
    return Conversation.objects.create()


def _make_requirement(conversation, content="Build feature X"):
    """Helper: create a minimal Requirement."""
    return Requirement.objects.create(
        conversation=conversation,
        content=content,
    )


def _make_agent(agent_no="AGT-001"):
    """Helper: create a minimal Agent."""
    return Agent.objects.create(agent_no=agent_no, name=agent_no)


def _make_team_member(project, agent, role=""):
    """Helper: create a TeamMember."""
    return TeamMember.objects.create(project=project, agent=agent, role=role)


class TestPersistDepartmentsToDB(TestCase):
    """test_persist_departments_to_db: creates departments with M2M and FK links."""

    def test_persist_departments_to_db(self):
        project = _make_project("P1")
        conv = _make_conversation()
        req1 = _make_requirement(conv, "Build video showcase page")
        req2 = _make_requirement(conv, "Write copy for landing page")

        agent1 = _make_agent("AGT-101")
        agent2 = _make_agent("AGT-102")
        tm1 = _make_team_member(project, agent1, role="前端工程师")
        tm2 = _make_team_member(project, agent2, role="内容策划")

        split_result = {
            "departments": [
                {
                    "name": "代码部",
                    "description": "负责前端开发",
                    "requirement_ids": [req1.id],
                    "member_roles": ["前端工程师"],
                    "agent_ids": [agent1.agent_no],
                },
                {
                    "name": "内容部",
                    "description": "负责内容创作",
                    "requirement_ids": [req2.id],
                    "member_roles": ["内容策划"],
                    "agent_ids": [agent2.agent_no],
                },
            ],
            "cross_domain_deps": [],
        }

        created = persist_departments(project, split_result)

        # 2 departments created
        self.assertEqual(len(created), 2)
        self.assertEqual(Department.objects.filter(project=project).count(), 2)

        # Requirements linked correctly via M2M
        dept_code = Department.objects.get(project=project, name="代码部")
        dept_content = Department.objects.get(project=project, name="内容部")

        self.assertIn(req1, dept_code.requirements.all())
        self.assertNotIn(req2, dept_code.requirements.all())

        self.assertIn(req2, dept_content.requirements.all())
        self.assertNotIn(req1, dept_content.requirements.all())

        # Team members linked to correct departments
        tm1.refresh_from_db()
        tm2.refresh_from_db()
        self.assertEqual(tm1.department, dept_code)
        self.assertEqual(tm2.department, dept_content)

    def test_persist_departments_agent_id_by_str_pk(self):
        """agent_ids can also be str(agent.id) instead of agent_no."""
        project = _make_project("P2")
        conv = _make_conversation()
        req1 = _make_requirement(conv, "Setup CI pipeline")

        agent1 = _make_agent("AGT-201")
        tm1 = _make_team_member(project, agent1, role="DevOps")

        split_result = {
            "departments": [
                {
                    "name": "运维部",
                    "description": "CI/CD 运维",
                    "requirement_ids": [req1.id],
                    "member_roles": ["DevOps"],
                    "agent_ids": [str(agent1.id)],  # Use str(pk) instead of agent_no
                },
            ],
            "cross_domain_deps": [],
        }

        created = persist_departments(project, split_result)

        self.assertEqual(len(created), 1)
        tm1.refresh_from_db()
        dept = Department.objects.get(project=project, name="运维部")
        self.assertEqual(tm1.department, dept)


class TestPersistClearsExistingDepartments(TestCase):
    """test_persist_clears_existing_departments: old dept gone, new one exists."""

    def test_persist_clears_existing_departments(self):
        project = _make_project("P3")

        # Create a pre-existing department
        old_dept = Department.objects.create(project=project, name="旧部门", description="旧的")
        old_dept_id = old_dept.id

        conv = _make_conversation()
        req1 = _make_requirement(conv, "New requirement")

        split_result = {
            "departments": [
                {
                    "name": "新部门",
                    "description": "新的部门",
                    "requirement_ids": [req1.id],
                    "member_roles": [],
                    "agent_ids": [],
                },
            ],
            "cross_domain_deps": [],
        }

        created = persist_departments(project, split_result)

        # Old department should be gone
        self.assertFalse(Department.objects.filter(id=old_dept_id).exists())

        # New department should exist
        self.assertEqual(len(created), 1)
        self.assertTrue(Department.objects.filter(project=project, name="新部门").exists())
        self.assertFalse(Department.objects.filter(project=project, name="旧部门").exists())

    def test_persist_empty_departments(self):
        """Empty departments list clears all existing departments."""
        project = _make_project("P4")
        Department.objects.create(project=project, name="存在的部门")

        split_result = {"departments": [], "cross_domain_deps": []}
        created = persist_departments(project, split_result)

        self.assertEqual(created, [])
        self.assertEqual(Department.objects.filter(project=project).count(), 0)

    def test_persist_preserves_description(self):
        """Description field is correctly stored."""
        project = _make_project("P5")
        conv = _make_conversation()
        req1 = _make_requirement(conv, "Analyse data")

        split_result = {
            "departments": [
                {
                    "name": "数据部",
                    "description": "负责数据分析与可视化",
                    "requirement_ids": [req1.id],
                    "member_roles": [],
                    "agent_ids": [],
                },
            ],
            "cross_domain_deps": [],
        }

        created = persist_departments(project, split_result)
        self.assertEqual(created[0].description, "负责数据分析与可视化")

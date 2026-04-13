"""Tests for the Department model and related TeamMember fields."""

import django
import os
import sys

# Ensure backend is on path and Django settings are configured
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "backend.settings_test")
django.setup()

from django.test import TestCase

from api.models import Agent, Conversation, Department, Project, Requirement, TeamMember


def _make_project(name="Test Project"):
    """Helper: create a minimal Project."""
    return Project.objects.create(name=name)


def _make_conversation(project=None):
    """Helper: create a minimal Conversation."""
    return Conversation.objects.create()


def _make_requirement(conversation):
    """Helper: create a minimal Requirement."""
    return Requirement.objects.create(
        conversation=conversation,
        content="Build video showcase page",
    )


def _make_agent(agent_no="AGT-001"):
    """Helper: create a minimal Agent."""
    return Agent.objects.create(agent_no=agent_no, name=agent_no)


class TestCreateDepartment(TestCase):
    """test_create_department: create dept with project FK."""

    def test_create_department(self):
        project = _make_project()
        dept = Department.objects.create(project=project, name="代码部")
        self.assertEqual(dept.project, project)
        self.assertEqual(dept.name, "代码部")
        self.assertEqual(dept.description, "")
        self.assertIsNotNone(dept.created_at)

    def test_str_representation(self):
        project = _make_project()
        dept = Department.objects.create(project=project, name="内容部")
        self.assertEqual(str(dept), f"{project.id}:内容部")

    def test_unique_together_constraint(self):
        """Same project cannot have two departments with the same name."""
        from django.db import IntegrityError

        project = _make_project()
        Department.objects.create(project=project, name="代码部")
        with self.assertRaises(IntegrityError):
            Department.objects.create(project=project, name="代码部")


class TestDepartmentRequirementsM2M(TestCase):
    """test_department_requirements_m2m: M2M with Requirement."""

    def test_department_requirements_m2m(self):
        project = _make_project()
        conv = _make_conversation()
        req1 = _make_requirement(conv)
        req2 = _make_requirement(conv)

        dept = Department.objects.create(project=project, name="代码部")
        dept.requirements.set([req1, req2])

        self.assertEqual(dept.requirements.count(), 2)
        self.assertIn(req1, dept.requirements.all())
        self.assertIn(req2, dept.requirements.all())


class TestRequirementInMultipleDepartments(TestCase):
    """test_requirement_in_multiple_departments: same req in 2 depts."""

    def test_requirement_in_multiple_departments(self):
        project = _make_project()
        conv = _make_conversation()
        req = _make_requirement(conv)

        dept_code = Department.objects.create(project=project, name="代码部")
        dept_content = Department.objects.create(project=project, name="内容部")

        dept_code.requirements.add(req)
        dept_content.requirements.add(req)

        # Requirement belongs to both departments via reverse relation
        self.assertEqual(req.departments.count(), 2)
        self.assertIn(dept_code, req.departments.all())
        self.assertIn(dept_content, req.departments.all())


class TestTeamMemberDepartmentFK(TestCase):
    """test_team_member_department_fk: TeamMember.department FK."""

    def test_team_member_department_fk(self):
        project = _make_project()
        agent = _make_agent("AGT-010")
        dept = Department.objects.create(project=project, name="代码部")

        member = TeamMember.objects.create(
            project=project,
            agent=agent,
            department=dept,
        )
        self.assertEqual(member.department, dept)
        self.assertIn(member, dept.members.all())

    def test_team_member_department_nullable(self):
        """Existing members without a department should be allowed (null)."""
        project = _make_project()
        agent = _make_agent("AGT-020")
        member = TeamMember.objects.create(project=project, agent=agent)
        self.assertIsNone(member.department)


class TestTeamMemberDeptManagerFlag(TestCase):
    """test_team_member_dept_manager_flag: is_dept_manager boolean."""

    def test_team_member_dept_manager_flag(self):
        project = _make_project()
        agent = _make_agent("AGT-030")
        dept = Department.objects.create(project=project, name="代码部")

        manager = TeamMember.objects.create(
            project=project,
            agent=agent,
            department=dept,
            is_dept_manager=True,
        )
        self.assertTrue(manager.is_dept_manager)

    def test_is_dept_manager_default_false(self):
        project = _make_project()
        agent = _make_agent("AGT-031")
        member = TeamMember.objects.create(project=project, agent=agent)
        self.assertFalse(member.is_dept_manager)


class TestTeamMemberQAFlag(TestCase):
    """test_team_member_qa_flag: is_qa boolean."""

    def test_team_member_qa_flag(self):
        project = _make_project()
        agent = _make_agent("AGT-040")
        dept = Department.objects.create(project=project, name="QA部")

        qa_member = TeamMember.objects.create(
            project=project,
            agent=agent,
            department=dept,
            is_qa=True,
        )
        self.assertTrue(qa_member.is_qa)

    def test_is_qa_default_false(self):
        project = _make_project()
        agent = _make_agent("AGT-041")
        member = TeamMember.objects.create(project=project, agent=agent)
        self.assertFalse(member.is_qa)


class TestDepartmentCascadeDelete(TestCase):
    """test_department_cascade_delete: delete project cascades to dept."""

    def test_department_cascade_delete(self):
        project = _make_project()
        dept = Department.objects.create(project=project, name="代码部")
        dept_id = dept.id

        project.delete()

        with self.assertRaises(Department.DoesNotExist):
            Department.objects.get(id=dept_id)

    def test_member_department_set_null_on_dept_delete(self):
        """Deleting a department sets TeamMember.department to NULL (SET_NULL)."""
        project = _make_project()
        agent = _make_agent("AGT-050")
        dept = Department.objects.create(project=project, name="代码部")
        member = TeamMember.objects.create(
            project=project, agent=agent, department=dept
        )

        dept.delete()
        member.refresh_from_db()
        self.assertIsNone(member.department)

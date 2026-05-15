"""Tests for the R4 lookup_skills tool helper (P-G.5).

The orchestrator must:
1. Define a `lookup_skills` tool alongside `submit_plan`
2. Multi-turn loop: handle lookup_skills tool calls by hitting catalog,
   appending results, continuing until LLM calls submit_plan or limit hit
3. Cap iterations at 10 (P5 decision)
4. Cap each lookup result at 50 items (P4 decision)
"""

from unittest.mock import MagicMock


def test_run_lookup_skills_executes_catalog_query():
    """Helper makes HTTP request via api_client and returns top 50 items."""
    from orchestration.container_orchestrator import _run_lookup_skills

    api_client = MagicMock()
    api_client.get.return_value = {
        'results': [
            {'name': 'django-orm-basics', 'description_short': 'Django ORM'},
            {'name': 'python-rest', 'description_short': 'REST patterns'},
        ],
        'count': 2,
    }
    items = _run_lookup_skills(api_client=api_client, query='django')
    assert len(items) == 2
    assert items[0]['name'] == 'django-orm-basics'
    # Verify the URL passed search and page_size limit.
    call_path = api_client.get.call_args.args[0]
    assert 'search=django' in call_path
    assert 'page_size=50' in call_path


def test_run_lookup_skills_caps_at_50_items():
    """P4: lookup never returns more than 50 items even if backend doesn't paginate."""
    from orchestration.container_orchestrator import _run_lookup_skills
    api_client = MagicMock()
    api_client.get.return_value = {
        'results': [{'name': f'skill-{i}', 'description_short': f'S{i}'} for i in range(100)],
        'count': 100,
    }
    items = _run_lookup_skills(api_client=api_client, query='')
    assert len(items) == 50


def test_run_lookup_skills_tolerates_list_response_shape():
    """If backend ever returns bare list (no pagination), the helper still works."""
    from orchestration.container_orchestrator import _run_lookup_skills
    api_client = MagicMock()
    api_client.get.return_value = [
        {'name': 'a', 'description_short': 'A'},
        {'name': 'b', 'description_short': 'B'},
    ]
    items = _run_lookup_skills(api_client=api_client, query='')
    assert len(items) == 2

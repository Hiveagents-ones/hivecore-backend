# Agent Templates

Each template defines a CLAUDE.md work specification for a category of agents.
Templates are static (define work mode), skills are dynamic (injected per project).

## Template Selection

Templates are assigned during team formation, not during consensus.
Each agent in the registry has a `template` field.

## Files

- `code_backend.py` - Backend development (API, DB, server logic)
- `code_frontend.py` - Frontend development (framework, components, routing)
- `design.py` - Visual design (styles, animations, responsive, on existing code)
- `research.py` - Research and documentation
- `_base.py` - Shared sections (network, git rules, reflection, skills workflow)

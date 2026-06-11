# Skill Bundle Mount + Invocation Tracking Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Make staging round really mount skill bundles to `/home/node/.claude/skills/<name>/` and accurately count agent invocations via Stop hook → backend endpoint.

**Architecture:** Backend signs OSS pre-signed URLs and injects them via `SKILL_BUNDLES_JSON` env; sidecar bootstrap (`deploy/agent/start.sh`) fetches and extracts bundles before `a2a_serve.py` starts; Claude Stop hook parses transcript, grep-matches skill names, POSTs counts to a token-authed backend endpoint that accumulates into `SkillAdoptionRecord.invocation_count`.

**Tech Stack:** Python 3.11 / Django 4.x / DRF / Celery / bash / Alibaba Cloud OSS STS / Claude Code hook protocol

**Source spec:** `docs/superpowers/specs/2026-05-18-skill-bundle-mount-and-invocation-tracking-design.md`

**Workspace:** `/Users/prayer/yiju/yisui-staging/` (branch `beta` for `backend/` and `deploy/`)

---

## Revision (post-T1 preflight, 2026-05-18)

T1 preflight and a follow-up architecture audit uncovered that **the skill bundle mount half of this plan is already implemented** and the architecture in the original Goal/Architecture lines above is **wrong about where the mount happens**.

### What the original plan assumed (wrong)

Backend `tasks.py` `_build_agent_launch_env` → injects `SKILL_BUNDLES_JSON` env (pre-signed URLs) at ECI launch time → sidecar `deploy/agent/start.sh` bootstrap → curl + tar -xzf to `/home/node/.claude/skills/`.

### Why it's wrong

The ECI ContainerGroup launches orchestrator + N agent containers **simultaneously**. At launch time, **no one knows which skills each agent will use** — skills are decided inside the orchestrator container, at runtime, by `_run_consensus` → `_split_skill_sources`. So an env-time payload is impossible: the data simply doesn't exist yet at that point in the lifecycle.

### What actually already exists

The orchestrator container is a full Django process (loads `backend/orchestration/*`). After consensus fills `_approved_skills`, it ALREADY calls `prepare_agent_home(dynamic_skills=list(self._approved_skills))` at `container_orchestrator.py:10044-10075`, which in turn calls `install_skill_bundle(name, dest_dir, tier='production')` — which downloads from OSS via `cloud_storage.download_object(rel.oss_key)` and extracts via `tarfile.extractall(filter='data')` into `/workspace/_agent-homes/{agent_id}/skills/<name>/`. The agent container sees the same path as `/home/node/.claude/skills/<name>/`. Claude CLI re-scans the skills dir on every spawn, so the next A2A task automatically picks up the new skills.

This pipeline was completed in earlier P-G.2/P-G.5 work. It just hasn't been exercised end-to-end on staging because every test round so far either (a) hit `_approved_skills = {}` (no catalog skills, all-create + create crash) or (b) ran on an old beta bundle. There is no missing wire.

### Revised task set

| Plan task | Status | Reason |
|---|---|---|
| T1 Preflight | ✅ done | Notes at `runbooks/skill-mount-preflight-notes.md` |
| T2 Extract OSS signing helper | ✅ done | `1152587c`. Still useful — `CODE_BUNDLE_URL` path benefits, future helpers can reuse. |
| **T3 Backend `SKILL_BUNDLES_JSON` env injection** | ❌ **DELETED** | Mount happens inside orchestrator at runtime, not via env. The whole task is moot. |
| T4 HMAC token auth | ✅ keep | Stop hook authn |
| T5 `POST /api/v1/skill-invocations/` | ✅ keep | Stop hook callback |
| T6 Placeholder semantic + unique_together | ✅ keep | Adoption count integrity |
| **T7 Mint token in `_build_agent_launch_env`** | ⚠️ **REPLACED** by T7' below |
| **T8 Sidecar `fetch_skill_bundles` bash** | ❌ **DELETED** | Mount path is in-process Python, not bash. |
| T9 Stop hook + transcript parser | ⚠️ **modified** | Reads meta from `~/.claude/skill_invocation_meta.json` (file), not from env. |
| T10 Register Stop hook | ✅ keep | Same as before. |
| T11 Image rebuild | ✅ keep, smaller diff | Only Stop hook + meta-file writer changes are deploy-side. |
| T12 Staging deploy | ✅ keep | |
| T13 E2E verify | ✅ keep | Use catalog-hit prompt so `_approved_skills` is non-empty. |

### NEW Task 7' — Orchestrator runtime writes `skill_invocation_meta.json`

Replaces original T7.

**Files:**
- Modify: `backend/orchestration/container_orchestrator.py` around line 10075 (after `prepare_agent_home` loop completes, inside the same `if self._approved_skills:` block)
- Modify: `backend/orchestration/agent_home_preparer.py` OR add a small sibling helper for the meta-file write (keep `prepare_agent_home` focused on skills)

**Behavior:**

After installing skills into agent home, for each agent write `/workspace/_agent-homes/{agent_id}/skill_invocation_meta.json` containing:

```json
{
  "token": "<HMAC-signed token from T4 mint_token>",
  "url": "<backend public URL>/api/v1/skill-invocations/",
  "project_id": "<self.config['project_id']>",
  "round_seq": "<current round seq>",
  "agent_id": "<agent_runtime_id>",
  "skill_names": ["django-orm-basics", ...]  // from self._approved_skills
}
```

Token is minted per-agent (project_id + round_seq + agent_runtime_id scope). TTL ≥ round lifetime (2h is fine). Backend URL comes from `BACKEND_PUBLIC_URL` env or hardcoded staging fallback.

This meta file replaces both:
- The 4 env vars (`BACKEND_SKILL_INVOCATION_TOKEN`, `BACKEND_SKILL_INVOCATION_URL`, `PROJECT_ID`, `ROUND_SEQ`) that the original T7 wanted to inject at ECI launch.
- The `AGENT_SKILLS_JSON` env that T9 was going to read.

The agent's Stop hook will read this file from `/home/node/.claude/skill_invocation_meta.json`.

### Task 9 revision summary

- Read `transcript_path` from hook stdin (unchanged).
- Read `/home/node/.claude/skill_invocation_meta.json` for `{token, url, project_id, round_seq, agent_id, skill_names}` — NOT env vars.
- Everything else (transcript scan, count assistant occurrences, POST) is the same.
- Hook still uses `_report_skill_usage.py` Python parser as planned.

### Net effect on workload

- 2 tasks deleted (T3, T8 — pure savings, no longer have to write or test)
- 1 task replaced (T7 → T7', shorter; Python in-process vs bash + env wiring)
- 1 task modified (T9 — reads file instead of env, ~5 LoC difference)
- Plan steps & exact code in T1, T2, T4, T5, T6, T10, T11, T12, T13 unchanged. The exact text for those tasks below is still valid.

---

## Second Revision (post-T10 implementation, 2026-05-18)

After T10 landed, the user pushed back: **must not affect existing flow**. T10's `start.sh` edit changes a load-bearing file in the running orchestrator image; even with smoke tests passing, a real-ECI regression would block every round. The plan didn't price this risk in.

### Decision

**Revert T10. Skip T11. Reduce T12 scope. Adjust T13 acceptance criteria.**

### Revised task set (final)

| Task | Status | Notes |
|---|---|---|
| T1–T9 | ✅ done | All landed and reviewed |
| **T10 Stop-hook registration** | ❌ **REVERTED** (`git revert fd397b1` → `691a94a`) | Touching `start.sh` requires image rebuild. Deferred. |
| **T11 Image rebuild** | ❌ **DELETED** | Image stays at current beta tag. |
| **T12 Staging deploy** | ⚠️ **REDUCED** | Only `staging-services.sh deploy` (backend `git pull beta` + migrate + restart). No image bump. |
| **T13 E2E verify** | ⚠️ **REDUCED SCOPE** | Verify only: (a) `prepare_agent_home` actually installs skill bundles into per-agent home volume, (b) `SkillAdoptionRecord` rows written with `invocation_count=0` placeholder, (c) `skill_invocation_meta.json` is written to agent home. Skip: verifying Stop hook fires and `invocation_count` > 0 (the hook is on disk but unregistered, so this is expected to be 0). |

### Why this is OK

- The "skill bundle really mounts to agent" half of the work was ALREADY implemented before this plan (see first revision section). The plan effectively verifies that.
- Backend invocation endpoint + auth + token mint + meta file write all land — they just sit idle until a future image rebuild registers the Stop hook.
- The T9 hook files DO ship into the container (they ride `code-bundle` via `agent-config/hooks/`), they're just not referenced by `settings.json`. A future image bump + 3-line `start.sh` change activates them. Zero new work to "turn it on later".
- T2, T4, T5, T6, T7' provide future-ready scaffolding with no production effect when unused. T6 is the only change visible without the Stop hook: `SkillAdoptionRecord.invocation_count` now starts at 0 instead of 1. Downstream (e.g. dashboard) querying for `invocation_count > 0` will see different numbers — flag during T13.

### Sequence ahead

1. T12 reduced: backend deploy only.
2. T13 reduced: 3 staging E2E checks, NOT invocation_count.

---

For the implementer of T7': write a small new helper next to `prepare_agent_home`. Suggested name `write_skill_invocation_meta`. Single responsibility, single file write, plus the mint_token call.

---

## Task 1: Pre-flight assumption verification

Spec §5 makes 3 assumptions that, if wrong, invalidate later tasks. Verify them all at once before any code change. **No code commit in this task** — just record findings in `docs/superpowers/runbooks/skill-mount-preflight-notes.md`.

**Files:**
- Create: `backend/docs/superpowers/runbooks/skill-mount-preflight-notes.md` (one-shot note file, will be deleted at end of plan execution)

**Verification steps:**

- [ ] **Step 1: Verify `SkillAdoptionRecord` unique_together**

```bash
cd /Users/prayer/yiju/yisui-staging/backend
grep -nE "class SkillAdoptionRecord|unique_together|UniqueConstraint" execution/models.py | head -30
```

Expected: find class def + check whether `unique_together = ('project_id','round_seq','agent_id','skill_name')` exists. If absent → flag for Task 6 to add a migration.

- [ ] **Step 2: Verify skill bundle tar layout**

```bash
cd /Users/prayer/yiju/yisui-staging/backend
grep -nA 20 "def install_skill_bundle\|def pack_skill_bundle\|def build_skill_bundle" orchestration/composer/skill_registry.py
```

Expected: read pack logic to confirm `tar -czf ... <name>/` (creates `<name>/SKILL.md` inside) vs flat (`tar -czf ... ./SKILL.md`). Record finding — determines `--strip-components=<N>` in Task 7.

- [ ] **Step 3: Verify Claude Code hook registration mechanism**

```bash
grep -rnE "hooks|PostToolUse|PreToolUse|Stop" /Users/prayer/yiju/yisui-staging/deploy/orchestrator/agent-config/ 2>/dev/null
grep -rnE "log-mcp-result|hooks" /Users/prayer/yiju/yisui-staging/deploy/orchestrator/start.sh 2>/dev/null
ls /Users/prayer/yiju/yisui-staging/deploy/orchestrator/agent-config/
```

Expected: locate where `log-mcp-result.sh` gets registered. Likely candidates:
- `agent-config/settings.json` with `hooks.PostToolUse[].command`
- `agent-config/CLAUDE.md` referencing hook (unlikely)
- runtime-injected via `start.sh` writing to `~/.claude/settings.json`

Record exact file path + JSON structure so Task 9 can mirror the pattern.

- [ ] **Step 4: Record findings**

Write to `backend/docs/superpowers/runbooks/skill-mount-preflight-notes.md`:

```markdown
# Pre-flight Findings

## SkillAdoptionRecord unique_together
- Exists / Absent: <result>
- If absent: migration needed in Task 6

## Skill bundle tar layout
- `tar -czf` invocation pattern: <copy from skill_registry.py>
- `--strip-components` value for Task 7: <0 or 1>

## Hook registration
- Config file: <path>
- JSON structure example: <snippet>
- Stop hook supported by Claude Code version in use: <yes/no — check via `claude --version` in agent image>
```

- [ ] **Step 5: No commit** — these findings are notes, not code

---

## Task 2: Extract OSS pre-signed URL helper

The existing OSS signing helper for `CODE_BUNDLE_URL` is inlined in `tasks.py:1040-1061`. Extract it into a focused module so the new `SKILL_BUNDLES_JSON` path can reuse it.

**Files:**
- Create: `backend/orchestration/_oss_signing.py`
- Modify: `backend/orchestration/tasks.py:1040-1061` (replace inline impl with import)
- Test: `backend/tests/orchestration/test_oss_signing.py`

- [ ] **Step 1: Read current inline signing code**

```bash
sed -n '1030,1075p' /Users/prayer/yiju/yisui-staging/backend/orchestration/tasks.py
```

Expected output contains the current signing block. Read carefully so the extracted function has the exact same semantics (algorithm, expires, region/endpoint handling).

- [ ] **Step 2: Write failing test**

Create `backend/tests/orchestration/test_oss_signing.py`:

```python
"""Tests for the extracted OSS pre-signed GET URL helper."""
from unittest.mock import MagicMock, patch

import pytest


def test_sign_get_url_returns_https_url_with_signature():
    """Returned URL should be https, point at the configured bucket+endpoint, and include a signature query."""
    from orchestration._oss_signing import sign_get_url

    fake_bucket = MagicMock()
    fake_bucket.sign_url.return_value = (
        'https://test-hives.oss-cn-hangzhou.aliyuncs.com/skills/foo/v1.tar.gz'
        '?Expires=1700000000&OSSAccessKeyId=AKxxx&Signature=abc%3D'
    )
    with patch(
        'orchestration._oss_signing._get_oss_bucket',
        return_value=fake_bucket,
    ):
        url = sign_get_url('skills/foo/v1.tar.gz', expires_seconds=3600)

    assert url.startswith('https://')
    assert 'Signature=' in url
    assert 'OSSAccessKeyId=' in url
    fake_bucket.sign_url.assert_called_once()
    call_args = fake_bucket.sign_url.call_args
    assert call_args.args[0] == 'GET'
    assert call_args.args[1] == 'skills/foo/v1.tar.gz'
    assert call_args.args[2] == 3600


def test_sign_get_url_raises_on_empty_key():
    from orchestration._oss_signing import sign_get_url
    with pytest.raises(ValueError, match='oss_key'):
        sign_get_url('', expires_seconds=3600)
```

- [ ] **Step 3: Run test to verify it fails**

```bash
cd /Users/prayer/yiju/yisui-staging/backend
pytest tests/orchestration/test_oss_signing.py -v
```

Expected: FAIL with `ModuleNotFoundError: No module named 'orchestration._oss_signing'`.

- [ ] **Step 4: Implement helper**

Create `backend/orchestration/_oss_signing.py`:

```python
"""OSS pre-signed GET URL helper.

Extracted from ``orchestration.tasks`` so multiple env-injection paths
(``CODE_BUNDLE_URL``, ``SKILL_BUNDLES_JSON``) can share one signing
implementation.
"""
from __future__ import annotations

import os


def _get_oss_bucket():
    """Return a configured ``oss2.Bucket`` instance.

    Imported lazily so module import doesn't pay the cost when OSS
    isn't reachable (e.g. unit tests that don't touch the network).
    """
    import oss2  # type: ignore

    access_id = os.environ['OSS_ACCESS_KEY_ID']
    access_secret = os.environ['OSS_ACCESS_KEY_SECRET']
    endpoint = os.environ.get(
        'OSS_ENDPOINT', 'oss-cn-hangzhou.aliyuncs.com',
    )
    bucket_name = os.environ['OSS_BUCKET_NAME']
    auth = oss2.Auth(access_id, access_secret)
    return oss2.Bucket(auth, endpoint, bucket_name)


def sign_get_url(oss_key: str, *, expires_seconds: int = 3600) -> str:
    """Sign an OSS GET URL for ``oss_key`` valid for ``expires_seconds``.

    Args:
        oss_key (`str`):
            The OSS object key (e.g. ``skills/foo/v1.tar.gz``).
        expires_seconds (`int`):
            Validity window. Default 3600.

    Returns:
        `str`:
            An ``https://...`` URL with ``Expires`` + ``Signature``
            query parameters appended.
    """
    if not oss_key:
        raise ValueError('oss_key must be a non-empty string')
    bucket = _get_oss_bucket()
    return bucket.sign_url('GET', oss_key, expires_seconds)
```

- [ ] **Step 5: Run test to verify pass**

```bash
cd /Users/prayer/yiju/yisui-staging/backend
pytest tests/orchestration/test_oss_signing.py -v
```

Expected: PASS (2 passed).

- [ ] **Step 6: Replace inline signing in tasks.py**

Open `backend/orchestration/tasks.py`, locate the inline block (approx lines 1040-1061 — the block that produces `CODE_BUNDLE_URL`). Replace the body of the inline signing with:

```python
from orchestration._oss_signing import sign_get_url
code_bundle_url = sign_get_url(code_bundle_key, expires_seconds=3600)
```

Keep the surrounding logic that decides `code_bundle_key` and appends to `env_pairs` unchanged. Variable names in the surrounding code (`code_bundle_key`, `env_pairs`) come from the current file — do not invent new names.

- [ ] **Step 7: Run a broader test sweep to confirm nothing broke**

```bash
cd /Users/prayer/yiju/yisui-staging/backend
pytest tests/orchestration/ -v --ignore=tests/orchestration/__init__.py 2>&1 | tail -40
```

Expected: existing tests pass (or the same set of pre-existing failures — note them but they are not introduced by this task).

- [ ] **Step 8: Commit**

```bash
cd /Users/prayer/yiju/yisui-staging/backend
git add orchestration/_oss_signing.py tests/orchestration/test_oss_signing.py orchestration/tasks.py
git commit -m "refactor(orchestration): extract OSS pre-signed URL helper

Move inline CODE_BUNDLE_URL signing logic into orchestration/_oss_signing.py
so the upcoming SKILL_BUNDLES_JSON env injection can reuse it without
duplicating OSS auth handling."
```

---

## Task 3: Backend — inject `SKILL_BUNDLES_JSON` env

Currently `_build_agent_launch_env` populates `AGENT_SKILLS_JSON` (name list). Add a sibling `SKILL_BUNDLES_JSON` carrying `[{name, url, sha256}]`.

**Files:**
- Modify: `backend/orchestration/tasks.py` (function `_build_agent_launch_env`)
- Test: `backend/tests/orchestration/test_agent_launch_env_skills.py`

- [ ] **Step 1: Locate `_build_agent_launch_env`**

```bash
grep -n "def _build_agent_launch_env" /Users/prayer/yiju/yisui-staging/backend/orchestration/tasks.py
```

Expected: one line number. Open the file around that line and read the function in full (typically 80-100 lines based on explore notes at 1015-1094).

Also locate the AGENT_SKILLS_JSON construction site inside that function:

```bash
grep -n "AGENT_SKILLS_JSON" /Users/prayer/yiju/yisui-staging/backend/orchestration/tasks.py
```

- [ ] **Step 2: Write failing test**

Create `backend/tests/orchestration/test_agent_launch_env_skills.py`:

```python
"""Test that _build_agent_launch_env emits SKILL_BUNDLES_JSON alongside
AGENT_SKILLS_JSON when skills are requested."""
import json
from unittest.mock import patch

import pytest


@pytest.mark.django_db
def test_build_agent_launch_env_emits_skill_bundles_json():
    """When agent_skills contains a skill that matches a current SkillRelease,
    SKILL_BUNDLES_JSON should appear in env with a signed URL."""
    from execution.models import SkillRelease
    from orchestration.tasks import _build_agent_launch_env

    SkillRelease.objects.create(
        name='probe-skill', version='v1',
        oss_key='skills/probe-skill/v1.tar.gz',
        sha256='deadbeef' * 8,
        hivecore_type='knowledge', hivecore_tier='workshop',
        is_current=True, is_public=True, tier='production',
    )

    with patch(
        'orchestration._oss_signing.sign_get_url',
        return_value='https://test-hives.oss/probe?Signature=xxx',
    ):
        env_pairs = _build_agent_launch_env(
            agent_id='agent-1',
            agent_role='backend',
            agent_template='backend',
            agent_persona='',
            agent_skills=['probe-skill'],
            a2a_port=18080,
            workspace_dir='/workspace/agent-1',
            project_id='proj-1',
            round_seq=1,
        )

    env_dict = dict(env_pairs)
    assert 'SKILL_BUNDLES_JSON' in env_dict
    bundles = json.loads(env_dict['SKILL_BUNDLES_JSON'])
    assert len(bundles) == 1
    assert bundles[0]['name'] == 'probe-skill'
    assert bundles[0]['url'].startswith('https://')
    assert bundles[0]['sha256'] == 'deadbeef' * 8


@pytest.mark.django_db
def test_build_agent_launch_env_skips_unknown_skill_name():
    """A skill name that has no current SkillRelease row should be silently
    skipped (not raise). Bundles list ends up empty."""
    from orchestration.tasks import _build_agent_launch_env

    env_pairs = _build_agent_launch_env(
        agent_id='agent-1',
        agent_role='backend',
        agent_template='backend',
        agent_persona='',
        agent_skills=['no-such-skill'],
        a2a_port=18080,
        workspace_dir='/workspace/agent-1',
        project_id='proj-1',
        round_seq=1,
    )

    env_dict = dict(env_pairs)
    assert env_dict.get('SKILL_BUNDLES_JSON', '[]') == '[]'
```

> If the signature of `_build_agent_launch_env` does not accept the kwargs above, adjust the test to call it the way it is actually called in `tasks.py`. The point of the test is the env_pairs content, not the call signature.

- [ ] **Step 3: Run test to verify it fails**

```bash
cd /Users/prayer/yiju/yisui-staging/backend
pytest tests/orchestration/test_agent_launch_env_skills.py -v
```

Expected: FAIL with `assert 'SKILL_BUNDLES_JSON' in env_dict` (key not present).

- [ ] **Step 4: Implement SKILL_BUNDLES_JSON injection**

Edit `backend/orchestration/tasks.py` inside `_build_agent_launch_env`. After the existing `AGENT_SKILLS_JSON` append, add:

```python
# Build SKILL_BUNDLES_JSON — pre-signed OSS URLs for each skill name so
# the sidecar can fetch+mount them under /home/node/.claude/skills/.
try:
    from execution.models import SkillRelease
    from orchestration._oss_signing import sign_get_url
    bundles = []
    for _name in (agent_skills or []):
        _rel = SkillRelease.objects.filter(
            name=_name, is_current=True,
        ).first()
        if _rel is None:
            continue
        try:
            _url = sign_get_url(_rel.oss_key, expires_seconds=3600)
        except Exception:  # noqa: BLE001 — signing failure shouldn't fail the round
            continue
        bundles.append({
            'name': _rel.name,
            'url': _url,
            'sha256': _rel.sha256 or '',
        })
    env_pairs.append(('SKILL_BUNDLES_JSON', json.dumps(bundles)))
except Exception:  # noqa: BLE001
    # Defensive — never let skill bundle wiring fail agent launch.
    env_pairs.append(('SKILL_BUNDLES_JSON', '[]'))
```

> Verify `json` is already imported at file top. If not, add `import json` to the imports.
>
> Verify `agent_skills` is the actual parameter name. If the existing function uses a different name (e.g. `skill_names`, `skills`), use that name.

- [ ] **Step 5: Run test to verify it passes**

```bash
cd /Users/prayer/yiju/yisui-staging/backend
pytest tests/orchestration/test_agent_launch_env_skills.py -v
```

Expected: PASS (2 passed).

- [ ] **Step 6: Commit**

```bash
cd /Users/prayer/yiju/yisui-staging/backend
git add orchestration/tasks.py tests/orchestration/test_agent_launch_env_skills.py
git commit -m "feat(orchestration): inject SKILL_BUNDLES_JSON env for sidecar mount

Sidecar bootstrap will fetch each pre-signed URL and extract under
/home/node/.claude/skills/<name>/. Empty list on signing failure or
unknown skill name — never aborts agent launch."
```

---

## Task 4: Backend — one-shot token authentication for hook callback

The Stop hook running inside the agent container needs a credential to authenticate against the new endpoint. Reuse the existing `CODE_BUNDLE` one-shot token pattern. If no shared module exists, build one focused on skill invocation auth.

**Files:**
- Create: `backend/api/_skill_invocation_auth.py`
- Test: `backend/tests/api/test_skill_invocation_auth.py`

- [ ] **Step 1: Verify whether a generic one-shot token helper already exists**

```bash
grep -rn "one_shot_token\|OneShotToken\|mint_one_shot" /Users/prayer/yiju/yisui-staging/backend/ --include="*.py" | head -20
```

If any match is a usable generic helper (e.g. accepts a subject/scope and returns a bearer + verifier), reuse it and skip Step 2/3 of this task — just import it from the appropriate module in Task 5 / 7. Otherwise proceed with the dedicated module below.

- [ ] **Step 2: Write failing test**

Create `backend/tests/api/test_skill_invocation_auth.py`:

```python
"""Tests for skill-invocation one-shot token mint + verify."""
import time

import pytest
from rest_framework.test import APIRequestFactory


@pytest.mark.django_db
def test_mint_and_verify_roundtrip():
    """A freshly minted token must verify, and the verified payload must
    match the scope it was minted with."""
    from api._skill_invocation_auth import mint_token, verify_token

    token = mint_token(
        project_id='proj-1',
        round_seq=42,
        agent_id='agent-1',
        ttl_seconds=600,
    )

    payload = verify_token(token)
    assert payload['project_id'] == 'proj-1'
    assert payload['round_seq'] == 42
    assert payload['agent_id'] == 'agent-1'


@pytest.mark.django_db
def test_verify_rejects_tampered_token():
    from api._skill_invocation_auth import mint_token, verify_token, TokenInvalid

    token = mint_token(
        project_id='proj-1',
        round_seq=42,
        agent_id='agent-1',
        ttl_seconds=600,
    )
    tampered = token[:-4] + 'AAAA'
    with pytest.raises(TokenInvalid):
        verify_token(tampered)


@pytest.mark.django_db
def test_verify_rejects_expired_token():
    from api._skill_invocation_auth import mint_token, verify_token, TokenInvalid

    token = mint_token(
        project_id='proj-1',
        round_seq=42,
        agent_id='agent-1',
        ttl_seconds=1,
    )
    time.sleep(2)
    with pytest.raises(TokenInvalid):
        verify_token(token)
```

- [ ] **Step 3: Run test to verify it fails**

```bash
cd /Users/prayer/yiju/yisui-staging/backend
pytest tests/api/test_skill_invocation_auth.py -v
```

Expected: FAIL with `ModuleNotFoundError: No module named 'api._skill_invocation_auth'`.

- [ ] **Step 4: Implement token helper**

Create `backend/api/_skill_invocation_auth.py`:

```python
"""HMAC-signed one-shot token for sidecar → backend skill-invocation POSTs.

The Stop hook running inside the agent ECI container holds this token
in the env ``BACKEND_SKILL_INVOCATION_TOKEN``. It carries the scope
(``project_id``, ``round_seq``, ``agent_id``) it is allowed to write
for, signed with the Django ``SECRET_KEY``. Tokens expire after
``ttl_seconds`` from mint time.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time
from typing import Any

from django.conf import settings


class TokenInvalid(Exception):
    """Raised when ``verify_token`` rejects a token."""


def mint_token(
    *,
    project_id: str,
    round_seq: int,
    agent_id: str,
    ttl_seconds: int,
) -> str:
    """Mint a signed token bound to ``(project_id, round_seq, agent_id)``.

    Args:
        project_id (`str`):
            HiveCore project this round belongs to.
        round_seq (`int`):
            Round sequence within the project.
        agent_id (`str`):
            Agent ID the token is bound to.
        ttl_seconds (`int`):
            Token validity window.

    Returns:
        `str`:
            ``base64url(payload).base64url(signature)`` — opaque bearer.
    """
    payload = {
        'project_id': str(project_id),
        'round_seq': int(round_seq),
        'agent_id': str(agent_id),
        'exp': int(time.time()) + int(ttl_seconds),
    }
    payload_bytes = json.dumps(payload, sort_keys=True).encode('utf-8')
    sig = hmac.new(
        settings.SECRET_KEY.encode('utf-8'),
        payload_bytes,
        hashlib.sha256,
    ).digest()
    return (
        base64.urlsafe_b64encode(payload_bytes).rstrip(b'=').decode('ascii')
        + '.'
        + base64.urlsafe_b64encode(sig).rstrip(b'=').decode('ascii')
    )


def verify_token(token: str) -> dict[str, Any]:
    """Decode and verify a token minted by ``mint_token``.

    Args:
        token (`str`):
            Opaque bearer.

    Returns:
        `dict`:
            ``{project_id, round_seq, agent_id, exp}`` on success.

    Raises:
        TokenInvalid:
            Bad shape, bad signature, or expired.
    """
    try:
        payload_b64, sig_b64 = token.split('.', 1)
    except ValueError as exc:
        raise TokenInvalid('malformed token') from exc

    def _pad(s: str) -> bytes:
        return (s + '=' * (-len(s) % 4)).encode('ascii')

    try:
        payload_bytes = base64.urlsafe_b64decode(_pad(payload_b64))
        sig = base64.urlsafe_b64decode(_pad(sig_b64))
    except Exception as exc:  # noqa: BLE001
        raise TokenInvalid('base64 decode failed') from exc

    expected_sig = hmac.new(
        settings.SECRET_KEY.encode('utf-8'),
        payload_bytes,
        hashlib.sha256,
    ).digest()
    if not hmac.compare_digest(sig, expected_sig):
        raise TokenInvalid('signature mismatch')

    try:
        payload = json.loads(payload_bytes.decode('utf-8'))
    except Exception as exc:  # noqa: BLE001
        raise TokenInvalid('payload not JSON') from exc

    exp = int(payload.get('exp', 0))
    if exp < int(time.time()):
        raise TokenInvalid('expired')
    return payload
```

- [ ] **Step 5: Run test to verify pass**

```bash
cd /Users/prayer/yiju/yisui-staging/backend
pytest tests/api/test_skill_invocation_auth.py -v
```

Expected: PASS (3 passed).

- [ ] **Step 6: Commit**

```bash
cd /Users/prayer/yiju/yisui-staging/backend
git add api/_skill_invocation_auth.py tests/api/test_skill_invocation_auth.py
git commit -m "feat(api): one-shot token for sidecar skill-invocation reporting

HMAC-signed bearer carrying (project_id, round_seq, agent_id) scope and
exp timestamp. The Stop hook inside the agent container holds it in env
and presents on POST to /api/v1/skill-invocations/."
```

---

## Task 5: Backend — `POST /api/v1/skill-invocations/` endpoint

**Files:**
- Create: `backend/api/views_skill_invocations.py`
- Modify: `backend/api/urls.py` (route registration)
- Test: `backend/tests/api/test_skill_invocations.py`

- [ ] **Step 1: Write failing test**

Create `backend/tests/api/test_skill_invocations.py`:

```python
"""Tests for POST /api/v1/skill-invocations/ — sidecar Stop hook callback."""
import pytest
from django.urls import reverse
from rest_framework.test import APIClient


@pytest.fixture
def issued_token():
    from api._skill_invocation_auth import mint_token
    return mint_token(
        project_id='proj-1', round_seq=1,
        agent_id='agent-1', ttl_seconds=600,
    )


@pytest.mark.django_db
def test_post_creates_adoption_records_with_invocation_counts(issued_token):
    """A POST with valid token and a counts dict must upsert
    SkillAdoptionRecord rows with invocation_count = the posted value."""
    from execution.models import SkillAdoptionRecord
    client = APIClient()
    resp = client.post(
        '/api/v1/skill-invocations/',
        data={
            'agent_id': 'agent-1',
            'round_seq': 1,
            'project_id': 'proj-1',
            'skill_invocations': {'django-orm-basics': 3, 'rest-best-practices': 1},
        },
        format='json',
        HTTP_AUTHORIZATION=f'Bearer {issued_token}',
    )
    assert resp.status_code == 200
    assert resp.json() == {'updated': 2}

    rec = SkillAdoptionRecord.objects.get(
        project_id='proj-1', round_seq=1,
        agent_id='agent-1', skill_name='django-orm-basics',
    )
    assert rec.invocation_count == 3


@pytest.mark.django_db
def test_post_accumulates_on_second_call(issued_token):
    """If a record already exists with count=N, second POST adds, not replaces."""
    from execution.models import SkillAdoptionRecord
    SkillAdoptionRecord.objects.create(
        project_id='proj-1', round_seq=1,
        agent_id='agent-1', skill_name='django-orm-basics',
        invocation_count=2, was_helpful=False,
    )
    client = APIClient()
    resp = client.post(
        '/api/v1/skill-invocations/',
        data={
            'agent_id': 'agent-1',
            'round_seq': 1,
            'project_id': 'proj-1',
            'skill_invocations': {'django-orm-basics': 5},
        },
        format='json',
        HTTP_AUTHORIZATION=f'Bearer {issued_token}',
    )
    assert resp.status_code == 200
    rec = SkillAdoptionRecord.objects.get(skill_name='django-orm-basics')
    assert rec.invocation_count == 7  # 2 + 5


@pytest.mark.django_db
def test_post_rejects_missing_token():
    client = APIClient()
    resp = client.post(
        '/api/v1/skill-invocations/',
        data={'agent_id': 'a', 'round_seq': 1, 'project_id': 'p', 'skill_invocations': {}},
        format='json',
    )
    assert resp.status_code in (401, 403)


@pytest.mark.django_db
def test_post_rejects_scope_mismatch(issued_token):
    """Token bound to (proj-1, round 1, agent-1) but body says agent-2 → reject."""
    client = APIClient()
    resp = client.post(
        '/api/v1/skill-invocations/',
        data={
            'agent_id': 'agent-2',  # mismatch
            'round_seq': 1,
            'project_id': 'proj-1',
            'skill_invocations': {'x': 1},
        },
        format='json',
        HTTP_AUTHORIZATION=f'Bearer {issued_token}',
    )
    assert resp.status_code == 403
```

- [ ] **Step 2: Run test to verify it fails**

```bash
cd /Users/prayer/yiju/yisui-staging/backend
pytest tests/api/test_skill_invocations.py -v
```

Expected: FAIL — likely 404 because the URL is not yet registered.

- [ ] **Step 3: Implement view**

Create `backend/api/views_skill_invocations.py`:

```python
"""POST /api/v1/skill-invocations/ — sidecar Stop hook callback.

Accepts a one-shot-token-authenticated request reporting how many times
each mounted skill was actually referenced in the agent's transcript.
Increments ``SkillAdoptionRecord.invocation_count`` accordingly.
"""
from __future__ import annotations

from django.db.models import F
from rest_framework import status
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.views import APIView

from api._skill_invocation_auth import TokenInvalid, verify_token


class SkillInvocationView(APIView):
    """Endpoint that the Stop hook posts to."""

    permission_classes = [AllowAny]  # auth handled inline via bearer token

    def post(self, request):
        auth = request.headers.get('Authorization', '')
        if not auth.startswith('Bearer '):
            return Response(
                {'error': 'missing bearer token'},
                status=status.HTTP_401_UNAUTHORIZED,
            )
        token = auth[len('Bearer '):].strip()
        try:
            payload = verify_token(token)
        except TokenInvalid as exc:
            return Response(
                {'error': f'token invalid: {exc}'},
                status=status.HTTP_401_UNAUTHORIZED,
            )

        body = request.data
        project_id = str(body.get('project_id', ''))
        round_seq = int(body.get('round_seq', 0))
        agent_id = str(body.get('agent_id', ''))
        invocations: dict = body.get('skill_invocations') or {}

        if (
            project_id != payload['project_id']
            or round_seq != payload['round_seq']
            or agent_id != payload['agent_id']
        ):
            return Response(
                {'error': 'token scope does not match body'},
                status=status.HTTP_403_FORBIDDEN,
            )

        from execution.models import SkillAdoptionRecord

        updated = 0
        for skill_name, count in invocations.items():
            try:
                count_int = int(count)
            except (TypeError, ValueError):
                continue
            if count_int <= 0:
                continue
            rec, _ = SkillAdoptionRecord.objects.get_or_create(
                project_id=project_id,
                round_seq=round_seq,
                agent_id=agent_id,
                skill_name=str(skill_name),
                defaults={'invocation_count': 0, 'was_helpful': False},
            )
            SkillAdoptionRecord.objects.filter(pk=rec.pk).update(
                invocation_count=F('invocation_count') + count_int,
            )
            updated += 1
        return Response({'updated': updated}, status=status.HTTP_200_OK)
```

- [ ] **Step 4: Register URL**

Open `backend/api/urls.py` and add the route. The exact insertion point depends on the existing URL list shape — typically you'll see `path(...)` entries inside a list. Add:

```python
from api.views_skill_invocations import SkillInvocationView

urlpatterns += [
    path('v1/skill-invocations/', SkillInvocationView.as_view(), name='skill-invocations'),
]
```

If `urlpatterns` is built once with all entries inline, append the new `path(...)` line inside the same list and add the import near the other view imports.

- [ ] **Step 5: Run tests to verify pass**

```bash
cd /Users/prayer/yiju/yisui-staging/backend
pytest tests/api/test_skill_invocations.py -v
```

Expected: PASS (4 passed).

- [ ] **Step 6: Commit**

```bash
cd /Users/prayer/yiju/yisui-staging/backend
git add api/views_skill_invocations.py api/urls.py tests/api/test_skill_invocations.py
git commit -m "feat(api): POST /api/v1/skill-invocations/ Stop-hook endpoint

Token-authed accumulator that upserts SkillAdoptionRecord.invocation_count
from the per-round transcript scan emitted by the agent's Stop hook."
```

---

## Task 6: Backend — change adoption placeholder semantics + add unique constraint

Spec §5.4 calls for a semantic shift: the existing wire at `container_orchestrator.py:6776` writes `invocation_count=1` per assignment ("assembled"), but the new model is that real counts come from the Stop hook. The wire should now write `invocation_count=0` placeholders so the hook can `F() + N` accumulate against them. Also add `unique_together` if pre-flight (Task 1) flagged it missing.

**Files:**
- Modify: `backend/orchestration/composer/skill_adoption.py` (the `write_adoption_records` helper)
- Modify: `backend/execution/models.py` (if Task 1 found `unique_together` absent)
- Create: `backend/execution/migrations/0031_skill_adoption_unique.py` (if migration needed)
- Test: `backend/tests/orchestration/test_placeholder_adoption_record.py`

- [ ] **Step 1: Locate current write_adoption_records**

```bash
grep -nA 30 "def write_adoption_records" /Users/prayer/yiju/yisui-staging/backend/orchestration/composer/skill_adoption.py
```

Read the existing implementation — note exactly which fields it sets and what `invocation_count` default it currently writes.

- [ ] **Step 2: Write failing test**

Create `backend/tests/orchestration/test_placeholder_adoption_record.py`:

```python
"""write_adoption_records must now create placeholder rows
(invocation_count=0), not "assembled-once" rows (invocation_count=1).

Real counts arrive via POST /api/v1/skill-invocations/ from the Stop hook.
"""
import pytest


@pytest.mark.django_db
def test_write_adoption_records_creates_placeholders_with_zero():
    from execution.models import SkillAdoptionRecord, SkillRelease
    from orchestration.composer.skill_adoption import write_adoption_records

    SkillRelease.objects.create(
        name='probe', version='v1',
        oss_key='skills/probe/v1.tar.gz',
        hivecore_type='knowledge', hivecore_tier='workshop',
        is_current=True, is_public=True, tier='production',
    )

    n = write_adoption_records(
        project_id='proj-1',
        round_seq=1,
        agent_skill_assignments={'agent-1': ['probe']},
    )
    assert n == 1
    rec = SkillAdoptionRecord.objects.get(
        project_id='proj-1', round_seq=1,
        agent_id='agent-1', skill_name='probe',
    )
    assert rec.invocation_count == 0  # placeholder, NOT 1


@pytest.mark.django_db
def test_write_adoption_records_idempotent_on_replay():
    """Calling twice with same assignments must not duplicate rows."""
    from execution.models import SkillAdoptionRecord, SkillRelease
    from orchestration.composer.skill_adoption import write_adoption_records

    SkillRelease.objects.create(
        name='probe', version='v1',
        oss_key='skills/probe/v1.tar.gz',
        hivecore_type='knowledge', hivecore_tier='workshop',
        is_current=True, is_public=True, tier='production',
    )

    write_adoption_records(
        project_id='proj-1', round_seq=1,
        agent_skill_assignments={'agent-1': ['probe']},
    )
    write_adoption_records(
        project_id='proj-1', round_seq=1,
        agent_skill_assignments={'agent-1': ['probe']},
    )
    assert SkillAdoptionRecord.objects.filter(
        project_id='proj-1', round_seq=1,
        agent_id='agent-1', skill_name='probe',
    ).count() == 1
```

- [ ] **Step 3: Run test to verify it fails**

```bash
cd /Users/prayer/yiju/yisui-staging/backend
pytest tests/orchestration/test_placeholder_adoption_record.py -v
```

Expected: FAIL on `assert rec.invocation_count == 0` (current value is 1).

- [ ] **Step 4: Change semantics in write_adoption_records**

Open `backend/orchestration/composer/skill_adoption.py`. Locate the row-creation block. Change the `invocation_count` default from whatever it is now (likely `1`) to `0`. Make sure the lookup is `get_or_create` keyed on `(project_id, round_seq, agent_id, skill_name)` for idempotency:

```python
# Replace the per-(agent, skill) record write with:
SkillAdoptionRecord.objects.get_or_create(
    project_id=project_id,
    round_seq=round_seq,
    agent_id=agent_id,
    skill_name=skill_name,
    defaults={'invocation_count': 0, 'was_helpful': False},
)
```

Do NOT change the return value semantics (number of records touched, including pre-existing).

- [ ] **Step 5: Run test to verify pass**

```bash
cd /Users/prayer/yiju/yisui-staging/backend
pytest tests/orchestration/test_placeholder_adoption_record.py -v
```

Expected: PASS (2 passed).

- [ ] **Step 6: Add unique_together if Task 1 flagged absent**

If pre-flight notes say `unique_together` is absent: edit `backend/execution/models.py` `class SkillAdoptionRecord.Meta`:

```python
class Meta:
    # ... existing meta ...
    unique_together = (
        ('project_id', 'round_seq', 'agent_id', 'skill_name'),
    )
```

Then make the migration:

```bash
cd /Users/prayer/yiju/yisui-staging/backend
python manage.py makemigrations execution
```

Verify the migration file gets created (it'll be the next number after `0030_skill_scenarios_test_adoption_daily.py`).

If pre-flight notes say it already exists, skip this step.

- [ ] **Step 7: Re-run all related tests**

```bash
cd /Users/prayer/yiju/yisui-staging/backend
pytest tests/orchestration/test_placeholder_adoption_record.py tests/api/test_skill_invocations.py -v
```

Expected: all PASS.

- [ ] **Step 8: Commit**

```bash
cd /Users/prayer/yiju/yisui-staging/backend
git add orchestration/composer/skill_adoption.py tests/orchestration/test_placeholder_adoption_record.py
# If migration was generated:
git add execution/models.py execution/migrations/0031_*.py 2>/dev/null
git commit -m "fix(adoption): write invocation_count=0 placeholders

Real counts now come from the Stop hook via /api/v1/skill-invocations/.
write_adoption_records becomes an idempotent placeholder writer keyed on
(project_id, round_seq, agent_id, skill_name)."
```

---

## Task 7: Backend — mint `BACKEND_SKILL_INVOCATION_TOKEN` at ECI launch

The hook needs the token in env. Mint it inside `_build_agent_launch_env` per agent.

**Files:**
- Modify: `backend/orchestration/tasks.py` (`_build_agent_launch_env`)
- Test: extend `backend/tests/orchestration/test_agent_launch_env_skills.py`

- [ ] **Step 1: Write failing test (append to existing test file)**

Append to `backend/tests/orchestration/test_agent_launch_env_skills.py`:

```python
@pytest.mark.django_db
def test_build_agent_launch_env_emits_skill_invocation_token():
    """env must contain BACKEND_SKILL_INVOCATION_TOKEN and a matching
    BACKEND_SKILL_INVOCATION_URL pointing at the public backend."""
    from orchestration.tasks import _build_agent_launch_env

    env_pairs = _build_agent_launch_env(
        agent_id='agent-1',
        agent_role='backend',
        agent_template='backend',
        agent_persona='',
        agent_skills=[],
        a2a_port=18080,
        workspace_dir='/workspace/agent-1',
        project_id='proj-1',
        round_seq=1,
    )
    env_dict = dict(env_pairs)
    assert env_dict['BACKEND_SKILL_INVOCATION_TOKEN']
    assert env_dict['BACKEND_SKILL_INVOCATION_URL'].startswith('http')

    # Token must verify for the (project, round, agent) scope it was minted for
    from api._skill_invocation_auth import verify_token
    payload = verify_token(env_dict['BACKEND_SKILL_INVOCATION_TOKEN'])
    assert payload['project_id'] == 'proj-1'
    assert payload['round_seq'] == 1
    assert payload['agent_id'] == 'agent-1'
```

- [ ] **Step 2: Run test to verify it fails**

```bash
cd /Users/prayer/yiju/yisui-staging/backend
pytest tests/orchestration/test_agent_launch_env_skills.py::test_build_agent_launch_env_emits_skill_invocation_token -v
```

Expected: FAIL with KeyError on `BACKEND_SKILL_INVOCATION_TOKEN`.

- [ ] **Step 3: Implement token mint in _build_agent_launch_env**

Open `backend/orchestration/tasks.py`. Near the end of `_build_agent_launch_env`, after `SKILL_BUNDLES_JSON` is appended, add:

```python
# Mint Stop-hook callback credentials.
try:
    from api._skill_invocation_auth import mint_token
    _skill_token = mint_token(
        project_id=str(project_id),
        round_seq=int(round_seq),
        agent_id=str(agent_id),
        ttl_seconds=7200,  # round lifetime + buffer
    )
    env_pairs.append(('BACKEND_SKILL_INVOCATION_TOKEN', _skill_token))
    from django.conf import settings as _settings
    _backend_url = getattr(_settings, 'BACKEND_PUBLIC_URL', '') or 'https://testapi.yisuitec.com'
    env_pairs.append((
        'BACKEND_SKILL_INVOCATION_URL',
        _backend_url.rstrip('/') + '/api/v1/skill-invocations/',
    ))
except Exception:  # noqa: BLE001
    pass
```

- [ ] **Step 4: Run test to verify pass**

```bash
cd /Users/prayer/yiju/yisui-staging/backend
pytest tests/orchestration/test_agent_launch_env_skills.py -v
```

Expected: PASS (3 passed total now).

- [ ] **Step 5: Commit**

```bash
cd /Users/prayer/yiju/yisui-staging/backend
git add orchestration/tasks.py tests/orchestration/test_agent_launch_env_skills.py
git commit -m "feat(orchestration): mint Stop-hook callback token per agent

Sidecar Stop hook posts to BACKEND_SKILL_INVOCATION_URL with the
scoped token. TTL=2h covers worst-case round runtime."
```

---

## Task 8: Sidecar — `fetch_skill_bundles` bash function

**Files:**
- Modify: `deploy/agent/start.sh`
- Test (smoke): `deploy/agent/test_start_skill_fetch.sh` (new bash test harness)

- [ ] **Step 1: Write failing bash smoke test**

Create `deploy/agent/test_start_skill_fetch.sh`:

```bash
#!/bin/bash
# Smoke test: source start.sh's fetch_skill_bundles in a sandbox tmp HOME.
# Uses a local HTTP server (python3 -m http.server) to serve a fake tar.gz.
set -euo pipefail

THIS_DIR="$(cd "$(dirname "$0")" && pwd)"

# Stage a fake skill tarball
TMP_OSS=$(mktemp -d)
trap 'rm -rf "$TMP_OSS" "$TEST_HOME" 2>/dev/null; kill $SERVER_PID 2>/dev/null || true' EXIT
mkdir -p "$TMP_OSS/inner-foo"
echo "# probe skill" > "$TMP_OSS/inner-foo/SKILL.md"
(cd "$TMP_OSS" && tar -czf foo.tar.gz inner-foo)

python3 -m http.server 18099 --directory "$TMP_OSS" >/dev/null 2>&1 &
SERVER_PID=$!
sleep 0.5

TEST_HOME=$(mktemp -d)
export HOME="$TEST_HOME"
export SKILL_BUNDLES_JSON='[{"name":"foo","url":"http://127.0.0.1:18099/foo.tar.gz","sha256":""}]'

# Source the function from start.sh and invoke it
. "$THIS_DIR/start.sh" --source-only
fetch_skill_bundles

# Verify
if [ ! -f "$TEST_HOME/.claude/skills/foo/SKILL.md" ]; then
    echo "FAIL: SKILL.md not mounted at $TEST_HOME/.claude/skills/foo/"
    exit 1
fi
echo "PASS"
```

```bash
chmod +x /Users/prayer/yiju/yisui-staging/deploy/agent/test_start_skill_fetch.sh
```

- [ ] **Step 2: Run smoke test to verify it fails**

```bash
bash /Users/prayer/yiju/yisui-staging/deploy/agent/test_start_skill_fetch.sh
```

Expected: FAIL — either start.sh has no `--source-only` flag, no `fetch_skill_bundles` function, or both.

- [ ] **Step 3: Read existing start.sh**

```bash
sed -n '1,40p' /Users/prayer/yiju/yisui-staging/deploy/agent/start.sh
```

Then read lines around `a2a_serve` invocation (use grep to find):

```bash
grep -n "a2a_serve\|fetch_code_bundle\|exec\|while" /Users/prayer/yiju/yisui-staging/deploy/agent/start.sh
```

This tells you the right place to insert `fetch_skill_bundles` call (before the a2a_serve loop, after any existing code-bundle fetch logic).

- [ ] **Step 4: Implement `fetch_skill_bundles` function and the `--source-only` guard**

Open `/Users/prayer/yiju/yisui-staging/deploy/agent/start.sh`.

Near the top (after `set -...` lines if any, before any other top-level logic), add the source-only guard:

```bash
# Allow ``. start.sh --source-only`` for unit tests to import functions
# without executing the bootstrap. Place this BEFORE any top-level work.
if [ "${1:-}" = "--source-only" ]; then
    SOURCE_ONLY=1
else
    SOURCE_ONLY=0
fi
```

Add the function definition (place near other helper function definitions; if there are none, just before the first top-level command):

```bash
fetch_skill_bundles() {
    local json="${SKILL_BUNDLES_JSON:-}"
    if [ -z "$json" ] || [ "$json" = "[]" ]; then
        echo "[skill-bootstrap] SKILL_BUNDLES_JSON empty; skipping"
        return 0
    fi
    local skills_root="${HOME}/.claude/skills"
    mkdir -p "$skills_root"
    local n
    n=$(echo "$json" | python3 -c "import sys,json; print(len(json.load(sys.stdin)))" 2>/dev/null) || {
        echo "[skill-bootstrap] WARN cannot parse SKILL_BUNDLES_JSON; skipping" >&2
        return 0
    }
    local i name url tmp
    for i in $(seq 0 $((n-1))); do
        name=$(echo "$json" | python3 -c "import sys,json; print(json.load(sys.stdin)[$i]['name'])" 2>/dev/null) || continue
        url=$(echo "$json" | python3 -c "import sys,json; print(json.load(sys.stdin)[$i]['url'])" 2>/dev/null) || continue
        [ -z "$name" ] && continue
        [ -z "$url" ] && continue
        tmp="/tmp/_skill_${name}.tar.gz"
        echo "[skill-bootstrap] fetching $name"
        if ! curl -fsSL -o "$tmp" "$url"; then
            echo "[skill-bootstrap] WARN fetch failed for $name; skipping" >&2
            continue
        fi
        mkdir -p "$skills_root/$name"
        # --strip-components=1 strips the top-level "<name>/" inside the tarball.
        # If pre-flight (plan Task 1) determined flat layout, change to 0.
        if tar -xzf "$tmp" -C "$skills_root/$name" --strip-components=1 2>/dev/null; then
            echo "[skill-bootstrap] mounted $name"
        else
            echo "[skill-bootstrap] WARN tar failed for $name; skipping" >&2
        fi
        rm -f "$tmp"
    done
}
```

> If pre-flight (Task 1) noted **flat layout** (`tar -czf` with no top-level dir), change `--strip-components=1` to `--strip-components=0`.

At the very bottom of `start.sh`, after all function definitions but before the bootstrap commands (i.e. right around the place where the orig start.sh begins doing real work like running `a2a_serve`), add the guard:

```bash
if [ "$SOURCE_ONLY" = "1" ]; then
    return 0 2>/dev/null || exit 0
fi
```

This ensures sourcing for tests doesn't actually start a2a_serve.

Finally, **call** `fetch_skill_bundles` right before the `python3 /opt/agent/a2a_serve.py` loop:

```bash
# Mount skill bundles before claude CLI starts so /home/node/.claude/skills/
# is populated for the first request.
fetch_skill_bundles || true
```

- [ ] **Step 5: Run smoke test to verify it passes**

```bash
bash /Users/prayer/yiju/yisui-staging/deploy/agent/test_start_skill_fetch.sh
```

Expected: PASS.

- [ ] **Step 6: Add empty-env and bad-url variants to the smoke test**

Append to `deploy/agent/test_start_skill_fetch.sh` (before final exit):

```bash
# Variant: empty env should not error
unset SKILL_BUNDLES_JSON
fetch_skill_bundles  # should print "empty; skipping" and return 0
echo "PASS empty-env"

# Variant: unreachable URL should log warn but return 0
export SKILL_BUNDLES_JSON='[{"name":"unreachable","url":"http://127.0.0.1:1/nope.tar.gz","sha256":""}]'
fetch_skill_bundles || { echo "FAIL: function should not exit non-zero on fetch failure"; exit 1; }
echo "PASS unreachable-url"
```

Re-run:

```bash
bash /Users/prayer/yiju/yisui-staging/deploy/agent/test_start_skill_fetch.sh
```

Expected: 3 PASS lines.

- [ ] **Step 7: Commit (in deploy repo)**

```bash
cd /Users/prayer/yiju/yisui-staging/deploy
git add agent/start.sh agent/test_start_skill_fetch.sh
git commit -m "feat(agent): fetch + extract skill bundles in start.sh bootstrap

Reads SKILL_BUNDLES_JSON (pre-signed URLs) and extracts each tar.gz
under \$HOME/.claude/skills/<name>/ before a2a_serve starts. Per-skill
failures log a warning and continue."
```

---

## Task 9: Stop hook — `report-skill-usage.sh`

**Files:**
- Create: `deploy/orchestrator/agent-config/hooks/report-skill-usage.sh`
- Create: `deploy/orchestrator/agent-config/hooks/_report_skill_usage.py` (the actual Python parser, called by the .sh)
- Test: `deploy/orchestrator/agent-config/hooks/test_report_skill_usage.py`

- [ ] **Step 1: Write failing Python parser test**

Create `deploy/orchestrator/agent-config/hooks/test_report_skill_usage.py`:

```python
"""Tests for the transcript parser used by report-skill-usage.sh."""
import json
import os
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)


def _write_transcript(rows):
    f = tempfile.NamedTemporaryFile(
        mode='w', suffix='.jsonl', delete=False,
    )
    for row in rows:
        f.write(json.dumps(row) + '\n')
    f.close()
    return f.name


def test_parser_counts_skill_name_appearances_in_assistant_only():
    """Skill names in user/system messages do NOT count — only assistant output."""
    from _report_skill_usage import count_skill_invocations

    path = _write_transcript([
        {'role': 'system', 'content': 'You have access to django-orm-basics'},
        {'role': 'user', 'content': 'Help with django-orm-basics please'},
        {'role': 'assistant', 'content': 'Using django-orm-basics: step 1...'},
        {'role': 'assistant', 'content': 'still django-orm-basics ok'},
    ])
    counts = count_skill_invocations(
        transcript_path=path,
        skill_names=['django-orm-basics', 'rest-best-practices'],
    )
    assert counts == {'django-orm-basics': 2, 'rest-best-practices': 0}


def test_parser_handles_content_as_list_of_blocks():
    """Anthropic transcript stores assistant content as a list of blocks."""
    from _report_skill_usage import count_skill_invocations
    path = _write_transcript([
        {'role': 'assistant', 'content': [
            {'type': 'text', 'text': 'apply django-orm-basics here'},
            {'type': 'tool_use', 'input': {}},
        ]},
    ])
    counts = count_skill_invocations(
        transcript_path=path,
        skill_names=['django-orm-basics'],
    )
    assert counts == {'django-orm-basics': 1}


def test_parser_returns_zero_on_missing_file():
    from _report_skill_usage import count_skill_invocations
    counts = count_skill_invocations(
        transcript_path='/tmp/no-such-file-xyz.jsonl',
        skill_names=['x'],
    )
    assert counts == {'x': 0}
```

- [ ] **Step 2: Run test to verify it fails**

```bash
cd /Users/prayer/yiju/yisui-staging/deploy/orchestrator/agent-config/hooks
python3 -m pytest test_report_skill_usage.py -v
```

Expected: FAIL with `ModuleNotFoundError: No module named '_report_skill_usage'`.

- [ ] **Step 3: Implement Python parser**

Create `deploy/orchestrator/agent-config/hooks/_report_skill_usage.py`:

```python
"""Transcript parser used by report-skill-usage.sh.

Counts how many times each skill name appears in *assistant* messages
of the Claude Code transcript JSONL. System / user message hits are
deliberately excluded — we only care whether the agent's output
references the skill.
"""
from __future__ import annotations

import json
import os
from typing import Any


def _blocks_to_text(content: Any) -> str:
    """Flatten an Anthropic-style content field to plain text.

    Anthropic transcripts store ``content`` as either:
    - a string (older format), or
    - a list of dict blocks with ``type`` (``text``, ``tool_use``, ...).

    Args:
        content: The raw ``content`` field from one transcript row.

    Returns:
        Concatenated text across all text blocks. Non-text blocks ignored.
    """
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        out = []
        for block in content:
            if isinstance(block, dict) and block.get('type') == 'text':
                text = block.get('text', '')
                if isinstance(text, str):
                    out.append(text)
        return ' '.join(out)
    return ''


def count_skill_invocations(
    *,
    transcript_path: str,
    skill_names: list[str],
) -> dict[str, int]:
    """Return ``{skill_name: count_in_assistant_output}``.

    Args:
        transcript_path (`str`):
            Path to the Claude Code session transcript (JSONL).
        skill_names (`list[str]`):
            Skill names to look for.

    Returns:
        `dict[str, int]`:
            Each requested skill name mapped to its assistant-message
            occurrence count. Missing transcript → all zeros.
    """
    counts: dict[str, int] = {name: 0 for name in skill_names}
    if not os.path.exists(transcript_path):
        return counts

    try:
        with open(transcript_path, 'r', encoding='utf-8') as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    row = json.loads(line)
                except Exception:  # noqa: BLE001
                    continue
                if row.get('role') != 'assistant':
                    continue
                text = _blocks_to_text(row.get('content', ''))
                if not text:
                    continue
                for name in skill_names:
                    if not name:
                        continue
                    counts[name] += text.count(name)
    except Exception:  # noqa: BLE001
        # Hook must never raise.
        pass
    return counts
```

- [ ] **Step 4: Run test to verify pass**

```bash
cd /Users/prayer/yiju/yisui-staging/deploy/orchestrator/agent-config/hooks
python3 -m pytest test_report_skill_usage.py -v
```

Expected: PASS (3 passed).

- [ ] **Step 5: Write the shell hook**

Create `deploy/orchestrator/agent-config/hooks/report-skill-usage.sh`:

```bash
#!/bin/bash
# Claude Code Stop hook — parses the just-finished session transcript and
# POSTs per-skill invocation counts back to backend.
#
# Hook protocol: stdin receives JSON {session_id, transcript_path, ...}.
# We MUST NOT block (exit 0 always) and MUST NOT print to stdout — only stderr.

set +e  # never propagate failures

INPUT=$(cat)

TRANSCRIPT_PATH=$(echo "$INPUT" | python3 -c "
import sys, json
try:
    d = json.load(sys.stdin)
    print(d.get('transcript_path', ''))
except Exception:
    print('')
" 2>/dev/null)

if [ -z "$TRANSCRIPT_PATH" ] || [ ! -f "$TRANSCRIPT_PATH" ]; then
    exit 0
fi

# Skill name list is in AGENT_SKILLS_JSON, e.g. ["django-orm-basics", ...]
SKILLS_JSON="${AGENT_SKILLS_JSON:-[]}"
TOKEN="${BACKEND_SKILL_INVOCATION_TOKEN:-}"
URL="${BACKEND_SKILL_INVOCATION_URL:-}"
PROJECT_ID="${PROJECT_ID:-}"
ROUND_SEQ="${ROUND_SEQ:-0}"
AGENT_ID="${AGENT_ID:-}"

[ -z "$TOKEN" ] && exit 0
[ -z "$URL" ] && exit 0
[ -z "$AGENT_ID" ] && exit 0

COUNTS=$(SKILLS_JSON="$SKILLS_JSON" \
    TRANSCRIPT="$TRANSCRIPT_PATH" \
    python3 -c "
import json, os, sys
HERE = '/opt/agent/hooks'
sys.path.insert(0, HERE)
try:
    from _report_skill_usage import count_skill_invocations
    names = json.loads(os.environ.get('SKILLS_JSON', '[]'))
    counts = count_skill_invocations(
        transcript_path=os.environ['TRANSCRIPT'],
        skill_names=names,
    )
    # Drop zeros to keep payload tight
    counts = {k: v for k, v in counts.items() if v > 0}
    print(json.dumps(counts))
except Exception:
    print('{}')
" 2>/dev/null)

[ "$COUNTS" = "{}" ] && exit 0
[ -z "$COUNTS" ] && exit 0

BODY=$(python3 -c "
import json, os
print(json.dumps({
    'agent_id': os.environ['AGENT_ID'],
    'round_seq': int(os.environ.get('ROUND_SEQ', '0')),
    'project_id': os.environ.get('PROJECT_ID', ''),
    'skill_invocations': json.loads(os.environ['COUNTS']),
}))
" 2>/dev/null) || exit 0

# Best-effort POST; ignore network errors.
curl -fsS -X POST "$URL" \
    -H "Authorization: Bearer $TOKEN" \
    -H "Content-Type: application/json" \
    --max-time 10 \
    --data "$BODY" >/dev/null 2>&1

exit 0
```

```bash
chmod +x /Users/prayer/yiju/yisui-staging/deploy/orchestrator/agent-config/hooks/report-skill-usage.sh
```

- [ ] **Step 6: Smoke-test the shell hook end-to-end against a mock backend**

```bash
cd /Users/prayer/yiju/yisui-staging/deploy/orchestrator/agent-config/hooks

# Stage a fake transcript
TRANSCRIPT=$(mktemp --suffix=.jsonl)
cat > "$TRANSCRIPT" <<'EOF'
{"role": "assistant", "content": "I'll use django-orm-basics now"}
{"role": "assistant", "content": [{"type":"text","text":"more django-orm-basics here"}]}
EOF

# Stage a mock backend with a one-line netcat capture
(printf 'HTTP/1.1 200 OK\r\nContent-Length: 16\r\n\r\n{"updated":1}\r\n' | nc -l 18100 > /tmp/_skill_hook_capture.txt 2>/dev/null) &
sleep 0.2

AGENT_SKILLS_JSON='["django-orm-basics"]' \
BACKEND_SKILL_INVOCATION_TOKEN='dummy' \
BACKEND_SKILL_INVOCATION_URL='http://127.0.0.1:18100/' \
PROJECT_ID='proj-1' ROUND_SEQ=1 AGENT_ID='agent-1' \
    bash report-skill-usage.sh \
    <<EOF
{"session_id": "s1", "transcript_path": "$TRANSCRIPT"}
EOF

# Inspect the capture
grep -q "django-orm-basics" /tmp/_skill_hook_capture.txt && echo "PASS curl POST observed" \
    || echo "FAIL no POST seen"

rm -f "$TRANSCRIPT" /tmp/_skill_hook_capture.txt
```

Expected: `PASS curl POST observed`.

> `nc -l` syntax varies across BSD/GNU netcat. If the listener won't accept this exact form on the developer's machine, run the test from inside an Ubuntu container or replace with a `python3 -m http.server` mock. Document the actual invocation used so CI can replay.

- [ ] **Step 7: Commit (deploy repo)**

```bash
cd /Users/prayer/yiju/yisui-staging/deploy
git add orchestrator/agent-config/hooks/report-skill-usage.sh \
        orchestrator/agent-config/hooks/_report_skill_usage.py \
        orchestrator/agent-config/hooks/test_report_skill_usage.py
git commit -m "feat(agent-config): Stop hook to report skill invocations

Parses Claude Code session transcript, counts skill name appearances in
assistant content, POSTs to BACKEND_SKILL_INVOCATION_URL with the
per-agent BACKEND_SKILL_INVOCATION_TOKEN. Failures never abort Stop."
```

---

## Task 10: Hook registration

Wire the Stop hook into the Claude Code settings JSON that gets injected at container start.

**Files (one or both, depending on Task 1 finding):**
- Modify or Create: `deploy/orchestrator/agent-config/settings.json` (if this file is the registration locus)
- Modify: `deploy/orchestrator/start.sh` (if the registration is dynamic — likely the case)

- [ ] **Step 1: Look at Task 1 finding for the registration pattern**

Re-open `backend/docs/superpowers/runbooks/skill-mount-preflight-notes.md` (created in Task 1) and read the "Hook registration" section. The path and JSON structure recorded there determines what changes here.

- [ ] **Step 2a — If `agent-config/settings.json` exists with a `hooks` block:**

Open the file and add a `Stop` entry alongside the existing PostToolUse:

```json
{
  "hooks": {
    "PostToolUse": [
      {
        "matcher": "",
        "hooks": [
          {"type": "command", "command": "/opt/agent/hooks/log-mcp-result.sh"}
        ]
      }
    ],
    "Stop": [
      {
        "matcher": "",
        "hooks": [
          {"type": "command", "command": "/opt/agent/hooks/report-skill-usage.sh"}
        ]
      }
    ]
  }
}
```

> Use the exact JSON shape observed in pre-flight notes — Claude Code hook config has evolved (older `hooks.PostToolUse[].command` flat shape vs newer wrapper). Do not guess.

- [ ] **Step 2b — If `start.sh` writes the settings.json dynamically:**

Locate the block in `deploy/orchestrator/start.sh` that creates `~/.claude/settings.json` (or merges into it). Add the Stop hook entry the same way it currently adds PostToolUse. If the existing entry uses `cat > settings.json <<EOF ... EOF`, append a `Stop` array inside the `hooks` object.

- [ ] **Step 3: Verify hook file is reachable inside container**

In whatever bootstrap script or Dockerfile copies `agent-config/hooks/` into the container (Task 1 finding will tell you which), confirm the new files are picked up:

```bash
grep -n "agent-config/hooks\|/opt/agent/hooks\|/opt/orchestrator/agent-config" /Users/prayer/yiju/yisui-staging/deploy/orchestrator/start.sh /Users/prayer/yiju/yisui-staging/deploy/orchestrator/Dockerfile
```

The existing `log-mcp-result.sh` deployment path must already work — make sure `report-skill-usage.sh` and `_report_skill_usage.py` go to the same destination (`chmod 755` for .sh, `644` for .py).

- [ ] **Step 4: Commit**

```bash
cd /Users/prayer/yiju/yisui-staging/deploy
git add orchestrator/agent-config/settings.json orchestrator/start.sh 2>/dev/null
git commit -m "feat(agent-config): register Stop hook for skill invocation reporting"
```

> If nothing actually changed in this task (e.g. the settings.json was already a placeholder), record that in the commit body and proceed.

---

## Task 11: Re-image agent + orchestrator containers

The sidecar `start.sh` and `agent-config/hooks/` are baked into Docker images. Rebuild both and push to the staging container registry.

**Files:** none modified — build/push only.

- [ ] **Step 1: Identify image registry + tags**

```bash
grep -rn "container_registry\|ECI_AGENT_IMAGE\|ECI_ORCHESTRATOR_IMAGE\|registry-vpc\|cr.aliyuncs.com" \
    /Users/prayer/yiju/yisui-staging/backend/.env \
    /Users/prayer/yiju/yisui-staging/backend/.env.staging 2>/dev/null | head -10
```

Note: registry URL, current image tag for agent and orchestrator. New tag = current + git short SHA from the deploy repo (e.g. `vBeta-${git rev-parse --short HEAD}`).

- [ ] **Step 2: Build + push agent image**

```bash
cd /Users/prayer/yiju/yisui-staging/deploy
GIT_SHA=$(git rev-parse --short HEAD)
NEW_TAG="vBeta-${GIT_SHA}"
docker build -t "<registry>/hivecore-agent:${NEW_TAG}" -f agent/Dockerfile .
docker push "<registry>/hivecore-agent:${NEW_TAG}"
echo "AGENT IMAGE: <registry>/hivecore-agent:${NEW_TAG}"
```

Substitute `<registry>` from Step 1.

- [ ] **Step 3: Build + push orchestrator image**

```bash
cd /Users/prayer/yiju/yisui-staging/deploy
NEW_TAG="vBeta-$(git rev-parse --short HEAD)"
docker build -t "<registry>/hivecore-orchestrator:${NEW_TAG}" -f orchestrator/Dockerfile .
docker push "<registry>/hivecore-orchestrator:${NEW_TAG}"
echo "ORCH IMAGE: <registry>/hivecore-orchestrator:${NEW_TAG}"
```

- [ ] **Step 4: Update backend `.env` to point at new tags**

```bash
# Edit /Users/prayer/yiju/yisui-staging/backend/.env
# Find lines:
#   ECI_AGENT_IMAGE=hivecore-agent:vBeta-XXXXXX
#   ECI_ORCHESTRATOR_IMAGE=hivecore-orchestrator:vBeta-XXXXXX
# Update both to the new tags from Step 2 + 3.
```

Use a real edit (not pseudocode) — the `.env` is the active staging config.

- [ ] **Step 5: Commit deploy repo (image tag bump if recorded anywhere there) + commit backend .env if you tracked it**

```bash
# Deploy repo: usually no commit needed (images are pushed to registry)
# Backend .env is typically gitignored — but if it's tracked here, commit:
cd /Users/prayer/yiju/yisui-staging/backend
git status .env  # confirm tracked status before committing
```

Skip the backend `.env` commit if it's gitignored (standard case).

---

## Task 12: Staging deploy

**Files:** none — operational task.

- [ ] **Step 1: Deploy backend with new code**

```bash
bash /Users/prayer/yiju/yisui-staging/backend/scripts/staging-services.sh deploy
```

Expected: `git pull beta`, migrate (will apply `0031_skill_adoption_unique.py` if Task 6 created it), restart hivecore-backend / celery / celery-chat.

- [ ] **Step 2: Verify health**

```bash
bash /Users/prayer/yiju/yisui-staging/backend/scripts/staging-services.sh health
bash /Users/prayer/yiju/yisui-staging/backend/scripts/staging-services.sh status
```

Expected: `health` returns 200; `status` shows 6 services active.

- [ ] **Step 3: Smoke-test the new endpoint via curl (no token → 401, sanity check)**

```bash
curl -s -o /dev/null -w '%{http_code}\n' -X POST \
    https://testapi.yisuitec.com/api/v1/skill-invocations/ \
    -H 'Content-Type: application/json' \
    --data '{}'
```

Expected: `401`.

- [ ] **Step 4: Sanity check that backend has registered the new images for future ECI launches**

```bash
ssh aliyun-staging "grep -E '^ECI_AGENT_IMAGE|^ECI_ORCHESTRATOR_IMAGE' /opt/hivecore-backend/.env"
```

Expected: both lines reference the `vBeta-<SHA>` tags from Task 11.

---

## Task 13: Staging E2E verification

**Files:** none — verification only.

- [ ] **Step 1: Trigger a round whose prompt steers LLM toward an existing catalog skill**

In Django shell (or via API), create a project + dispatch a round with a prompt designed to hit the catalog rather than create-from-scratch:

```bash
ssh aliyun-staging "cd /opt/hivecore-backend && DJANGO_SETTINGS_MODULE=backend.settings python manage.py shell" <<'EOF'
from api.models import Project
from orchestration.tasks import trigger_round
proj, _ = Project.objects.get_or_create(
    name='skill-mount-verify',
    defaults={'description': 'verify Phase 2 mount + invocation'},
)
trigger_round(
    project_id=str(proj.id),
    user_prompt=(
        'Use the django-orm-basics skill to write a Django model for a Book '
        'with title and author. Reference the skill explicitly in your answer.'
    ),
)
print('PROJECT_ID:', proj.id)
EOF
```

Note the printed `PROJECT_ID`.

- [ ] **Step 2: Watch round complete**

```bash
ssh aliyun-staging "tail -f /var/log/hivecore/celery-chat.log" &
# Wait until you see [Orchestrator] ... round X completed
# Or check via:
ssh aliyun-staging "cd /opt/hivecore-backend && DJANGO_SETTINGS_MODULE=backend.settings python manage.py shell -c \"
from execution.models import Round
from api.models import Project
p = Project.objects.get(name='skill-mount-verify')
print(Round.objects.filter(project=p).order_by('-round_seq').first().__dict__)
\""
```

- [ ] **Step 3: Pull ECI container log and verify mount**

```bash
# Get the ECI container group ID for the agent that just ran
ssh aliyun-staging "cd /opt/hivecore-backend && DJANGO_SETTINGS_MODULE=backend.settings python manage.py shell -c \"
from execution.models import AgentInstance
from api.models import Project
p = Project.objects.get(name='skill-mount-verify')
ai = AgentInstance.objects.filter(project=p).order_by('-id').first()
print('CONTAINER_GROUP_ID:', ai.container_group_id)
print('AGENT_ID:', ai.agent_id)
\""

# Pull log
aliyun eci DescribeContainerLog --RegionId cn-hangzhou \
    --ContainerGroupId <CONTAINER_GROUP_ID> \
    --ContainerName agent-1 \
    | grep -E "skill-bootstrap|django-orm-basics"
```

Expected output contains:
- `[skill-bootstrap] fetching django-orm-basics`
- `[skill-bootstrap] mounted django-orm-basics`

- [ ] **Step 4: Verify `SkillAdoptionRecord` invocation_count > 0**

```bash
ssh aliyun-staging "cd /opt/hivecore-backend && DJANGO_SETTINGS_MODULE=backend.settings python manage.py shell -c \"
from execution.models import SkillAdoptionRecord
recs = SkillAdoptionRecord.objects.filter(
    skill_name='django-orm-basics',
).order_by('-round_seq')[:5]
for r in recs:
    print(f'round={r.round_seq} agent={r.agent_id} count={r.invocation_count}')
\""
```

Expected: at least one row with `count >= 1`. If all rows are `count=0`, the hook fired but found no transcript matches — re-check Step 3 for the actual transcript content.

- [ ] **Step 5: Trigger and verify daily aggregation**

```bash
ssh aliyun-staging "cd /opt/hivecore-backend && DJANGO_SETTINGS_MODULE=backend.settings python manage.py shell -c \"
from orchestration.tasks import daily_skill_evaluation_task
daily_skill_evaluation_task()
from execution.models import SkillDailyMetric
import datetime as dt
m = SkillDailyMetric.objects.filter(date=dt.date.today()).order_by('-invocation_count').first()
print(f'top metric: skill={m.skill_release.name if m else None} count={m.invocation_count if m else None}')
\""
```

Expected: `count >= 1` (non-zero).

- [ ] **Step 6: Cleanup pre-flight notes**

```bash
rm /Users/prayer/yiju/yisui-staging/backend/docs/superpowers/runbooks/skill-mount-preflight-notes.md
cd /Users/prayer/yiju/yisui-staging/backend
git add -u docs/superpowers/runbooks/
git commit -m "chore: remove skill-mount preflight notes (plan completed)"
```

- [ ] **Step 7: Update follow-up tracker**

Edit `backend/docs/superpowers/runbooks/roadmap-stage2-followups.md` — update TODO #1 status:

```
| #1 eci-launch | Phase 1+2 done | ✅ **2026-05-18 已完成** — skill bundle 真挂 + invocation 真计数(commit batch SHA1..SHA2) |
```

Change the bottom-line summary from "~95%" to "~100% (阶段 2 真闭环)".

```bash
cd /Users/prayer/yiju/yisui-staging/backend
git add docs/superpowers/runbooks/roadmap-stage2-followups.md
git commit -m "docs: mark TODO(eci-launch) Phase 2 complete; stage 2 closed"
```

---

## Self-Review

### Spec coverage check

| Spec section | Task covering it |
|---|---|
| §5.1 backend env signing | Task 2 + 3 |
| §5.2 sidecar fetch + extract | Task 8 |
| §5.3 Stop hook + transcript parser | Task 9 |
| §5.3 hook registration | Task 10 |
| §5.4 backend endpoint + auth | Task 4 + 5 |
| §5.4 invocation_count semantics shift | Task 6 |
| §5.4 mint token at launch | Task 7 |
| §6 unique_together (conditional) | Task 6 step 6 |
| §7 failure-mode behavior | Tested in Task 8 step 6 (variants) and Task 9 step 6 |
| §8 four-point E2E validation | Task 13 step 3, 4, 5 |

All spec sections covered.

### Placeholder scan

- No "TBD" / "TODO" / "fill in details" — all step bodies are concrete.
- Two conditional branches ("if pre-flight finds X") are explicit conditionals with both branches defined, not placeholders.
- Bash variant tests (Task 8 step 6) include actual variant commands, not "test edge cases" handwave.

### Type consistency

- `SkillAdoptionRecord` fields used: `project_id`, `round_seq`, `agent_id`, `skill_name`, `invocation_count`, `was_helpful` — consistent across Task 5, 6, 13.
- Env var names: `SKILL_BUNDLES_JSON`, `AGENT_SKILLS_JSON`, `BACKEND_SKILL_INVOCATION_TOKEN`, `BACKEND_SKILL_INVOCATION_URL`, `PROJECT_ID`, `ROUND_SEQ`, `AGENT_ID` — consistent across Task 3, 7, 8, 9.
- Function names: `sign_get_url` (Task 2), `mint_token` / `verify_token` (Task 4), `count_skill_invocations` (Task 9), `fetch_skill_bundles` (Task 8) — used consistently.

### Notes

- Task 1 (pre-flight) is required to make Tasks 6, 8, 10 unambiguous. Skipping it = guessing at SkillAdoptionRecord constraints, tar layout, and hook registration form.
- All sidecar/hook tests run on the developer host (not requiring an ECI container) for fast iteration.
- E2E (Task 13) requires staging access — that is the only step that touches the cloud.

---

## Execution Handoff

Plan complete and saved to `docs/superpowers/plans/2026-05-18-skill-bundle-mount-and-invocation-tracking.md`. Two execution options:

1. **Subagent-Driven (recommended)** — fresh subagent per task, two-stage review (spec compliance + code quality) between tasks, continuous execution
2. **Inline Execution** — execute in this session via `superpowers:executing-plans`, batch with checkpoints

Which approach?

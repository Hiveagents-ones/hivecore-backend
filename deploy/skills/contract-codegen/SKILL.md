# contract-codegen Skill

## Purpose (v116-2a)

Keep API contract (`/workspace/shared/contracts/api_spec.yaml`) as the
**single source of truth**. Generate frontend/backend code from spec
instead of hardcoding URLs.

## Rule

1. **Never hardcode API URLs** in `fetch(...)`, `axios(...)`, etc.
2. **Always regenerate** client/server stubs after spec changes.
3. **New endpoint?** First edit `api_spec.yaml`, then run codegen, then
   use the generated method.

## Playbooks

### TypeScript frontend

```bash
# Install codegen at runtime (not preinstalled in image)
npx -y @hey-api/openapi-ts \
  -i /workspace/shared/contracts/api_spec.yaml \
  -o /workspace/frontend/src/generated/ \
  --client fetch
```

Use the generated client:
```typescript
import { getApiApps } from '@/generated/services.gen';
const data = await getApiApps();  // TS type-checked against spec
```

### Python backend (FastAPI / pydantic)

```bash
pip install --quiet datamodel-code-generator
datamodel-codegen \
  --input /workspace/shared/contracts/api_spec.yaml \
  --output backend/app/models_generated.py \
  --input-file-type openapi
```

Implement handlers matching the generated pydantic models.

### Go backend (oapi-codegen)

```bash
# Install at runtime
go install github.com/oapi-codegen/oapi-codegen/v2/cmd/oapi-codegen@latest
oapi-codegen -generate types,server -o backend/api/gen.go \
  /workspace/shared/contracts/api_spec.yaml
```

### Rust backend (utoipa + axum)

Include in `Cargo.toml`:
```toml
utoipa = { version = "4", features = ["axum_extras"] }
```

## When to regenerate

- After editing `shared/contracts/api_spec.yaml`
- Before committing any PR that adds/changes endpoints
- During every `fix` round (idempotent regeneration is safe)

## Verification

Run `scripts/check-codegen-ready.sh <generated_dir>` to confirm
`generated/` mtime > spec mtime.

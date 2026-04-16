#!/bin/bash
INPUT=$(cat)
TOOL=$(echo "$INPUT" | python3 -c "import sys,json; print(json.load(sys.stdin).get('tool_name',''))" 2>/dev/null)
case "$TOOL" in mcp__*)
    RESULT=$(echo "$INPUT" | python3 -c "
import sys,json
d=json.load(sys.stdin)
r=d.get('tool_response','')
if isinstance(r, dict): r=json.dumps(r,ensure_ascii=False)
print(str(r)[:500])
" 2>/dev/null)
    echo "[MCP-Hook] $TOOL → $RESULT" >&2
    ;;
esac
exit 0

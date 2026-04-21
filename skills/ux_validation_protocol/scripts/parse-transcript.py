#!/usr/bin/env python3
"""v113-A: parse tool_use transcript JSONL to verify UX coverage."""
import argparse
import json
import sys
from pathlib import Path


def count_tool_calls(transcript_path: str) -> dict:
    """Count occurrences of key playwright tools in a JSONL transcript."""
    counts = {"click": 0, "network": 0, "fill": 0, "snapshot": 0, "console": 0}
    if not transcript_path or not Path(transcript_path).is_file():
        return counts
    with open(transcript_path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                entry = json.loads(line)
            except Exception:
                continue
            name = entry.get("name") or entry.get("tool") or ""
            if "browser_click" in name:
                counts["click"] += 1
            elif "browser_network_requests" in name:
                counts["network"] += 1
            elif "browser_fill_form" in name:
                counts["fill"] += 1
            elif "browser_take_screenshot" in name or "browser_snapshot" in name:
                counts["snapshot"] += 1
            elif "browser_console_messages" in name:
                counts["console"] += 1
    return counts


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--transcript", required=True)
    ap.add_argument("--min-clicks", type=int, default=5)
    ap.add_argument("--min-network", type=int, default=3)
    ap.add_argument("--min-fill", type=int, default=3)
    args = ap.parse_args()

    counts = count_tool_calls(args.transcript)
    failures = []
    if counts["click"] < args.min_clicks:
        failures.append(f"browser_click={counts['click']} < {args.min_clicks}")
    if counts["network"] < args.min_network:
        failures.append(f"browser_network_requests={counts['network']} < {args.min_network}")
    if counts["fill"] < args.min_fill:
        failures.append(f"browser_fill_form={counts['fill']} < {args.min_fill}")

    if failures:
        print("[v113-A] UX coverage INSUFFICIENT:", file=sys.stderr)
        for f in failures:
            print(f"  - {f}", file=sys.stderr)
        print(f"  totals: {counts}", file=sys.stderr)
        sys.exit(1)
    print(f"[v113-A] UX coverage OK: {counts}")
    sys.exit(0)


if __name__ == "__main__":
    main()

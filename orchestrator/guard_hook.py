#!/usr/bin/env python3
"""PreToolUse hook script enforcing read-only & secret-file protection in discuss mode."""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

# Allow direct invocation as a standalone script
ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from orchestrator.guard import evaluate_tool_call  # noqa: E402


def _deny_response(cli: str, reason: str) -> str:
    if cli == "agy":
        return json.dumps({"decision": "deny", "reason": reason}, ensure_ascii=False)
    # Claude Code & Codex share PreToolUse hookSpecificOutput schema
    return json.dumps(
        {
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "permissionDecision": "deny",
                "permissionDecisionReason": reason,
            }
        },
        ensure_ascii=False,
    )


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--cli", choices=("claude", "codex", "agy"), default="claude")
    args = parser.parse_args()

    raw = sys.stdin.read()
    if not raw.strip():
        return 0

    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:
        # Fail closed on malformed payload for safety
        print(_deny_response(args.cli, "フック入力JSONの解析に失敗したためツール実行を拒否しました。"))
        return 0

    if args.cli == "agy":
        tool_call = payload.get("toolCall") or {}
        tool_name = str(tool_call.get("name") or "")
        tool_input = tool_call.get("args") or {}
    else:
        tool_name = str(payload.get("tool_name") or payload.get("toolName") or "")
        tool_input = payload.get("tool_input") or payload.get("toolInput") or {}

    allowed, reason = evaluate_tool_call(tool_name, tool_input)
    if not allowed:
        print(_deny_response(args.cli, reason))
        return 0

    return 0


if __name__ == "__main__":
    raise SystemExit(main())

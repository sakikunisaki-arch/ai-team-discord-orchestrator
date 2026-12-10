from __future__ import annotations

import json
import os
import re
import shlex
import sys
from pathlib import Path

# Sensitive filename / path patterns blocked in discuss mode
SENSITIVE_BASENAME_PATTERNS = [
    re.compile(r"^\.env(?:\..+)?$", re.IGNORECASE),
    re.compile(r"\.(?:pem|key|p12|pfx|jks|keystore|p8|mobileprovision|cer|crt|der|asc|gpg|kdbx)$", re.IGNORECASE),
    re.compile(r"^id_(?:rsa|ed25519|ecdsa|dsa)(?:\.pub)?$", re.IGNORECASE),
    re.compile(r"^(?:credentials|service[-_]?account.*)\.json$", re.IGNORECASE),
    re.compile(r"(?:^|[._-])(?:secret|signing|private[-_]?key)(?:[._-]|$)", re.IGNORECASE),
]

SENSITIVE_PATH_FRAGMENTS = (
    "/.ssh/",
    "/.aws/",
    "/.gnupg/",
    "/.kube/",
)

# Allowed git subcommands in read-only discuss mode
ALLOWED_GIT_SUBCOMMANDS = frozenset({"status", "diff", "log", "show"})

# Forbidden git subcommands / flags even inside git invocations
FORBIDDEN_GIT_FLAGS = frozenset({
    "-c",
    "--config",
    "--output",
    "-o",
    "--exec-path",
    "--git-dir",
    "--work-tree",
})

# Shell metacharacters that could smuggle write/redirect/chained commands
FORBIDDEN_SHELL_PATTERNS = [
    re.compile(r"[<>`]|&&|\|\||;|\$\("),
    re.compile(r"(?:^|\s)\|(?!\|)"),
    re.compile(r"\n|\r"),
]

# Write / destructive tool names across CLIs
WRITE_TOOL_NAMES = frozenset({
    "edit",
    "write",
    "notebookedit",
    "write_file",
    "edit_file",
    "replace_file_content",
    "multi_replace_file_content",
    "write_to_file",
    "apply_patch",
    "delete_file",
    "create_file",
})

PRIVATE_KEY_BLOCK_RE = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----",
    re.MULTILINE,
)


def is_sensitive_path(path_str: str) -> bool:
    """Return True if path_str refers to .env, private keys, signing keys, or secret files."""
    if not path_str:
        return False
    raw = path_str.strip().strip("'\"")
    if not raw:
        return False

    # Handle git object spec like "dc90af4:path/to/.env" or "HEAD:.env"
    if ":" in raw and not raw.startswith("/"):
        _, maybe_path = raw.split(":", 1)
        if maybe_path and is_sensitive_path(maybe_path):
            return True

    norm = raw.replace("\\", "/")
    lower = norm.lower()
    for frag in SENSITIVE_PATH_FRAGMENTS:
        if frag in lower or lower.endswith(frag.rstrip("/")):
            return True

    parts = [p for p in norm.split("/") if p and p != "."]
    for part in parts:
        for pat in SENSITIVE_BASENAME_PATTERNS:
            if pat.search(part):
                return True
    return False


def _extract_git_subcommand(tokens: list[str]) -> tuple[str | None, list[str]]:
    """Parse git [-C dir] [--no-pager] <subcommand> <args...> safely."""
    if not tokens or os.path.basename(tokens[0]) != "git":
        return None, []
    i = 1
    while i < len(tokens):
        tok = tokens[i]
        if tok in FORBIDDEN_GIT_FLAGS or any(tok.startswith(f"{flag}=") for flag in FORBIDDEN_GIT_FLAGS):
            return "__FORBIDDEN_FLAG__", []
        if tok == "-C":
            i += 2
            continue
        if tok in ("--no-pager", "--paginate", "-P"):
            i += 1
            continue
        if tok.startswith("-"):
            return "__FORBIDDEN_FLAG__", []
        return tok, tokens[i + 1 :]
    return None, []


def validate_readonly_shell_command(command: str) -> tuple[bool, str]:
    """Allow ONLY single non-destructive git status/diff/log/show commands without sensitive paths."""
    cmd = (command or "").strip()
    if not cmd:
        return False, "空のシェルコマンドは拒否されました。"

    for pat in FORBIDDEN_SHELL_PATTERNS:
        if pat.search(cmd):
            return False, "議論モードではパイプ・リダイレクト・コマンド連結を含むシェル実行は禁止されています。"

    try:
        tokens = shlex.split(cmd)
    except ValueError:
        return False, "シェルコマンドの構文を検証できないため拒否されました。"

    if not tokens:
        return False, "空のシェルコマンドは拒否されました。"

    if os.path.basename(tokens[0]) != "git":
        return (
            False,
            f"議論モードでは非破壊 git コマンド（git status / diff / log / show）以外のシェル実行は禁止されています: `{tokens[0]}`",
        )

    subcmd, rest = _extract_git_subcommand(tokens)
    if subcmd == "__FORBIDDEN_FLAG__":
        return False, "議論モードでは出力・設定変更系の git オプションは禁止されています。"
    if subcmd not in ALLOWED_GIT_SUBCOMMANDS:
        return (
            False,
            f"議論モードでは `git {subcmd or ''}` は禁止されています（許可: git status / diff / log / show のみ）。",
        )

    for arg in rest:
        if arg in FORBIDDEN_GIT_FLAGS or any(arg.startswith(f"{flag}=") for flag in FORBIDDEN_GIT_FLAGS):
            return False, f"議論モードではオプション `{arg}` は禁止されています。"
        if is_sensitive_path(arg):
            return False, f"機密ファイル（`{arg}`）の参照はセキュリティポリシーにより遮断されました。"

    return True, ""


def evaluate_tool_call(tool_name: str, tool_input: dict | None) -> tuple[bool, str]:
    """Evaluate a PreToolUse tool call across Claude Code / Codex / Antigravity."""
    name_norm = (tool_name or "").strip().lower()
    args = tool_input or {}

    if name_norm in WRITE_TOOL_NAMES:
        return False, f"議論モード（読み取り専用）では書き込み系ツール `{tool_name}` は禁止されています。"

    # Shell / Bash / Command tools
    if name_norm in ("bash", "run_command", "shell", "shell_command", "exec_command", "local_shell"):
        cmd = (
            args.get("command")
            or args.get("CommandLine")
            or args.get("cmd")
            or ""
        )
        if isinstance(cmd, list):
            cmd = " ".join(str(x) for x in cmd)
        return validate_readonly_shell_command(str(cmd))

    # File read / search / glob / grep tools: inspect all path-like arguments
    path_keys = (
        "file_path",
        "path",
        "Path",
        "AbsolutePath",
        "TargetFile",
        "SearchPath",
        "SearchDirectory",
        "DirectoryPath",
        "pattern",
        "Pattern",
        "Query",
        "glob",
    )
    for key in path_keys:
        val = args.get(key)
        if isinstance(val, str) and is_sensitive_path(val):
            return False, f"機密ファイル（`{val}`）の読み取り・検索はセキュリティポリシーにより遮断されました。"

    # Check nested string values conservatively for exact .env / key path references
    for key, val in args.items():
        if key in path_keys:
            continue
        if isinstance(val, str) and is_sensitive_path(val):
            return False, f"機密ファイル（`{val}`）へのアクセスはセキュリティポリシーにより遮断されました。"

    return True, ""


def redact_sensitive_output(text: str) -> str:
    """Defense-in-depth output scrubber so private keys never leak to Discord."""
    if not text:
        return text
    return PRIVATE_KEY_BLOCK_RE.sub("[REDACTED PRIVATE KEY]", text)


def _python_executable() -> str:
    return sys.executable or "python3"


def ensure_guard_files(base_dir: Path) -> dict[str, Path]:
    """Generate/refresh runtime read-only settings and hook files inside base_dir/.runtime_guards."""
    guard_dir = base_dir / ".runtime_guards"
    guard_dir.mkdir(parents=True, exist_ok=True)

    empty_cwd = guard_dir / "empty_cwd"
    empty_cwd.mkdir(parents=True, exist_ok=True)

    hook_script = (base_dir / "orchestrator" / "guard_hook.py").resolve()
    py_bin = _python_executable()

    # 1. Claude Code discuss-mode settings.json (permissions.deny + PreToolUse hook)
    claude_settings_path = guard_dir / "claude_discuss_settings.json"
    claude_settings = {
        "permissions": {
            "deny": [
                "Edit",
                "Write",
                "NotebookEdit",
                "Read(.env)",
                "Read(.env.*)",
                "Read(**/.env)",
                "Read(**/.env.*)",
                "Read(**/*.pem)",
                "Read(**/*.key)",
                "Read(**/*.p12)",
                "Read(**/*.pfx)",
                "Read(**/*.jks)",
                "Read(**/*.keystore)",
                "Read(**/*.p8)",
                "Read(**/*.mobileprovision)",
                "Read(**/*.cer)",
                "Read(**/*.crt)",
                "Read(**/*id_rsa*)",
                "Read(**/*id_ed25519*)",
                "Bash(git checkout*)",
                "Bash(git switch*)",
                "Bash(git reset*)",
                "Bash(git clean*)",
                "Bash(git restore*)",
                "Bash(git commit*)",
                "Bash(git push*)",
                "Bash(git merge*)",
                "Bash(git rebase*)",
                "Bash(git cherry-pick*)",
                "Bash(git stash*)",
            ]
        },
        "hooks": {
            "PreToolUse": [
                {
                    "matcher": ".*",
                    "hooks": [
                        {
                            "type": "command",
                            "command": f'"{py_bin}" "{hook_script}" --cli claude',
                            "timeout": 10,
                        }
                    ],
                }
            ]
        },
    }
    claude_settings_path.write_text(
        json.dumps(claude_settings, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

    # 2. Antigravity discuss-mode settings.json (session-only via --settings)
    agy_settings_path = guard_dir / "agy_discuss_settings.json"
    agy_settings = {
        "permissions": {
            "allow": [
                "command(git status)",
                "command(git diff)",
                "command(git log)",
                "command(git show)",
            ],
            "deny": [
                "write_file(*)",
                "edit_file(*)",
                "read_file(.env)",
                "read_file(.env.*)",
                "read_file(**/.env)",
                "read_file(**/.env.*)",
                "read_file(**/*.pem)",
                "read_file(**/*.key)",
                "read_file(**/*.p12)",
                "read_file(**/*.pfx)",
                "read_file(**/*.jks)",
                "read_file(**/*.keystore)",
                "read_file(**/*.p8)",
                "read_file(**/*.mobileprovision)",
                "read_file(**/*.cer)",
                "read_file(**/*.crt)",
                "read_file(**/*id_rsa*)",
                "read_file(**/*id_ed25519*)",
                "command(git checkout)",
                "command(git switch)",
                "command(git reset)",
                "command(git clean)",
                "command(git restore)",
                "command(git commit)",
                "command(git push)",
                "command(rm)",
                "command(touch)",
                "command(tee)",
                "command(mv)",
                "command(cp)",
                "command(mkdir)",
                "command(chmod)",
                "command(cat)",
                "command(head)",
                "command(tail)",
                "command(sed)",
                "command(awk)",
                "command(echo)",
                "command(printf)",
                "command(env)",
                "command(printenv)",
                "command(python)",
                "command(python3)",
                "command(node)",
                "command(perl)",
                "command(ruby)",
                "command(sh)",
                "command(bash)",
                "command(zsh)",
                "command(curl)",
                "command(wget)",
                "command(dd)",
                "command(install)",
                "command(ln)",
            ],
        }
    }
    agy_settings_path.write_text(
        json.dumps(agy_settings, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

    # 3. Codex discuss-mode CODEX_HOME (inherits ~/.codex/auth.json & config.toml, adds PreToolUse hook)
    codex_home = guard_dir / "codex_discuss_home"
    codex_home.mkdir(parents=True, exist_ok=True)
    real_codex_home = Path.home() / ".codex"
    for fname in ("auth.json", "config.toml", "version.json"):
        src = real_codex_home / fname
        dst = codex_home / fname
        if src.exists():
            if dst.is_symlink() or dst.exists():
                try:
                    if dst.is_symlink() and dst.resolve() == src.resolve():
                        continue
                    dst.unlink()
                except OSError:
                    continue
            try:
                dst.symlink_to(src)
            except OSError:
                pass

    codex_hooks_path = codex_home / "hooks.json"
    codex_hooks = {
        "hooks": {
            "PreToolUse": [
                {
                    "matcher": ".*",
                    "hooks": [
                        {
                            "type": "command",
                            "command": f'"{py_bin}" "{hook_script}" --cli codex',
                            "timeout": 10,
                        }
                    ],
                }
            ]
        }
    }
    codex_hooks_path.write_text(
        json.dumps(codex_hooks, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

    return {
        "guard_dir": guard_dir,
        "empty_cwd": empty_cwd,
        "claude_settings": claude_settings_path,
        "agy_settings": agy_settings_path,
        "codex_home": codex_home,
        "codex_hooks": codex_hooks_path,
    }

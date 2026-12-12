from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import tempfile
from dataclasses import dataclass
from pathlib import Path

from orchestrator.config import AgentConfig
from orchestrator.guard import ensure_guard_files, redact_sensitive_output

log = logging.getLogger("ai-orchestrator.runners")

QUOTA_ERROR_RE = re.compile(
    r"(?:"
    r"rate[\s_-]?limit(?:ed|\s+(?:exceeded|reached|error|hit))|"
    r"usage[\s_-]?limit(?:\s+(?:exceeded|reached))?|"
    r"quota[\s_-]+(?:exceeded|exhausted|limit|reached)|"
    r"insufficient_quota|"
    r"resource_exhausted|"
    r"too many requests|"
    r"\bhttp\s*429\b|\berror\s*429\b|"
    r"hit your limit|"
    r"you(?:'ve| have) reached (?:your )?(?:usage |rate )?limit|"
    r"limit reached|"
    r"out of (?:usage|credits|quota)|"
    r"credit balance is too low|"
    r"billing(?:\s+hard)?\s+limit|"
    r"usage cap|"
    r"capacity exhausted|"
    r"利用枠(?:の)?上限|使用量(?:の)?上限|上限に達しました|クォータ(?:超過|上限)|残高不足|クレジット不足"
    r")",
    re.IGNORECASE,
)


def is_quota_or_limit_error(text: str) -> bool:
    if not text:
        return False
    return bool(QUOTA_ERROR_RE.search(text))


class RunnerError(Exception):
    pass


class RunnerQuotaError(RunnerError):
    """Raised when an AI CLI cannot respond due to usage/rate/quota exhaustion."""


class RunnerTimeoutError(RunnerError):
    pass


class RunnerCancelledError(RunnerError):
    pass


@dataclass
class RunResult:
    output: str
    stderr: str
    returncode: int


class ProcessRegistry:
    """Tracks active CLI subprocesses per Discord channel so !stop can terminate them."""

    def __init__(self) -> None:
        self._procs: dict[int, set[asyncio.subprocess.Process]] = {}

    def register(self, channel_id: int, proc: asyncio.subprocess.Process) -> None:
        self._procs.setdefault(channel_id, set()).add(proc)

    def unregister(self, channel_id: int, proc: asyncio.subprocess.Process) -> None:
        bucket = self._procs.get(channel_id)
        if bucket:
            bucket.discard(proc)

    async def terminate_channel(self, channel_id: int) -> int:
        bucket = list(self._procs.get(channel_id, set()))
        killed = 0
        for proc in bucket:
            if proc.returncode is None:
                killed += 1
                try:
                    proc.terminate()
                except ProcessLookupError:
                    continue
        if killed:
            await asyncio.sleep(0.5)
            for proc in bucket:
                if proc.returncode is None:
                    try:
                        proc.kill()
                    except ProcessLookupError:
                        pass
        return killed


def build_cli_command(
    agent: AgentConfig,
    prompt: str,
    mode: str,
    workspace_dir: Path,
    tmp_output_path: str | None = None,
    code_access: bool = False,
    guard_files: dict[str, Path] | None = None,
) -> tuple[list[str], bytes | None]:
    if not agent.resolved_binary:
        raise RunnerError(
            f"{agent.name} のCLIバイナリ (`{agent.binary}`) が見つかりません。"
            "`config.yaml` のパスとインストール状態を確認してください。"
        )

    binary = agent.resolved_binary
    model_val = agent.model_for(mode)
    effort_val = agent.effort_for(mode)
    stdin_bytes: bytes | None = None
    is_work = mode == "work"
    effective_cwd = workspace_dir if (is_work or code_access) else (
        guard_files["empty_cwd"] if guard_files and "empty_cwd" in guard_files else workspace_dir
    )

    if agent.runner == "agy":
        cmd = [
            binary,
            "-p",
            prompt,
            "--disable-slash-commands",
            "--output-format",
            "json",
        ]
        if is_work:
            cmd.extend(["--mode", "accept-edits"])
        else:
            cmd.append("--sandbox")
            if guard_files and "agy_settings" in guard_files:
                cmd.extend(["--settings", str(guard_files["agy_settings"])])
        if model_val:
            cmd.extend(["--model", model_val])
        if effort_val:
            cmd.extend(["--effort", effort_val])
    elif agent.runner == "claude":
        if is_work:
            cmd = [
                binary,
                "-p",
                "--output-format",
                "text",
                "--permission-mode",
                "acceptEdits",
                "--no-session-persistence",
            ]
        elif code_access:
            cmd = [
                binary,
                "-p",
                "--output-format",
                "text",
                "--permission-mode",
                "plan",
                "--permission-prompts",
                "none",
                "--no-session-persistence",
                "--tools",
                "Read,Glob,Grep,Bash",
                "--allowedTools",
                "Read",
                "Glob",
                "Grep",
                "Bash(git status*)",
                "Bash(git diff*)",
                "Bash(git log*)",
                "Bash(git show*)",
                "--disallowedTools",
                "Edit",
                "Write",
                "NotebookEdit",
            ]
            if guard_files and "claude_settings" in guard_files:
                cmd.extend(["--settings", str(guard_files["claude_settings"])])
        else:
            cmd = [
                binary,
                "-p",
                "--output-format",
                "text",
                "--permission-mode",
                "plan",
                "--permission-prompts",
                "none",
                "--no-session-persistence",
                "--tools",
                "",
            ]
        if model_val:
            cmd.extend(["--model", model_val])
        if effort_val:
            cmd.extend(["--effort", effort_val])
        stdin_bytes = prompt.encode("utf-8")
    elif agent.runner == "codex":
        if is_work:
            cmd = [
                binary,
                "exec",
                "--skip-git-repo-check",
                "--sandbox",
                "workspace-write",
                "--color",
                "never",
                "-C",
                str(effective_cwd),
            ]
        else:
            cmd = [
                binary,
                "--ask-for-approval",
                "never",
                "exec",
                "--sandbox",
                "read-only",
                "--cd",
                str(effective_cwd),
                "--color",
                "never",
                "-c",
                'approval_policy="never"',
                "--dangerously-bypass-hook-trust",
            ]
            if not code_access:
                cmd.append("--skip-git-repo-check")
        if model_val:
            cmd.extend(["-m", model_val])
        if effort_val:
            cmd.extend(["-c", f'model_reasoning_effort="{effort_val}"'])
        if tmp_output_path:
            cmd.extend(["-o", tmp_output_path])
        cmd.append("-")
        stdin_bytes = prompt.encode("utf-8")
    else:
        raise RunnerError(f"未対応のrunner種別です: {agent.runner}")

    return cmd, stdin_bytes


def extract_agy_json_response(stdout_text: str) -> tuple[str, str | None]:
    """Extract (response_text, status) from `agy --output-format json` stdout."""
    text = stdout_text.strip()
    if not text:
        return "", None

    candidates = [text]
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    if len(lines) > 1:
        candidates.append(lines[-1])

    for cand in candidates:
        if not cand.startswith("{"):
            continue
        try:
            data = json.loads(cand)
        except json.JSONDecodeError:
            continue
        if isinstance(data, dict) and ("response" in data or "status" in data):
            resp = str(data.get("response") or "").strip()
            status = str(data.get("status")) if data.get("status") is not None else None
            return resp, status

    return text, None


async def _run_agent_once(
    agent: AgentConfig,
    prompt: str,
    mode: str,
    workspace_dir: Path,
    env: dict[str, str],
    channel_id: int,
    registry: ProcessRegistry,
    code_access: bool = False,
    base_dir: Path | None = None,
) -> RunResult:
    tmp_output_path: str | None = None
    if agent.runner == "codex":
        fd, tmp_output_path = tempfile.mkstemp(prefix="codex_out_", suffix=".txt")
        os.close(fd)

    guard_files: dict[str, Path] | None = None
    run_env = env.copy()
    effective_cwd = workspace_dir

    if mode != "work":
        guard_root = base_dir or Path(__file__).resolve().parent.parent
        guard_files = ensure_guard_files(guard_root)
        if not code_access:
            effective_cwd = guard_files["empty_cwd"]
        if agent.runner == "codex":
            run_env["CODEX_HOME"] = str(guard_files["codex_home"])

    try:
        cmd, stdin_bytes = build_cli_command(
            agent=agent,
            prompt=prompt,
            mode=mode,
            workspace_dir=effective_cwd,
            tmp_output_path=tmp_output_path,
            code_access=code_access,
            guard_files=guard_files,
        )
    except Exception:
        if tmp_output_path and os.path.exists(tmp_output_path):
            try:
                os.remove(tmp_output_path)
            except OSError:
                pass
        raise

    proc = await asyncio.create_subprocess_exec(
        *cmd,
        cwd=str(effective_cwd),
        env=run_env,
        stdin=asyncio.subprocess.PIPE if stdin_bytes is not None else asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    registry.register(channel_id, proc)

    try:
        try:
            stdout_b, stderr_b = await asyncio.wait_for(
                proc.communicate(input=stdin_bytes),
                timeout=agent.timeout_seconds,
            )
        except asyncio.TimeoutError as exc:
            try:
                proc.terminate()
                await asyncio.wait_for(proc.wait(), timeout=3.0)
            except Exception:
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass
            raise RunnerTimeoutError(
                f"{agent.name} がタイムアウトしました（{agent.timeout_seconds}秒）。"
            ) from exc
        except asyncio.CancelledError:
            if proc.returncode is None:
                try:
                    proc.terminate()
                except ProcessLookupError:
                    pass
            raise RunnerCancelledError(f"{agent.name} の実行が中断されました。")

        stdout_text = stdout_b.decode("utf-8", errors="replace").strip()
        stderr_text = stderr_b.decode("utf-8", errors="replace").strip()

        final_output = stdout_text
        if agent.runner == "agy":
            final_output, agy_status = extract_agy_json_response(stdout_text)
            if agy_status and agy_status != "SUCCESS" and not final_output:
                log.warning(
                    "agy returned non-SUCCESS status=%s (rc=%s, stderr=%s)",
                    agy_status,
                    proc.returncode,
                    stderr_text[:300],
                )
        elif tmp_output_path and os.path.exists(tmp_output_path):
            file_text = Path(tmp_output_path).read_text(encoding="utf-8", errors="replace").strip()
            if file_text:
                final_output = file_text

        if mode != "work" and final_output:
            final_output = redact_sensitive_output(final_output)

        returncode = proc.returncode or 0
        combined_diag = f"{stderr_text}\n{final_output}".strip()
        if returncode != 0 and is_quota_or_limit_error(combined_diag):
            snippet = (stderr_text or final_output)[:400]
            raise RunnerQuotaError(f"{agent.name} の使用量上限/レート制限を検知しました: {snippet}")
        if returncode == 0 and final_output and len(final_output) < 400 and is_quota_or_limit_error(final_output):
            raise RunnerQuotaError(f"{agent.name} の使用量上限/レート制限を検知しました: {final_output}")
        if returncode != 0 and not final_output:
            detail = stderr_text[:600] if stderr_text else f"終了コード {returncode}"
            raise RunnerError(f"{agent.name} の実行に失敗しました:\n```\n{detail}\n```")

        return RunResult(output=final_output, stderr=stderr_text, returncode=returncode)
    finally:
        registry.unregister(channel_id, proc)
        if tmp_output_path and os.path.exists(tmp_output_path):
            try:
                os.remove(tmp_output_path)
            except OSError:
                pass


async def run_agent_cli(
    agent: AgentConfig,
    prompt: str,
    mode: str,
    workspace_dir: Path,
    env: dict[str, str],
    channel_id: int,
    registry: ProcessRegistry,
    code_access: bool = False,
    base_dir: Path | None = None,
) -> RunResult:
    result = await _run_agent_once(
        agent=agent,
        prompt=prompt,
        mode=mode,
        workspace_dir=workspace_dir,
        env=env,
        channel_id=channel_id,
        registry=registry,
        code_access=code_access,
        base_dir=base_dir,
    )
    if result.output:
        return result

    log.warning(
        "%s returned empty output (rc=%s, stderr=%s). Retrying once...",
        agent.name,
        result.returncode,
        result.stderr[:300],
    )
    retry_prompt = (
        prompt
        + "\n\n【重要】直前の応答が空でした。ツール呼び出しや質問UIは一切使わず、"
        "通常のテキスト本文のみで簡潔に発言を出力してください。"
    )
    retry_result = await _run_agent_once(
        agent=agent,
        prompt=retry_prompt,
        mode=mode,
        workspace_dir=workspace_dir,
        env=env,
        channel_id=channel_id,
        registry=registry,
        code_access=code_access,
        base_dir=base_dir,
    )
    if not retry_result.output:
        log.warning(
            "%s still returned empty output after retry (rc=%s, stderr=%s).",
            agent.name,
            retry_result.returncode,
            retry_result.stderr[:300],
        )
    return retry_result

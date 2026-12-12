from __future__ import annotations

import glob
import os
import re
import shutil
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml
from dotenv import load_dotenv

WEBHOOK_ID_RE = re.compile(r"/webhooks/(\d+)/")


def extract_webhook_id(url: str) -> int | None:
    if not url:
        return None
    m = WEBHOOK_ID_RE.search(url)
    return int(m.group(1)) if m else None


def extract_webhook_ids(raw: str) -> list[int]:
    if not raw:
        return []
    ids: list[int] = []
    for part in raw.split(","):
        wid = extract_webhook_id(part.strip())
        if wid is not None and wid not in ids:
            ids.append(wid)
    return ids


@dataclass
class AgentConfig:
    id: str
    name: str
    enabled: bool
    runner: str
    binary: str
    webhook_env: str
    aliases: list[str]
    role: str
    timeout_seconds: int = 180
    webhook_url: str = ""
    webhook_id: int | None = None
    webhook_ids: list[int] = field(default_factory=list)
    bot_names: list[str] = field(default_factory=list)
    resolved_binary: str | None = None
    model: str = ""
    discuss_model: str = ""
    work_model: str = ""
    effort: str = ""
    discuss_effort: str = ""
    work_effort: str = ""

    def model_for(self, mode: str) -> str:
        if mode == "work" and self.work_model:
            return self.work_model
        if mode != "work" and self.discuss_model:
            return self.discuss_model
        return self.model

    def effort_for(self, mode: str) -> str:
        if mode == "work" and self.work_effort:
            return self.work_effort
        if mode != "work" and self.discuss_effort:
            return self.discuss_effort
        return self.effort

    def matches(self, token: str) -> bool:
        cleaned = token.strip().lstrip("@").lower()
        if not cleaned:
            return False
        return cleaned == self.id.lower() or cleaned in [a.lower() for a in self.aliases]


@dataclass
class ChannelSetting:
    code_access: bool | None = None
    repo: Path | None = None
    tech_lead: str | None = None


@dataclass
class OrchestratorConfig:
    bot_token: str
    allowed_channel_ids: set[int]
    allowed_user_ids: set[int]
    workspace_dir: Path
    max_turns: int
    history_limit: int
    default_timeout_seconds: int
    default_order: list[str]
    extra_paths: list[str]
    user_display_name: str = "ユーザー"
    auto_reply_without_mention: str = "all_once"
    code_access_default: bool = False
    default_repo: Path | None = None
    disallowed_broad_roots: list[Path] = field(default_factory=list)
    channel_settings: dict[int, ChannelSetting] = field(default_factory=dict)
    require_tech_lead_in_new_channel: bool = True
    base_dir: Path = field(default_factory=lambda: Path(__file__).resolve().parent.parent)
    agents: dict[str, AgentConfig] = field(default_factory=dict)

    def validate_code_repo(self, candidate: Path) -> tuple[bool, str]:
        resolved = candidate.expanduser().resolve()
        if not resolved.is_dir():
            return False, f"指定されたディレクトリが見つかりません: `{resolved}`"
        for broad in self.disallowed_broad_roots:
            if resolved == broad.expanduser().resolve():
                return (
                    False,
                    f"`{resolved}` は広すぎる親ディレクトリのためコード参照対象にできません。"
                    "個別のリポジトリディレクトリ（例: `/path/to/your-repo`）を指定してください。",
                )
        return True, ""

    def enabled_agents(self) -> list[AgentConfig]:
        return [a for a in self.agents.values() if a.enabled]

    def find_agent(self, token: str) -> AgentConfig | None:
        for agent in self.agents.values():
            if agent.matches(token):
                return agent
        return None

    def build_subprocess_env(self) -> dict[str, str]:
        env = os.environ.copy()
        existing = env.get("PATH", "")
        parts = [p for p in self.extra_paths if p]
        if existing:
            parts.append(existing)
        # Preserve order while deduplicating
        seen: set[str] = set()
        deduped: list[str] = []
        for entry in ":".join(parts).split(":"):
            if entry and entry not in seen:
                seen.add(entry)
                deduped.append(entry)
        env["PATH"] = ":".join(deduped)
        return env


def _parse_int_set(raw: str | None) -> set[int]:
    if not raw:
        return set()
    result: set[int] = set()
    for part in raw.split(","):
        s = part.strip()
        if s.isdigit():
            result.add(int(s))
    return result


def _resolve_binary(binary: str, search_path: str) -> str | None:
    if not binary:
        return None
    expanded = os.path.expanduser(binary)
    if os.path.isabs(expanded):
        if os.path.isfile(expanded) and os.access(expanded, os.X_OK):
            return expanded
        # Fallback to basename in PATH
        return shutil.which(os.path.basename(expanded), path=search_path)
    return shutil.which(expanded, path=search_path)


def _expand_extra_paths(raw_paths: list[Any]) -> list[str]:
    expanded: list[str] = []
    for item in raw_paths:
        pattern = os.path.expanduser(str(item))
        if any(ch in pattern for ch in "*?["):
            matches = sorted(p for p in glob.glob(pattern) if os.path.isdir(p))
            expanded.extend(matches)
        elif pattern:
            expanded.append(pattern)
    return expanded


def load_config(
    base_dir: Path | None = None,
    config_filename: str = "config.yaml",
) -> OrchestratorConfig:
    root = base_dir or Path(__file__).resolve().parent.parent
    load_dotenv(root / ".env")

    yaml_path = root / config_filename
    if not yaml_path.exists():
        raise FileNotFoundError(
            f"`{yaml_path.name}` が見つかりません。まず `cp config.example.yaml config.yaml` を実行して設定ファイルを作成してください。"
        )
    with yaml_path.open("r", encoding="utf-8") as f:
        raw: dict[str, Any] = yaml.safe_load(f) or {}

    orch = raw.get("orchestrator", {})
    extra_paths = _expand_extra_paths(raw.get("extra_paths", []))
    combined_path = ":".join(extra_paths + [os.environ.get("PATH", "")])

    workspace_raw = os.getenv("WORKSPACE_DIR", "").strip()
    workspace_dir = Path(os.path.expanduser(workspace_raw)).resolve() if workspace_raw else root.resolve()

    default_timeout = int(orch.get("default_timeout_seconds", 180))

    agents: dict[str, AgentConfig] = {}
    for agent_id, spec in (raw.get("agents") or {}).items():
        webhook_env = str(spec.get("webhook_env", ""))
        webhook_raw = os.getenv(webhook_env, "").strip() if webhook_env else ""
        webhook_url = webhook_raw.split(",")[0].strip() if webhook_raw else ""
        webhook_ids = extract_webhook_ids(webhook_raw)
        binary = str(spec.get("binary", ""))
        runner = str(spec.get("runner", "manual"))
        resolved = None if runner in ("manual", "external_bot") else _resolve_binary(binary, combined_path)

        agents[agent_id] = AgentConfig(
            id=agent_id,
            name=str(spec.get("name", agent_id)),
            enabled=bool(spec.get("enabled", True)),
            runner=runner,
            binary=binary,
            webhook_env=webhook_env,
            aliases=[str(a) for a in spec.get("aliases", [agent_id])],
            role=str(spec.get("role", "")),
            timeout_seconds=int(spec.get("timeout_seconds", default_timeout)),
            webhook_url=webhook_url,
            webhook_id=webhook_ids[0] if webhook_ids else None,
            webhook_ids=webhook_ids,
            bot_names=[str(b) for b in spec.get("bot_names", [])],
            resolved_binary=resolved,
            model=str(spec.get("model", "") or "").strip(),
            discuss_model=str(spec.get("discuss_model", "") or "").strip(),
            work_model=str(spec.get("work_model", "") or "").strip(),
            effort=str(spec.get("effort", "") or "").strip(),
            discuss_effort=str(spec.get("discuss_effort", "") or "").strip(),
            work_effort=str(spec.get("work_effort", "") or "").strip(),
        )

    default_repo_raw = str(orch.get("default_repo", "") or "").strip()
    default_repo = Path(os.path.expanduser(default_repo_raw)).resolve() if default_repo_raw else None
    disallowed_broad_roots = [
        Path(os.path.expanduser(str(p))).resolve()
        for p in (orch.get("disallowed_broad_roots") or [])
        if str(p).strip()
    ]
    channel_settings: dict[int, ChannelSetting] = {}
    for ch_key, ch_spec in (orch.get("channel_settings") or {}).items():
        if not str(ch_key).strip().isdigit() or not isinstance(ch_spec, dict):
            continue
        ch_id = int(str(ch_key).strip())
        ch_ca = ch_spec.get("code_access")
        ch_repo_raw = str(ch_spec.get("repo", "") or "").strip()
        ch_lead_raw = str(ch_spec.get("tech_lead", "") or "").strip().lower()
        channel_settings[ch_id] = ChannelSetting(
            code_access=bool(ch_ca) if ch_ca is not None else None,
            repo=Path(os.path.expanduser(ch_repo_raw)).resolve() if ch_repo_raw else None,
            tech_lead=ch_lead_raw or None,
        )

    return OrchestratorConfig(
        bot_token=os.getenv("DISCORD_BOT_TOKEN", "").strip(),
        allowed_channel_ids=_parse_int_set(os.getenv("ALLOWED_CHANNEL_IDS")),
        allowed_user_ids=_parse_int_set(os.getenv("ALLOWED_USER_IDS")),
        workspace_dir=workspace_dir,
        max_turns=int(orch.get("max_turns", 6)),
        history_limit=int(orch.get("history_limit", 20)),
        default_timeout_seconds=default_timeout,
        default_order=[str(x) for x in orch.get("default_order", list(agents.keys()))],
        extra_paths=extra_paths,
        user_display_name=str(orch.get("user_display_name", "ユーザー") or "ユーザー").strip(),
        auto_reply_without_mention=str(orch.get("auto_reply_without_mention", "all_once")).strip().lower(),
        code_access_default=bool(orch.get("code_access_default", False)),
        default_repo=default_repo,
        disallowed_broad_roots=disallowed_broad_roots,
        channel_settings=channel_settings,
        require_tech_lead_in_new_channel=bool(orch.get("require_tech_lead_in_new_channel", True)),
        base_dir=root.resolve(),
        agents=agents,
    )

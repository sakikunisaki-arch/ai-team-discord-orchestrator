from __future__ import annotations

import json
import logging
from pathlib import Path

log = logging.getLogger("ai-orchestrator.state")


class RuntimeState:
    """Persists dynamic per-channel Tech Lead assignments and skipped AI agents."""

    def __init__(self, state_path: Path) -> None:
        self.path = state_path
        self.channel_tech_lead: dict[int, str] = {}
        self.skipped_agents: dict[str, str] = {}
        self.load()

    def load(self) -> None:
        if not self.path.exists():
            return
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except Exception as exc:
            log.warning("Failed to load state file %s: %s", self.path, exc)
            return

        if isinstance(raw, dict):
            leads = raw.get("channel_tech_lead") or {}
            if isinstance(leads, dict):
                self.channel_tech_lead = {
                    int(k): str(v)
                    for k, v in leads.items()
                    if str(k).isdigit() and isinstance(v, str) and v
                }
            skipped = raw.get("skipped_agents") or {}
            if isinstance(skipped, dict):
                self.skipped_agents = {
                    str(k): str(v) for k, v in skipped.items() if isinstance(k, str) and k
                }

    def save(self) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            payload = {
                "channel_tech_lead": {str(k): v for k, v in self.channel_tech_lead.items()},
                "skipped_agents": self.skipped_agents,
            }
            self.path.write_text(
                json.dumps(payload, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
        except Exception as exc:
            log.warning("Failed to save state file %s: %s", self.path, exc)

    def set_tech_lead(self, channel_id: int, agent_id: str) -> None:
        self.channel_tech_lead[channel_id] = agent_id
        self.save()

    def clear_tech_lead(self, channel_id: int) -> None:
        if channel_id in self.channel_tech_lead:
            self.channel_tech_lead.pop(channel_id, None)
            self.save()

    def skip_agent(self, agent_id: str, reason: str = "手動スキップ") -> None:
        self.skipped_agents[agent_id] = reason
        self.save()

    def resume_agent(self, agent_id: str) -> bool:
        existed = agent_id in self.skipped_agents
        if existed:
            self.skipped_agents.pop(agent_id, None)
            self.save()
        return existed

    def is_skipped(self, agent_id: str) -> bool:
        return agent_id in self.skipped_agents

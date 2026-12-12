from __future__ import annotations

import re
from dataclasses import dataclass, field

from orchestrator.config import AgentConfig

NEXT_LINE_RE = re.compile(
    r"^\s*(?:[*_`>\-]+\s*)?NEXT\s*[:：]\s*(.+?)\s*(?:[*_`]+)?\s*$",
    re.IGNORECASE,
)
MENTION_RE = re.compile(r"@([A-Za-z0-9_\-\u3040-\u30ff\u4e00-\u9fff]+)")
TECH_LEAD_KEYWORD_RE = re.compile(r"(?:テックリード|tech\s*lead|techlead)", re.IGNORECASE)
TECH_LEAD_ACTION_RE = re.compile(
    r"(?:にして|にする|お願い|変更|交代|任せ|担当|割り当て|割当|指名|決める|決定|で(?:いい|よい|OK|おねがい|進めて|いく)?|set|assign|change|[:：])",
    re.IGNORECASE,
)
SKIP_KEYWORD_RE = re.compile(
    r"(?:スキップ|お休み|休止|停止|外して|抜いて|応答でき(?:ない|ません)|使用量(?:を)?使い切|利用枠(?:を)?使い切|上限に達|クォータ切れ|skip|pause)",
    re.IGNORECASE,
)
RESUME_KEYWORD_RE = re.compile(
    r"(?:復帰|再開|スキップ解除|戻して|resume|unskip)",
    re.IGNORECASE,
)
DISCUSS_TURNS_RE = re.compile(
    r"(?:(\d{1,2})\s*(?:ターン|往復)[^\n。]{0,12}議論|議論[^\n。]{0,12}(\d{1,2})\s*(?:ターン|往復))",
    re.IGNORECASE,
)
DISCUSS_REQUEST_RE = re.compile(
    r"議論(?:して|してみて|しよう|をお願い|を始め|を進め|ください)",
    re.IGNORECASE,
)


@dataclass
class ControlDirectives:
    tech_lead: AgentConfig | None = None
    skip_agents: list[AgentConfig] = field(default_factory=list)
    resume_agents: list[AgentConfig] = field(default_factory=list)
    remaining_text: str = ""


def _find_agents_in_line(line: str, agents: dict[str, AgentConfig]) -> list[AgentConfig]:
    mentioned = extract_mentioned_agents(line, agents)
    if mentioned:
        return mentioned
    lower = line.lower()
    matched: list[AgentConfig] = []
    for agent in agents.values():
        if not agent.enabled:
            continue
        candidates = [agent.id.lower(), agent.name.lower(), *(a.lower() for a in agent.aliases)]
        if any(c and c in lower for c in candidates):
            matched.append(agent)
    return matched


def _effective_role(member: AgentConfig, tech_lead_id: str | None) -> str:
    base_role = member.role
    if not tech_lead_id or tech_lead_id == "__none__":
        return base_role
    if member.id == tech_lead_id:
        if "テックリード" in base_role:
            return f"【テックリード担当】{base_role}"
        return f"【テックリード担当】全体方針の整理・議論の進行・タスク統合を担当。加えて {base_role}"
    cleaned = re.sub(r"を担当するテックリード", "を担当", base_role)
    cleaned = re.sub(r"テックリード[・、\s]*", "", cleaned).strip()
    return cleaned or base_role


def detect_tech_lead_change(text: str, agents: dict[str, AgentConfig]) -> AgentConfig | None:
    """Detect natural-language Tech Lead assignment line-by-line (e.g. 'テックリードを@claudeにして')."""
    if not text:
        return None
    for line in text.splitlines():
        if not TECH_LEAD_KEYWORD_RE.search(line) or not TECH_LEAD_ACTION_RE.search(line):
            continue
        found = _find_agents_in_line(line, agents)
        if len(found) == 1:
            return found[0]
    return None


def extract_control_directives(text: str, agents: dict[str, AgentConfig]) -> ControlDirectives:
    """Extract per-line natural-language Tech Lead / skip / resume directives and return remaining body."""
    directives = ControlDirectives()
    if not text:
        return directives

    kept_lines: list[str] = []
    skip_seen: set[str] = set()
    resume_seen: set[str] = set()

    for line in text.splitlines():
        stripped = line.strip()
        if not stripped:
            kept_lines.append(line)
            continue

        if TECH_LEAD_KEYWORD_RE.search(stripped) and TECH_LEAD_ACTION_RE.search(stripped):
            found = _find_agents_in_line(stripped, agents)
            if len(found) == 1:
                directives.tech_lead = found[0]
                continue

        if SKIP_KEYWORD_RE.search(stripped) and not RESUME_KEYWORD_RE.search(stripped):
            found = _find_agents_in_line(stripped, agents)
            if found:
                for ag in found:
                    if ag.id not in skip_seen:
                        skip_seen.add(ag.id)
                        directives.skip_agents.append(ag)
                continue

        if RESUME_KEYWORD_RE.search(stripped):
            found = _find_agents_in_line(stripped, agents)
            if found:
                for ag in found:
                    if ag.id not in resume_seen:
                        resume_seen.add(ag.id)
                        directives.resume_agents.append(ag)
                continue

        kept_lines.append(line)

    directives.remaining_text = "\n".join(kept_lines).strip()
    return directives


def detect_discussion_turns(text: str, default_turns: int) -> int | None:
    """Detect natural-language multi-turn discussion requests (e.g. 'まずは10ターン議論してみてください')."""
    if not text:
        return None
    m = DISCUSS_TURNS_RE.search(text)
    if m:
        raw_num = m.group(1) or m.group(2)
        if raw_num and raw_num.isdigit():
            return max(1, min(20, int(raw_num)))
    if DISCUSS_REQUEST_RE.search(text):
        return default_turns
    return None


def match_single_agent_reply(text: str, agents: dict[str, AgentConfig]) -> AgentConfig | None:
    """Match a short reply selecting one agent (e.g. 'Claude', '@codex', 'Antigravityで')."""
    cleaned = text.strip()
    if not cleaned or len(cleaned) > 60:
        return None
    mentioned = extract_mentioned_agents(cleaned, agents)
    if len(mentioned) == 1:
        return mentioned[0]
    lower = cleaned.lower()
    matched: list[AgentConfig] = []
    for agent in agents.values():
        if not agent.enabled:
            continue
        candidates = [agent.id.lower(), agent.name.lower(), *(a.lower() for a in agent.aliases)]
        if any(c and c in lower for c in candidates):
            matched.append(agent)
    return matched[0] if len(matched) == 1 else None


@dataclass
class ChatEntry:
    speaker: str
    content: str


@dataclass
class ParsedResponse:
    body: str
    next_agent_id: str | None = None
    is_done: bool = False
    wait_for_user: bool = False
    raw_next: str | None = None


def build_prompt(
    agent: AgentConfig,
    all_agents: dict[str, AgentConfig],
    history: list[ChatEntry],
    mode: str,
    workspace_dir: str,
    turn_index: int = 1,
    max_turns: int = 1,
    extra_instruction: str = "",
    code_access: bool = False,
    user_display_name: str = "ユーザー",
    tech_lead_id: str | None = None,
    skipped_agent_ids: set[str] | None = None,
) -> str:
    skipped = skipped_agent_ids or set()
    team_lines: list[str] = []
    handoff_targets: list[str] = []
    external_bots: list[AgentConfig] = []
    for member in all_agents.values():
        if member.enabled and member.id in skipped:
            status = "一時スキップ中（使用量上限または手動停止中・引き継ぎ不可）"
        elif member.enabled:
            status = "常駐（リアルタイム自動応答）"
        elif member.runner == "external_bot":
            bot_label = "/".join(member.bot_names) if member.bot_names else "外部Bot"
            status = f"常駐メンバー（{bot_label}・非同期ポーリングで自律応答／遅延あり）"
            external_bots.append(member)
        else:
            status = "手動合流（ユーザー経由で発言）"
        me_tag = " ← あなた" if member.id == agent.id else ""
        eff_role = _effective_role(member, tech_lead_id)
        team_lines.append(f"- {member.name} (`@{member.id}`): {eff_role} [{status}]{me_tag}")
        if member.enabled and member.id != agent.id and member.id not in skipped:
            handoff_targets.append(f"`@{member.id}`")

    if mode == "work":
        mode_desc = (
            "【作業実行モード】指定されたワークスペース内でファイルの編集・作成やコマンド実行を行って構いません。\n"
            "作業完了後、変更点・確認結果・残課題をDiscordメンバー（人間および他のAI）にわかりやすく簡潔に報告してください。"
        )
    elif code_access:
        mode_desc = (
            "【議論・設計モード（読み取り専用・実コード参照 ON）】\n"
            f"- 対象リポジトリ（`{workspace_dir}`）を読み取り専用で参照できます。ファイルの作成・編集・削除・ブランチ切替はCLI側で技術的に遮断されています。\n"
            "- 他ブランチや過去コミットの確認は `git checkout` を禁止とし、必ず `git show <ref>:<path>` や `git log` / `git diff` 等の非破壊参照のみを使用してください。\n"
            "- `.env`、秘密鍵、署名用鍵ファイル等の機密ファイルは読み取り禁止であり、Discordへ絶対に転記しないでください。\n"
            "- コードに関する根拠は必ず「コミットID・ファイルパス・行番号」で具体的に示してください。\n"
            "- ビルド・テストは実行せず、合格判定は実行セッション（`!work` 等）の報告に依ってください。\n"
            "- ツールによる質問UI（ask_question等）や計画アーティファクト作成は使わず、必ず通常のテキスト本文として発言を出力してください。\n"
            "- 人間にも読みやすいよう、1回の発言は要点を絞って400〜900文字程度にまとめてください。"
        )
    else:
        mode_desc = (
            "【議論・設計モード（コード参照 OFF）】\n"
            "- 現在このチャンネルではローカルリポジトリのコード参照が OFF です。ファイル操作やコード探索は行わず、会話履歴と設計知識をもとに議論してください。\n"
            "- コードに関する根拠は提示済みのコミットID・ファイルパス・行番号に基づき、未確認の実装を推測で断定しないでください。\n"
            "- ビルド・テストは実行せず、合格判定は実行セッションの報告に依ってください。\n"
            "- ツールによる質問UI（ask_question等）や計画アーティファクト作成は使わず、必ず通常のテキスト本文として発言を出力してください。\n"
            "- 人間にも読みやすいよう、1回の発言は要点を絞って400〜900文字程度にまとめてください。"
        )

    is_last_turn = turn_index >= max_turns
    if max_turns <= 1:
        handoff_rule = (
            "返答の末尾に制御行 `NEXT: USER` を1行だけ付けてください。"
        )
    elif is_last_turn:
        handoff_rule = (
            f"今回が最終ターン（{turn_index}/{max_turns}）です。これまでの議論の合意点と次のアクション案（誰が何を担当するか）を簡潔にまとめ、"
            "末尾に必ず `NEXT: USER` または `NEXT: DONE` を1行だけ付けてください。"
        )
    else:
        targets_str = " / ".join(handoff_targets) if handoff_targets else "なし"
        handoff_rule = (
            f"現在 {turn_index}/{max_turns} ターン目です。返答の**最後の1行**に、次の進行を示す制御行を必ず1行だけ書いてください：\n"
            f"- 他のAIに意見を求めたり引き継ぎたいとき: `NEXT: @<相手ID>`（指定可能: {targets_str}）\n"
            "- 人間（ユーザー）の確認・承認・追加情報が必要なとき: `NEXT: USER`\n"
            "- 議論や分担が十分まとまり完了したとき: `NEXT: DONE`"
        )

    transcript_lines = [f"[{entry.speaker}]\n{entry.content}" for entry in history]
    transcript = "\n\n---\n\n".join(transcript_lines) if transcript_lines else "（まだ会話履歴はありません）"

    workspace_label = workspace_dir if (mode == "work" or code_access) else "（コード参照 OFF）"
    my_role = _effective_role(agent, tech_lead_id)
    lead_name = (
        all_agents[tech_lead_id].name
        if tech_lead_id and tech_lead_id in all_agents
        else "未指定"
    )
    sections = [
        f"あなたは複数のAIと人間（{user_display_name}）が協業するDiscord会議室のメンバー「{agent.name}」です。",
        f"役割: {my_role}",
        f"このチャンネルのテックリード担当: {lead_name}",
        f"対象リポジトリ / ワークスペース: {workspace_label}",
        "",
        "## チームメンバー",
        "\n".join(team_lines),
        "",
        "## 現在のモード",
        mode_desc,
    ]

    for ext in external_bots:
        bot_label = "/".join(ext.bot_names) if ext.bot_names else ext.name
        sections.extend([
            "",
            f"## {ext.name}（{bot_label}）との協業ルール",
            f"- {ext.name} は専用ボット「{bot_label}」としてサーバーに参加し、非同期ポーリングで自律確認する常駐メンバーです（{user_display_name}の手動転送は不要）。",
            f"- 発言本文に `@{ext.id}`（または `!{ext.id}`）を含めると、{ext.name} が直近の文脈を読んで自律的に返信します。",
            f"- 担当領域（{ext.role}）に関する依頼は `@{ext.id}` 宛に直接投げ、タスク分担にも遅延ありの常駐メンバーとして組み込んでください。",
            f"- ポーリング方式のため返信には遅延があります。即時応答は前提にせず、現在の議論ターンの末尾制御行には `NEXT: @{ext.id}` を書かないでください（依頼は本文中に書き、制御行は他のリアルタイムAIまたは `NEXT: USER` / `NEXT: DONE` にする）。",
            f"- 不要な再起動・ループを防ぐため、単なるお礼や相槌だけの返答には `@{ext.id}` や `!{ext.id}` を含めないでください（新たな依頼をするときだけ使用）。",
            f"- {user_display_name}の意思決定が必要な事項や取り消しにくい操作については、{ext.name} は Discord 上で実行せず{user_display_name}へ確認に回します。",
        ])

    sections.extend([
        "",
        "## 会話ルール",
        "- 人間にもわかる自然な日本語で話してください。",
        "- 他のAIやユーザーの発言を踏まえ、単なる繰り返しではなく具体的な提案・反論・補足・分担案を出してください。",
        "- 自分の名前プレフィックス（例: `[Claude Code]`）は出力の先頭に付けないでください（Discord側で自動表示されます）。",
        f"- {handoff_rule}",
    ])

    if extra_instruction:
        sections.extend(["", "## 今回の追加指示", extra_instruction])

    sections.extend([
        "",
        "## これまでのDiscord会話履歴（古い順）",
        transcript,
        "",
        f"上記の流れを踏まえ、{agent.name} として返答してください。",
    ])

    return "\n".join(sections)


def parse_agent_response(raw_text: str, agents: dict[str, AgentConfig]) -> ParsedResponse:
    lines = raw_text.strip().splitlines()
    next_raw: str | None = None
    next_line_idx: int | None = None

    # Inspect from bottom up, ignoring trailing blank lines
    for idx in range(len(lines) - 1, -1, -1):
        line = lines[idx].strip()
        if not line:
            continue
        match = NEXT_LINE_RE.match(line)
        if match:
            next_raw = match.group(1).strip()
            next_line_idx = idx
        break

    if next_line_idx is not None:
        body_lines = lines[:next_line_idx] + lines[next_line_idx + 1 :]
        body = "\n".join(body_lines).strip()
    else:
        body = raw_text.strip()

    if not next_raw:
        return ParsedResponse(body=body)

    upper = next_raw.upper()
    if "DONE" in upper or "終了" in next_raw or "完了" in next_raw:
        return ParsedResponse(body=body, is_done=True, raw_next=next_raw)
    if "USER" in upper or "HUMAN" in upper or "ユーザー" in next_raw or "人間" in next_raw:
        return ParsedResponse(body=body, wait_for_user=True, raw_next=next_raw)

    # Check mention tokens first, then plain words
    tokens = MENTION_RE.findall(next_raw)
    if not tokens:
        tokens = re.split(r"[\s,、/]+", next_raw)

    for token in tokens:
        for agent in agents.values():
            if agent.enabled and agent.matches(token):
                return ParsedResponse(body=body, next_agent_id=agent.id, raw_next=next_raw)

    return ParsedResponse(body=body, raw_next=next_raw)


def extract_mentioned_agents(text: str, agents: dict[str, AgentConfig]) -> list[AgentConfig]:
    """Return enabled agents referenced via @name in order (or all enabled if @all)."""
    tokens = MENTION_RE.findall(text)
    if not tokens:
        return []

    if any(t.lower() in ("all", "everyone", "全員") for t in tokens):
        return [a for a in agents.values() if a.enabled]

    matched: list[AgentConfig] = []
    seen: set[str] = set()
    for token in tokens:
        for agent in agents.values():
            if agent.enabled and agent.id not in seen and agent.matches(token):
                seen.add(agent.id)
                matched.append(agent)
                break
    return matched


def is_muse_only_message(text: str, agents: dict[str, AgentConfig]) -> bool:
    """Return True when a message targets Muse (@muse / !muse) without mentioning real-time AIs."""
    if extract_mentioned_agents(text, agents):
        return False
    stripped = text.lstrip()
    if stripped.lower().startswith("!muse"):
        return True
    muse = agents.get("muse")
    if not muse:
        return False
    tokens = MENTION_RE.findall(stripped)
    return any(muse.matches(tok) for tok in tokens)


def split_discord_message(text: str, limit: int = 1900) -> list[str]:
    """Split text into Discord-safe chunks while keeping code blocks intact."""
    content = text.strip()
    if not content:
        return []
    if len(content) <= limit:
        return [content]

    chunks: list[str] = []
    current_lines: list[str] = []
    current_len = 0
    open_fence: str | None = None

    for line in content.splitlines():
        # Handle single overly long line
        segments = [line[i : i + limit - 20] for i in range(0, len(line), limit - 20)] if len(line) > limit - 20 else [line]

        for seg in segments:
            add_len = len(seg) + (1 if current_lines else 0)
            reserve = 5 if open_fence else 0
            if current_lines and current_len + add_len + reserve > limit:
                if open_fence:
                    current_lines.append("```")
                chunks.append("\n".join(current_lines))
                current_lines = [open_fence] if open_fence else []
                current_len = len(open_fence) if open_fence else 0

            current_lines.append(seg)
            current_len += len(seg) + (1 if len(current_lines) > 1 else 0)

            stripped = seg.strip()
            if stripped.startswith("```"):
                if open_fence is None:
                    open_fence = stripped
                else:
                    open_fence = None

    if current_lines:
        chunks.append("\n".join(current_lines))

    return chunks

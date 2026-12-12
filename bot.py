from __future__ import annotations

import asyncio
import logging
from pathlib import Path

import aiohttp
import discord

from orchestrator.config import AgentConfig, OrchestratorConfig, load_config
from orchestrator.protocol import (
    ChatEntry,
    build_prompt,
    detect_discussion_turns,
    detect_tech_lead_change,
    extract_control_directives,
    extract_mentioned_agents,
    is_muse_only_message,
    match_single_agent_reply,
    parse_agent_response,
    split_discord_message,
)
from orchestrator.runners import (
    ProcessRegistry,
    RunnerCancelledError,
    RunnerError,
    RunnerQuotaError,
    RunnerTimeoutError,
    run_agent_cli,
)
from orchestrator.state import RuntimeState

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
log = logging.getLogger("ai-orchestrator")


HELP_TEXT = """**AIチーム会議オーケストレーター コマンド一覧**
- `!discuss <議題>` … AI全員（Antigravity / Claude Code / Codex）で自動議論を開始（読み取り専用・最大6ターン）
- `!discuss <回数> <議題>` … ターン上限を指定して議論を開始（例: `!discuss 4 API設計を決めたい`）
- `!ask @claude <質問>` … 指定したAIだけに質問（複数指定や `@all` も可）
- `@claude <メッセージ>` / `@all <メッセージ>` … 特定のAI（または全員）を指定して質問
- `（メンションなしで普通に投稿）` … AI全員（Antigravity → Claude Code → Codex）が1回ずつ順番に自動返答
- `!memo <内容>` / `// <内容>` … AIに反応させずにメモだけ残す
- `!work @codex <タスク>` … 指定したAIを**作業モード（ファイル編集可）**で1回実行し、結果を報告
- `@muse <依頼>` / `!muse <依頼>` … 外部常駐ボット（設定時）へ調査・要約を直接依頼（非同期応答）
- `!model` … 各AIの使用モデルを確認・一時変更（例: `!model @claude sonnet` / `!model @claude discuss haiku`）
- `!lead` / `!lead @claude` / `!lead skip` … このチャンネルの**テックリード担当**を確認・変更（「テックリードはClaudeで」など自然文でも変更可）
- `!skip @codex` / `!resume @codex` / `!skip` … 使用量上限や温存したいAIを手動スキップ・復帰（上限エラー時は自動でスキップして続行）
- `!code` / `!code on` / `!code off` / `!code repo <絶対パス>` … 議論モードの**実コード参照（読み取り専用）**をチャンネル単位で ON/OFF・対象リポジトリ切替
- `!workspace` / `!workspace <絶対パス>` … 作業モード（`!work`）の作業フォルダを確認・変更
- `!status` … 各AIの接続状態・CLI検出状況・現在の設定を表示
- `!stop` … 進行中のAI議論・実行を即座に停止
- `!help` … このヘルプを表示
"""


class AIOrchestratorBot(discord.Client):
    def __init__(self, config: OrchestratorConfig) -> None:
        intents = discord.Intents.default()
        intents.message_content = True
        super().__init__(intents=intents)
        self.cfg = config
        self.registry = ProcessRegistry()
        self.http_session: aiohttp.ClientSession | None = None
        self.active_tasks: dict[int, asyncio.Task[None]] = {}
        self.channel_workspaces: dict[int, Path] = {}
        self.channel_code_access: dict[int, bool] = {}
        self.channel_repos: dict[int, Path] = {}
        self.state = RuntimeState(self.cfg.base_dir / ".runtime_guards" / "channel_state.json")
        self._pending_lead_messages: dict[int, str] = {}
        muse_agent = self.cfg.agents.get("muse")
        self._muse_webhook_ids: set[int] = (
            set(muse_agent.webhook_ids)
            if muse_agent and muse_agent.runner != "external_bot"
            else set()
        )
        self._muse_bot_names: set[str] = {
            n.lower()
            for a in self.cfg.agents.values()
            if a.runner == "external_bot"
            for n in a.bot_names
        }
        self._skip_muse_webhook_count: dict[int, int] = {}
        # Multi-channel webhook relay caches
        self._agent_webhook_channel: dict[str, int] = {}
        self._agent_avatar_url: dict[str, str | None] = {}
        self._channel_relay_webhooks: dict[int, discord.Webhook] = {}
        self._warned_missing_webhook_perm: set[int] = set()

    async def setup_hook(self) -> None:
        self.http_session = aiohttp.ClientSession()

    async def close(self) -> None:
        for channel_id, task in list(self.active_tasks.items()):
            task.cancel()
            await self.registry.terminate_channel(channel_id)
        if self.http_session and not self.http_session.closed:
            await self.http_session.close()
        await super().close()

    async def on_ready(self) -> None:
        log.info("Logged in as %s (id=%s)", self.user, self.user.id if self.user else "?")
        enabled = ", ".join(a.name for a in self.cfg.enabled_agents())
        log.info("Enabled agents: %s", enabled or "none")
        log.info("Default workspace: %s", self.cfg.workspace_dir)
        await self._sync_agent_webhook_metadata()
        if self._muse_webhook_ids:
            log.info(
                "Muse direct webhook auto-reply: enabled (webhook_ids=%s)",
                sorted(self._muse_webhook_ids),
            )
        if self._muse_bot_names:
            log.info(
                "Muse resident bot recognition: enabled (bot_names=%s)",
                sorted(self._muse_bot_names),
            )

    def _is_muse_bot(self, author: discord.abc.User) -> bool:
        if not getattr(author, "bot", False):
            return False
        if self.user and author.id == self.user.id:
            return False
        names = {
            (getattr(author, "name", "") or "").lower(),
            (getattr(author, "display_name", "") or "").lower(),
        }
        return bool(names & self._muse_bot_names)

    async def _sync_agent_webhook_metadata(self) -> None:
        """Fetch each configured webhook's channel ID and avatar URL for multi-channel reuse."""
        if not self.http_session:
            return
        for agent in self.cfg.agents.values():
            if agent.runner == "external_bot" or not agent.webhook_url:
                continue
            try:
                wh = discord.Webhook.from_url(agent.webhook_url, session=self.http_session)
                fetched = await wh.fetch()
                if fetched.channel_id:
                    self._agent_webhook_channel[agent.id] = fetched.channel_id
                self._agent_avatar_url[agent.id] = fetched.avatar.url if fetched.avatar else None
                log.info(
                    "Webhook metadata synced for %s (channel_id=%s, avatar=%s)",
                    agent.name,
                    fetched.channel_id,
                    "yes" if fetched.avatar else "default",
                )
            except Exception as exc:
                log.warning("Could not fetch webhook metadata for %s: %s", agent.name, exc)

    async def _get_or_create_channel_webhook(
        self,
        parent_channel: discord.abc.Messageable,
    ) -> discord.Webhook | None:
        channel_id = getattr(parent_channel, "id", None)
        if channel_id is None:
            return None

        cached = self._channel_relay_webhooks.get(channel_id)
        if cached is not None:
            return cached

        if not hasattr(parent_channel, "webhooks") or not hasattr(parent_channel, "create_webhook"):
            return None

        try:
            existing = await parent_channel.webhooks()
            for wh in existing:
                if wh.name == "AI-Team-Relay" and wh.token:
                    self._channel_relay_webhooks[channel_id] = wh
                    return wh
            created = await parent_channel.create_webhook(name="AI-Team-Relay")
            self._channel_relay_webhooks[channel_id] = created
            log.info("Created AI-Team-Relay webhook in channel_id=%s", channel_id)
            return created
        except discord.Forbidden:
            if channel_id not in self._warned_missing_webhook_perm:
                self._warned_missing_webhook_perm.add(channel_id)
                log.warning(
                    "Missing Manage Webhooks permission in channel_id=%s; falling back to Bot messages.",
                    channel_id,
                )
            return None
        except Exception as exc:
            log.warning("Failed to get/create relay webhook in channel_id=%s: %s", channel_id, exc)
            return None

    def _is_allowed_channel(self, channel: discord.abc.Messageable) -> bool:
        if not self.cfg.allowed_channel_ids:
            return True
        channel_id = getattr(channel, "id", None)
        parent_id = getattr(channel, "parent_id", None)
        return (channel_id in self.cfg.allowed_channel_ids) or (
            parent_id in self.cfg.allowed_channel_ids
        )

    def _is_allowed_user(self, user: discord.abc.User) -> bool:
        if not self.cfg.allowed_user_ids:
            return True
        return user.id in self.cfg.allowed_user_ids

    def _get_workspace(self, channel_id: int) -> Path:
        return self.channel_workspaces.get(channel_id, self.cfg.workspace_dir)

    def _get_code_access(self, channel: discord.abc.Messageable) -> bool:
        ch_id = getattr(channel, "id", None)
        parent_id = getattr(channel, "parent_id", None)
        if ch_id in self.channel_code_access:
            return self.channel_code_access[ch_id]
        if parent_id in self.channel_code_access:
            return self.channel_code_access[parent_id]
        for cid in (ch_id, parent_id):
            if cid in self.cfg.channel_settings and self.cfg.channel_settings[cid].code_access is not None:
                return bool(self.cfg.channel_settings[cid].code_access)
        return self.cfg.code_access_default

    def _get_tech_lead_id(self, channel: discord.abc.Messageable) -> str | None:
        ch_id = getattr(channel, "id", None)
        parent_id = getattr(channel, "parent_id", None)
        for cid in (ch_id, parent_id):
            if cid is not None and cid in self.state.channel_tech_lead:
                return self.state.channel_tech_lead[cid]
        for cid in (ch_id, parent_id):
            if cid is not None and cid in self.cfg.channel_settings:
                lead = self.cfg.channel_settings[cid].tech_lead
                if lead:
                    return lead
        return None

    def _active_agents(self) -> list[AgentConfig]:
        return [a for a in self.cfg.enabled_agents() if not self.state.is_skipped(a.id)]

    def _skipped_agent_ids(self) -> set[str]:
        return set(self.state.skipped_agents.keys())

    async def _prompt_for_tech_lead(
        self,
        channel: discord.abc.Messageable,
        pending_content: str | None = None,
    ) -> None:
        channel_id = getattr(channel, "id")
        if pending_content is not None:
            self._pending_lead_messages[channel_id] = pending_content
        candidates = " / ".join(f"`{a.name}`" for a in self._active_agents()) or "（有効なAIなし）"
        await channel.send(
            "📋 **このチャンネルのテックリード担当がまだ決まっていません！**\n"
            "各モデルの残り使用量などを踏まえて、最初にテックリード担当を指定してください：\n"
            f"- 候補: {candidates}\n"
            "- そのまま `Claude` や `@codex` など名前を返信するだけで設定できます（コマンド: `!lead @claude`）\n"
            "- 担当を決めずにそのまま進めたい場合は `!lead skip` と送ってください。"
        )

    async def on_guild_channel_create(self, channel: discord.abc.GuildChannel) -> None:
        if not isinstance(channel, discord.TextChannel):
            return
        if not self._is_allowed_channel(channel):
            return
        if self.cfg.require_tech_lead_in_new_channel and self._get_tech_lead_id(channel) is None:
            try:
                await self._prompt_for_tech_lead(channel)
            except discord.HTTPException:
                pass

    def _get_discuss_repo(self, channel: discord.abc.Messageable) -> Path | None:
        ch_id = getattr(channel, "id", None)
        parent_id = getattr(channel, "parent_id", None)
        for cid in (ch_id, parent_id):
            if cid in self.channel_repos:
                return self.channel_repos[cid]
        for cid in (ch_id, parent_id):
            if cid in self.cfg.channel_settings and self.cfg.channel_settings[cid].repo is not None:
                return self.cfg.channel_settings[cid].repo
        if self.cfg.default_repo is not None:
            return self.cfg.default_repo
        # Fallback to channel workspace only if it is NOT a broad disallowed root
        ws = self._get_workspace(ch_id) if ch_id is not None else self.cfg.workspace_dir
        ok, _ = self.cfg.validate_code_repo(ws)
        return ws if ok else None

    async def _post_as_agent(
        self,
        channel: discord.abc.Messageable,
        agent: AgentConfig,
        content: str,
    ) -> None:
        chunks = split_discord_message(content)
        if not chunks:
            chunks = ["（空の応答）"]

        is_thread = isinstance(channel, discord.Thread)
        parent_channel = channel.parent if is_thread and channel.parent else channel
        parent_id = getattr(parent_channel, "id", None)
        thread_kwargs = {"thread": channel} if is_thread else {}

        # Case 1: Target channel matches the agent's configured .env webhook channel
        configured_ch_id = self._agent_webhook_channel.get(agent.id)
        if agent.webhook_url and self.http_session and (configured_ch_id is None or configured_ch_id == parent_id):
            webhook = discord.Webhook.from_url(agent.webhook_url, session=self.http_session)
            for chunk in chunks:
                await webhook.send(
                    content=chunk,
                    username=agent.name,
                    wait=True,
                    **thread_kwargs,
                )
            return

        # Case 2: Different channel -> auto-use/create per-channel AI-Team-Relay webhook with same avatar & name
        relay = await self._get_or_create_channel_webhook(parent_channel)
        if relay is not None:
            avatar_url = self._agent_avatar_url.get(agent.id)
            send_kwargs: dict = {
                "username": agent.name,
                "wait": True,
                **thread_kwargs,
            }
            if avatar_url:
                send_kwargs["avatar_url"] = avatar_url

            for attempt in range(2):
                try:
                    for chunk in chunks:
                        await relay.send(content=chunk, **send_kwargs)
                    return
                except discord.NotFound:
                    # Webhook was deleted externally; clear cache and recreate once
                    if parent_id is not None:
                        self._channel_relay_webhooks.pop(parent_id, None)
                    if attempt == 0:
                        relay = await self._get_or_create_channel_webhook(parent_channel)
                        if relay is None:
                            break
                        continue
                    break

        # Fallback: Bot posts directly in the target channel
        for idx, chunk in enumerate(chunks):
            prefix = f"**[{agent.name}]**\n" if idx == 0 else ""
            await channel.send(f"{prefix}{chunk}")

    async def _fetch_history(self, channel: discord.abc.Messageable) -> list[ChatEntry]:
        entries: list[ChatEntry] = []
        async for msg in channel.history(limit=self.cfg.history_limit):
            text = (msg.content or "").strip()
            if not text:
                continue
            # Ignore Bot status/control chatter
            if self.user and msg.author.id == self.user.id:
                if text.startswith(("🤔", "🛑", "✅", "ℹ️", "⚠️", "📋", "⏭️", "**AIチーム会議")):
                    continue
            if text.startswith(
                ("!stop", "!status", "!help", "!workspace", "!model", "!code", "!lead", "!skip", "!pause", "!resume", "!unskip")
            ):
                continue
            speaker = msg.author.display_name
            entries.append(ChatEntry(speaker=speaker, content=text))
        entries.reverse()
        return entries

    def _pick_initial_order(
        self,
        preferred_first: AgentConfig | None = None,
        channel: discord.abc.Messageable | None = None,
    ) -> list[AgentConfig]:
        ordered: list[AgentConfig] = []
        seen: set[str] = set()
        if preferred_first and preferred_first.enabled and not self.state.is_skipped(preferred_first.id):
            ordered.append(preferred_first)
            seen.add(preferred_first.id)
        if channel is not None:
            lead_id = self._get_tech_lead_id(channel)
            lead_agent = self.cfg.agents.get(lead_id) if lead_id and lead_id != "__none__" else None
            if lead_agent and lead_agent.enabled and not self.state.is_skipped(lead_agent.id) and lead_agent.id not in seen:
                ordered.append(lead_agent)
                seen.add(lead_agent.id)
        for aid in self.cfg.default_order:
            agent = self.cfg.agents.get(aid)
            if agent and agent.enabled and not self.state.is_skipped(agent.id) and agent.id not in seen:
                ordered.append(agent)
                seen.add(agent.id)
        for agent in self._active_agents():
            if agent.id not in seen:
                ordered.append(agent)
                seen.add(agent.id)
        return ordered

    def _launch_channel_task(self, channel: discord.abc.Messageable, coro) -> None:
        channel_id = getattr(channel, "id")
        existing = self.active_tasks.get(channel_id)
        if existing and not existing.done():
            asyncio.create_task(
                channel.send("⚠️ このチャンネルではすでにAIが実行中です。中断したい場合は `!stop` を入力してください。")
            )
            coro.close()
            return

        task = asyncio.create_task(coro)
        self.active_tasks[channel_id] = task

        def _cleanup(t: asyncio.Task[None]) -> None:
            if self.active_tasks.get(channel_id) is t:
                self.active_tasks.pop(channel_id, None)
            if not t.cancelled():
                exc = t.exception()
                if exc:
                    log.exception("Unhandled error in channel task %s", channel_id, exc_info=exc)

        task.add_done_callback(_cleanup)

    async def _run_discussion(
        self,
        channel: discord.abc.Messageable,
        topic: str,
        max_turns: int,
        initial_agents: list[AgentConfig] | None = None,
    ) -> None:
        channel_id = getattr(channel, "id")
        code_access = self._get_code_access(channel)
        discuss_repo = self._get_discuss_repo(channel) if code_access else None
        if code_access:
            if discuss_repo is None:
                await channel.send(
                    "⚠️ コード参照が ON ですが、対象リポジトリが未設定または広すぎる親ディレクトリです。\n"
                    "`!code repo /path/to/your-repo` のように個別リポジトリを指定してください。"
                )
                return
            ok, err_msg = self.cfg.validate_code_repo(discuss_repo)
            if not ok:
                await channel.send(f"⚠️ {err_msg}")
                return
        workspace = discuss_repo if (code_access and discuss_repo is not None) else self._get_workspace(channel_id)
        env = self.cfg.build_subprocess_env()

        order = [a for a in (initial_agents or self._pick_initial_order(channel=channel)) if not self.state.is_skipped(a.id)]
        if not order:
            await channel.send(
                "⚠️ 応答可能なAIエージェントがありません（全員スキップ中の可能性があります）。`!resume all` で復帰できます。"
            )
            return

        history = await self._fetch_history(channel)
        spoken_ids: set[str] = set()
        current_agent = order[0]
        completed_turns = 0
        attempts = 0
        max_attempts = max_turns + len(order) + 3

        while completed_turns < max_turns and attempts < max_attempts:
            attempts += 1
            active_order = [a for a in order if not self.state.is_skipped(a.id)]
            if not active_order:
                await channel.send("⚠️ 応答可能なAIがいなくなったため議論を終了しました（復帰は `!resume all`）。")
                return
            if self.state.is_skipped(current_agent.id):
                unspoken = [a for a in active_order if a.id not in spoken_ids]
                current_agent = unspoken[0] if unspoken else active_order[0]

            turn = completed_turns + 1
            tech_lead_id = self._get_tech_lead_id(channel)
            ro_tag = "・コード参照ON" if code_access else ""
            lead_tag = "・テックリード" if tech_lead_id == current_agent.id else ""
            status_msg = await channel.send(
                f"🤔 **{current_agent.name}** が考え中...（ターン {turn}/{max_turns}{lead_tag}{ro_tag}）"
            )
            try:
                prompt = build_prompt(
                    agent=current_agent,
                    all_agents=self.cfg.agents,
                    history=history,
                    mode="discuss",
                    workspace_dir=str(workspace),
                    turn_index=turn,
                    max_turns=max_turns,
                    extra_instruction=f"今回の議題: {topic}" if topic else "",
                    code_access=code_access,
                    user_display_name=self.cfg.user_display_name,
                    tech_lead_id=tech_lead_id,
                    skipped_agent_ids=self._skipped_agent_ids(),
                )
                result = await run_agent_cli(
                    agent=current_agent,
                    prompt=prompt,
                    mode="discuss",
                    workspace_dir=workspace,
                    env=env,
                    channel_id=channel_id,
                    registry=self.registry,
                    code_access=code_access,
                    base_dir=self.cfg.base_dir,
                )
            except RunnerCancelledError:
                await status_msg.edit(content=f"🛑 {current_agent.name} の実行を停止しました。")
                return
            except RunnerQuotaError as err:
                self.state.skip_agent(current_agent.id, reason="使用量上限により自動スキップ")
                await channel.send(
                    f"⏭️ **{current_agent.name}** は使用量上限のため自動スキップしました（復帰は `!resume @{current_agent.id}`）。残りのメンバーで続行します。\n"
                    f"> 詳細: `{str(err)[:180]}`"
                )
                remaining = [a for a in order if not self.state.is_skipped(a.id)]
                if not remaining:
                    await channel.send("⚠️ 応答可能なAIがいなくなったため議論を終了しました。")
                    return
                unspoken = [a for a in remaining if a.id not in spoken_ids]
                current_agent = unspoken[0] if unspoken else remaining[0]
                continue
            except (RunnerTimeoutError, RunnerError) as err:
                await channel.send(f"⚠️ **{current_agent.name}** でエラーが発生したためスキップして続行します: {err}")
                spoken_ids.add(current_agent.id)
                remaining = [a for a in order if not self.state.is_skipped(a.id) and a.id != current_agent.id]
                if not remaining:
                    return
                unspoken = [a for a in remaining if a.id not in spoken_ids]
                current_agent = unspoken[0] if unspoken else remaining[0]
                continue
            finally:
                try:
                    await status_msg.delete()
                except discord.HTTPException:
                    pass

            completed_turns += 1
            parsed = parse_agent_response(result.output, self.cfg.agents)
            display_body = parsed.body or result.output or "（応答が空でした）"

            next_target_id = parsed.next_agent_id
            if next_target_id and self.state.is_skipped(next_target_id):
                next_target_id = None

            active_order = [a for a in order if not self.state.is_skipped(a.id)]
            single_survivor = len(active_order) <= 1

            footer = ""
            if not single_survivor and next_target_id and completed_turns < max_turns:
                next_a = self.cfg.agents[next_target_id]
                footer = f"\n\n> 👉 次は **{next_a.name}** に引き継ぎます"
            elif parsed.wait_for_user:
                footer = "\n\n> 💬 ユーザーの確認待ちです"
            elif parsed.is_done:
                footer = "\n\n> ✅ 議論がまとまりました"

            await self._post_as_agent(channel, current_agent, display_body + footer)
            history.append(ChatEntry(speaker=current_agent.name, content=display_body))
            spoken_ids.add(current_agent.id)

            if parsed.is_done or parsed.wait_for_user or single_survivor:
                return

            if completed_turns >= max_turns:
                await channel.send(
                    f"ℹ️ 最大ターン数（{max_turns}回）に達したため議論を区切りました。続ける場合は追加指示や `!discuss` を入力してください。"
                )
                return

            if next_target_id and next_target_id != current_agent.id:
                current_agent = self.cfg.agents[next_target_id]
            else:
                unspoken = [a for a in active_order if a.id not in spoken_ids]
                if unspoken:
                    current_agent = unspoken[0]
                else:
                    idx = active_order.index(current_agent) if current_agent in active_order else -1
                    current_agent = active_order[(idx + 1) % len(active_order)]

    async def _run_single_or_list(
        self,
        channel: discord.abc.Messageable,
        agents: list[AgentConfig],
        instruction: str,
        mode: str,
    ) -> None:
        channel_id = getattr(channel, "id")
        code_access = False if mode == "work" else self._get_code_access(channel)
        if mode == "work":
            workspace = self._get_workspace(channel_id)
        elif code_access:
            discuss_repo = self._get_discuss_repo(channel)
            if discuss_repo is None:
                await channel.send(
                    "⚠️ コード参照が ON ですが、対象リポジトリが未設定または広すぎる親ディレクトリです。\n"
                    "`!code repo /path/to/your-repo` のように個別リポジトリを指定してください。"
                )
                return
            ok, err_msg = self.cfg.validate_code_repo(discuss_repo)
            if not ok:
                await channel.send(f"⚠️ {err_msg}")
                return
            workspace = discuss_repo
        else:
            workspace = self._get_workspace(channel_id)

        env = self.cfg.build_subprocess_env()
        history = await self._fetch_history(channel)

        if mode == "work":
            mode_label = "作業モード"
        elif code_access:
            mode_label = "議論・コード参照ON（読取専用）"
        else:
            mode_label = "回答生成中"

        active_targets = [a for a in agents if not self.state.is_skipped(a.id)]
        skipped_targets = [a for a in agents if self.state.is_skipped(a.id)]
        if skipped_targets and not active_targets:
            names = "、".join(a.name for a in skipped_targets)
            await channel.send(
                f"⏭️ 指定された **{names}** は現在スキップ中です（復帰は `!resume @{skipped_targets[0].id}` または `!resume all`）。"
            )
            return

        tech_lead_id = self._get_tech_lead_id(channel)
        for agent in active_targets:
            lead_tag = "・テックリード" if tech_lead_id == agent.id else ""
            status_msg = await channel.send(f"🤔 **{agent.name}** が実行中...（{mode_label}{lead_tag}）")
            try:
                prompt = build_prompt(
                    agent=agent,
                    all_agents=self.cfg.agents,
                    history=history,
                    mode=mode,
                    workspace_dir=str(workspace),
                    turn_index=1,
                    max_turns=1,
                    extra_instruction=instruction,
                    code_access=code_access,
                    user_display_name=self.cfg.user_display_name,
                    tech_lead_id=tech_lead_id,
                    skipped_agent_ids=self._skipped_agent_ids(),
                )
                result = await run_agent_cli(
                    agent=agent,
                    prompt=prompt,
                    mode=mode,
                    workspace_dir=workspace,
                    env=env,
                    channel_id=channel_id,
                    registry=self.registry,
                    code_access=code_access,
                    base_dir=self.cfg.base_dir,
                )
            except RunnerCancelledError:
                await status_msg.edit(content=f"🛑 {agent.name} の実行を停止しました。")
                return
            except RunnerQuotaError as err:
                self.state.skip_agent(agent.id, reason="使用量上限により自動スキップ")
                await channel.send(
                    f"⏭️ **{agent.name}** は使用量上限のため自動スキップしました（復帰は `!resume @{agent.id}`）。\n"
                    f"> 詳細: `{str(err)[:180]}`"
                )
                continue
            except (RunnerTimeoutError, RunnerError) as err:
                await channel.send(f"⚠️ **{agent.name}** でエラーが発生したためスキップします: {err}")
                continue
            finally:
                try:
                    await status_msg.delete()
                except discord.HTTPException:
                    pass

            parsed = parse_agent_response(result.output, self.cfg.agents)
            display_body = parsed.body or result.output or "（応答が空でした）"
            await self._post_as_agent(channel, agent, display_body)
            history.append(ChatEntry(speaker=agent.name, content=display_body))

    async def _send_status(self, channel: discord.abc.Messageable) -> None:
        channel_id = getattr(channel, "id")
        ws = self._get_workspace(channel_id)
        code_on = self._get_code_access(channel)
        discuss_repo = self._get_discuss_repo(channel)
        lead_id = self._get_tech_lead_id(channel)
        if lead_id == "__none__":
            lead_label = "指定なし（`!lead @AI名` で設定可）"
        elif lead_id and lead_id in self.cfg.agents:
            lead_a = self.cfg.agents[lead_id]
            paused_note = " ⚠️現在スキップ中" if self.state.is_skipped(lead_id) else ""
            lead_label = f"**{lead_a.name}**{paused_note}（`!lead @AI名` で変更可）"
        else:
            lead_label = "未決定（`!lead @AI名` で設定してください）"
        running = channel_id in self.active_tasks and not self.active_tasks[channel_id].done()

        lines = [
            "ℹ️ **AIオーケストレーター 現在のステータス**",
            f"- このチャンネルのテックリード担当: {lead_label}",
            f"- 議論モード コード参照（読み取り専用）: **{'ON' if code_on else 'OFF'}**（`!code on` / `!code off`）",
            f"- 議論モード 対象リポジトリ: `{discuss_repo or '未設定'}`（`!code repo <パス>`）",
            f"- 作業モード (`!work`) ワークスペース: `{ws}`",
            f"- 実行中タスク: {'あり（`!stop` で停止可）' if running else 'なし'}",
            f"- `!discuss` 最大ターン数: `{self.cfg.max_turns}`",
            f"- メンションなし自動応答: `{self.cfg.auto_reply_without_mention}`（反応させたくない時は `!memo ` または `// `）",
            "",
            "**メンバー一覧:**",
        ]
        for agent in self.cfg.agents.values():
            if agent.runner == "external_bot":
                bot_label = "/".join(agent.bot_names) if agent.bot_names else "外部Bot"
                cli_state = f"常駐ボット ({bot_label}・非同期ポーリング)"
            elif agent.runner == "manual":
                cli_state = "手動 (`!muse`) ＋ 直接Webhook自動応答" if agent.webhook_id else "手動合流 (`!muse`)"
            elif agent.resolved_binary:
                cli_state = f"CLI OK (`{agent.resolved_binary}`)"
            else:
                cli_state = f"CLI未検出 (`{agent.binary}`)"
            if agent.runner == "external_bot":
                wh_state = "Webhook不要（外部Bot直接投稿）"
            else:
                wh_state = "Webhook OK" if agent.webhook_url else "Webhook未設定（Bot代理投稿）"
            if agent.enabled and self.state.is_skipped(agent.id):
                skip_reason = self.state.skipped_agents.get(agent.id, "スキップ中")
                enabled_str = f"⏭️スキップ中({skip_reason})"
            elif agent.enabled:
                enabled_str = "有効"
            elif agent.runner == "external_bot":
                enabled_str = "常駐(外部Bot)"
            else:
                enabled_str = "手動"
            model_info = ""
            if agent.runner not in ("manual", "external_bot"):
                dm = agent.model_for("discuss") or "CLIデフォルト"
                wm = agent.model_for("work") or "CLIデフォルト"
                de = agent.effort_for("discuss")
                we = agent.effort_for("work")
                d_str = f"{dm} (effort={de})" if de else dm
                w_str = f"{wm} (effort={we})" if we else wm
                model_info = f" / モデル: 議論=`{d_str}`, 作業=`{w_str}`"
            lines.append(f"- **{agent.name}** (`@{agent.id}`): {enabled_str} / {cli_state} / {wh_state}{model_info}")

        await channel.send("\n".join(lines))

    async def _handle_model_command(self, channel: discord.abc.Messageable, arg: str) -> None:
        if not arg:
            lines = ["ℹ️ **現在のAIモデル設定**（Bot起動中の一時変更。永続化は `config.yaml` を編集）"]
            for agent in self.cfg.enabled_agents():
                dm = agent.model_for("discuss") or "CLIデフォルト"
                wm = agent.model_for("work") or "CLIデフォルト"
                de = agent.effort_for("discuss") or "デフォルト"
                we = agent.effort_for("work") or "デフォルト"
                lines.append(f"- **{agent.name}** (`@{agent.id}`): 議論=`{dm}` (effort:`{de}`) / 作業=`{wm}` (effort:`{we}`)")
            lines.extend([
                "",
                "**変更例:**",
                "- `!model @claude sonnet`（共通モデル変更）",
                "- `!model @claude discuss haiku`（議論用のみ変更）",
                "- `!model @claude work opus`（作業用のみ変更）",
                "- `!model @claude effort low`（推論の深さ変更）",
                "- `!model @claude default`（CLIデフォルトに戻す）",
            ])
            await channel.send("\n".join(lines))
            return

        parts = arg.split()
        agent = self.cfg.find_agent(parts[0])
        if not agent or not agent.enabled:
            await channel.send("⚠️ 対象AIを指定してください（例: `!model @claude sonnet` / `@antigravity` / `@codex`）。")
            return

        if len(parts) < 2:
            await channel.send("⚠️ 設定したいモデル名を指定してください（例: `!model @claude sonnet` または `!model @claude default`）。")
            return

        sub = parts[1].lower()
        if sub in ("default", "reset", "clear"):
            agent.model = ""
            agent.discuss_model = ""
            agent.work_model = ""
            agent.effort = ""
            agent.discuss_effort = ""
            agent.work_effort = ""
            await channel.send(f"✅ **{agent.name}** のモデル・effort設定をCLIデフォルトに戻しました。")
            return

        if sub in ("discuss", "work", "effort") and len(parts) >= 3:
            val = "" if parts[2].lower() in ("default", "reset", "clear") else parts[2]
            if sub == "discuss":
                agent.discuss_model = val
                await channel.send(f"✅ **{agent.name}** の議論用モデルを `{val or 'CLIデフォルト'}` に変更しました。")
            elif sub == "work":
                agent.work_model = val
                await channel.send(f"✅ **{agent.name}** の作業用モデルを `{val or 'CLIデフォルト'}` に変更しました。")
            else:
                agent.effort = val
                agent.discuss_effort = ""
                agent.work_effort = ""
                await channel.send(f"✅ **{agent.name}** の effort を `{val or 'デフォルト'}` に変更しました。")
            return

        agent.model = parts[1]
        agent.discuss_model = ""
        agent.work_model = ""
        await channel.send(f"✅ **{agent.name}** の使用モデルを `{parts[1]}` に変更しました。")

    async def _handle_code_command(self, channel: discord.abc.Messageable, arg: str) -> None:
        channel_id = getattr(channel, "id")
        code_on = self._get_code_access(channel)
        repo = self._get_discuss_repo(channel)

        if not arg or arg.lower() == "status":
            await channel.send(
                "ℹ️ **議論モード 実コード参照（読み取り専用）設定**\n"
                f"- 現在の状態: **{'ON' if code_on else 'OFF'}**\n"
                f"- 対象リポジトリ: `{repo or '未設定'}`\n"
                "- 切替コマンド: `!code on` / `!code off` / `!code repo <絶対パス>`\n"
                "（※ 永続設定は `config.yaml` の `channel_settings` / `code_access_default` / `default_repo` で設定できます）"
            )
            return

        parts = arg.split(maxsplit=1)
        sub = parts[0].lower()

        if sub == "on":
            target_repo = self._get_discuss_repo(channel)
            if target_repo is None:
                await channel.send(
                    "⚠️ 対象リポジトリが未設定または広すぎる親ディレクトリです。\n"
                    "先に `!code repo /path/to/your-repo` のように個別リポジトリを指定してください。"
                )
                return
            ok, err = self.cfg.validate_code_repo(target_repo)
            if not ok:
                await channel.send(f"⚠️ {err}")
                return
            self.channel_code_access[channel_id] = True
            await channel.send(
                f"✅ このチャンネルの議論モード実コード参照（読み取り専用）を **ON** にしました。\n"
                f"- 対象リポジトリ: `{target_repo}`\n"
                "- 書き込み・`git checkout`・`.env`/秘密鍵読み取りはCLI設定・フックで技術的に遮断されます。"
            )
            return

        if sub == "off":
            self.channel_code_access[channel_id] = False
            await channel.send(
                "✅ このチャンネルの議論モード実コード参照を **OFF** にしました（軽量・省トークンモード）。"
            )
            return

        if sub == "repo":
            if len(parts) < 2 or not parts[1].strip():
                await channel.send("ℹ️ 使い方: `!code repo <対象リポジトリの絶対パス>`")
                return
            candidate = Path(parts[1].strip()).expanduser().resolve()
            ok, err = self.cfg.validate_code_repo(candidate)
            if not ok:
                await channel.send(f"⚠️ {err}")
                return
            self.channel_repos[channel_id] = candidate
            await channel.send(
                f"✅ このチャンネルの議論用対象リポジトリを変更しました: `{candidate}`\n"
                f"（現在のコード参照: **{'ON' if self._get_code_access(channel) else 'OFF'}** — 有効にするには `!code on`）"
            )
            return

        await channel.send(
            "ℹ️ 使い方: `!code`（状態確認） / `!code on` / `!code off` / `!code repo <絶対パス>`"
        )

    async def _handle_lead_command(self, channel: discord.abc.Messageable, arg: str) -> None:
        channel_id = getattr(channel, "id")
        if not arg:
            lead_id = self._get_tech_lead_id(channel)
            if lead_id == "__none__":
                current = "指定なし"
            elif lead_id and lead_id in self.cfg.agents:
                current = f"**{self.cfg.agents[lead_id].name}**"
            else:
                current = "未設定"
            await channel.send(
                "ℹ️ **テックリード担当設定**\n"
                f"- 現在の担当: {current}\n"
                "- 変更: `!lead @claude` / `!lead @codex` / `!lead @antigravity`（または「テックリードはClaudeで」など自然文でも変更可）\n"
                "- 担当を固定しない: `!lead skip`"
            )
            return

        lower = arg.strip().lower()
        if lower in ("skip", "none", "off", "なし", "未指定"):
            self.state.set_tech_lead(channel_id, "__none__")
            pending = self._pending_lead_messages.pop(channel_id, None)
            await channel.send("✅ このチャンネルのテックリード担当を「指定なし」に設定しました。")
            if pending:
                await self._dispatch_user_message(channel, pending)
            return

        if lower in ("reset", "clear"):
            self.state.clear_tech_lead(channel_id)
            await channel.send("✅ このチャンネルのテックリード設定をリセットしました（次回発言時に再確認します）。")
            return

        target = match_single_agent_reply(arg, self.cfg.agents)
        if not target:
            await channel.send(
                "⚠️ 対象AIを1人指定してください（例: `!lead @claude` / `!lead @codex` / `!lead @antigravity` / `!lead skip`）。"
            )
            return

        self.state.set_tech_lead(channel_id, target.id)
        pending = self._pending_lead_messages.pop(channel_id, None)
        skip_warn = (
            f"\n⚠️ なお **{target.name}** は現在スキップ中です（復帰は `!resume @{target.id}`）。"
            if self.state.is_skipped(target.id)
            else ""
        )
        await channel.send(
            f"✅ このチャンネルのテックリード担当を **{target.name}** に設定しました！"
            f"（以降の議論では **{target.name}** が全体整理・進行を担当します）{skip_warn}"
        )
        if pending:
            await self._dispatch_user_message(channel, pending)

    async def _handle_skip_command(self, channel: discord.abc.Messageable, arg: str) -> None:
        if not arg:
            if not self.state.skipped_agents:
                await channel.send("ℹ️ 現在スキップ中のAIはありません（スキップするには `!skip @codex`）。")
                return
            lines = ["ℹ️ **現在スキップ中のAI一覧**（復帰は `!resume @AI名` または `!resume all`）"]
            for aid, reason in self.state.skipped_agents.items():
                name = self.cfg.agents[aid].name if aid in self.cfg.agents else aid
                lines.append(f"- **{name}** (`@{aid}`): {reason}")
            await channel.send("\n".join(lines))
            return

        parts = arg.split(maxsplit=1)
        target = match_single_agent_reply(parts[0], self.cfg.agents)
        if not target:
            await channel.send("⚠️ スキップするAIを指定してください（例: `!skip @claude` / `!skip @codex` / `!skip @antigravity`）。")
            return

        reason = parts[1].strip() if len(parts) > 1 and parts[1].strip() else "手動スキップ"
        self.state.skip_agent(target.id, reason=reason)
        lead_note = ""
        if self._get_tech_lead_id(channel) == target.id:
            lead_note = "\n💡 このチャンネルのテックリード担当がスキップされたため、必要なら `!lead @別AI` で引き継いでください。"
        await channel.send(
            f"⏭️ **{target.name}** をスキップ対象に設定しました（理由: {reason} / 復帰: `!resume @{target.id}`）。{lead_note}"
        )

    async def _handle_resume_command(self, channel: discord.abc.Messageable, arg: str) -> None:
        if not arg or arg.strip().lower() in ("all", "全員"):
            if not self.state.skipped_agents:
                await channel.send("ℹ️ 現在スキップ中のAIはありません。")
                return
            resumed = list(self.state.skipped_agents.keys())
            for aid in resumed:
                self.state.resume_agent(aid)
            names = "、".join(self.cfg.agents[aid].name if aid in self.cfg.agents else aid for aid in resumed)
            await channel.send(f"✅ **{names}** をスキップ解除して復帰しました！")
            return

        target = match_single_agent_reply(arg, self.cfg.agents)
        if not target:
            await channel.send("⚠️ 復帰するAIを指定してください（例: `!resume @claude` または `!resume all`）。")
            return

        if self.state.resume_agent(target.id):
            await channel.send(f"✅ **{target.name}** をスキップ解除して復帰しました！")
        else:
            await channel.send(f"ℹ️ **{target.name}** は現在スキップされていません。")

    async def _dispatch_user_message(self, channel: discord.abc.Messageable, content: str) -> None:
        if content.startswith("!discuss"):
            rest = content[len("!discuss") :].strip()
            max_turns = self.cfg.max_turns
            topic = rest
            parts = rest.split(maxsplit=1)
            if parts and parts[0].isdigit():
                max_turns = max(1, min(20, int(parts[0])))
                topic = parts[1].strip() if len(parts) > 1 else ""
            if not topic:
                await channel.send("ℹ️ 使い方: `!discuss <議題>` または `!discuss <回数> <議題>`")
                return
            mentioned = extract_mentioned_agents(topic, self.cfg.agents)
            initial = self._pick_initial_order(mentioned[0], channel=channel) if mentioned else None
            self._launch_channel_task(
                channel,
                self._run_discussion(channel, topic=topic, max_turns=max_turns, initial_agents=initial),
            )
            return

        if content.startswith("!work"):
            rest = content[len("!work") :].strip()
            mentioned = extract_mentioned_agents(rest, self.cfg.agents)
            if len(mentioned) != 1:
                await channel.send(
                    "⚠️ `!work` はファイル競合を防ぐため、担当AIを**1人だけ**指定してください。\n"
                    "例: `!work @codex ユニットテストを追加して実行して`"
                )
                return
            self._launch_channel_task(
                channel,
                self._run_single_or_list(
                    channel,
                    [mentioned[0]],
                    instruction=rest,
                    mode="work",
                ),
            )
            return

        if content.startswith("!ask"):
            rest = content[len("!ask") :].strip()
            mentioned = extract_mentioned_agents(rest, self.cfg.agents)
            if not mentioned:
                mentioned = self._pick_initial_order(channel=channel)
            self._launch_channel_task(
                channel,
                self._run_single_or_list(channel, mentioned, instruction=rest, mode="discuss"),
            )
            return

        mentioned = extract_mentioned_agents(content, self.cfg.agents)
        disc_turns = detect_discussion_turns(content, self.cfg.max_turns)
        if mentioned:
            active_mentioned = [a for a in mentioned if not self.state.is_skipped(a.id)]
            if disc_turns is not None and len(active_mentioned) >= 2:
                self._launch_channel_task(
                    channel,
                    self._run_discussion(
                        channel,
                        topic=content,
                        max_turns=disc_turns,
                        initial_agents=active_mentioned,
                    ),
                )
            else:
                self._launch_channel_task(
                    channel,
                    self._run_single_or_list(channel, mentioned, instruction=content, mode="discuss"),
                )
            return

        if content.startswith(("!memo", "!note", "//", "!")):
            return
        if is_muse_only_message(content, self.cfg.agents):
            return

        if disc_turns is not None:
            self._launch_channel_task(
                channel,
                self._run_discussion(channel, topic=content, max_turns=disc_turns),
            )
            return

        mode_setting = self.cfg.auto_reply_without_mention
        if mode_setting == "discuss":
            self._launch_channel_task(
                channel,
                self._run_discussion(channel, topic=content, max_turns=self.cfg.max_turns),
            )
        elif mode_setting in ("all_once", "on", "true", "all"):
            order = self._pick_initial_order(channel=channel)
            if order:
                self._launch_channel_task(
                    channel,
                    self._run_single_or_list(channel, order, instruction=content, mode="discuss"),
                )

    async def _handle_muse_bot_message(
        self,
        channel: discord.abc.Messageable,
        content: str,
    ) -> None:
        """Handle messages posted by configured external resident bots only when they explicitly invoke our AIs."""
        if content.startswith("!discuss"):
            rest = content[len("!discuss") :].strip()
            max_turns = self.cfg.max_turns
            topic = rest
            parts = rest.split(maxsplit=1)
            if parts and parts[0].isdigit():
                max_turns = max(1, min(20, int(parts[0])))
                topic = parts[1].strip() if len(parts) > 1 else ""
            mentioned = extract_mentioned_agents(topic, self.cfg.agents)
            initial = self._pick_initial_order(mentioned[0]) if mentioned else None
            self._launch_channel_task(
                channel,
                self._run_discussion(
                    channel,
                    topic=topic or "直前の外部常駐ボットからの投稿について議論してください。",
                    max_turns=max_turns,
                    initial_agents=initial,
                ),
            )
            return

        mentioned = extract_mentioned_agents(content, self.cfg.agents)
        if mentioned:
            self._launch_channel_task(
                channel,
                self._run_single_or_list(
                    channel,
                    mentioned,
                    instruction=(
                        "直前の外部常駐ボットからの発言に対して返答してください。"
                        "新たな依頼がない限り、ループ防止のため返答に外部ボットへのメンション（`@muse` や `!muse` 等）を付けないでください。"
                    ),
                    mode="discuss",
                ),
            )

    async def _handle_muse_webhook_message(
        self,
        channel: discord.abc.Messageable,
        content: str,
    ) -> None:
        if "Webhook疎通テストOK" in content:
            return

        if content.startswith("!discuss"):
            rest = content[len("!discuss") :].strip()
            max_turns = self.cfg.max_turns
            topic = rest
            parts = rest.split(maxsplit=1)
            if parts and parts[0].isdigit():
                max_turns = max(1, min(20, int(parts[0])))
                topic = parts[1].strip() if len(parts) > 1 else ""
            mentioned = extract_mentioned_agents(topic, self.cfg.agents)
            initial = self._pick_initial_order(mentioned[0]) if mentioned else None
            self._launch_channel_task(
                channel,
                self._run_discussion(
                    channel,
                    topic=topic or "直前の Muse からの投稿について議論してください。",
                    max_turns=max_turns,
                    initial_agents=initial,
                ),
            )
            return

        mentioned = extract_mentioned_agents(content, self.cfg.agents)
        if mentioned:
            self._launch_channel_task(
                channel,
                self._run_single_or_list(
                    channel,
                    mentioned,
                    instruction="直前の Muse からの直接投稿に対して意見を返してください。",
                    mode="discuss",
                ),
            )
            return

        # No explicit @mention: start a read-only discussion among the enabled AIs
        self._launch_channel_task(
            channel,
            self._run_discussion(
                channel,
                topic="直前の Muse からの投稿を踏まえ、他のAIメンバーで意見交換・提案をしてください。",
                max_turns=self.cfg.max_turns,
            ),
        )

    async def on_message(self, message: discord.Message) -> None:
        if not self._is_allowed_channel(message.channel):
            return

        content = (message.content or "").strip()
        if not content:
            return

        channel = message.channel
        channel_id = channel.id

        # Allow direct webhook posts ONLY from Muse's webhook(s) (all other bots/webhooks are ignored)
        if message.webhook_id is not None:
            if message.webhook_id in self._muse_webhook_ids:
                pending_skip = self._skip_muse_webhook_count.get(channel_id, 0)
                if pending_skip > 0:
                    self._skip_muse_webhook_count[channel_id] = pending_skip - 1
                    return
                await self._handle_muse_webhook_message(channel, content)
            return

        if message.author.bot:
            if self._is_muse_bot(message.author):
                await self._handle_muse_bot_message(channel, content)
            return
        if not self._is_allowed_user(message.author):
            return

        if content == "!help":
            await channel.send(HELP_TEXT)
            return

        if content == "!status":
            await self._send_status(channel)
            return

        if content == "!stop":
            task = self.active_tasks.get(channel_id)
            killed = await self.registry.terminate_channel(channel_id)
            if task and not task.done():
                task.cancel()
                await channel.send(f"🛑 進行中の議論・実行を停止しました（終了プロセス数: {killed}）。")
            else:
                await channel.send("ℹ️ 現在実行中のAIタスクはありません。")
            return

        if content.startswith("!model"):
            await self._handle_model_command(channel, content[len("!model") :].strip())
            return

        if content.startswith("!code"):
            await self._handle_code_command(channel, content[len("!code") :].strip())
            return

        if content.startswith("!lead"):
            await self._handle_lead_command(channel, content[len("!lead") :].strip())
            return

        if content.startswith("!skip") or content.startswith("!pause"):
            prefix = "!skip" if content.startswith("!skip") else "!pause"
            await self._handle_skip_command(channel, content[len(prefix) :].strip())
            return

        if content.startswith("!resume") or content.startswith("!unskip"):
            prefix = "!resume" if content.startswith("!resume") else "!unskip"
            await self._handle_resume_command(channel, content[len(prefix) :].strip())
            return

        if content.startswith("!workspace"):
            arg = content[len("!workspace") :].strip()
            if not arg:
                await channel.send(f"ℹ️ 現在の作業モード (`!work`) ワークスペース: `{self._get_workspace(channel_id)}`")
                return
            candidate = Path(arg).expanduser().resolve()
            if not candidate.is_dir():
                await channel.send(f"⚠️ 指定されたディレクトリが見つかりません: `{candidate}`")
                return
            self.channel_workspaces[channel_id] = candidate
            ok_repo, _ = self.cfg.validate_code_repo(candidate)
            if ok_repo:
                self.channel_repos[channel_id] = candidate
                await channel.send(
                    f"✅ ワークスペースおよび議論用対象リポジトリを変更しました: `{candidate}`"
                )
            else:
                await channel.send(
                    f"✅ 作業モード (`!work`) のワークスペースを変更しました: `{candidate}`\n"
                    f"（議論モードの対象リポジトリは広すぎる親フォルダを避けるため `{self._get_discuss_repo(channel)}` のまま維持します）"
                )
            return

        # Note: external resident bots (such as Muse) monitor their own @mention / !trigger directly,
        # so we do NOT spoof-repost via webhook. If another AI is also mentioned in the
        # same message, the normal mention handler below still triggers them.

        if channel_id in self._pending_lead_messages:
            if content.strip().lower() in ("skip", "none", "off", "なし", "スキップ"):
                await self._handle_lead_command(channel, "skip")
                return
            quick_lead = match_single_agent_reply(content, self.cfg.agents)
            if quick_lead:
                await self._handle_lead_command(channel, quick_lead.id)
                return

        if content.startswith(("!memo", "!note", "//")):
            return
        if content.startswith("!") and not content.startswith(("!discuss", "!work", "!ask")):
            return

        dispatch_content = content
        if not content.startswith(("!discuss", "!work", "!ask")):
            directives = extract_control_directives(content, self.cfg.agents)
            notices: list[str] = []
            if directives.tech_lead is not None:
                self.state.set_tech_lead(channel_id, directives.tech_lead.id)
                self._pending_lead_messages.pop(channel_id, None)
                notices.append(
                    f"✅ このチャンネルのテックリード担当を **{directives.tech_lead.name}** に設定しました！"
                )
            for ag in directives.skip_agents:
                self.state.skip_agent(ag.id, reason="メッセージ指定によりスキップ")
                notices.append(f"⏭️ **{ag.name}** をスキップ対象に設定しました（復帰: `!resume @{ag.id}`）。")
            for ag in directives.resume_agents:
                self.state.resume_agent(ag.id)
                notices.append(f"✅ **{ag.name}** をスキップ解除して復帰しました！")

            if notices:
                await channel.send("\n".join(notices))
                dispatch_content = directives.remaining_text
                if not dispatch_content:
                    return

        if not dispatch_content.startswith(("!discuss", "!work", "!ask")) and is_muse_only_message(
            dispatch_content, self.cfg.agents
        ):
            return

        if self.cfg.require_tech_lead_in_new_channel and self._get_tech_lead_id(channel) is None:
            await self._prompt_for_tech_lead(channel, pending_content=dispatch_content)
            return

        await self._dispatch_user_message(channel, dispatch_content)


def main() -> None:
    try:
        cfg = load_config()
    except FileNotFoundError as exc:
        raise SystemExit(f"エラー: {exc}") from exc
    if not cfg.bot_token or cfg.bot_token == "your_discord_bot_token_here":
        raise SystemExit(
            "エラー: `.env` に有効な DISCORD_BOT_TOKEN を設定してください。\n"
            "まず `cp .env.example .env` を実行し、値を記入してください。"
        )
    bot = AIOrchestratorBot(cfg)
    bot.run(cfg.bot_token)


if __name__ == "__main__":
    main()

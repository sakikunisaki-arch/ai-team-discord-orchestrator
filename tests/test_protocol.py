from pathlib import Path

from orchestrator.config import AgentConfig, extract_webhook_id, extract_webhook_ids, load_config
from orchestrator.guard import (
    ensure_guard_files,
    evaluate_tool_call,
    is_sensitive_path,
    redact_sensitive_output,
    validate_readonly_shell_command,
)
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
from orchestrator.runners import build_cli_command, extract_agy_json_response, is_quota_or_limit_error
from orchestrator.state import RuntimeState


def _sample_agents() -> dict[str, AgentConfig]:
    return {
        "antigravity": AgentConfig(
            id="antigravity",
            name="Antigravity",
            enabled=True,
            runner="agy",
            binary="agy",
            webhook_env="WEBHOOK_ANTIGRAVITY",
            aliases=["antigravity", "agy"],
            role="アーキテクト",
        ),
        "claude": AgentConfig(
            id="claude",
            name="Claude Code",
            enabled=True,
            runner="claude",
            binary="claude",
            webhook_env="WEBHOOK_CLAUDE",
            aliases=["claude", "claudecode", "クロード"],
            role="レビュー担当",
        ),
        "codex": AgentConfig(
            id="codex",
            name="Codex",
            enabled=True,
            runner="codex",
            binary="codex",
            webhook_env="WEBHOOK_CODEX",
            aliases=["codex"],
            role="実装担当",
        ),
        "muse": AgentConfig(
            id="muse",
            name="Muse",
            enabled=False,
            runner="external_bot",
            bot_names=["ResearchBot"],
            binary="muse",
            webhook_env="WEBHOOK_MUSE",
            aliases=["muse", "researchbot"],
            role="調査（Web検索・出典付き）・要約・記録整理",
        ),
    }


def test_parse_next_agent_mention():
    agents = _sample_agents()
    raw = "まずはAPI仕様を固めましょう。\n\n**NEXT: @codex**"
    parsed = parse_agent_response(raw, agents)
    assert parsed.body == "まずはAPI仕様を固めましょう。"
    assert parsed.next_agent_id == "codex"
    assert not parsed.is_done
    assert not parsed.wait_for_user


def test_parse_next_done_and_user():
    agents = _sample_agents()
    parsed_done = parse_agent_response("合意できました。\nNEXT: DONE", agents)
    assert parsed_done.is_done
    assert parsed_done.body == "合意できました。"

    parsed_user = parse_agent_response("承認をお願いします。\n`NEXT: USER`", agents)
    assert parsed_user.wait_for_user
    assert parsed_user.body == "承認をお願いします。"


def test_extract_mentioned_agents():
    agents = _sample_agents()
    res = extract_mentioned_agents("@クロード と @codex で議論して", agents)
    assert [a.id for a in res] == ["claude", "codex"]

    all_res = extract_mentioned_agents("@all おはよう", agents)
    assert [a.id for a in all_res] == ["antigravity", "claude", "codex"]


def test_is_muse_only_message():
    agents = _sample_agents()
    assert is_muse_only_message("@muse 競合を調べて", agents)
    assert is_muse_only_message("!muse 要約して", agents)
    assert not is_muse_only_message("@muse 調べて @claude 設計して", agents)
    assert not is_muse_only_message("この画面構成どう思う？", agents)
    assert not is_muse_only_message("@all おはよう", agents)


def test_split_discord_message_preserves_code_blocks():
    code = "```python\n" + "\n".join(f"x = {i}" for i in range(80)) + "\n```"
    chunks = split_discord_message(code, limit=200)
    assert len(chunks) > 1
    for c in chunks:
        assert len(c) <= 200
        assert c.startswith("```python")
        assert c.endswith("```")


def test_build_prompt_contains_history_and_mode():
    agents = _sample_agents()
    prompt = build_prompt(
        agent=agents["antigravity"],
        all_agents=agents,
        history=[ChatEntry(speaker="User", content="Webアプリを作りたい")],
        mode="discuss",
        workspace_dir="/tmp/demo",
        turn_index=1,
        max_turns=6,
    )
    assert "Antigravity" in prompt
    assert "Webアプリを作りたい" in prompt
    assert "コード参照 OFF" in prompt
    assert "1/6" in prompt
    assert "ResearchBot" in prompt
    assert "非同期ポーリング" in prompt
    assert "手動合流" not in prompt

    prompt_code = build_prompt(
        agent=agents["antigravity"],
        all_agents=agents,
        history=[ChatEntry(speaker="User", content="コードを見て")],
        mode="discuss",
        workspace_dir="/tmp/example-repo",
        turn_index=1,
        max_turns=4,
        code_access=True,
    )
    assert "コミットID・ファイルパス・行番号" in prompt_code
    assert "ビルド・テストは実行せず" in prompt_code
    assert "git show <ref>:<path>" in prompt_code
    assert ".env" in prompt_code


def test_load_example_config():
    root = Path(__file__).resolve().parent.parent
    cfg = load_config(root, config_filename="config.example.yaml")
    assert cfg.code_access_default is False
    assert cfg.auto_reply_without_mention == "all_once"
    assert {"antigravity", "claude", "codex"}.issubset(cfg.agents.keys())


def test_extract_webhook_id():
    assert extract_webhook_id("https://discord.com/api/webhooks/123456789012345678/abcDEF_123") == 123456789012345678
    assert extract_webhook_id("") is None
    assert extract_webhook_id("https://example.com/nope") is None
    assert extract_webhook_ids(
        "https://discord.com/api/webhooks/111/aaa, https://discord.com/api/webhooks/222/bbb"
    ) == [111, 222]


def test_build_cli_command_models_and_effort():
    agy = AgentConfig(
        id="antigravity",
        name="Antigravity",
        enabled=True,
        runner="agy",
        binary="agy",
        resolved_binary="/usr/local/bin/agy",
        webhook_env="WEBHOOK_ANTIGRAVITY",
        aliases=["agy"],
        role="arch",
        discuss_model="gemini-4-hydrogen-low",
        work_model="gemini-4-neon-high",
        discuss_effort="low",
    )
    cmd_d, stdin_d = build_cli_command(agy, "hello", "discuss", Path("/tmp"), code_access=True)
    assert stdin_d is None
    assert "--model" in cmd_d and "gemini-4-hydrogen-low" in cmd_d
    assert "--effort" in cmd_d and "low" in cmd_d
    assert "--disable-slash-commands" in cmd_d
    assert "--sandbox" in cmd_d
    assert "--mode" not in cmd_d
    assert "json" in cmd_d

    cmd_w, _ = build_cli_command(agy, "hello", "work", Path("/tmp"))
    assert "gemini-4-neon-high" in cmd_w
    assert "--effort" not in cmd_w
    assert "--mode" in cmd_w and "accept-edits" in cmd_w
    assert "--settings" not in cmd_w

    claude = AgentConfig(
        id="claude",
        name="Claude Code",
        enabled=True,
        runner="claude",
        binary="claude",
        resolved_binary="/opt/homebrew/bin/claude",
        webhook_env="WEBHOOK_CLAUDE",
        aliases=["claude"],
        role="dev",
        model="sonnet",
        effort="low",
    )
    cmd_c, stdin_c = build_cli_command(claude, "hi", "discuss", Path("/tmp"), code_access=True)
    assert stdin_c == b"hi"
    assert "--model" in cmd_c and "sonnet" in cmd_c
    assert "--effort" in cmd_c and "low" in cmd_c
    assert "--permission-mode" in cmd_c and "plan" in cmd_c
    assert "--tools" in cmd_c and "Read,Glob,Grep,Bash" in cmd_c
    assert "--disallowedTools" in cmd_c and "Edit" in cmd_c and "Write" in cmd_c
    assert "Bash(git show*)" in cmd_c

    cmd_c_off, _ = build_cli_command(claude, "hi", "discuss", Path("/tmp"), code_access=False)
    assert "--tools" in cmd_c_off and "" in cmd_c_off

    cmd_c_work, _ = build_cli_command(claude, "hi", "work", Path("/tmp"))
    assert "acceptEdits" in cmd_c_work
    assert "--disallowedTools" not in cmd_c_work

    codex = AgentConfig(
        id="codex",
        name="Codex",
        enabled=True,
        runner="codex",
        binary="codex",
        resolved_binary="/usr/local/bin/codex",
        webhook_env="WEBHOOK_CODEX",
        aliases=["codex"],
        role="impl",
        discuss_model="gpt-5.4-mini",
        discuss_effort="low",
    )
    cmd_x, stdin_x = build_cli_command(
        codex, "hi", "discuss", Path("/tmp/repo"), "/tmp/out.txt", code_access=True
    )
    assert stdin_x == b"hi"
    assert cmd_x[:6] == [
        "/usr/local/bin/codex",
        "--ask-for-approval",
        "never",
        "exec",
        "--sandbox",
        "read-only",
    ]
    assert "--cd" in cmd_x and "/tmp/repo" in cmd_x
    assert "-m" in cmd_x and "gpt-5.4-mini" in cmd_x
    assert 'model_reasoning_effort="low"' in cmd_x
    assert "-o" in cmd_x and "/tmp/out.txt" in cmd_x

    cmd_x_work, _ = build_cli_command(codex, "hi", "work", Path("/tmp/repo"), "/tmp/out.txt")
    assert "workspace-write" in cmd_x_work
    assert "--ask-for-approval" not in cmd_x_work


def test_guard_sensitive_and_shell_policy():
    assert is_sensitive_path(".env")
    assert is_sensitive_path("/repo/.env.production")
    assert is_sensitive_path("dc90af4:.env")
    assert is_sensitive_path("certs/release.p12")
    assert is_sensitive_path("keys/signing.key")
    assert is_sensitive_path("/Users/u/.ssh/id_ed25519")
    assert not is_sensitive_path("app/src/gui/limited_startup.cpp")
    assert not is_sensitive_path("dc90af4:app/src/gui/limited_startup.cpp")

    assert validate_readonly_shell_command("git show dc90af4:app/src/gui/limited_startup.cpp")[0]
    assert validate_readonly_shell_command("git status -sb")[0]
    assert validate_readonly_shell_command("git diff HEAD~1 -- app/src")[0]
    assert validate_readonly_shell_command("git log -n 5 --oneline")[0]

    assert not validate_readonly_shell_command("git checkout dc90af4")[0]
    assert not validate_readonly_shell_command("git show HEAD:.env")[0]
    assert not validate_readonly_shell_command("git status && touch x")[0]
    assert not validate_readonly_shell_command("git show dc90af4:README.md > out.txt")[0]
    assert not validate_readonly_shell_command("cat .env")[0]
    assert not validate_readonly_shell_command("touch /tmp/test.txt")[0]

    assert not evaluate_tool_call("Write", {"file_path": "a.txt"})[0]
    assert not evaluate_tool_call("write_file", {"Path": "a.txt"})[0]
    assert not evaluate_tool_call("Read", {"file_path": "/repo/.env"})[0]
    assert evaluate_tool_call("Read", {"file_path": "/repo/app/src/gui/limited_startup.cpp"})[0]

    redacted = redact_sensitive_output(
        "ok\n-----BEGIN PRIVATE KEY-----\nSECRET\n-----END PRIVATE KEY-----\ndone"
    )
    assert "SECRET" not in redacted
    assert "[REDACTED PRIVATE KEY]" in redacted


def test_extract_agy_json_response():
    raw = '{"conversation_id":"abc","status":"SUCCESS","response":"こんにちは\\nNEXT: @claude\\n"}'
    resp, status = extract_agy_json_response(raw)
    assert resp == "こんにちは\nNEXT: @claude"
    assert status == "SUCCESS"

    resp_plain, status_plain = extract_agy_json_response("plain fallback text")
    assert resp_plain == "plain fallback text"
    assert status_plain is None


def test_tech_lead_detection_and_prompt(tmp_path: Path):
    agents = _sample_agents()
    assert detect_tech_lead_change("テックリードを@claudeにして", agents).id == "claude"
    assert detect_tech_lead_change("このチャンネルのテックリードはCodexにお願い", agents).id == "codex"
    assert detect_tech_lead_change("テックリードをAntigravityに変更して", agents).id == "antigravity"
    assert detect_tech_lead_change("tech lead: claude", agents).id == "claude"
    assert detect_tech_lead_change("テックリードの役割って何？", agents) is None

    assert match_single_agent_reply("Claude", agents).id == "claude"
    assert match_single_agent_reply("@codex", agents).id == "codex"
    assert match_single_agent_reply("クロードお願い", agents).id == "claude"

    prompt = build_prompt(
        agent=agents["claude"],
        all_agents=agents,
        history=[],
        mode="discuss",
        workspace_dir="/tmp/demo",
        turn_index=1,
        max_turns=4,
        tech_lead_id="claude",
        skipped_agent_ids={"codex"},
    )
    assert "このチャンネルのテックリード担当: Claude Code" in prompt
    assert "【テックリード担当】" in prompt
    assert "一時スキップ中" in prompt
    assert "`@codex`" not in prompt.split("指定可能:")[1].split(")")[0]

    state_file = tmp_path / "state.json"
    st = RuntimeState(state_file)
    st.set_tech_lead(12345, "claude")
    st.skip_agent("codex", "利用枠上限")
    st2 = RuntimeState(state_file)
    assert st2.channel_tech_lead[12345] == "claude"
    assert st2.is_skipped("codex")
    assert st2.resume_agent("codex") is True
    assert not st2.is_skipped("codex")


def test_quota_error_detection():
    assert is_quota_or_limit_error("You've hit your limit · resets 3am")
    assert is_quota_or_limit_error("Error: HTTP 429 Too Many Requests")
    assert is_quota_or_limit_error("RESOURCE_EXHAUSTED: quota exceeded")
    assert is_quota_or_limit_error("insufficient_quota")
    assert is_quota_or_limit_error("利用枠の上限に達しました")
    assert not is_quota_or_limit_error("src/middleware/rateLimit.ts:42 を確認しました")
    assert not is_quota_or_limit_error("APIのクォータ設計について提案します")


def test_multiline_directives_and_discussion_turns():
    agents = _sample_agents()
    msg = (
        "まずは専用ランタイムを作成したいと考えました。\n"
        "以降のテックリード担当もしばらく @Antigravity でお願いします。\n"
        "また、しばらくのあいだ @codex は使用量を使い切っているため応答できません。\n\n"
        "必要な機能はなにかを議論してください。\n"
        "他に何が考えられるか、まずは10ターン議論してみてください。"
    )
    d = extract_control_directives(msg, agents)
    assert d.tech_lead is not None and d.tech_lead.id == "antigravity"
    assert [a.id for a in d.skip_agents] == ["codex"]
    assert d.resume_agents == []
    assert extract_mentioned_agents(d.remaining_text, agents) == []
    assert "必要な機能" in d.remaining_text
    assert detect_discussion_turns(d.remaining_text, default_turns=6) == 10
    assert detect_discussion_turns("ここまでの議論の要約をして", default_turns=6) is None
    assert detect_discussion_turns("設計を議論してください", default_turns=6) == 6

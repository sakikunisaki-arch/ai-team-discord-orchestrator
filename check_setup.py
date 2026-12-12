from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path

import aiohttp
import discord

from orchestrator.config import load_config


async def test_webhooks() -> int:
    cfg = load_config()
    failures = 0
    async with aiohttp.ClientSession() as session:
        for agent in cfg.agents.values():
            if agent.runner == "external_bot":
                print(f"[SKIP] {agent.name}: 外部常駐ボットのためWebhook不要")
                continue
            if not agent.webhook_url:
                print(f"[SKIP] {agent.name}: {agent.webhook_env} 未設定")
                continue
            try:
                wh = discord.Webhook.from_url(agent.webhook_url, session=session)
                await wh.send(
                    content=f"👋 {agent.name} のWebhook疎通テストOKです！",
                    username=agent.name,
                    wait=True,
                )
                print(f"[OK]   {agent.name}: Webhook投稿成功")
            except Exception as exc:
                print(f"[FAIL] {agent.name}: Webhook投稿失敗 ({exc})")
                failures += 1
    return failures


def check_local() -> int:
    root = Path(__file__).resolve().parent
    env_file = root / ".env"
    cfg_file = root / "config.yaml"
    print("=== 1. 環境ファイル (.env / config.yaml) ===")
    if env_file.exists():
        print(f"[OK]   .env が存在します ({env_file})")
    else:
        print("[WARN] .env がまだありません。`cp .env.example .env` で作成してください。")

    if cfg_file.exists():
        print(f"[OK]   config.yaml が存在します ({cfg_file})")
        cfg = load_config(root)
    else:
        print("[WARN] config.yaml がまだありません。`cp config.example.yaml config.yaml` で作成してください。")
        print("[INFO] 参考として config.example.yaml でCLI検出状態を確認します。")
        cfg = load_config(root, config_filename="config.example.yaml")

    print("\n=== 2. Discord Bot設定 ===")
    if cfg.bot_token and cfg.bot_token != "your_discord_bot_token_here":
        print("[OK]   DISCORD_BOT_TOKEN 設定済み")
    else:
        print("[WARN] DISCORD_BOT_TOKEN 未設定")

    if cfg.allowed_channel_ids:
        print(f"[OK]   ALLOWED_CHANNEL_IDS = {sorted(cfg.allowed_channel_ids)}")
    else:
        print("[WARN] ALLOWED_CHANNEL_IDS 未設定（全チャンネル許可状態）")

    if cfg.allowed_user_ids:
        print(f"[OK]   ALLOWED_USER_IDS = {sorted(cfg.allowed_user_ids)}")
    else:
        print("[INFO] ALLOWED_USER_IDS 未設定（安全のため自分のユーザーID設定を推奨）")

    print(f"[OK]   WORKSPACE_DIR = {cfg.workspace_dir}")

    print("\n=== 3. AIエージェント CLI & Webhook 状態 ===")
    errors = 0
    for agent in cfg.agents.values():
        if agent.runner == "external_bot":
            bot_label = "/".join(agent.bot_names) if agent.bot_names else "外部Bot"
            cli_msg = f"常駐ボット ({bot_label}・非同期ポーリング)"
        elif agent.runner == "manual":
            cli_msg = "手動合流 (!muse)"
        elif agent.resolved_binary:
            cli_msg = f"OK -> {agent.resolved_binary}"
        else:
            cli_msg = f"未検出 ({agent.binary})"
            if agent.enabled:
                errors += 1
        if agent.runner == "external_bot":
            wh_msg = "不要（外部Bot直接投稿）"
        else:
            wh_msg = "設定済み" if agent.webhook_url and "discord.com/api/webhooks/" in agent.webhook_url and "..." not in agent.webhook_url else "未設定"
        if agent.enabled:
            status = "有効"
        elif agent.runner == "external_bot":
            status = "常駐Bot"
        else:
            status = "手動"
        print(f"- {agent.name:12s} [{status}] | CLI: {cli_msg} | Webhook: {wh_msg}")

    return errors


def main() -> None:
    parser = argparse.ArgumentParser(description="AI Discord Orchestrator セットアップ診断ツール")
    parser.add_argument(
        "--test-webhooks",
        action="store_true",
        help="設定済みの全Webhookにテストメッセージを送信する",
    )
    args = parser.parse_args()

    errors = check_local()
    if args.test_webhooks:
        print("\n=== 4. Webhook 疎通テスト ===")
        errors += asyncio.run(test_webhooks())

    sys.exit(1 if errors else 0)


if __name__ == "__main__":
    main()

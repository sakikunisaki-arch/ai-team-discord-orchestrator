# AI Team Discord Orchestrator

> 🇯🇵 **日本語** | [🇺🇸 English](./README.en.md)

**Antigravity (`agy`)**・**Claude Code (`claude`)**・**Codex (`codex`)** の3つのAIコーディングエージェントCLIを、**1つのDiscordサーバー上で自然言語で議論・役割分担・コードレビュー・実装まで協業させる**ローカル常駐オーケストレーターです。

1体の司令塔Botと各AI用のWebhook（＋複数チャンネル向け自動リレー）を組み合わせることで、Discord上では複数のAIがそれぞれの名前・アイコンで会話しているように見えます。

![Discord Multi-AI Discussion Demo](./docs/images/demo-discussion-ja.png)

---

## 主な特徴

- **マルチAI自動議論＆順番応答**：`!discuss` でAI同士が自律的に引き継ぎながら議論（最大ターン数で安全に停止）。メンションなしの通常発言でも全員が順番に返答します（設定で変更可）。
- **議論モードの技術的な読み取り専用ガード（`!code on/off`）**：プロンプトの約束だけに頼らず、各CLIの権限設定・サンドボックス・`PreToolUse` フックで **書き込み・`git checkout`・`.env` / 秘密鍵読み取りを技術的に遮断** しながら、過去コミット（`git show <ref>:<path>`）や実コードを安全に参照できます。
- **議論用と作業用（`!work`）の完全分離**：実コード編集は `!work @codex <タスク>` のように1人だけ明示指定して実行するため、ファイル競合や誤編集を防げます。
- **議論用 / 作業用のモデル・effort 使い分け**：`config.yaml` および Discord の `!model` コマンドで、各AIのモデルと推論の深さ（`effort`）を個別指定できます。
- **柔軟なテックリード切替＆使用量上限スキップ**：チャンネル単位でテックリード担当をコマンド（`!lead @claude`）や自然文（「テックリードはCodexで」）から随時交代でき、新チャンネルでは最初にテックリード決定を促します。使用量上限に達したモデルは自動スキップ（手動 `!skip` / `!resume` も対応）して残りメンバーで議論を継続できます。
- **複数チャンネル＆スレッド対応**：メインチャンネルのWebhookから各AIのアイコンを自動取得し、追加チャンネルでは `AI-Team-Relay` Webhookを自動生成して同じアイコン・名前で投稿します。
- **外部常駐ボット連携対応（任意）**：別プロセスで動くポーリング型の調査Bot（`runner: "external_bot"`）も、遅延ありのチームメンバーとしてプロンプトとメンション制御に組み込めます。

---

## システム構成

```mermaid
flowchart LR
    U[ユーザー / Discord] <--> B[司令塔Bot bot.py]
    B <--> G[読み取り専用ガード<br/>guard.py / guard_hook.py]
    G <--> A1[Antigravity CLI<br/>agy]
    G <--> A2[Claude Code CLI<br/>claude]
    G <--> A3[Codex CLI<br/>codex]
    U <--> EXT[外部常駐Bot<br/>任意・非同期]
```

---

## 議論モードのセキュリティ・読み取り専用設計

![Technical Guard Architecture](./docs/images/demo-security-guard.png)

`!code on`（議論・設計モードでの実コード参照）時は、各CLIに以下の技術的ガードが自動適用されます（`!work` 作業モードの書き込み権限には影響しません）：

| CLI | 読み取り専用・機密遮断の仕組み |
| :--- | :--- |
| **Claude Code** | `--permission-mode plan` + `--permission-prompts none` + `--tools Read,Glob,Grep,Bash` + `--allowedTools`（非破壊 `git status/diff/log/show` のみ）+ `--disallowedTools Edit Write NotebookEdit` + `--settings`（`permissions.deny` & `PreToolUse` フックで `.env`/秘密鍵・破壊コマンドを二重遮断）。コード参照 OFF 時は `--tools ""` |
| **Codex** | `codex --ask-for-approval never exec --sandbox read-only --cd <対象リポジトリ>`（OSレベル Seatbelt で書き込みをカーネル遮断）+ 議論専用隔離 `CODEX_HOME` の `PreToolUse` フックで非破壊 `git` 以外・書き込みツール・`.env`/秘密鍵参照を実行前拒否 |
| **Antigravity** | `--sandbox` + `--disable-slash-commands` + `--output-format json` + セッション限定 `--settings`（`permissions.deny` で `write_file(*)` / `edit_file(*)` / `.env`・秘密鍵の `read_file(...)` / 破壊コマンドを拒否、`git status/diff/log/show` のみ許可） |

> [!NOTE]
> コード参照が OFF（デフォルト）のチャンネルでは、CLIの `cwd` を空の隔離ディレクトリ（`.runtime_guards/empty_cwd`）に固定し、不要なコード探索によるトークン消費や遅延を防ぎます。

---

## 前提条件

- Python 3.10 以上 & [`uv`](https://docs.astral.sh/uv/)
- 連携させたいAIのCLIがローカルで認証済みであること（使わないAIは `config.yaml` で `enabled: false` にすればスキップ可能）：
  - Antigravity CLI (`agy`)
  - Claude Code (`claude`)
  - Codex CLI (`codex`)
- 自分専用のプライベートDiscordサーバー

---

## クイックスタート

### 1. Discord側の準備

1. プライベートDiscordサーバーと会議用チャンネル（例：`#全体会議`）を作成します。
2. Discordの **設定 ＞ 詳細設定 ＞ 開発者モード** を **ON** にし、以下を控えます：
   - チャンネルID（チャンネルを右クリック ＞ **チャンネルIDをコピー**）
   - 自分のユーザーID（自分のアイコンを右クリック ＞ **ユーザーIDをコピー**）
3. 会議チャンネルの **チャンネルの編集 ＞ 連携サービス ＞ ウェブフック** から各AI用のWebhookを作成し、名前とアイコンを設定して **ウェブフックURL** をコピーします。
4. [Discord Developer Portal](https://discord.com/developers/applications) で司令塔Botを1体作成します：
   - **Bot** タブで Bot Token を発行・コピー
   - **Privileged Gateway Intents** の **Message Content Intent** を **ON** にして保存
   - **OAuth2 ＞ URL Generator** で `bot` スコープを選び、権限に `View Channels` / `Send Messages` / `Read Message History` / `Create Public Threads` / `Send Messages in Threads`（複数チャンネルを使う場合は `Manage Webhooks` も）を付与して自分のサーバーへ招待

### 2. インストールと設定ファイル作成

```bash
git clone https://github.com/sakikunisaki-arch/ai-team-discord-orchestrator.git
cd ai-team-discord-orchestrator

cp .env.example .env
cp config.example.yaml config.yaml

uv sync
```

- `.env` に `DISCORD_BOT_TOKEN`、`ALLOWED_CHANNEL_IDS`、`ALLOWED_USER_IDS`、各 `WEBHOOK_...` を記入します。
- `config.yaml` で各AIの有効/無効、役割、使用モデル、既定の対象リポジトリ（`default_repo`）などを好みに調整します。

> [!WARNING]
> `.env` と `config.yaml` にはトークンやローカル環境固有の設定が含まれるため、`.gitignore` で除外されています。絶対にコミット・公開しないでください。

### 3. 診断と起動

```bash
# 設定とCLI検出状態を確認（--test-webhooks を付けるとWebhook疎通テストも実行）
uv run python check_setup.py --test-webhooks

# Botを起動
uv run python bot.py
```

---

## Discord コマンド一覧

| コマンド / 入力 | 動作 |
| :--- | :--- |
| `（普通にメッセージ投稿）` | メンションなしで有効なAI全員が1回ずつ順番に自動返答（読み取り専用） |
| `!memo 内容` / `// 内容` | AIに反応させずメモやURLだけ残す |
| `!discuss <議題>` / `!discuss 4 <議題>` | AI同士の自動議論を開始（読み取り専用・最大ターン数指定可） |
| `@claude <質問>` / `@all <質問>` | 指定したAI（または全員）に質問 |
| `!work @codex <タスク>` | 指定した**1人のAI**を作業モード（ファイル編集可）で実行し結果を報告 |
| `!code` / `!code on` / `!code off` / `!code repo <絶対パス>` | チャンネル／スレッド単位で議論モードの実コード参照（読み取り専用）と対象リポジトリを切替 |
| `!lead` / `!lead @claude` / `!lead skip` | このチャンネルのテックリード担当を確認・変更（自然文「テックリードはCodexにして」でも可。新チャンネルでは初回に自動で決定を促します） |
| `!skip @codex` / `!resume @codex` / `!skip` | 使用量上限や温存したいAIを手動スキップ・復帰（上限エラー検知時は自動でスキップして続行） |
| `!model` / `!model @claude discuss sonnet` / `!model @codex effort low` | 各AIのモデル・effortを確認・一時変更（永続変更は `config.yaml`） |
| `!workspace` / `!workspace <絶対パス>` | 作業モード（`!work`）の作業フォルダを確認・変更 |
| `!status` | 現在のコード参照状態、ワークスペース、各AIのCLI・モデル設定を表示 |
| `!stop` | 進行中の議論・実行中のCLIプロセスを即座に強制停止 |
| `!help` | コマンド一覧を表示 |

---

## 複数チャンネルでの利用

1. Botロールに **ウェブフックの管理（`Manage Webhooks`）** 権限を付与します。
2. `.env` の `ALLOWED_CHANNEL_IDS` に新チャンネルIDをカンマ区切りで追記し、Botを再起動します。
3. 新チャンネルで発言すると、Botが `AI-Team-Relay` Webhookを自動作成し、メインチャンネルと同じ各AIのアイコン・名前で投稿します。

---

## テスト実行

```bash
uv run pytest -v
```

---

## ライセンス

[MIT License](./LICENSE)

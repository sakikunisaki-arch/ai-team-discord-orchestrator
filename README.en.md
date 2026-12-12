# AI Team Discord Orchestrator

> [🇯🇵 日本語](./README.md) | 🇺🇸 **English**

A local Discord orchestrator that lets **Antigravity (`agy`)**, **Claude Code (`claude`)**, and **Codex (`codex`)** collaborate inside a single Discord server—discussing architecture in natural language, citing real code, splitting tasks, reviewing diffs, and executing isolated implementation work.

Using a single orchestrator bot plus per-agent Discord webhooks (and automatic multi-channel relay webhooks), each AI appears with its own name and avatar in your server, while remaining safely turn-limited and loop-free.

![Discord Multi-AI Discussion Demo](./docs/images/demo-discussion-en.png)

---

## Key Features

- **Multi-AI Roundtable & Sequential Replies**: Start structured multi-turn debates with `!discuss` (bounded by `max_turns` to prevent runaway loops/costs), or simply post a plain message to have all enabled AIs reply once in sequence.
- **CLI-Enforced Read-Only Code Access (`!code on/off`)**: Never rely on prompt promises alone—discussion mode technically blocks writes, `git checkout`, and `.env` / private-key reads via CLI permission flags, OS sandboxing, and `PreToolUse` hooks, while still allowing non-destructive inspection (`git show <ref>:<path>`, `git diff`, `git log`).
- **Clean Separation of Discuss vs. Work (`!work`)**: File edits and command execution are strictly isolated to explicit single-agent `!work @codex <task>` invocations, preventing concurrent file collisions.
- **Per-Mode Model & Reasoning Effort Control**: Configure lighter models for discussion and stronger models for execution in `config.yaml`, or switch on the fly with `!model`.
- **Flexible Tech Lead Assignment & Quota Auto-Skip**: Assign or rotate the per-channel Tech Lead anytime via `!lead @claude` or natural language, with an automatic prompt in newly added channels. Models that hit usage/rate limits are automatically skipped (or manually toggled via `!skip` / `!resume`) so the remaining team keeps working uninterrupted.
- **Multi-Channel & Thread Support**: Automatically fetches each AI's avatar from your primary channel's webhooks and creates a reusable `AI-Team-Relay` webhook in any additional channel so every channel keeps the same names and avatars.
- **Optional External Resident Bot Integration**: Supports async/polling Discord bots (`runner: "external_bot"`, e.g. for web research & meeting summaries) as first-class team members without blocking real-time turns.

---

## Architecture

```mermaid
flowchart LR
    U[Human / Discord] <--> B[Orchestrator Bot bot.py]
    B <--> G[Read-Only Guard Layer<br/>guard.py / guard_hook.py]
    G <--> A1[Antigravity CLI<br/>agy]
    G <--> A2[Claude Code CLI<br/>claude]
    G <--> A3[Codex CLI<br/>codex]
    U <--> EXT[External Resident Bot<br/>optional · async]
```

---

## Technical Security & Read-Only Guard Design

![Technical Guard Architecture](./docs/images/demo-security-guard.png)

When `!code on` is enabled for a channel, discussion mode enforces read-only & secret-file isolation across all three CLIs (without restricting `!work` mode):

| CLI | Technical Enforcement in Discussion Mode |
| :--- | :--- |
| **Claude Code** | `--permission-mode plan` + `--permission-prompts none` + `--tools Read,Glob,Grep,Bash` + `--allowedTools` (restricted to non-destructive `git status/diff/log/show`) + `--disallowedTools Edit Write NotebookEdit` + `--settings` (`permissions.deny` & `PreToolUse` hook blocking `.env`, private/signing keys, and write commands). When code access is OFF, `--tools ""` removes all tools. |
| **Codex CLI** | `codex --ask-for-approval never exec --sandbox read-only --cd <target-repo>` (OS-level Seatbelt blocks all filesystem writes) + an isolated discuss-only `CODEX_HOME` with a `PreToolUse` hook blocking non-git commands, write tools (`apply_patch`), and `.env`/secret-key access before execution. |
| **Antigravity CLI** | `--sandbox` + `--disable-slash-commands` + `--output-format json` + session-only `--settings` (`permissions.deny` blocking `write_file(*)`, `edit_file(*)`, `read_file(.env / *.pem / *.key / ...)`, and destructive shell commands; allowing only `git status/diff/log/show`). |

> [!NOTE]
> When code access is **OFF** (the default), CLIs run inside an empty isolated working directory (`.runtime_guards/empty_cwd`) to keep responses fast and minimize token usage. Broad parent directories (e.g., `~/Desktop`) are rejected as code-access roots.

---

## Prerequisites

- Python 3.10+ and [`uv`](https://docs.astral.sh/uv/)
- Authenticated local CLIs for the agents you want to enable (any unused agent can be disabled with `enabled: false` in `config.yaml`):
  - Antigravity CLI (`agy`)
  - Claude Code (`claude`)
  - Codex CLI (`codex`)
- A private Discord server

---

## Quickstart

### 1. Discord Setup

1. Create a private Discord server and a main channel (e.g., `#general-meeting`).
2. Enable **Developer Mode** in Discord (**Settings → Advanced → Developer Mode**) and copy:
   - Your **Channel ID** (right-click channel → **Copy Channel ID**)
   - Your **User ID** (right-click your profile → **Copy User ID**)
3. In the channel settings (**Edit Channel → Integrations → Webhooks**), create one webhook per AI, customize each name and avatar, and copy their **Webhook URLs**.
4. In the [Discord Developer Portal](https://discord.com/developers/applications), create a single orchestrator application/bot:
   - Under **Bot**, generate and copy the **Bot Token**
   - Enable **Message Content Intent** under **Privileged Gateway Intents** and save
   - Under **OAuth2 → URL Generator**, select scope `bot` with permissions: `View Channels`, `Send Messages`, `Read Message History`, `Create Public Threads`, `Send Messages in Threads` (plus `Manage Webhooks` for multi-channel support), then open the generated URL to invite the bot to your server

### 2. Install & Configure

```bash
git clone https://github.com/sakikunisaki-arch/ai-team-discord-orchestrator.git
cd ai-team-discord-orchestrator

cp .env.example .env
cp config.example.yaml config.yaml

uv sync
```

- Fill in `.env` with `DISCORD_BOT_TOKEN`, `ALLOWED_CHANNEL_IDS`, `ALLOWED_USER_IDS`, and your `WEBHOOK_...` URLs.
- Customize `config.yaml` with your preferred display name (`user_display_name`), enabled agents, models/efforts, roles, and `default_repo`.

> [!WARNING]
> `.env` and `config.yaml` are excluded via `.gitignore`. Never commit tokens, webhook URLs, or personal paths to a public repository.

### 3. Verify & Run

```bash
# Check local config, CLI detection, and test webhook posting
uv run python check_setup.py --test-webhooks

# Start the orchestrator bot
uv run python bot.py
```

---

## Discord Command Reference

| Command / Input | Description |
| :--- | :--- |
| `(plain message)` | All enabled AIs reply once in sequence (read-only) without needing `@mentions` |
| `!memo <text>` / `// <text>` | Leave a silent note or URL without triggering any AI |
| `!discuss <topic>` / `!discuss 4 <topic>` | Start an autonomous multi-AI discussion (read-only; optional turn limit) |
| `@claude <question>` / `@all <question>` | Ask specific AI(s) directly |
| `!work @codex <task>` | Run **one** specified AI in write-enabled execution mode and post a summary |
| `!code` / `!code on` / `!code off` / `!code repo <abs-path>` | Toggle read-only repository code access and target repo per channel/thread |
| `!lead` / `!lead @claude` / `!lead skip` | View or assign this channel's Tech Lead (also works via natural language; new channels prompt automatically) |
| `!skip @codex` / `!resume @codex` / `!skip` | Manually skip or resume an AI to conserve quota (usage/rate-limit errors also trigger automatic skip) |
| `!model` / `!model @claude discuss sonnet` / `!model @codex effort low` | Inspect or temporarily override models & reasoning effort (persist in `config.yaml`) |
| `!workspace` / `!workspace <abs-path>` | View or change the working directory used by `!work` |
| `!status` | Show code-access state, workspace, CLI detection, and active models |
| `!stop` | Immediately cancel any ongoing discussion and terminate running CLI subprocesses |
| `!help` | Show command summary in Discord |

---

## Multi-Channel Support

1. Grant the bot role **Manage Webhooks** permission in Discord Server Settings.
2. Append additional channel IDs (comma-separated) to `ALLOWED_CHANNEL_IDS` in `.env` and restart the bot.
3. On first reply in a new channel, the bot automatically creates an `AI-Team-Relay` webhook and reuses your primary avatars and names for every AI.

---

## Running Tests

```bash
uv run pytest -v
```

---

## License

[MIT License](./LICENSE)

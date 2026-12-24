# Pocket Desk Agent: control your Windows PC, and the AI coding agents on it, from Telegram

<p align="center">
  <a href="https://pypi.org/project/pocket-desk-agent/"><img src="https://img.shields.io/pypi/v/pocket-desk-agent.svg?style=for-the-badge&color=3776AB" alt="PyPI version" /></a>
  <a href="https://pypi.org/project/pocket-desk-agent/"><img src="https://img.shields.io/pypi/pyversions/pocket-desk-agent.svg?style=for-the-badge&logo=python&logoColor=white" alt="Python versions" /></a>
  <a href="https://github.com/techgniouss/pdagent/actions/workflows/tests.yml"><img src="https://img.shields.io/github/actions/workflow/status/techgniouss/pdagent/tests.yml?branch=main&style=for-the-badge&label=tests" alt="Tests" /></a>
  <a href="https://pepy.tech/project/pocket-desk-agent"><img src="https://static.pepy.tech/badge/pocket-desk-agent?style=for-the-badge" alt="Total downloads" /></a>
  <a href="LICENSE"><img src="https://img.shields.io/github/license/techgniouss/pdagent?style=for-the-badge" alt="License: MIT" /></a>
  <a href="https://github.com/techgniouss/pdagent/stargazers"><img src="https://img.shields.io/github/stars/techgniouss/pdagent?style=for-the-badge&logo=github" alt="GitHub stars" /></a>
</p>

<p align="center"><strong>A self-hosted Telegram bot for your Windows PC: screen, files, apps and a live remote desktop, plus Claude Code, Codex and Antigravity with every approval as an Approve / Decline button.</strong></p>
<p align="center"><em>If Pocket Desk Agent saves you time, a GitHub star helps more people find it.</em></p>

<p align="center">
  <a href="#quick-start">Quick start</a> •
  <a href="docs/COMMANDS.md">All commands</a> •
  <a href="docs/AGENTS_CONTROL.md">Coding agents</a> •
  <a href="docs/REMOTE.md">Remote desktop</a> •
  <a href="CHANGELOG.md">Changelog</a> •
  <a href="CONTRIBUTING.md">Contributing</a> •
  <a href="SECURITY.md">Security</a>
</p>

<p align="center">
  <a href="README.md"><strong>English</strong></a> •
  <a href="README.zh-CN.md">中文</a> •
  <a href="README.ru.md">Русский</a> •
  <a href="README.es.md">Español</a> •
  <a href="README.de.md">Deutsch</a> •
  <a href="README.fr.md">Français</a> •
  <a href="README.ja.md">日本語</a> •
  <a href="README.pt-BR.md">Português</a> •
  <a href="README.ko.md">한국어</a> •
  <a href="README.tr.md">Türkçe</a> •
  <a href="README.uk.md">Українська</a>
</p>

> The translated READMEs may lag behind this English one.

## Why Pocket Desk Agent?

You start a coding agent on your PC, walk away, and it stops to ask "may I run this command?". Pocket Desk Agent sends that question to your phone as one Telegram message with **Approve** and **Decline**, and your tap answers it on the PC. The same bot gives you the rest of the PC too: screenshots, files, apps, schedules and a live remote desktop.

- **Self-hosted:** it runs on your PC and connects out to Telegram. No account, no open ports, no subscription.
- **Only you:** only the Telegram accounts you list can use it, and file access stays inside the folders you approve.
- **Buttons first:** `/menu` reaches every feature with buttons; slash commands still work. Its 📖 Guide has a short how-to for each area, and a quick tour shows the main buttons the first time.
- **No Telegram Premium needed.**

## What you get

### Claude Code, Codex and Antigravity from your phone
- **Approvals as buttons:** every command, file change or tool use an agent wants approved arrives as one message naming the agent and what it wants. "Always allow" is never chosen for you, and no answer within 15 minutes counts as Decline.
- **Codex** (`/codex`) through its official app-server, using the copy that ships with the Codex app if the command line isn't installed. Pick up threads from the Codex app.
- **Claude Code** (`/claudecode`) through Anthropic's Agent SDK, with Claude's multiple-choice questions as buttons, or a Remote Control link for the Claude app (`/claudecode remote`).
- **Antigravity** (`/agy`) through its official `agy acp` agent.
- **The desktop apps on their own:** `/appsend claude|codex|antigravity <message>` types into the app, streams the reply back and turns the app's approval prompts into buttons. `/watchperm` does the same for prompts in the app windows.
- Conversations carry on after a restart. `/agents` shows what works on your PC.

### Your PC, everywhere
- **Live remote desktop** (`/remote`) in your phone's browser or inside Telegram, over a private HTTPS tunnel: touch, keyboard (with F-keys and window snapping), clipboard and multi-monitor controls, a view of just the app in front, files both ways, and optionally the PC's sound. Only the changed parts of the screen are sent, so it stays quick on mobile data. Use the quick link, or your own Cloudflare or Tailscale account for a fixed address (`/remote setup`).
- **Desktop control:** screenshots, hotkeys, clipboard, windows, typing, scrolling, sleep, shutdown and a privacy screen.
- **Any app's buttons and text** (`/appbuttons`, `/appread`, `/appsend <app>`) through Windows UI Automation, plus click-by-text with OCR.
- **Files:** browse, read, search and download inside approved folders; send a file to the bot to save it on the PC; new folder, rename, move and delete with `/file`.
- **PC tools:** `/sysinfo` for memory, disks and busy programs, `/settings` for start with Windows and update notices, `/media` for volume and lock.

### Automation
- **Schedules and watchers** that survive restarts: run a saved command later or on repeat, watch the screen for text, schedule a shutdown.
- **Macros and recipes:** record a sequence of steps once and replay it, or chain steps into a `/recipe`.
- **Build and fetch Android APKs** from React Native and Gradle projects.

### Optional extras
- **AI chat and computer use:** chat, image analysis and natural-language PC control, with a confirmation button before it types, opens or closes apps, or changes files. Clicks and scrolling on the screen happen as you ask. Use Gemini, NVIDIA, OpenAI, Claude, OpenRouter or your own model (Ollama, LM Studio and others), set up from Telegram with `/aimodel`, and pick the order they're tried in.
- **Battery care** with a Qubo smart plug, and **auto-update** with `/update`, which tells you what's new.

## Screenshots

The remote desktop from `/remote`, in a phone-sized browser: tap an app, type from the phone, switch apps and show only the app in front.

![Remote desktop demo: typing in Notepad from the phone, then switching to Calculator](assets/remote-demo.gif)

[Watch the clip as MP4](assets/remote-demo.mp4)

<p>
  <img src="assets/remote-keys.png" alt="Remote viewer with Notepad open and the Keys row showing Ctrl, Alt, Shift, Win, Esc, Tab and Enter" width="300">
  <img src="assets/remote-apps.png" alt="Remote viewer with the Apps panel listing Notepad, the demo folder and Calculator" width="300">
</p>

## Quick start

1. Create a Telegram bot with [@BotFather](https://t.me/BotFather) and copy its token (details in [Before You Start](#before-you-start)).
2. On your Windows PC:

```bash
pip install pocket-desk-agent
pdagent           # the first run guides you through the setup, then starts the bot
```

   It checks the token, finds your Telegram ID, and offers Tesseract OCR and agent-desktop, each only after you say yes.

3. On your phone, open your bot and send `/setup`. It shows what is ready and helps with the rest, step by step. `/menu` has everything else.

`pdagent setup` looks for the programs again later, the coding agents included.

To drive Claude Code through the SDK, install the extra: `pip install "pocket-desk-agent[claude]"`.

## Requirements

| Piece | Needed for | How to get it |
| :--- | :--- | :--- |
| Windows 10 or 11, Python 3.11+ | Everything (files, AI chat and schedules also run on macOS and Linux) | [python.org](https://www.python.org/downloads/) |
| A Telegram bot token and your user ID | Everything | [@BotFather](https://t.me/BotFather), [@userinfobot](https://t.me/userinfobot) |
| Tesseract OCR | Click-by-text, screen watchers | `pdagent setup` (winget) |
| agent-desktop (recommended) | `/appsend`, `/appread`, `/appbuttons`, approvals from app windows | One tap in `/setup` in Telegram, or `pdagent setup` |
| Codex app or Codex CLI | `/codex` | Codex app, or `npm install -g @openai/codex` |
| Claude Agent SDK | `/claudecode` | `pip install "pocket-desk-agent[claude]"` |
| Claude Code CLI | `/claudecode remote` | [Claude Code](https://docs.anthropic.com/en/docs/claude-code) |
| Antigravity CLI (`agy`) | `/agy` | [antigravity.google](https://antigravity.google) |
| cloudflared | `/remote` | Offered by `/remote` (winget) |
| Tailscale (optional) | The backup for `/remote` when the quick link is late or fails, or a fixed address on your own account | `/remote setup` → Set up Tailscale |
| Remote extras (optional) | The PC's sound in the remote viewer, faster screen capture | `pip install "pocket-desk-agent[remote]"` |
| An AI model | AI chat, `/enhance` | `/aimodel`: a Gemini API key, or for NVIDIA, OpenAI, Claude, OpenRouter or your own model |
| Ollama, LM Studio or another OpenAI-compatible server | Your own model, offline | [ollama.com](https://ollama.com) or [lmstudio.ai](https://lmstudio.ai), then `/aimodel` |
| DeskDive, T3 Code | `/deskdive`, `/t3` (optional, separate projects) | See [AGENTS_CONTROL.md](docs/AGENTS_CONTROL.md) |

The bot never installs other programs by itself; `pdagent setup` and the buttons in Telegram ask first. It only adds missing Python packages of its own after an update.

## How Pocket Desk Agent compares

| | Pocket Desk Agent | TeamViewer / AnyDesk | RDP |
| :--- | :---: | :---: | :---: |
| Account or subscription | None | Required | None |
| Open inbound ports / router setup | None (outbound only) | None | Required |
| Works from any Telegram client | ✅ | ❌ | ❌ |
| Coding-agent approvals as buttons | ✅ | ❌ | ❌ |
| Scheduled and repeating tasks | ✅ | ❌ | ❌ |
| Self-hosted, runs only on your PC | ✅ | ❌ | ✅ |

## How It Works

Pocket Desk Agent runs as a local process on your Windows PC and connects **outbound** to Telegram's servers via long-polling. No inbound port forwarding, router configuration or dynamic DNS is needed.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="assets/architecture-dark.svg">
  <img alt="How Pocket Desk Agent works: your phone talks to the bot on your PC through Telegram. The bot checks it's you, then runs AI chat, coding agents with Approve / Decline buttons, PC control, schedules and the remote desktop, which streams over a one-time link through Cloudflare or Tailscale." src="assets/architecture-light.svg" width="100%">
</picture>

| Component | Role |
| :--- | :--- |
| `python-telegram-bot` | Receives and dispatches every command and button tap |
| `command_map.py` + `safe_command` | One registry; every handler gets authorization, rate limiting and error reporting |
| `FileManager` | File access limited to `APPROVED_DIRECTORIES` |
| `integrations/` | Codex app-server, Claude Agent SDK, `agy acp`, Remote Control, the desktop apps and the shared approval buttons |
| `SchedulerRegistry` | Scheduled tasks and watchers, saved to disk |
| `ai_router` | Tries your AI providers in your order: Gemini, NVIDIA, OpenAI, Claude, OpenRouter or your own model |
| `RemoteSession` | Screen capture (changed parts only), the browser viewer and its Cloudflare or Tailscale tunnel for `/remote` |

## Platform Compatibility

| Feature | Windows | macOS / Linux |
| :--- | :---: | :---: |
| File system, AI chat, scheduling, auto-update | ✅ | ✅ |
| Screenshots, battery, smart plug | ✅ | ✅ |
| Hotkeys, clipboard | ✅ | ⚠️ partial |
| UI automation, window management, app control | ✅ | ❌ |
| Coding agents (`/codex`, `/claudecode`, `/agy`) | ✅ | ⚠️ not tested |
| Desktop apps (`/appsend`, `/watchperm`) | ✅ | ❌ |
| Live remote desktop, automatic startup, build automation | ✅ | ❌ |

---

## Before You Start

You only need two things to get started. Google credentials are optional and only needed if you want AI chat.

### 1. Create a Telegram Bot

1. Open Telegram and message **[@BotFather](https://t.me/BotFather)**
2. Send `/newbot` and follow the prompts to name your bot
3. Copy the **bot token** (looks like `123456789:ABCdef...`) — this is your `TELEGRAM_BOT_TOKEN`

### 2. Get Your Telegram User ID

1. Message **[@userinfobot](https://t.me/userinfobot)** on Telegram
2. It will reply with your numeric user ID — this is your `AUTHORIZED_USER_IDS`

> Only Telegram accounts listed in `AUTHORIZED_USER_IDS` can control the bot. Keep this to yourself.

### 3. (Optional) Get Google / Gemini Credentials

Only needed if you want AI chat, image analysis, or the `/enhance` command. All other features work without this.

Choose one option:

**Option A — API key (recommended):** Google's free tier is enough to start.
1. Go to [Google AI Studio](https://aistudio.google.com/app/apikey) and create an API key
2. Paste it in the setup on the PC, or later from your phone: `/aimodel gemini`, then Paste API key. The bot deletes your message, tests the key and uses it at once

**Option B — Google sign-in (Antigravity or Gemini CLI):** it may not answer. Google's terms for Antigravity don't allow its sign-in in other apps, and Google now refuses such requests. The bot keeps the option for accounts where it still works, says so when it doesn't, and leads you to a key.

> **Custom OAuth app:** If you want to use your own GCP OAuth credentials instead of the built-in ones, set `GOOGLE_OAUTH_CLIENT_ID` and `GOOGLE_OAUTH_CLIENT_SECRET` in your config. The redirect URI to register is `http://localhost:51121/oauth-callback`.

---

## Quick Start & Installation

### System Requirements

- **Python 3.11+**
- **Windows 10 or later** — required for UI automation features (`pywinauto`, `pyautogui`, `pygetwindow`). File system access, Gemini AI chat, and task scheduling also work on macOS/Linux (see [Platform Compatibility](#platform-compatibility)).
- **Tesseract OCR** — needed for `/findtext`, `/smartclick`, and Claude/Antigravity UI automation. `pdagent` detects if it's missing on first run and offers to install it automatically via winget. Run `pdagent setup` at any time to re-check.
- **Visual C++ Redistributables** — required by `pywinauto` and `pyautogui` on Windows. Usually already present; install the latest from Microsoft if you hit `ImportError` on startup.

### Option A: Install from PyPI (Recommended)

```bash
pip install pocket-desk-agent
pdagent
```

On the first run, `pdagent` launches an interactive setup wizard that walks you through all configuration values and offers to install Tesseract OCR automatically. That's it.

```bash
pdagent start        # run as a background daemon instead
pdagent configure    # re-run the setup wizard at any time
pdagent setup        # re-check and install system dependencies (e.g. Tesseract)
pdagent startup status
pdagent startup configure
```

### Option B: Local Developer Mode

```bash
git clone https://github.com/techgniouss/pdagent.git
cd pdagent
pip install -e ".[dev]"
pdagent
```



For the full local development guide (virtual environment setup, live reloader, make targets, resource profile), see **[docs/LOCAL_DEVELOPMENT.md](docs/LOCAL_DEVELOPMENT.md)**.

---

## Configuration

### Using the Setup Wizard (Recommended)

```bash
pdagent configure
```

On the **first run**, `pdagent configure` checks your bot's token with Telegram, reads your user ID from a message you send to the bot, walks through all three sections (Telegram, Gemini auth, and optional settings) and saves everything to `~/.pdagent/config`.

On **subsequent runs** (when a config already exists), it shows your current values and presents a **selective update menu** — you can change a single field (e.g. Authorized User IDs or Approved Directories) without re-entering everything else.

On Windows, the wizard also offers optional **automatic background startup after login**. This is disabled by default. If you enable it, Pocket Desk Agent starts automatically in the background after you sign in, so you do not need to run `pdagent start` after every reboot. This is **not** a Windows Service and is designed to preserve screenshot, OCR, Claude Desktop, and VS Code automation features.

The Gemini authentication step offers four choices:

| Choice | Description | Best for |
| :--- | :--- | :--- |
| `1) Gemini API key` | Paste a Google AI Studio key. Press Enter to skip it for now. | Most users (recommended) |
| `2) Antigravity OAuth` | Signs in with your browser. Google may refuse to answer other apps with this sign-in. | Accounts where it still works |
| `3) Gemini CLI OAuth` | Browser login against the public Gemini API. No GCP project required. | Users already on the Gemini CLI ecosystem |
| `4) Later` | Skips Gemini setup. Add a key any time with `/aimodel gemini` in Telegram. | Trying the bot without AI first |

> **Token refresh:** OAuth tokens (options 2 and 3) are stored locally under `~/.pdagent/auth/` and refresh automatically in the background. You will only need to re-authenticate if you explicitly log out or if the refresh token expires (typically after 7 days of inactivity).

> **Switching providers:** You can switch between auth modes at any time. Send `/aimodel gemini` in Telegram to use a key or go back to your Google sign-in, or run `pdagent configure` on the PC and choose "Gemini Auth Mode".

### Manual Configuration

The wizard (`pdagent configure`) writes these for you. To set them by hand instead, copy the template to the bot's own folder and edit it there (a `.env` in the project folder isn't read):

```bash
mkdir -p ~/.pdagent && cp .env.example ~/.pdagent/.env
```

Put Windows paths in single quotes, because `\n` or `\t` inside double quotes becomes a line break or a tab.

**Required variables:**

```ini
TELEGRAM_BOT_TOKEN="your_telegram_bot_token"
TELEGRAM_BOT_USERNAME="your_bot_username"
AUTHORIZED_USER_IDS="123456789"
APPROVED_DIRECTORIES='C:\Users\YourName\Documents'
```

**Google/Gemini authentication — optional, required only for AI chat and `/enhance`:**

```ini
# Option 1: API key (recommended)
GEMINI_AUTH_MODE=apikey
GOOGLE_OAUTH_ENABLED=false
GOOGLE_API_KEY="your_google_ai_studio_key"

# Option 2: Google sign-in, which Google may refuse for other apps
# GOOGLE_OAUTH_ENABLED=true
# GEMINI_AUTH_MODE=gemini-cli    # or antigravity
# If Antigravity project auto-detection fails, set GOOGLE_PROJECT_ID.
# Then use /login in Telegram after starting the bot.

# Optional override: bring your own GCP OAuth client
# Register redirect URI: http://localhost:51121/oauth-callback
GOOGLE_OAUTH_CLIENT_ID="your_client_id"
GOOGLE_OAUTH_CLIENT_SECRET="your_client_secret"
```

**Optional variables:**

| Variable | Default | Purpose |
| :--- | :--- | :--- |
| `GEMINI_MODEL` | `gemini-2.5-flash` | Gemini model to use. The bot moves from its default to newer Flash models by itself (see `AI_AUTO_MODELS`); a model you set here is kept |
| `AI_AUTO_MODELS` | `true` | Keep each AI provider on the newest suitable version of its model: looked up once a day, tested before use. Only the bot's own defaults move. `false` keeps the models set here |
| `GEMINI_AUTH_MODE` | `antigravity` | Auth provider: `antigravity`, `gemini-cli`, or `apikey` |
| `ALLOW_GROUP_CHATS` | `false` | Serve commands from group chats. Off by default so screenshots, clipboard text and remote-viewer links are never posted where other people can read them |
| `GOOGLE_PROJECT_ID` | `(unset)` | Optional Antigravity project override if auto-detection fails |
| `UPLOAD_EXPIRY_TIME` | `1h` | TempFile upload expiry for large-file links (`1h`/`12h`/`24h`/`72h`) |
| `LOG_LEVEL` | `INFO` | Logging verbosity |
| `MAX_TOKENS_PER_REQUEST` | `8000` | Gemini token limit per request |
| `CLAUDE_DEFAULT_REPO_PATH` | `~/Documents` | Default repo root for Claude CLI integration. **Also automatically added to the file-system sandbox at runtime**, so the bot can always access this path even if it is not listed in `APPROVED_DIRECTORIES`. |
| `SYSTEM_PROMPT` | — | Custom Gemini system prompt |
| `DROPBOX_ACCESS_TOKEN` | — | Dropbox token for optional large-file uploads (see [docs/dropbox-setup.md](docs/dropbox-setup.md)) |
| `APPROVAL_TIMEOUT_MINUTES` | `15` | How long an agent approval waits for your tap before it counts as Decline (1–720) |
| `REMOTE_ENABLED` | `true` | Enable the `/remote` live desktop feature |
| `REMOTE_AI_TOOLS_ENABLED` | `true` | Allow Gemini to start/stop remote sessions via tool-calling |
| `REMOTE_BIND_HOST` | `127.0.0.1` | Local host the aiohttp WebSocket server binds to |
| `REMOTE_IDLE_TIMEOUT_SECS` | `900` | Seconds of inactivity before the remote session auto-closes (min 60) |
| `REMOTE_DEFAULT_FPS` | `10` | Default frame rate for the desktop stream (2–30) |
| `REMOTE_JPEG_QUALITY` | `60` | Default JPEG compression quality for the stream (30–85) |
| `REMOTE_MAX_WIDTH` | `1280` | Max pixel width to which the desktop frame is downscaled (640–1920) |
| `CLOUDFLARED_PATH` | `(auto)` | Override the path to the `cloudflared` binary used by `/remote` |
| `QUBO_USERNAME` | — | Qubo account email for smart plug control (`/smartplug`, `/autobattery`) |
| `QUBO_PASSWORD` | — | Qubo account password |
| `QUBO_DEVICE_NAME` | `Smart Plug 10A` | Exact device name as shown in the Qubo app |
| `BATTERY_HIGH_THRESHOLD` | `85` | Plug turns OFF above this % while charging |
| `BATTERY_LOW_THRESHOLD` | `15` | Plug turns ON below this % while not charging |
| `BATTERY_POLL_INTERVAL` | `300` | Seconds between battery checks (minimum 30) |

### Legacy Config Aliases

If you are upgrading from an earlier version of Pocket Desk Agent, the following environment variable names still work but are deprecated. Migrate to the current names when convenient.

| Legacy name | Current name |
| :--- | :--- |
| `ALLOWED_USERS` | `AUTHORIZED_USER_IDS` |
| `SYSTEM_INSTRUCTION` | `SYSTEM_PROMPT` |
| `ANTIGRAVITY_ENABLED` | `GOOGLE_OAUTH_ENABLED` |
| `DEFAULT_REPO_PATH` | `CLAUDE_DEFAULT_REPO_PATH` |

### Config File Locations (precedence order)

1. Shell environment variables (highest priority)
2. `~/.pdagent/config` (INI format — written by `pdagent configure`)
3. `~/.pdagent/.env` (legacy dotenv)
4. `~/.pd-agent/config` and `~/.pd-agent/.env` (temporary compatibility fallback)

---

## Running the Bot

| Command | Description |
| :--- | :--- |
| `pdagent` | Run in foreground (attached to terminal) |
| `pdagent start` | Start as background daemon |
| `pdagent stop` | Stop the background daemon |
| `pdagent restart` | Restart the daemon |
| `pdagent status` | Check if the daemon is running |
| `pdagent configure` | Run the interactive setup wizard |
| `pdagent setup` | Check and offer to install Tesseract OCR, agent-desktop and the coding agents |
| `pdagent startup enable` | Enable automatic startup after Windows login |
| `pdagent startup disable` | Disable automatic startup after Windows login |
| `pdagent startup status` | Show automatic startup status |
| `pdagent startup configure` | Interactively configure automatic startup |
| `pdagent auth` | Manage Gemini authentication credentials |
| `pdagent version` | Print the installed version |

---

## Commands Quick Reference

> For the complete reference with all built-in commands, see **[docs/COMMANDS.md](docs/COMMANDS.md)**.

<details>
<summary><strong>Expand cheat sheet</strong></summary>

### Authentication & Core

| Command | Description |
| :--- | :--- |
| `/start` | Initialize the bot |
| `/menu` | Show the button menu (also shown by `/start`), with a 📖 Guide for each area and a quick tour |
| `/cancel` | Stop a question the bot is waiting on (a menu button's reply prompt, or a picker like `/getfile`) and remove its reply bar |
| `/restart` | Restart the bot |
| `/scroll up\|down [amount]` | Scroll the active window |
| `/watch [screen\|notify\|perm\|stop]` | One entry point for the screen, notification and permission watchers |
| `/schedules` | Scheduled tasks and watchers together |
| `/help` | Show the help menu |
| `/status` | Check Gemini API and session status |
| `/aimodel` | Set up AI providers with buttons: paste a key, set your own server, pick a model or let the bot keep the newest, test it, sign in from your phone |
| `/aiprovider [order]` | View or set the order AI providers are tried in (`gemini`, `nvidia`, `openai`, `claude`, `openrouter`, `local`) |
| `/login` | Choose an authentication method and start the OAuth login flow |
| `/authcode <code>` | Enter an OAuth verification code |
| `/checkauth` | Check current authentication status |
| `/logout` | Sign out of Google |
| `/setnvidiakey <key>` | Configure the NVIDIA NIM fallback API key (used automatically when Gemini's quota is exhausted) |
| `/new` | Clear chat history and start fresh |
| `/enhance <prompt>` | Let Gemini improve a prompt |
| `/update` | Upgrade the installed package and restart; says what's new |
| `/setup` | What is ready on this PC and what is left, with a button for each step. `/setup agent-desktop` installs agent-desktop |
| `/settings` | Start with Windows, update notices and the approval wait as buttons, with Check setup and the bot log |
| `/sync` | Force-sync the command list with Telegram's bot menu |
| `/selftest` | Run non-GUI functional checks for command wiring |
| *(any text/photo)* | Chat with Gemini |

### Coding agents and desktop apps

| Command | Description |
| :--- | :--- |
| `/agents` | App by app, what works with Claude, Codex and Antigravity on this PC |
| `/codex <message>` | Talk to Codex; each command and file change comes as Approve / Decline. `/codex` lists threads, `new`, `stop`, `login` (sign in with your ChatGPT plan) |
| `/claudecode <message>` | Talk to Claude Code; tool uses and Claude's questions come as buttons. `continue`, `new`, `stop`, `remote`, `login` (sign in with your Claude plan) |
| `/agy <message>` | Talk to Antigravity through `agy acp`; approvals come as buttons. `new`, `stop` |
| `/appsend <claude\|codex\|antigravity> <message>` | Message the desktop app itself; the reply and its approval prompts come back here. `/appsend <any app> <text>` types into that app |
| `/appread <app>` | Read the latest text an app shows |
| `/appbuttons <app>` | Tap a desktop app's buttons |
| `/watchperm <claude\|antigravity\|codex> every <interval> for <duration>` | Send each approval prompt in the app window to Telegram as buttons |
| `/deskdive <task>` | Optional DeskDive screen control, after you approve |
| `/t3 <message>` | Message a T3 Code thread |
| `/freefall <task>` | Optional Freefall screen agent; each task waits for your Approve |
| `/localdive <task>` | Optional localdive screen agent that runs fully offline; each task waits for your Approve |

### File System

| Command | Description |
| :--- | :--- |
| `/pwd` | Show current directory |
| `/ls [path]` | List files |
| `/cd <path>` | Change directory |
| `/cat <file>` | Read file contents |
| `/getfile <file>` | Download a file via Telegram (or large-file upload) |
| `/find <pattern>` | Search files by glob |
| `/info <path>` | File/folder metadata |
| `/approvedirs` | View or change the sandboxed directory allowlist |
| `/file` | New folder, rename, move or delete (delete asks first) |
| *(send a file)* | Send any file to the bot to save it in the current folder |

### Desktop Control

| Command | Description |
| :--- | :--- |
| `/openapp [name]` | Open an approved desktop app (picker when no arg) |
| `/closeapp <name>` | Close a running desktop app |
| `/screenshot` | Capture the current display |
| `/hotkey <keys>` | Send a keyboard shortcut (e.g. `ctrl+c`) |
| `/windows` | List open application windows and let you switch by number |
| `/focuswindow <number>` | Activate a window from the most recent `/windows` list |
| `/clipboard <text>` | Set the clipboard |
| `/pasteimage` | Reply to a Telegram photo to paste it into the focused desktop app (reply to an album picture to paste the whole album) |
| `/viewclipboard` | Read the clipboard |
| `/sysinfo` | Processor, memory, disks and the busiest programs, each with a Close button |
| `/media` | Volume, play/pause and Lock the PC buttons |
| `/battery` | Battery status |
| `/autobattery <on\|off\|status>` | Auto-manage charging via smart plug (Qubo Smart Plug 10A) |
| `/smartplug <on\|off\|status\|toggle>` | Control the smart plug manually |
| `/privacy <on|off|status>` | Blank or wake the display without locking Windows |
| `/sleep` | Put PC to sleep |
| `/shutdown` | Shut down the PC |
| `/wakeup` | Wake-on-LAN instructions |
| `/stopbot` | Stop the bot process |

### UI Automation

> Requires Tesseract OCR. Run `pdagent setup` to install.

| Command | Description |
| :--- | :--- |
| `/smartclick <text>` | Find text on screen and click it |
| `/findtext <text>` | Locate text on screen (returns coordinates, no click) |
| `/clicktext <x> <y>` | Click at specific coordinates |
| `/typeenter <text>` | Type text and press Enter |
| `/pasteenter` | Paste the current clipboard contents and press Enter |

`/windows` and `/focuswindow` switch top-level application windows. They do not switch browser tabs inside a single app.

### Macro Recording

| Command | Description |
| :--- | :--- |
| `/savecommand <name>` | Start recording a custom macro |
| `/done` | Finish recording and save |
| `/cancelrecord` | Discard the current recording |
| `/listcommands` | List all saved macros |
| `/deletecommand <name>` | Delete a saved macro |

### Claude Desktop Integration

| Command | Description |
| :--- | :--- |
| `/openclaude` | Launch Claude Desktop |
| `/claudescreen` | Screenshot of the Claude app |
| `/claudeschedule <HH:MM> <text>` | Schedule a Claude prompt |

> The brittle OCR/pixel Claude-desktop automation commands (`/claudeask`, `/claudenew`,
> `/claudechat`, `/clauderepo`, `/claudebranch`, `/claudelatest`, `/claudesearch`,
> `/claudeselect`, `/claudemode`, `/claudeacceptedits`, `/claudemodel`, `/clauderemote`,
> `/stopclaude`) were removed in favour of the robust Claude CLI commands and `/remote`.

### VS Code / Antigravity Integration

| Command | Description |
| :--- | :--- |
| `/openantigravity` | Open VS Code with Antigravity |
| `/openclaudeinvscode` | Run `Claude Code: Open` in VS Code |
| `/antigravityopenfolder [path-or-name]` | Open a folder directly, or show picker buttons when no argument is provided |
| `/claudecli [path-or-name] [optional prompt]` | Open Claude Code CLI directly when the first argument resolves to a folder; otherwise show picker buttons and treat text as an initial prompt |
| `/claudeclisend <text>` | Send a prompt to an active Claude CLI session |
| `/openbrowser [browser]` | Open a browser directly (`edge`, `chrome`, `firefox`, `brave`) or show picker buttons with no argument |

### Scheduling

| Command | Description |
| :--- | :--- |
| `/schedule <HH:MM>` | Start recording a scheduled automation sequence |
| `/scheduleshutdown <HH:MM>` | Schedule a one-shot shutdown (confirm when scheduling, no prompt at trigger time) |
| `/repeatschedule every <interval> for <duration>` | Record an automation sequence that repeats for a limited time |
| `/watchperm <claude\|antigravity\|codex> every <interval> for <duration>` | Send each approval prompt in the Claude, Antigravity or Codex app window to Telegram as Approve / Decline buttons, and click only after your tap |
| `/watch screen <text> every <interval> press <hotkey>` | Repeatedly scan the full screen or a target app for text and send a hotkey until stopped |
| `/watch notify <text> every <interval>` | Repeatedly scan the full screen or a target app for text and notify via Telegram when found |
| `/watch` | Show active watcher tasks with quick task IDs |
| `/watch stop [task_id\|all]` | Stop one or all active screen watchers |
| `/claudeschedule <HH:MM> <text>` | Schedule a Claude prompt |
| `/schedules` | View all pending scheduled tasks |
| `/cancelschedule <id>` | Cancel a scheduled task |

### Workflow Recipes

Build reusable multi-step workflows with optional template variables (`{repo}`, `{branch}`, etc.).

| Command | Description |
| :--- | :--- |
| `/recipe create <name>` | Create an empty recipe |
| `/recipe add command <recipe> <saved_macro>` | Append a saved macro as a recipe step |
| `/recipe add claude <recipe> <prompt template>` | Append a Claude prompt step (supports `{variables}`) |
| `/recipe add wait <recipe> <duration>` | Append a fixed wait step (`10s`, `2m`, `1h`) |
| `/recipe add waittext <recipe> <text> \| timeout=...` | Append an OCR polling wait until text appears on screen |
| `/recipe add notify <recipe> <message>` | Append a Telegram notification step |
| `/recipe list` | List all recipes with step counts and usage stats |
| `/recipe show <recipe>` | Show all steps in a recipe |
| `/recipe run <recipe> [key=value ...]` | Run a recipe with optional template variables |
| `/recipe delete <recipe>` | Delete a recipe permanently |

### Build Automation

| Command | Description |
| :--- | :--- |
| `/build` | Start a React Native Android build |
| `/getapk` | Download the latest built APK |
| `/stopbuildscreenshot` | Stop build screenshot monitoring |

### Remote Desktop

> Requires `cloudflared` on PATH (`winget install Cloudflare.cloudflared`), or Tailscale if you choose it in `/remote setup`. See [docs/REMOTE.md](docs/REMOTE.md).

| Command | Description |
| :--- | :--- |
| `/remote` | Start a live remote desktop session: a one-time link, a QR code and Open, New link, Status and Stop buttons. While it runs, a Remote button sits next to the message box |
| `/remote status` | Show the session (address, idle time, FPS, quality) with buttons for a fresh link |
| `/remote stop` | Stop the active remote desktop session |
| `/remote setup` | Choose the link: the quick link (default), your own Cloudflare tunnel, or Tailscale, for a fixed address that opens faster. Set up Tailscale here too: it takes over by itself when the quick link is late or fails |

The viewer's bottom bar has Keys (including F1 to F12, window snapping, Close app and Task Manager), Touchpad, Apps (switch apps, or show only the app in front), Files (download, send to your chat, add from the phone) and Sound (needs `pip install "pocket-desk-agent[remote]"`). It says when Windows ignores taps, for example in an administrator app or on the lock screen.

### Smart Plug & Auto Battery

> Requires Qubo credentials in `~/.pdagent/config`. See [docs/SMART_PLUG.md](docs/SMART_PLUG.md).

| Command | Description |
| :--- | :--- |
| `/autobattery on` | Enable auto battery management (charges within 15%–85% by default) |
| `/autobattery off` | Disable it |
| `/autobattery status` | Check state, battery %, and thresholds |
| `/autobattery high <n>` | Set the upper charge threshold |
| `/autobattery low <n>` | Set the lower charge threshold |
| `/autobattery interval <n>` | Set poll interval in seconds |
| `/smartplug on\|off\|status\|toggle` | Manual smart plug control |

</details>

---

## Security

Pocket Desk Agent runs **entirely on your local machine**. Besides Telegram's message relay, data goes only to the services you turn on: the AI provider you set up (Gemini, NVIDIA, OpenAI, Claude, OpenRouter, or none with your own model), and the tunnel for `/remote` (Cloudflare, or Tailscale if you choose it). See [SECURITY.md](SECURITY.md). Configure it carefully, as it provides system-level access to your workstation.

1. **User allowlist**: Every request is checked against `AUTHORIZED_USER_IDS`. Unrecognized Telegram accounts are silently rejected — no error is returned to the sender.
2. **Directory sandboxing**: File operations are restricted to `APPROVED_DIRECTORIES` using `Path.relative_to()` validation. Path traversal attacks (`../`) are blocked at the framework level.
3. **Rate limiting**: All commands are rate-limited per user. Sensitive or expensive operations have stricter limits than routine commands.
4. **Secret isolation**: Config, credentials, logs, and default runtime state live in `~/.pdagent/`, and legacy `~/.pd-agent/` files are still read for compatibility. Never commit `.env` files, OAuth token files, or credential files.
5. **Agent approvals**: every approval a coding agent asks for comes to the one Telegram user it belongs to, as Approve / Decline buttons, and is answered once. "Always allow" and "allow for the session" options are never chosen by the bot; an unanswered request counts as Decline. Codex threads started from Telegram write only inside their folder, and Claude Code loads a folder's project settings only if you already trusted it in Claude Code.
6. **AI safety**: Gemini AI cannot execute shell commands directly. System automation tool access is tightly controlled, and any side-effecting UI interaction (keyboard, mouse, file modification, app launching, scheduling) triggers an inline confirmation prompt requiring explicit human-in-the-loop approval before execution.

---

## Troubleshooting

**Something stopped working after an update, or on an older setup**
- The bot checks the PC's setup each time it starts and repairs what it can: its own packages, AI models their provider turned off, and Start with Windows after a Python change. It tells you in Telegram what it fixed and what needs you
- To run the check again: `/settings`, then **Check setup**
- If `/update` itself fails: `pdagent stop`, then `py -m pip install -U pocket-desk-agent`, then `pdagent start`

**`pdagent start` says the bot stopped**
- It shows the reason. For a wrong token or missing user ID run `pdagent configure`
- The full details are in `~/.pdagent/bot.log` and `~/.pdagent/bot-console.log`

**Bot starts but doesn't respond to messages**
- Confirm your Telegram user ID is in `AUTHORIZED_USER_IDS` (get it from [@userinfobot](https://t.me/userinfobot))
- Check `~/.pdagent/bot.log` for errors
- Verify the bot token is correct — a wrong token causes silent polling failures
- Run `/status` in the bot chat to verify the Gemini connection

**`/findtext` or `/smartclick` returns an error**
- Tesseract OCR is not installed or not on PATH
- Run `pdagent setup` to install it automatically, or manually: `winget install UB-Mannheim.TesseractOCR`
- After installing, restart your terminal before running the bot again

**Gemini authentication fails**
- "Google doesn't answer this bot with an Antigravity sign-in any more": use an API key instead. Send `/aimodel gemini` in Telegram
- Run `pdagent auth` and choose "Login" to re-authenticate, or use `/login` in Telegram
- For OAuth: make sure port `51121` is not blocked by a firewall or in use by another process; the bot starts a local HTTP server on that port to receive the OAuth callback
- For API key mode: check your key is valid at [Google AI Studio](https://aistudio.google.com/app/apikey)
- If you see "invalid_grant", your refresh token has expired — log out and re-authenticate

**Bot crashes on startup with `ImportError`**
- Run `pip install --upgrade pocket-desk-agent` to ensure all dependencies are current
- On Windows, some packages (`pywinauto`, `pyautogui`) require Visual C++ Redistributables — install the latest from Microsoft's website

**"Another bot instance is already running"**
- Run `pdagent stop` to clear the stale process lock, then `pdagent start`
- If `pdagent stop` does not resolve it, find and kill the process manually: `taskkill /F /IM python.exe` (Windows) or check for a leftover `.pid` file in `~/.pdagent/`
**File operation fails with "Access denied" or "Path not allowed"**
- The requested path is outside `APPROVED_DIRECTORIES`
- Run `pdagent configure` and choose **2) Approved Directories** to add a single path using the **A** option, without replacing the existing list
- Or edit the config directly: `APPROVED_DIRECTORIES="C:\\Users\\YourName\\Documents,C:\\projects"` (comma-separated absolute paths)
- Note: `CLAUDE_DEFAULT_REPO_PATH` is **always** added to the sandbox at runtime, even if not listed in `APPROVED_DIRECTORIES`

**Scheduled tasks don't fire**
- The bot must be running when the scheduled time arrives -- tasks do not fire if the bot is stopped
- Run `/schedules` to confirm the task is still pending and the time format is correct (`HH:MM` in 24-hour time)
- Check `LOG_LEVEL=DEBUG` output for scheduler errors

**Bot is running but commands respond very slowly**
- Gemini API latency can vary; non-AI commands should respond in under 2 seconds
- For UI automation, large screenshots slow OCR — try `/screenshot` first to confirm the display is being captured correctly
- Run `pdagent status` to check if a background command is still executing

**`/build` or `/getapk` reports "no APK found"**
- Ensure `CLAUDE_DEFAULT_REPO_PATH` points to a project root containing `android/` (React Native) or `app/` with a Gradle file (native Kotlin)
- Use `/cd <path>` to switch the bot's working directory to your project, then retry
- Check build logs in the Telegram chat for the exact Gradle error

---

## FAQ

**Can I use my own model, or one that runs offline?**
Yes. Run Ollama, LM Studio or another server that speaks the OpenAI chat format, then tap Set server in `/aimodel`. For desktop control, pick a model that handles tools and pictures. The 27B to 31B class (for example `qwen3.8:27b` or `gemma4:31b`) comes closest to Gemini 2.5 Flash but needs about a 24 GB graphics card or 32 GB+ of memory. Smaller models run on more PCs and make more mistakes.

**Can it click accurately with a small or local model?**
Better than before: the AI can take a screenshot with a numbered box on every button and word, then click by number. For more, the optional `/freefall` and `/localdive` screen agents work alongside, each task approved in Telegram.

**Can I use my Claude or ChatGPT plan instead of an API key?**
Through Claude Code and Codex, yes: tap the sign-in buttons in `/aimodel` (or `/claudecode login`, `/codex login`), sign in on your phone, and paste back the code or address the page shows. Then `/claudecode` and `/codex` use your plan. Anthropic and OpenAI don't let other apps use those plans for their own chat, so the bot's own AI chat uses an API key for Claude or OpenAI. OpenRouter can be signed in to from your phone too.

**Do I need the command line tools for Claude, Codex or Antigravity?**
No. With the desktop app and agent-desktop, `/appsend`, `/appread` and `/watchperm` work on their own, and `/codex` uses the copy that comes with the Codex app. The command line routes add one thing: each approval names its exact command or file.

**Will it ever approve something for me?**
No. Agent approvals wait for your tap and count as Decline if nobody answers in time (`APPROVAL_TIMEOUT_MINUTES`, default 15). "Always allow" is never pressed.

**How do I find my way around?**
Open `/menu` and tap 📖 Guide for a short how-to for each area, or take the quick tour again from there.

**Can the remote desktop link stay the same?**
Yes. The quick link is new each time, but `/remote setup` can use your own free Cloudflare or Tailscale account for a fixed address that opens faster. Each link still works only once, and the browser that opens it keeps access.

**Does it need Telegram Premium?**
No. It uses standard Bot API features only.

**Can someone else use my bot?**
Only the Telegram user IDs in `AUTHORIZED_USER_IDS`. Everyone else is ignored, and by default the bot only works in a private chat.

**Where are my settings and logs?**
In `~/.pdagent/` on the PC.

**A command I used is gone.**
Some commands were folded into shorter ones in 3.9.0 (for example `/recipelist` is now `/recipe list`). The old names still work for this release and say what replaced them; see [Renamed commands](docs/COMMANDS.md#renamed-commands).

## Roadmap

These are ideas, not promises. Open an issue to vote or help.

- Check the Codex and Antigravity app button names on more PCs and versions.
- A wider set of desktop apps with ready-made chat box and approval names.
- Screenshots and a short video for this README.
- Better macOS and Linux support where the platform allows it.

---

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md) for development setup, coding standards, and how to add new commands.

---

## License

Distributed under the MIT License. See [LICENSE](LICENSE) for details.

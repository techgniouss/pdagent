# Pocket Desk Agent: Full Command Reference

Welcome to the definitive guide for interacting with your Pocket Desk Agent.
This document covers all commands organized by capability.

## Table of Contents

- [Core Bot Commands](#core-bot-commands)
- [Native AI Chat](#native-ai-chat-no-command-needed)
- [File System Operations](#file-system-operations)
- [System Settings & Controls](#system-settings--controls)
- [Smart Plug & Auto Battery Management](#smart-plug--auto-battery-management)
- [Vision & UI Automation](#vision--ui-automation)
- [Remote Desktop](#remote-desktop)
- [Custom Command Sequences](#custom-command-sequences)
- [Claude & CLI Integration](#claude--cli-integration)
- [Antigravity Controller](#antigravity-controller)
- [Coding Agents: Codex, Claude Code, Antigravity](#coding-agents-codex-claude-code-antigravity)
- [Browser Automation](#browser-automation)
- [Task Scheduling](#task-scheduling)
- [Workflow Recipes](#workflow-recipes)
- [Workflow Builder](#workflow-builder)
- [Access & Security Notes](#access--security-notes)

---

## Core Bot Commands

Manage the fundamental runtime state, session lifecycle, and system capabilities of the bot.

| Command | Description | Example |
| :--- | :--- | :--- |
| `/start` | Initialize the bot and check authentication status. | `/start` |
| `/menu` | Show the button menu: seven areas (Screen, Apps, Coding agents, Files, Schedules, System, AI & account) and a 📖 Guide with a short how-to per area and a quick tour. Buttons that need input ask for it with a reply prompt. `/start` shows the same menu, and the tour once. | `/menu` |
| `/cancel` | Stop whatever the bot is waiting for you to type: a menu button's reply prompt (its reply bar goes away too) or a step-by-step picker such as `/getfile`. Typing `cancel` as the answer does the same. | `/cancel` |
| `/help` | Show the interactive help menu. | `/help` |
| `/status` | Verify Gemini API and session status. | `/status` |
| `/aiprovider [order]` | View or set the AI provider fallback order (`gemini`, `nvidia`, `local`, `openrouter`, `openai`, `anthropic`; `claude`, `ollama` and `chatgpt` also work). | `/aiprovider local,gemini` |
| `/aimodel` | Set up every AI provider with buttons: keep each one on its newest suitable model by itself (`/aimodel auto on\|off\|now`, `/aimodel <provider> model <name>\|auto`), paste an API key (your message is deleted after saving), set your own model's server, pick a model, test it, try it first or turn it off. Also signs you in to OpenRouter from your phone, and to Claude Code and Codex with your Claude or ChatGPT plan. `/aimodel gemini` sets up a Gemini API key, tests it, or goes back to your Google sign-in. | `/aimodel`, `/aimodel gemini`, `/aimodel local ollama qwen3.8:27b` |
| `/login` | Set up Gemini: an API key (recommended), or a Google sign-in, which Google may refuse for other apps. | `/login` |
| `/authcode <code>` | Complete OAuth login with the authorization code from your browser. | `/authcode 4/1ABCDEF...` |
| `/checkauth` | Verify current authentication status and token health. | `/checkauth` |
| `/logout` | Sign out, revoke credentials, and clear the session. | `/logout` |
| `/setnvidiakey <key>` | Configure the NVIDIA NIM fallback API key (used automatically when Gemini's quota is exhausted). | `/setnvidiakey nvapi-...` |
| `/new` | Purge current Gemini chat history and start a fresh session. | `/new` |
| `/enhance <text>` | Ask Gemini to rewrite or improve a prompt. | `/enhance write an email to my boss` |
| `/sync` | Force-sync the command list with Telegram's bot menu. Use it when the list looks out of date. Your saved macros aren't in that list; `/listcommands` shows them. | `/sync` |
| `/selftest` | Run safe non-GUI functional checks for command wiring and parser/runtime paths. | `/selftest` |
| `/update` | Upgrade the installed package and restart the bot. | `/update` |
| `/stopbot` | Shut down the bot process gracefully (requires confirmation). | `/stopbot` |

---

## Native AI Chat & Agentic Automation

You do not need a slash command to talk to the AI.

- **Text**: Send any message directly to chat with Gemini.
- **Vision**: Attach a photo or image document and ask a question — Gemini will analyze the image.
- **Agentic Automation**: Gemini is equipped with tool-calling capabilities to actively browse files, capture screenshots, and automate UI tasks (clicking, typing, opening apps, scheduling actions) on your host PC via natural language. Typing, opening or closing apps, changing files and system actions wait for your tap on a confirmation button; clicks and scrolling on the screen happen as you ask.

---

## File System Operations

Browse, read, and search files on the host machine. All operations are confined to directories in your `APPROVED_DIRECTORIES` whitelist.

| Command | Description | Example |
| :--- | :--- | :--- |
| `/pwd` | Show the current working directory path. | `/pwd` |
| `/cd <path>` | Change directory. | `/cd src/components` |
| `/ls [path]` | List files and folders. | `/ls` or `/ls src/` |
| `/cat <file>` | Display the contents of a file. | `/cat README.md` |
| `/getfile <file>` | Download a file directly to Telegram (or as a large-file upload for files over the Telegram limit). | `/getfile build/app-release.apk` |
| `/find <pattern>` | Search for files matching a glob pattern. | `/find *.py` |
| `/info <path>` | Show metadata, size, and permissions for a file or folder. | `/info C:\data\log.txt` |
| `/approvedirs` | View or change the sandbox's approved-directory allowlist at runtime — no restart needed. | `/approvedirs add C:\Projects` |
| `/file new\|rename\|move\|delete` | Make a folder, rename (`old -> new`), move (`name -> folder`) or delete (asks first; folders only when empty) in the current folder. | `/file rename notes.txt -> todo.txt` |
| *(send a file)* | Any file sent to the bot (not a picture) is saved in the current folder, up to 20 MB. A file with the same name is never overwritten. | — |

---

## System Settings & Controls

Direct Windows system management.

| Command | Description | Example |
| :--- | :--- | :--- |
| `/setup` | What is ready on this PC and what is left: AI, agent-desktop, remote desktop, screen reading, start with Windows. Explains the next step, with a button for each. `/setup agent-desktop` installs agent-desktop right away; add `remove` to take it out again. | `/setup` |
| `/settings` | Buttons for start with Windows, automatic updates and how long agents' approvals wait, plus Check setup (looks for missing or broken parts and repairs what it can) and the bot log (keys and tokens hidden). `/settings log` shows the log directly. | `/settings` |
| `/sysinfo` | PC health: processor and memory use, free disk space, battery, and the programs using the most memory, each with a Close button that asks first. | `/sysinfo` |
| `/media` | Volume down, mute, volume up, previous, play/pause, next, and lock the PC. | `/media` |
| `/openapp <name>` | Open an approved desktop application by name (e.g. `notepad`, `calc`, `chrome`). Shows a picker when no argument is provided. | `/openapp notepad` |
| `/closeapp <name>` | Close a running desktop application by name. | `/closeapp notepad` |
| `/screenshot` | Capture and return the host's primary display. | `/screenshot` |
| `/hotkey <keys>` | Send a keyboard shortcut to the host. | `/hotkey ctrl+shift+esc` |
| `/windows` | List open application windows and present numbered switch targets. | `/windows` |
| `/focuswindow <number>` | Activate a window from the most recent `/windows` list. | `/focuswindow 3` |
| `/clipboard <text>` | Overwrite the host clipboard with the given text. | `/clipboard https://example.com` |
| `/pasteimage` | Reply to a Telegram photo/image and paste it into the currently focused desktop app via `Ctrl+V`. Reply to one picture of an album and every picture in the album is pasted one by one. Clipboard image is auto-cleared after 2 minutes if unchanged. | `/pasteimage` |
| `/viewclipboard` | Read and return whatever is currently in the clipboard. | `/viewclipboard` |
| `/battery` | Check battery percentage and charging status. | `/battery` |
| `/autobattery <on\|off\|status\|high <n>\|low <n>\|interval <n>>` | Enable/disable the auto battery manager (Qubo Smart Plug 10A) or adjust charge thresholds. | `/autobattery on` |
| `/smartplug <on\|off\|status\|toggle>` | Manually control the Qubo Smart Plug 10A. | `/smartplug status` |
| `/privacy <on\|off\|status>` | Blank the display or wake it without locking the Windows session. | `/privacy on` |
| `/sleep` | Put the host PC to sleep immediately. | `/sleep` |
| `/wakeup` | Show wake-up instructions and last wake time. | `/wakeup` |
| `/shutdown` | Shut down the host PC (requires confirmation). | `/shutdown` |

---

## Smart Plug & Auto Battery Management

Automatically control a **Qubo Smart Plug 10A** to keep your laptop battery within healthy thresholds. The MQTT client runs embedded in the bot — no external service required. Credentials must be set in `~/.pdagent/config` before use.

> **Hardware:** Qubo Smart Plug 10A (confirmed). See [docs/SMART_PLUG.md](SMART_PLUG.md) for full setup, troubleshooting, and hardware compatibility.

### `/autobattery` — Auto battery manager

| Subcommand | Description | Example |
| :--- | :--- | :--- |
| `/autobattery on` | Enable auto battery management. Validates credentials and starts background polling. | `/autobattery on` |
| `/autobattery off` | Disable auto battery management and disconnect the plug client. | `/autobattery off` |
| `/autobattery status` | Show enabled state, current battery %, thresholds, and poll interval. | `/autobattery status` |
| `/autobattery high <n>` | Set the high threshold (1–100). Plug turns **OFF** when battery is at or above this % while charging. | `/autobattery high 90` |
| `/autobattery low <n>` | Set the low threshold (0–99). Plug turns **ON** when battery drops to or below this % while not charging. | `/autobattery low 20` |
| `/autobattery interval <n>` | Set the poll interval in seconds (minimum 30). Run `/autobattery off` then `/autobattery on` to apply. | `/autobattery interval 600` |

**Default thresholds:** plug OFF at ≥ 85% (charging), plug ON at ≤ 15% (discharging). Poll every 300 s.

**Behaviour:** The manager seeds its initial state from the plug's actual physical state before the first poll — no redundant commands are sent. State and thresholds are persisted to disk and monitoring resumes automatically after a bot restart.

### `/smartplug` — Manual plug control

| Subcommand | Description | Example |
| :--- | :--- | :--- |
| `/smartplug on` | Turn the smart plug on immediately. | `/smartplug on` |
| `/smartplug off` | Turn the smart plug off immediately. | `/smartplug off` |
| `/smartplug status` | Show MQTT connection state and current power state. | `/smartplug status` |
| `/smartplug toggle` | Toggle based on current physical state. Reports if state is unknown and asks for explicit on/off. | `/smartplug toggle` |

---

## Vision & UI Automation

Robotic Process Automation using OCR.

| Command | Description | Example |
| :--- | :--- | :--- |
| `/clicktext <x> <y>` | Click at specific screen coordinates. | `/clicktext 500 800` |
| `/findtext <text>` | Locate visible on-screen text with OCR and return click coordinates. | `/findtext Submit` |
| `/smartclick <text>` | Find visible on-screen text with OCR and let you choose which match to click. | `/smartclick Cancel` |
| `/typeenter <text>` | Type text character-by-character and press Enter. | `/typeenter admin123` |
| `/pasteenter` | Paste the current clipboard contents and press Enter. | `/pasteenter` |
| `/scroll up [amount]` | Scroll up in the active window. | `/scroll up 500` |
| `/scroll down [amount]` | Scroll down in the active window. | `/scroll down 1200` |

> **Note:** OCR commands (`/findtext`, `/smartclick`) require Tesseract OCR installed on the host.
> For icons/symbols without text, use `/remote` and tap the element directly.
> `/windows` and `/focuswindow` switch top-level application windows, not browser tabs within a single app.

---

## Remote Desktop

Stream your desktop to a mobile browser and control mouse + keyboard from anywhere over the internet. Backed by a [cloudflared](https://developers.cloudflare.com/cloudflare-one/connections/connect-networks/downloads/) quick-tunnel (free, no account, no port forwarding).

| Command | Description | Example |
| :--- | :--- | :--- |
| `/remote` | Start a live remote-control session. Returns a public HTTPS URL and a QR code. The first browser that opens the link is bound to the session. | `/remote` |
| `/remote status` | Show the active session (address, open connections, idle time, FPS, quality, start time) with buttons for a fresh link. | `/remote status` |
| `/remote stop` | Stop the active remote session for this user. | `/remote stop` |
| `/remote setup` | Choose the link: the quick link (default), your own Cloudflare tunnel, or Tailscale. Paste the tunnel token and address here. A quick link can take minutes to come online at Cloudflare; the bot keeps it open and sends it as soon as it works. **Set up Tailscale** adds a second way in that takes over by itself when the quick link is late or fails. | `/remote setup` |

The message has **Open inside Telegram**, **New link**, **Status** and **Stop** buttons, and while a session runs a **Remote** button sits next to the message box.

**Prerequisites:** `cloudflared` must be available. If it is missing, `/remote` detects this and offers to install it automatically via `winget` (Windows only) — approve with the inline button. To install manually: `winget install Cloudflare.cloudflared`. Set `CLOUDFLARED_PATH` in `~/.pdagent/config` to point to a custom binary location.

**Mobile controls (toolbar at bottom of viewer):**

| Control | Action |
| :--- | :--- |
| Tap | Left click |
| Swipe | Move cursor without dragging/selecting |
| Long-press (500 ms), then release | Right click |
| Two-finger vertical scroll | Scroll up/down with larger wheel steps |
| Pinch in / out | Zoom the viewer in/out around your fingers (digital zoom, 1.0×–3.0×) |
| **drag** button | Toggle intentional click-and-drag mode |
| **keys** button | Open on-screen keyboard input |
| **right click** button | Next tap sends a right click instead of left |
| **mouse pad** button | Toggle trackpad panel — drag to move cursor, tap to click, two-finger to scroll |
| **zoom** button | Cycle zoom levels: 1.0× → 1.5× → 2.0× → 3.0× → 1.0× |
| **view pan** button | When zoomed: drag the canvas to scroll the viewport (instead of dragging the remote mouse) |
| Quality slider | Adjust JPEG stream quality (30–85); lower = faster on slow connections |
| **Apps** button | List open apps to switch to, and "Show only the app in front" (window view) |
| **Files** button | Browse your approved folders; download a file, send it to your chat, or add files from the phone |
| **Sound** button | Hear the PC (needs the optional `pocket-desk-agent[remote]` add-on on the PC) |
| Key row | Esc, Tab, arrows, Copy/Paste, Alt+Tab, Snap left/right, Maximize, Minimize, Close app (Alt+F4), Task Manager, New/Close tab, F1–F12 |
| **End** button | End the session |

**Desktop browser:** full mouse (move, left/right/middle click, drag, scroll wheel) and keyboard are supported natively.

**Session security:** the viewer URL contains a one-shot token. After the first valid browser opens it, the session is bound to that browser's fingerprint (User-Agent + hashed IP). WebSocket connections are verified against the same token and fingerprint.

**Auto-end conditions:** explicit `/remote stop`, 15-minute idle timeout, or bot shutdown.

See [docs/REMOTE.md](REMOTE.md) for the full setup, security, and troubleshooting guide.

---

## Custom Command Sequences

Record, save, and replay multi-step automation workflows.

**Recordable actions:** `/hotkey`, `/clipboard`, `/findtext`, `/smartclick`, `/clicktext`, `/pasteenter`, `/typeenter`, `/scroll up`, `/scroll down`, `/openclaude`, and more.

> **Non-recordable commands** (such as `/screenshot`, `/ls`, `/pasteimage`, `/pasteimages`, or Gemini chat messages) sent during recording are executed immediately as normal — they are not added to the macro sequence.

| Command | Description | Example |
| :--- | :--- | :--- |
| `/savecommand <name>` | Start recording a new macro. Subsequent supported commands are recorded rather than executed. | `/savecommand deploy` |
| `/done` | Stop recording and save the macro. | `/done` |
| `/cancelrecord` | Abort recording without saving. | `/cancelrecord` |
| `/listcommands` | Show all saved macros. | `/listcommands` |
| `/deletecommand <name>` | Delete a saved macro. | `/deletecommand deploy` |

To run a saved macro, send `/<name>` — e.g., `/deploy`. Macros replay each recorded command in sequence with no delay between steps. `/listcommands` shows them all.

---

## Claude & CLI Integration

Control the Anthropic Claude Desktop app and Claude Code CLI from your phone.

### App Management

| Command | Description | Example |
| :--- | :--- | :--- |
| `/openclaude` | Launch or focus the Claude Desktop application. | `/openclaude` |
| `/claudescreen` | Capture a screenshot of the Claude Desktop window. | `/claudescreen` |

> **Note:** The brittle OCR/pixel desktop-automation commands (`/claudeask`, `/claudenew`,
> `/claudechat`, `/claudelatest`, `/clauderepo`, `/claudebranch`, `/claudeselect`,
> `/claudemode`, `/claudeacceptedits`, `/claudemodel`, `/claudesearch`, `/clauderemote`,
> `/stopclaude`) were removed. Use the **Claude CLI** commands below (robust) or `/remote`.

### CLI & Context

| Command | Description | Example |
| :--- | :--- | :--- |
| `/claudecli [path-or-name] [optional prompt]` | If the first argument resolves to a folder, open Claude CLI there and optionally send the remaining text as the first prompt. Otherwise show a folder picker and treat all args as an optional prompt. | `/claudecli myrepo run tests` |
| `/claudeclisend <text>` | Send a prompt to an already-open Claude Code CLI session. | `/claudeclisend run the tests` |

---

## Antigravity Controller

Bridge the bot to VS Code via the Antigravity desktop extension.

| Command | Description | Example |
| :--- | :--- | :--- |
| `/openantigravity` | Launch or focus the Antigravity window. | `/openantigravity` |
| `/openclaudeinvscode` | Run `Claude Code: Open` from the VS Code command palette. | `/openclaudeinvscode` |
| `/antigravityopenfolder [path-or-name]` | Open a project folder directly when an argument is provided, or show a picker when no argument is provided. | `/antigravityopenfolder myrepo` |

---

## Coding Agents: Codex, Claude Code, Antigravity

Talk to coding agents on your PC from Telegram through their official interfaces. The desktop apps alone are enough for `/appsend`, `/appread` and `/watchperm`; `/codex` also uses the command line that comes with the Codex app. `/agents` shows what works and how to add the rest. Nothing is installed by the bot. See [AGENTS_CONTROL.md](AGENTS_CONTROL.md) for how it works.

**Approvals:** every time an agent wants to run a command, change files or use a tool, you get one message naming the agent and what it wants, with **Approve** and **Decline** buttons. A tap answers it on the PC and the message is edited to show your choice. No answer within 15 minutes counts as Decline. "Always allow" options are never chosen for you.

| Command | Description | Example |
| :--- | :--- | :--- |
| `/agents` | App by app, what works on this PC (desktop app, command line or both), with what to install for the rest. | `/agents` |
| `/appsend <claude\|codex\|antigravity> <message>` | Type a message into the desktop app itself and stream its reply back here; approval prompts the app shows meanwhile come as buttons. Needs only the app and agent-desktop. `/appsend stop` stops waiting. | `/appsend codex fix the failing test` |
| `/codex <message>` | Talk to Codex through `codex app-server`. Replies stream into one message. New threads start in your current folder, ask before acting, and write only inside it. | `/codex fix the failing test` |
| `/codex login`, `/claudecode login` | Sign Codex or Claude Code in with your ChatGPT or Claude plan: open the link on your phone, then paste back the code or the address the page shows. Codex can also use a one-time code. | `/codex login` |
| `/codex` | List your Codex threads (including ones from the Codex app) as buttons to continue. `/codex new` starts fresh, `/codex stop` stops it. | `/codex` |
| `/claudecode <message>` | Talk to Claude Code through the Claude Agent SDK (`pip install claude-agent-sdk`). Claude's multiple-choice questions come as buttons too. `continue` picks up your latest session in the folder, `new`, `stop`. | `/claudecode add a dark mode toggle` |
| `/claudecode remote` | Start Claude Code's official Remote Control in your current folder and get the link to continue in the Claude app (approvals happen there). `/claudecode remote stop` ends it. | `/claudecode remote` |
| `/agy <message>` | Talk to Antigravity through `agy acp` (Agent Client Protocol), which asks for approvals live. `new`, `stop`. | `/agy explain this repo` |
| `/watchperm <claude\|antigravity\|codex> every <interval> for <duration>` | Watch the Claude desktop, Antigravity or Codex app window for approval prompts and send each one here with Approve / Decline buttons (needs agent-desktop). `mode=auto` clicks by itself instead (not for codex). | `/watchperm claude every 30s for 1h` |
| `/appread <app>` | The latest text an app shows, e.g. Claude's last reply (needs agent-desktop). | `/appread Claude` |
| `/deskdive <task>` | Optional DeskDive screen control, a last resort for apps nothing else reaches (install it yourself from its GitHub release; needs your own model key). Asks Approve / Decline first; steps DeskDive thinks are destructive wait for Confirm on the PC. `status` runs its check, `stop` ends the task. | `/deskdive open Notepad and type hello` |
| `/freefall [preview] <task>` | Optional [Freefall](https://github.com/walidboulanouar/freefall) screen agent (Windows is a preview). Each task waits for your Approve; `preview` plans without clicking. It uses the AI you set up in `/aimodel` (or `FREEFALL_PROVIDER`, e.g. `chatgpt:` for your ChatGPT plan through the Codex CLI). Questions it asks on its command line come here as buttons; ones it shows only on screen stay on the PC. `stop`, `check`. | `/freefall preview open Notepad` |
| `/localdive [preview] <task>` | Optional [localdive](https://github.com/EschatiaLabs/localdive) screen agent, fully offline on Ollama. `/localdive` shows the largest model profile this PC can run, with buttons to switch to it and download its models (after you approve). Same approvals as `/freefall`. | `/localdive open the Downloads folder` |
| `/t3 <message>` | Message a T3 Code thread if its `t3` command is installed. `list`, `new`, `use <id>`. | `/t3 summarize the open PRs` |

---

## Browser Automation

| Command | Description | Example |
| :--- | :--- | :--- |
| `/openbrowser [browser]` | Open `edge`, `chrome`, `firefox`, or `brave` directly, or show an inline picker with no argument. | `/openbrowser chrome` |

---

## Task Scheduling

Schedule one-shot or repeating automations, Claude prompts, and temporary permission watchers. Tasks persist across restarts.

> The scheduler checks for due tasks every **5 seconds**. The bot must be running when the scheduled time arrives. A one-shot task that was missed while the bot (or PC) was off is **skipped and reported** instead of running late — more than 10 minutes late for most tasks, more than 2 minutes late for a scheduled shutdown — so a shutdown set for last night never fires the next morning. Schedule it again if you still want it. Watcher tasks (`/watchperm`, `/watch screen`, `/watch notify`) run in background threads independent of the main scheduler loop.

| Command | Description | Example |
| :--- | :--- | :--- |
| `/schedule <HH:MM>` | Start recording an automation sequence to run at a specific time. | `/schedule 14:00` |
| `/scheduleshutdown <HH:MM>` | Schedule a one-shot system shutdown. Confirmation is required when creating the schedule; due-time execution runs without another prompt. | `/scheduleshutdown 23:45` |
| `/repeatschedule every <interval> for <duration>` | Record an automation sequence that starts immediately after `/done` and repeats for a limited time. | `/repeatschedule every 1m for 15m` |
| `/watchperm <claude\|antigravity\|codex> every <interval> for <duration> [labels=...] [mode=ask\|auto]` | Repeatedly scan the Claude, Antigravity or Codex app window for approval buttons like `Allow` or `Run`. By default (`mode=ask`) each prompt is sent to Telegram with Approve / Decline buttons and clicked only after your tap (needs agent-desktop); a prompt that changes before your tap is never clicked. `mode=auto` clicks when there is exactly one strong match (not available for codex). "Always allow" is never clicked. | `/watchperm claude every 1m for 15m` |
| `/watch screen <text> every <interval> press <hotkey>` | Repeatedly scan the full screen or a target app for visible text and send a hotkey whenever it appears, until you stop the watcher. Optional suffixes: `in <screen\|claude\|antigravity>` and `cooldown <duration>`. | `/watch screen Allow command every 1m press ctrl+enter in claude cooldown 30s` |
| `/watch notify <text> every <interval>` | Repeatedly scan the full screen or a target app for visible text and send a Telegram notification when it appears. Optional suffixes: `in <screen\|claude\|antigravity>` and `cooldown <duration>`. | `/watch notify Usage limit reached every 30s in claude cooldown 2m` |
| `/watch` | Show only active watcher tasks (`/watchperm`, `/watch screen`, `/watch notify`) with quick task IDs for stop/cancel actions. | `/watch` |
| `/watch stop [task_id\|all]` | Stop one active screen watcher by task ID or stop all active screen watchers for your account. | `/watch stop all` |
| `/claudeschedule <HH:MM> <text>` | Schedule a prompt to be sent to Claude at a specific time. | `/claudeschedule 02:00 run tests and summarize` |
| `/schedules` | View all pending scheduled tasks with countdown timers. | `/schedules` |
| `/cancelschedule <id>` | Cancel a pending scheduled task by its ID. | `/cancelschedule claude_123` |

**Time formats:**
- `HH:MM` — queues for later today, or tomorrow if the time has already passed (24-hour format)
- `YYYY-MM-DD HH:MM` — explicit future date and time (a time in the past is rejected)

**Repeat formats:**
- `every 1m for 15m`
- `every 30s for 10m`
- `every 2h for 6h`

`/watchperm`, `/watch screen`, and `/watch notify` are Windows-only and require Tesseract OCR. `/watchperm` only clicks when the target app window has a single clear OCR match among the configured labels. `/watch screen` and `/watch notify` can watch the whole screen or just Claude/Antigravity, and an optional cooldown can suppress repeated triggers while the same dialog stays visible.

---

## Workflow Recipes

Build reusable multi-step workflows and run them with optional template variables (`{repo}`, `{branch}`, etc.). `/recipe` alone lists them with buttons.

| Command | Description | Example |
| :--- | :--- | :--- |
| `/recipe create <name>` | Create an empty recipe shell. | `/recipe create claude_fix` |
| `/recipe add command <recipe> <saved_custom_command>` | Append a saved custom command as a recipe step. | `/recipe add command claude_fix collect_logs` |
| `/recipe add claude <recipe> <prompt template>` | Append a Claude prompt step with optional `{variables}`. | `/recipe add claude claude_fix Review {repo} on branch {branch}` |
| `/recipe add wait <recipe> <duration>` | Append a fixed wait step (`10s`, `2m`, `1h`). | `/recipe add wait claude_fix 20s` |
| `/recipe add waittext <recipe> <text> \| timeout=... [scope=...] [interval=...]` | Append an OCR polling wait step until target text appears in `screen`, `claude`, or `antigravity`. | `/recipe add waittext claude_fix Build complete \| timeout=5m scope=claude interval=10s` |
| `/recipe add notify <recipe> <message template>` | Append a Telegram notification step with optional `{variables}`. | `/recipe add notify claude_fix Finished {repo} on {branch}` |
| `/recipe list` | List all recipes with step count and usage stats. | `/recipe list` |
| `/recipe show <recipe>` | Show all steps in a recipe. | `/recipe show claude_fix` |
| `/recipe run <recipe> [key=value ...]` | Execute recipe steps sequentially with optional template variables. The recipe runs in the background, so other commands (including `/stopbot` and `/remote stop`) stay available; only one recipe can run at a time. | `/recipe run claude_fix repo=pdagent branch=main` |
| `/recipe delete <recipe>` | Delete a recipe permanently. | `/recipe delete claude_fix` |

---

## Workflow Builder

CI/CD commands for React Native Android build pipelines.

| Command | Description | Example |
| :--- | :--- | :--- |
| `/build` | Start the React Native / Android build workflow. When the build starts, you are asked whether to enable screenshot monitoring. | `/build` |
| `/getapk` | Browse build outputs and deliver an `.apk`/`.aab` via Telegram or a large-file upload option. Works on React Native (`android/`) and native Gradle/Kotlin (`app/`) projects. | `/getapk` |
| `/stopbuildscreenshot` | Cancel the active build screenshot monitoring started during `/build`. | `/stopbuildscreenshot` |

See [BUILD_WORKFLOW.md](BUILD_WORKFLOW.md) for the full build guide.

---

## Access & Security Notes

- **Authorization:** Only Telegram user IDs in `AUTHORIZED_USER_IDS` (set via `pdagent configure` or `~/.pdagent/.env`) can use the bot. All others are silently rejected.
- **Directory sandboxing:** File operations (`/cat`, `/ls`, `/find`, etc.) are restricted to `APPROVED_DIRECTORIES` using strict path validation. Run `pdagent configure` and select **2) Approved Directories** to add or remove individual paths without re-entering all settings.
- **Implicit sandbox expansion:** `CLAUDE_DEFAULT_REPO_PATH` (the Default Projects Directory) is **always** appended to the approved sandbox at runtime by `FileManager`, even if it is not listed in `APPROVED_DIRECTORIES`. This ensures commands like `/claudecli`, `/getapk`, and `/build` can always reach your projects folder.
- **Rate limiting:** All commands are rate-limited per user. Dangerous commands (e.g., `/shutdown`) have much stricter limits.
- **OS requirements:** UI automation commands (`/screenshot`, `/hotkey`, `/smartclick`, etc.) require Windows.
- **OCR requirement:** `/findtext` and `/smartclick` additionally require [Tesseract OCR](https://github.com/UB-Mannheim/tesseract/wiki) installed on the host.

## Shortcuts and desktop app buttons

| Command | What it does | Example |
|---|---|---|
| `/restart` | Ask, then restart the bot process. | `/restart` |
| `/scroll up\|down [amount]` | Scroll the active window. | `/scroll down 5` |
| `/watch [screen\|notify\|perm\|stop] ...` | One entry point for watchers: no argument lists them, otherwise it runs `/watch screen`, `/watch notify`, `/watchperm` or `/watch stop` with the rest. | `/watch perm claude every 1m for 15m` |
| `/schedules` | Scheduled tasks and active watchers together. | `/schedules` |
| `/appbuttons <app>` | List the buttons of a desktop app as Telegram buttons; tapping one clicks it through UI Automation without moving the mouse. Needs [agent-desktop](https://github.com/vercel-labs/agent-desktop) (one tap in `/setup`). | `/appbuttons Claude` |

When agent-desktop is installed, `/watchperm` clicks approval buttons through it without bringing the window to the front, and prompts to Claude desktop focus the composer through it. Antigravity only shows its buttons to agent-desktop when started with `--force-renderer-accessibility`; `/openantigravity` adds that switch when agent-desktop is installed, so restart Antigravity through it (an already running window keeps its old setting).

`/watchperm` looks for `Allow`, `Run` and `Approve` by default. `Continue` is not a default because Antigravity's first-run screen uses a single `Continue` button to accept its Terms of Service; add it with `labels=` if you need it. Claude's `Always allow` button is never clicked, whatever the labels: it switches the whole session to Accept edits instead of allowing one action. Claude Code's permission prompt shows `Deny`, `Always allow` and a `More allow options` menu, with no one-click `Allow` button, so `mode=auto` leaves those prompts for you; in the default ask mode the Telegram message offers `Allow once`, and Approve opens `More allow options` and clicks `Allow once` only. Without it, the screen-reading (OCR) route is used as before. Set `AGENT_DESKTOP_ENABLED=false` to never use it, or `AGENT_DESKTOP_PATH` to point at its `.exe`.

## Telegram conveniences (no Telegram Premium needed)

- **Reactions:** the bot reacts 👀 when a command arrives and 👎 if it fails. Turn off with `REACTIONS_ENABLED=false`.
- **Private command list:** the "/" command list is set only in the chats of `AUTHORIZED_USER_IDS`; anyone else sees none.
- **Deep links:** `https://t.me/<your_bot>?start=menu_screen` (or `menu_apps`, `menu_files`, `menu_agents`, `menu_schedules`, `menu_system`) opens that menu area. `/menu` lists the links.
- **Live progress:** `/update` and `/remote` edit one message as they go instead of sending several.
- **Remote viewer inside Telegram:** `/remote` adds an "Open inside Telegram" button (a Web App). The text link, the QR code and this button each carry their own one-time code.
- **Buttons for login and recipes:** after choosing a sign-in method, `/login` shows "Open Google sign-in" and "Paste the code" buttons. `/recipe list` shows each recipe as a button with Run, Add step and Delete.
- **Separate Google logins:** each allowed Telegram user signs in with their own Google account. The bot's owner (the first ID in `AUTHORIZED_USER_IDS`) keeps the existing sign-in; other users need `/login` once after updating.

---

## Renamed commands

These names were folded into shorter commands. The old names still work until the next release and say what replaced them; they no longer show in Telegram's command list.

| Old | Now |
| :--- | :--- |
| `/scrollup`, `/scrolldown` | `/scroll up`, `/scroll down` |
| `/watchscreen`, `/watchnotify` | `/watch screen`, `/watch notify` |
| `/watchstatus`, `/stopscreenwatch` | `/watch`, `/watch stop` |
| `/listschedules` | `/schedules` |
| `/remoteinfo`, `/stopremote` | `/remote status`, `/remote stop` |
| `/pasteimages` | `/pasteimage` (reply to one picture of an album) |
| `/recipecreate`, `/recipeaddcommand`, `/recipeaddclaude`, `/recipeaddwait`, `/recipeaddwaittext`, `/recipeaddnotify`, `/recipelist`, `/recipeshow`, `/reciperun`, `/recipedelete` | `/recipe create`, `/recipe add command\|claude\|wait\|waittext\|notify`, `/recipe list`, `/recipe show`, `/recipe run`, `/recipe delete` |

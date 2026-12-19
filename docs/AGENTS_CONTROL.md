# Coding agents from Telegram

Pocket Desk Agent can talk to Codex, Claude Code and Antigravity on your PC, and every approval they ask for comes to Telegram as **Approve** and **Decline** buttons.

## How each agent is reached

| Agent | Route | Approvals |
| :--- | :--- | :--- |
| Codex (CLI and the Windows Codex app) | Codex's official `codex app-server`, JSON-RPC over stdio | `item/commandExecution/requestApproval` and `item/fileChange/requestApproval` become buttons |
| Claude Code | Anthropic's Claude Agent SDK (`pip install claude-agent-sdk`) | `can_use_tool` becomes buttons; `AskUserQuestion` options become buttons |
| Claude Code on your phone | Claude Code's official Remote Control (`claude remote-control`) | In the Claude app |
| Antigravity | Google's official ACP agent, `agy acp` (Agent Client Protocol) | `session/request_permission` becomes buttons |
| Claude desktop, Antigravity and Codex app windows | agent-desktop (Windows UI Automation) with `/watchperm` | Each on-screen prompt becomes buttons; the tap clicks the matching button (Codex: ask mode only) |
| The Claude, Codex and Antigravity desktop apps, with no command line tool | `/appsend` types into the app's chat box with agent-desktop and streams the reply back | The app's own prompts come as buttons while it works (same as `/watchperm` ask mode) |
| Any other app | `/appbuttons` (tap its buttons), `/appread` (read it), `/appsend <app> <text>` (type into its text box), `/remote` (the whole screen) | Each tap is yours |
| Anything else on screen | DeskDive (optional, separate) | You approve the task first; steps DeskDive thinks are destructive wait for Confirm on its own overlay on the PC, which only the PC can answer by DeskDive's design |
| T3 Code threads | `t3 thread` (optional, separate) | In T3 Code's own app |

Everything is optional and detected at run time; `/agents` lists, app by app, what works. The desktop apps alone are enough for `/appsend`, `/appread` and `/watchperm` (with agent-desktop), and `/codex` uses the command line that ships inside the Codex app (`%LOCALAPPDATA%\OpenAI\Codex\bin\<hash>\codex.exe`, newest copy that runs). The bot installs nothing by itself; `pdagent setup` reports what's there and offers the optional installs, each only after you type yes.

## DeskDive

DeskDive (github.com/lymvista/DeskDive) is a separate open-source screen agent in the style of OpenAI's Skydive. It is tested mainly on Linux, needs your own model API key or a local model, and on Windows is installed from its release zip (`deskdive-x86_64-pc-windows-msvc.zip`, put `deskdive.exe` on PATH, then `deskdive doctor`). `/deskdive <task>` starts it only after your Approve tap and runs `deskdive run --text-only --prompt=<task>`. DeskDive has no stop command, so `/deskdive stop` ends the run the bot started; pressing Esc twice on the PC also stops it. Its Confirm step for destructive actions is answered only on the PC, so DeskDive can't send those to Telegram. For everyday app control, agent-desktop (`/appbuttons`, `/appread`, `/appsend`) and `/remote` cover any app without it.

## The approval message

One message per request: which agent is asking, and what it wants (the command, the files, or the tool and its input). Two buttons:

- **Approve** answers yes for this one request.
- **Decline** answers no; the agent is told and can try something else.

The message is edited to show your choice. A request nobody answers within 15 minutes is declined (set `APPROVAL_TIMEOUT_MINUTES`, 1 to 720, to change that). Only the person the request was sent to can answer it, and only once. "Always allow" or "allow for the session" options are never picked by the bot.

New Codex threads started from Telegram use `approvalPolicy: on-request` and `sandbox: workspace-write`, so Codex may still run read-only commands inside the folder without asking. Claude Code runs with its own system prompt and tools in its `default` permission mode, so it asks for anything its settings don't already allow; it loads your user settings, and the folder's project settings and CLAUDE.md only when you already trusted that folder in Claude Code on the PC (project settings can run hooks). Antigravity asks according to its own settings.

## Edge cases

| Situation | What happens |
| :--- | :--- |
| The agent isn't installed | The command says what to install; `/agents` lists everything. Nothing is installed by the bot. |
| Nobody answers in time (phone off, offline) | The request is declined and the message says so; the agent is told no. |
| The buttons can't be sent (no network) | The request is declined; nothing is approved without a tap. |
| Several approvals at once | Each is its own message and is answered separately. |
| Someone else taps | Only the person the request was sent to can answer; anyone not on the bot's allowed list is ignored before any handler runs. |
| Many taps in a minute | Approval taps are never rate limited, so an agent is never left waiting because of the limit. |
| The turn ends, is stopped or crashes while a request is open | Its open requests are withdrawn ("nothing was done") instead of being left with live buttons. |
| Codex (app-server) crashes mid-turn | The turn ends at once as failed, with the reason, instead of waiting an hour. |
| `/codex stop` before the turn has started | The stop is kept and sent as soon as Codex has the turn. |
| A second message to a busy conversation | It is refused with a note to wait or stop the first. |
| The bot restarts (`/update`, crash, reboot) | Open requests are marked "the bot stopped, nothing was done", agent processes are stopped, and your Codex, Claude Code and Antigravity conversation ids are saved, so the next message continues the same conversation. An Antigravity version that can't reopen old conversations starts a new one and says so. Tapping a button from before the restart says the request is no longer open. |
| Two folders with Antigravity | One `agy acp` process serves both; opening a second folder no longer cuts off the first. |
| A window prompt changes before you tap | The older message is withdrawn, and every tap re-reads the window first; if the prompt changed, nothing is clicked. |
| You choose "Leave it" on a window prompt | That prompt isn't sent again; a new prompt is. |
| Claude's prompt has no plain Allow button | When it shows only Deny, Always allow and More allow options, Approve opens More allow options and clicks Allow once, and nothing else. |

## Why not click the apps' windows for everything?

Window clicking depends on the app's layout and breaks when it changes, and it can't read what an agent is asking for. The official interfaces above give the exact command or file, a reliable reply, and a defined answer. Window clicking (agent-desktop) stays for the Claude desktop chat, the Antigravity app and the Codex app's own window, and DeskDive for apps with no other way in.

## What we took from T3 Code

[T3 Code](https://github.com/pingdotgg/t3code) (MIT) is an open-source control plane for coding agents with a phone app for approvals. We read its code to confirm the routes above: it drives Codex through `codex app-server`, Claude Code through the Agent SDK, and Antigravity through `agy acp`. Its code is TypeScript built on Effect, so Pocket Desk Agent copies no code; it follows the same approach in Python and offers `/t3` for people who already run T3 Code.

## Things a PC test still has to confirm

- The exact JSON field names Codex and `agy acp` send on the installed versions (the code accepts a few variants).
- That threads made in the Windows Codex app show up in `/codex`.
- That `claude remote-control` prints its link when not started from a terminal.
- The Claude, Antigravity and Codex app approval button names seen by agent-desktop (`Allow once`, `Deny`, `Reject`, More allow options → Allow once…).
- That Claude Code through the SDK picks up CLAUDE.md in a trusted folder and leaves it out in an untrusted one.

# Coding agents from Telegram

Pocket Desk Agent can talk to Codex, Claude Code and Antigravity on your PC, and every approval they ask for comes to Telegram as **Approve** and **Decline** buttons.

## How each agent is reached

| Agent | Route | Approvals |
| :--- | :--- | :--- |
| Codex (CLI and the Windows Codex app) | Codex's official `codex app-server`, JSON-RPC over stdio | `item/commandExecution/requestApproval` and `item/fileChange/requestApproval` become buttons |
| Claude Code | Anthropic's Claude Agent SDK (`pip install claude-agent-sdk`) | `can_use_tool` becomes buttons; `AskUserQuestion` options become buttons |
| Claude Code on your phone | Claude Code's official Remote Control (`claude remote-control`) | In the Claude app |
| Antigravity | Google's official ACP agent, `agy acp` (Agent Client Protocol) | `session/request_permission` becomes buttons |
| Claude desktop and Antigravity windows | agent-desktop (Windows UI Automation) with `/watchperm` | Each on-screen prompt becomes buttons; the tap clicks the matching button |
| Anything else on screen | DeskDive (optional, separate) | You approve the task first; risky steps wait for Confirm on the PC |
| T3 Code threads | `t3 thread` (optional, separate) | In T3 Code's own app |

Everything is optional and detected at run time; `/agents` lists what's found. The bot installs nothing.

## The approval message

One message per request: which agent is asking, and what it wants (the command, the files, or the tool and its input). Two buttons:

- **Approve** answers yes for this one request.
- **Decline** answers no; the agent is told and can try something else.

The message is edited to show your choice. A request nobody answers within 15 minutes is declined. Only the person the request was sent to can answer it, and only once. "Always allow" or "allow for the session" options are never picked by the bot.

New Codex threads started from Telegram use `approvalPolicy: on-request` and `sandbox: workspace-write`. Claude Code runs in its `default` permission mode, so it asks for anything its own settings don't already allow. Antigravity asks according to its own settings.

## Why not click the apps' windows for everything?

Window clicking depends on the app's layout and breaks when it changes, and it can't read what an agent is asking for. The official interfaces above give the exact command or file, a reliable reply, and a defined answer. Window clicking (agent-desktop) stays for the Claude desktop chat and the Antigravity app, and DeskDive for apps with no other way in.

## What we took from T3 Code

[T3 Code](https://github.com/pingdotgg/t3code) (MIT) is an open-source control plane for coding agents with a phone app for approvals. We read its code to confirm the routes above: it drives Codex through `codex app-server`, Claude Code through the Agent SDK, and Antigravity through `agy acp`. Its code is TypeScript built on Effect, so Pocket Desk Agent copies no code; it follows the same approach in Python and offers `/t3` for people who already run T3 Code.

## Things a PC test still has to confirm

- The exact JSON field names Codex and `agy acp` send on the installed versions (the code accepts a few variants).
- That threads made in the Windows Codex app show up in `/codex`.
- That `claude remote-control` prints its link when not started from a terminal.
- The Claude and Antigravity approval button names seen by agent-desktop (`Allow once`, `Deny`, `Reject`…).

# Changelog

All notable changes to Pocket Desk Agent are listed here. The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and versions follow [Semantic Versioning](https://semver.org/).

## [Unreleased]

## [3.11.1] - 2026-12-25

### Fixed
- `/authcode` only accepts the address from a Google sign-in you started with `/login`, so a link from someone else can't sign the bot in to their account. After a bot restart, start again with `/login`.

### Changed
- `/smartclick` and screen watchers find text faster when it's clearly readable on screen.
- Screen watcher messages no longer include a match count.

## [3.11.0] - 2026-12-23

### Added
- The bot keeps each AI provider on its newest suitable model by itself. Once a day it looks for a newer version of the kind of model you use, tests it, and moves to it only when it works. If anything goes wrong it stays on, or goes back to, the model you had. A model you picked yourself is kept; if its provider turns it off, the bot moves to a current one and tells you. Turn this off, look now or pick a model in `/aimodel`. A newer version can cost more on a paid plan.
- Install agent-desktop from Telegram with one tap. It lets the bot press buttons, read and type in your apps without taking over the screen. It no longer needs Node.js or anything at the PC, and the bot offers it once to everyone who doesn't have it.
- `/setup` in Telegram shows what is ready on this PC and what is left, explains the next step, and has a button for it.
- The first setup on the PC guides you: it checks your bot's token right away, reads your Telegram ID from a message you send to the bot, and ends with what to do next on your phone.
- After every update the bot checks your PC's setup, however old your version was, and repairs what it can: missing packages, AI models that were turned off, and Start with Windows after a Python change. It tells you once what it fixed and what needs you. Your own settings stay as they are.
- Check setup button in `/settings` runs the same check any time.
- Set up Gemini from Telegram with an API key: send `/aimodel gemini`, open the page it links, and paste the key. The bot deletes your message, tests the key and uses it right away.

### Fixed
- Gemini with a Google sign-in: Google no longer answers other apps that use the Antigravity sign-in, and its terms don't allow it. The bot used to call this "limit used up". Now it says what's wrong, goes on with your next AI, and leads you to an API key.
- An AI model that was shut down always leads to a working one, for every provider, also when it was the bot's own default. NVIDIA shut down the old default in October; the bot now uses its successor.
- `/remote` no longer sends a link that doesn't open yet. Cloudflare sometimes starts new links minutes late. The bot now keeps the session open, tells you, and sends the link as soon as it works. Sending `/remote` again doesn't start the wait over.
- `/remote` works with the longer links that the newest cloudflared gives, and says what to do when Cloudflare refuses more links for a while.
- `/appread` reads the text in apps again, and the bot notices when agent-desktop has no access to the screen.
- The bot finds the Claude app when a chat is open in it. The app now shows the chat's name in its title. The app also comes before Claude's website.
- Long chats: reading an app's text, tapping its buttons, sending it a message and approving its prompts get the time they need. If an app still takes too long to read, the bot says so.
- A full check of the whole bot found and fixed over 100 smaller problems. The ones you may have noticed:
- AI chat: the bot goes on answering your other messages while the AI works. An expired Google sign-in renews itself instead of signing you out. A long file or an unusual answer no longer breaks the conversation. The AI says so when it was cut off, instead of "Done".
- Buttons: an old list no longer acts on the wrong item, and long names and long lists work.
- Files: voice notes, music and videos you send are saved, larger files are accepted, and sign-in files are protected.
- Coding agents: long requests are shown whole before you approve them, and the final answer always arrives.
- Schedules and recordings: tasks that were cut off by a restart are reported, repeats no longer drift, and a recording stops when a step can't find its target.
- An AI's schedule shows every step before you approve it.
- PC control: only the app you named is closed, clicks land on the right screen with several monitors, and line breaks in typed text are kept.
- Settings: every remote desktop setting in the config file is used, and a damaged or locked file is never overwritten.
- Start with Windows works for every Windows language and user name.
- AI models that providers turned off no longer break the bot. Claude's old default stopped working on 30 November, and new Google accounts can't use the old Gemini default; the bot now moves to a current model by itself.
- OpenAI's newer models work. They refused every message before, because they need other settings.
- Newer Gemini models can use the bot's tools.
- Remote desktop works on more PCs: networks that block Cloudflare's usual connection, PCs that already have other Cloudflare settings, and fresh installs that the bot couldn't find before.
- Remote desktop no longer leaves you with a blank page. The page says what's wrong (locked PC, screen off, blocked connection, lost sign-in) and what to do.
- When `/remote` can't start, it names the step that failed and how to fix it, and it checks that the link works before sending it to you.
- NVIDIA "too many requests" errors: the bot now stays under NVIDIA's limit, stops asking while the limit lasts, and switches to your next AI at once. You get a plain explanation with what you can do.
- The bot no longer freezes for minutes while NVIDIA or Gemini is limiting it.
- When an AI fails halfway through a job, the next AI no longer does the finished steps a second time.
- AI errors are in plain words with what to do. When all your AIs fail, you see the reason for each.
- The bot comes back after a PC restart even when the internet isn't ready yet. Before, it could stop silently.
- `pdagent start` waits until the bot is connected and says why if it isn't, instead of always saying it started.
- Settings changed on the PC now take effect after `/restart` and `/update`.
- The bot log keeps working after it reaches its size limit on Windows, and updates no longer open a black window.
- Remote desktop opens inside Telegram Web too.

### Changed
- Installing cloudflared from Telegram normally needs no permission click at the PC, and a copy that doesn't start can be reinstalled from Telegram.

## [3.10.1] - 2026-12-20

### Fixed
- Cancelling a menu question now really ends it. `/cancel` used to answer "Unknown command", and the question's reply bar kept coming back each time you opened the chat. Now `/cancel`, typing `cancel`, another command or another button all close the question and remove its reply bar.

### Added
- `/cancel` also stops a step-by-step picker that waits for a typed answer, such as `/getfile`.

## [3.10.0] - 2026-12-20

### Added
- Use your own AI model: point the bot at Ollama, LM Studio or any server that speaks the OpenAI chat format. It works offline and needs no Gemini sign-in.
- OpenAI, Claude and OpenRouter as AI providers, next to Gemini and NVIDIA, tried in the order you choose.
- `/aimodel`: set up every AI provider from Telegram with buttons. Paste a key, set your server, pick a model, test it, or move it first.
- Sign in from your phone: OpenRouter, plus Claude Code and Codex with your Claude or ChatGPT plan (`/claudecode login`, `/codex login`).
- Send any file to the bot to save it on the PC, in the folder you're in.
- `/file`: new folder, rename, move and delete, with a confirm step for delete.
- `/sysinfo`: processor, memory, disks and the busiest programs, each with a Close button.
- `/settings`: start with Windows, automatic updates and the approval wait as buttons, with the bot log inside.
- `/media`: volume, play/pause and lock buttons.
- `pdagent setup` asks about your own model and the new keys.
- Numbered labels on screenshots: the AI can click "box 7" instead of guessing where to click, which helps smaller and local models most. Screenshots the AI takes now reach every model that can see pictures, not only Gemini.
- `/freefall` and `/localdive`: two optional screen agents you install yourself. Each task waits for your Approve, and their questions come to Telegram as buttons. localdive runs fully offline and picks the largest model your PC can run.
- Remote desktop: Open, New link, Status and Stop buttons under the message, and a Remote button next to the message box while a session runs.
- Remote desktop: use your own free Cloudflare or Tailscale account for a fixed address that opens faster (`/remote setup`). The quick link stays the default.
- Remote desktop: only the changed parts of the screen are sent, so typing and small changes use much less data.
- Remote desktop: show only the app in front, and switch between open apps from the phone.
- Remote desktop: the viewer says when Windows is ignoring taps (an administrator app, or a locked PC).
- Remote desktop: browse files on the PC, download them or send them to your chat, and add files from the phone.
- Remote desktop: F1 to F12, window snapping, Close app, Task Manager and tab keys.
- Remote desktop: hear the PC's sound on the phone (optional add-on).
- A Guide button in the menu with a short how-to for each area, and a quick tour of the main buttons the first time.
- Update messages say what's new, and after an update the bot tells you what changed.

### Changed
- The coding agents menu is one list, grouped by Claude, Codex and Antigravity, with sign-in, stop and status buttons.
- `/remote status` gives a fresh link instead of repeating one that may already be used.

## [3.9.0] - 2026-12-19

### Added
- Coding agents from Telegram, every approval as Approve / Decline buttons: `/codex` (Codex app-server), `/claudecode` (Claude Agent SDK, with Claude's questions as buttons), `/agy` (Antigravity through `agy acp`). Replies stream into one message.
- `/appsend claude|codex|antigravity <message>`: message the desktop app itself, get its reply, and get its approval prompts as buttons. `/appsend <any app> <text>` types into any app.
- `/codex` uses the command line that ships with the Codex app when the Codex CLI isn't installed (newest copy that runs).
- `/claudecode remote`: a Remote Control link for the Claude app.
- `/watchperm` ask mode (the default): each prompt in the Claude, Antigravity or Codex app window comes as buttons and is clicked only after your tap, including Claude's "More allow options → Allow once".
- `/agents`: app by app, what works on this PC.
- Optional `/deskdive` (DeskDive) and `/t3` (T3 Code).
- `pdagent setup` reports the coding agents and offers the optional installs, each after a typed yes.
- `APPROVAL_TIMEOUT_MINUTES` (default 15).
- `/recipe`, `/remote stop|status`; `/pasteimage` pastes a whole album.

### Changed
- 20 commands folded into `/recipe`, `/remote`, `/watch`, `/scroll`, `/schedules` and `/pasteimage` (82 commands left). The old names still work in 3.9.0 and say what replaced them; they will be removed in a later release. See [Renamed commands](docs/COMMANDS.md#renamed-commands).
- Agent conversations continue after a restart or `/update`.

### Fixed
- Approval taps are never rate limited, so an agent is never left waiting.
- Open approvals are withdrawn when a turn ends and closed when the bot stops; an old window-prompt message can never click a newer prompt.

### Security
- "Always allow" options are never chosen. Claude Code loads a folder's project settings only if you already trusted that folder in Claude Code.

## [3.8.0] - 2026-12-19

### Added
- Buttons for every command: `/start` and `/menu` open a button menu; commands that need text ask for it with a reply prompt.
- Live remote desktop on a phone: faster stream with automatic quality, long-press drag, two-finger scroll and right-click, special keys, clipboard both ways, multi-monitor, Telegram Mini App support.
- Separate Google logins per allowed user; login and recipe buttons; list buttons for saved commands and schedules.
- agent-desktop (optional): `/appbuttons` taps a desktop app's buttons; `pdagent setup` offers to install it.
- `/restart`, `/scroll`, `/watch`, `/schedules`.

### Changed
- `/wakeup` wakes the display.

### Fixed
- Claude desktop (including the Microsoft Store install), Claude CLI and Antigravity open reliably and report success only when a window appears.
- `/update` on Windows no longer fails with WinError 32 when `pdagent.exe` is in use.

### Security
- Confirmations expire, a wider list of files the AI may not read, and tasks of removed users stop.

## Earlier versions

See the [GitHub releases](https://github.com/techgniouss/pdagent/releases) for 3.7.0 and before.

[3.9.0]: https://github.com/techgniouss/pdagent/compare/v3.8.0...HEAD
[3.8.0]: https://github.com/techgniouss/pdagent/compare/v3.7.0...v3.8.0

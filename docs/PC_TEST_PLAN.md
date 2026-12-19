# Manual test plan for PR 25 (Windows PC)

Automated tests cover the logic; these checks need a real Windows desktop,
Telegram, and the apps installed. Run them on the branch
`fix/review-fixes-and-button-menu` (`pip install -e .` in a checkout), from
the user's normal signed-in Windows session.

Mark each step pass/fail and paste the bot's reply for any failure.

## 0. Setup

1. `pdagent setup`
   - Tesseract check runs as before.
   - agent-desktop: if Node.js is missing it offers winget `OpenJS.NodeJS.LTS`; if npm exists it offers `npm install -g agent-desktop@1.4.1`, then prints `agent-desktop: <path> (UI Automation access: granted)`.
2. `agent-desktop status` in a terminal shows `permissions.accessibility: granted`.
3. `pdagent start`; Telegram shows "Bot started — v…". Without agent-desktop the message adds the `pdagent setup` tip.

## 1. agent-desktop against the real apps (most important)

With Claude desktop and Antigravity open:

1. `agent-desktop find --app Claude --role textfield --limit 5` — expect exactly one match (the composer). Note the `name`.
2. `agent-desktop find --app Claude --role button --limit 40` — note the names of the approval buttons when Claude shows a tool-permission prompt (e.g. "Allow", "Allow once", "Deny").
3. Same two commands with `--app Antigravity`, with an agent step waiting for approval ("Run", "Accept", "Allow"…).
4. If `--app Claude` / `--app Antigravity` returns `APP_NOT_FOUND` or `AMBIGUOUS_TARGET`, run `agent-desktop list-apps` and `agent-desktop list-windows` and record the exact app names: the bot uses "Claude" and "Antigravity" (`_AGENT_DESKTOP_APP_NAMES` in `handlers/scheduling.py`, and `handlers/claude.py`).
5. In Telegram: `/appbuttons Claude` — buttons listed; tap a harmless one (e.g. a sidebar toggle) — "Clicked …", and the window was NOT brought to the front.
6. `/watchperm claude every 1m for 5m`, then trigger a Claude permission prompt — the bot clicks it within a minute and reports "clicked 'Allow'", without changing which window is in front. Repeat for `antigravity`.
7. Send a prompt to Claude desktop via `/claudeschedule <time 1-2 min ahead> hello` — it lands in the composer (log line "Focused Claude input via agent-desktop").
8. `AGENT_DESKTOP_ENABLED=false` in the config, restart, repeat 6 — the OCR route still works (window comes to the front, then focus returns to the previous window).

## 2. Claude CLI, Antigravity, VS Code

1. `/claudecli <repo> say hi` — a new console titled "Claude CLI" opens in that folder, the first prompt is pasted after start. Try a prompt with non-English text (e.g. Telugu) and an emoji.
2. While Claude Code is working, `/claudeclisend what did you change?` — it reaches the same window (title stayed "Claude CLI").
3. Run the bot in a terminal (`pdagent run`) and repeat 1 — Claude opens in a NEW window, not inside the bot's terminal.
4. `/openantigravity` with Antigravity closed — it starts and the reply says "Antigravity is open."; with it minimised — it comes to front.
5. `/antigravityopenfolder <repo>` — the folder opens in Antigravity (not VS Code). Try a folder whose name contains `&`.
6. `/openclaudeinvscode` with VS Code open — the Claude Code panel opens (palette got `>Claude Code: Open`).
7. `/openclaude` with Claude closed — opens and reports success only once the window exists; with Claude not installed (or a wrong `CLAUDE_DESKTOP_PATH`) — reports failure.

## 3. /update and restart

1. On an older version installed with pip (e.g. `pip install pocket-desk-agent==3.7.0`), started with `pdagent run` (so `pdagent.exe` is in use), install this branch's build as a fake newer version, or test against the next release: `/update` should not fail with WinError 32. Expect either "Upgraded…" or "Some files are in use… will be installed right after the bot stops", then a restart and "Update finished: now on v…" in the startup message.
2. `%USERPROFILE%\.pdagent\update.log` shows the helper's attempts when the hand-off route was used.
3. `/restart` → confirm → bot comes back with "Bot started".
4. The old `Scripts\pdagent.exe.<n>.old` file is deleted on the next start.

## 4. Telegram features

1. `/start` and `/menu` show 7 areas; every area's buttons run (spot-check 2 per area). Ask-type buttons show a reply prompt; the reply runs the command; `/cancel` stops it.
2. Reactions: 👀 on each typed command; 👎 when one errors.
3. Command list: in your chat the "/" list is full; from a second Telegram account that isn't allowed, the bot shows no list.
4. Deep links from `/menu` open the right area.
5. `/remote` — the "Opening…" message turns into the result; the text link works once (a second browser gets "Not found"); the QR code and "Open inside Telegram" each work once; the Mini App shows the desktop and accepts taps. No link preview appears under the message.
6. `/login` → choose a method → "Open Google sign-in" and "Paste the code" buttons work end to end.
7. Second allowed user: `/checkauth` shows not signed in; after their own `/login` both users chat with their own Google accounts; `/logout` by one leaves the other signed in.
8. `/recipelist` → New recipe → add a Wait step and a Notify step by buttons → Run → Delete with confirmation.
9. `/listcommands` ▶️ runs a saved command, 🗑 asks then deletes. `/listschedules` cancel buttons cancel the right task.
10. `/shutdown`, `/sleep`, `/stopbot`, `/restart`: Yes works once; tapping an old Yes after 5 minutes says it expired.
11. `/wakeup` after `/privacy on` turns the screen back on.

## 5. Security spot checks

1. Ask the AI to write a file, then `/cd` elsewhere before approving — the approval shows and writes the absolute path shown.
2. Ask the AI to read `%LOCALAPPDATA%\Google\Chrome\User Data\Local State` or `~/.git-credentials` — denied.
3. A remote session ends after `REMOTE_MAX_SESSION_SECS` even with the viewer left open (set it to 600 to test).

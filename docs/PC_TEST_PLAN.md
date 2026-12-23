# Manual test plan for PR 25 (Windows PC)

Automated tests cover the logic; these checks need a real Windows desktop,
Telegram, and the apps installed. Run them on the branch
`fix/review-fixes-and-button-menu` (`pip install -e .` in a checkout), from
the user's normal signed-in Windows session.

Mark each step pass/fail and paste the bot's reply for any failure.

## 0. Setup

1. `pdagent setup`
   - Tesseract check runs as before.
   - agent-desktop: it downloads the pinned program (no Node.js needed), checks and tries it, then prints `agent-desktop: <path> (UI Automation access: granted)`.
2. `agent-desktop status` in a terminal shows `permissions.accessibility: granted`.
3. `pdagent start`; Telegram shows "Bot started — v…". Without agent-desktop a second message recommends it, with an Install button: tap it, watch the three steps in one message, then `/appbuttons Claude` without a restart. Try it once with Windows Security on, and once with the PC offline (it must say why and offer the button again).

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

## 5. Remote desktop on a phone

Before the steps below, on the quick link: `/remote` either gives a link that
opens at once, or says the link isn't online yet with Status, Stop and Other
ways in. In the second case send `/remote` again (same wait, no new tunnel),
then wait for "Your link is online after N minutes": that link must open. Note
the minutes. Do it with the oldest and the newest cloudflared you have; the
newest can give `words.something.trycloudflare.com`.

Open `/remote` on the phone (once in the browser, once with "Open inside Telegram").

1. **Speed:** the top bar shows ms, fps, KB and q. Type in Notepad on the PC: each letter, including a full stop, shows within one frame, not seconds later. Leave the screen still: fps falls to about 0 and PC CPU to about 1 %.
2. **Weak network:** switch the phone to mobile data or throttle it. The picture should stay current (q drops toward 35) instead of lagging behind; on good Wi-Fi q climbs back to the slider value.
3. **Taps:** tap opens things; two quick taps on a desktop icon open it (double-click); long-press and release opens the right-click menu; long-press then move selects text or drags a window; a plain swipe only moves the pointer.
4. **Scroll and zoom:** two-finger swipe scrolls a web page up/down and a wide spreadsheet sideways; two-finger tap right-clicks; pinch zooms and the picture moves at once even when the PC screen is still.
5. **Touchpad:** turn it on; the arrow follows your finger without jumping; tap clicks, long-press then move drags, two fingers scroll.
6. **Keyboard:** with Gboard (Android) and the iOS keyboard: type a sentence with autocorrect, backspace, Enter. Then Ctrl → c, Shift → arrow (selects), Alt+Tab, Desktop, Start, Esc.
7. **Clipboard:** copy text on the phone → Paste to PC pastes it in Notepad. Copy text on the PC → Copy from PC → paste on the phone. Try one non-English text (e.g. Hindi) both ways.
8. **Two monitors (if you have them):** Screen 1/2 appears; switching shows the other screen and taps land there, including a monitor to the left of the main one.
9. **Telegram Mini App:** dragging down on the picture does not close the viewer; closing asks first; taps buzz.
10. **Lock the phone for a minute:** the PC stops sending frames (CPU falls); unlock and the picture is back within a second.
11. **End:** asks once; the page says ended, does not reconnect, and the link no longer opens. `/remote` gives a fresh link.
12. **Settings:** set 30 fps and 1920 px on Wi-Fi; reopen the viewer and the settings are kept.
13. **Buttons:** under the message, New link gives a link that opens once; Status shows no old link; Stop ends it. While it runs, the Remote button next to the message box opens the viewer; after Stop the bot's usual button is back.
14. **Changed parts:** with typing in Notepad, the KB figure stays small (a few KB); scrolling a long page still looks right, with no stale strips.
15. **Apps:** the list shows your open apps; tapping one brings it to the front. "Show only the app in front" crops to it and taps land in the right place; switching apps follows.
16. **Blocked taps:** open Registry Editor (admin) with the bot not running as admin: the red note names it. Lock the PC (Win+L): the note says the PC is locked.
17. **Files:** list a folder, Download a file (browser and inside Telegram), Send to my chat, Add from phone (a photo), and check a .exe can't be sent.
18. **More keys:** F5 refreshes a browser, Snap ← / → snap a window, Task Mgr opens Task Manager, Close app closes Notepad.
19. **Sound (after `pip install soundcard`):** Sound plays a YouTube video's audio on the phone within about a second; Sound off stops it. Without the add-on the viewer says what to install.
20. **Fixed link:** in `/remote setup` choose your Cloudflare tunnel (token and address) and check `/remote` opens at your address; then Tailscale Funnel; then back to Quick link.
21. **Tailscale from Telegram:** on a PC without Tailscale, `/remote setup` → Set up Tailscale. Go through the four steps from the phone (one Yes at the PC). The sign-in page and its address must not be in the bot log. Afterwards the page says Tailscale is ready and sees the phone.
22. **Tailscale as the backup:** with the quick link chosen, block cloudflared (rename it back afterwards, or use a moment when Cloudflare is late) and send `/remote`: a Tailscale link comes by itself and opens on the phone with Tailscale on. With Tailscale off on the phone the message says so. After opening one of two links, `/remote status` shows only that one.
23. **dxcam (optional):** with `REMOTE_CAPTURE=dxcam` and `pip install dxcam`, the picture works and capture_ms in the log is lower.
24. **Unlock helper, first the lock screen test:** run `pdagent-lock-test.exe` from the "Unlock helper" check, press Yes and OK, wait half a minute, unlock. Its folder must hold a picture of the PIN box with two dots, and the next one without them.
25. **Unlock helper:** install it (Yes at the PC), lock the PC, open `/remote` with Tailscale private: the lock screen and a box for the PIN show. A wrong PIN says one more try is left and is told in the chat; the right one unlocks and the desktop shows. With the quick link the box must not show. Turn it off in `/remote setup` → Unlock with PIN and check it's gone; then remove it in Windows' Apps list.

## 6. Coding agents and approvals (PR: app control)

Do `/agents` first: it shows which tools the PC has. Skip a step whose tool is missing.

1. **Codex:** `/codex` lists your threads, including ones from the Codex app. `/codex new`, then `/codex create a file hello.txt with hi in it` in a test folder. An approval message names Codex and the file; tap Decline: nothing is written. Repeat and tap Approve: the file appears. The reply streams into one message.
2. **Codex command:** `/codex run the tests` — the command shows in the approval; Approve runs it. `/codex stop` while it works stops it.
3. **Claude Code (SDK):** `pip install claude-agent-sdk`, then `/claudecode create notes.md with a todo list` → approval naming the file; Decline then Approve. Ask something that makes Claude ask a multiple-choice question: the options come as buttons. `/claudecode continue` then a message continues your last session.
4. **Remote Control:** `/claudecode remote` gives a claude.ai/code link that opens the session in the Claude app. If it says it needs a one-time yes, run `claude remote-control` in that folder once on the PC and try again. `/claudecode remote stop` ends it.
5. **Antigravity:** `/agy list the files here` replies. `/agy create a file test.txt` → approval naming Antigravity; Decline then Approve. Note whether a "not signed in" message appears (sign in once with `agy`).
6. **Window prompts:** start a Claude Code task in the Claude desktop app that needs approval, then `/watchperm claude every 30s for 30m`. The prompt arrives with "✅ Allow once" (or similar) and "❌ Deny". Tap Deny once, then trigger another and tap Allow: the PC clicks the right button and "Always allow" is never pressed. Repeat with Antigravity (opened with `/openantigravity`).
7. **Read text:** `/appread Claude` shows Claude's last reply.
8. **DeskDive (only if installed):** `/deskdive status`, then `/deskdive open Notepad` → Approve → it acts; `/deskdive stop` stops it.
9. **T3 Code (only if installed):** `/t3 list`, `/t3 hello` starts a thread.
10. **Busy and timeouts:** send a second `/codex` message while one runs: it says it's still working. Leave an approval unanswered 15 minutes: it shows "declined".
11. **Claude's More allow options:** in the Claude desktop app, trigger a Claude Code prompt that shows Deny, Always allow and More allow options. With `/watchperm claude …` running, the message offers "✅ Allow once"; Approve opens the menu and clicks Allow once only.
12. **Codex app window:** start a task in the Codex app itself that needs approval, then `/watchperm codex every 30s for 30m`. Note the button names the message shows; Decline and Approve each click the right one. `mode=auto` is refused for codex.
13. **Restart:** start `/codex` and `/claudecode` conversations, leave one approval open, then `/restart`. The open approval message says the bot stopped and nothing was done. After the restart, `/codex <message>` and `/claudecode <message>` continue the same conversations.
14. **Stop with an approval open:** while an approval waits, `/codex stop`: the turn ends and the approval message says nothing was done.
15. **Trusted folders:** `/claudecode` in a folder you trusted in Claude Code follows its CLAUDE.md; in a new folder the reply notes that project settings weren't loaded.

## 7. Security spot checks

1. Ask the AI to write a file, then `/cd` elsewhere before approving — the approval shows and writes the absolute path shown.
2. Ask the AI to read `%LOCALAPPDATA%\Google\Chrome\User Data\Local State` or `~/.git-credentials` — denied.
3. A remote session ends after `REMOTE_MAX_SESSION_SECS` even with the viewer left open (set it to 600 to test).

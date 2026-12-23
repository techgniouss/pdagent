# Security Policy

## IMPORTANT

Pocket Desk Agent provides **system-level access** to your PC via Telegram. Read this document before deploying.

---

## Supported Versions

Security fixes are applied to the latest published release only. Always run the most recent version.

| Version | Supported |
| :--- | :---: |
| Latest (`pip install pocket-desk-agent`) | ✅ |
| Older pinned versions | ❌ |

---

## Reporting a Vulnerability

If you discover a security vulnerability, please **do not open a public GitHub issue**.

Report privately via **GitHub's Security Advisory** feature:

1. Go to the [Security tab](../../security) of this repository
2. Click **"Report a vulnerability"**
3. Describe the issue, reproduction steps, and potential impact

You can expect an initial response within **72 hours** and a resolution or mitigation plan within **14 days** for confirmed issues.

---

## Security Model

### What the bot can access

Pocket Desk Agent has access to:
- Files and directories listed in `APPROVED_DIRECTORIES`
- The keyboard, mouse, and clipboard of the host PC
- Running applications visible on the desktop (for UI automation)
- The local network (to reach Telegram and optionally Google Gemini)

### Trust boundaries

| Boundary | Control |
| :--- | :--- |
| Who can send commands | `AUTHORIZED_USER_IDS` — only these Telegram user IDs are accepted |
| Which files can be read/written | `APPROVED_DIRECTORIES` — enforced with `Path.relative_to()`, not string matching |
| Which shell commands Gemini can run | None — Gemini has no shell access. All automation goes through typed UI interactions |
| Rate of commands | Per-user token-bucket rate limiter on every command (approval taps excepted, so an agent is never left waiting) |
| What coding agents may do | Every approval Codex, Claude Code, Antigravity or an app window asks for goes to the requesting user as Approve / Decline; nothing is approved without a tap, and "Always allow" is never chosen |

### What leaves your machine

- **Telegram**: all commands and replies pass through Telegram's servers (encrypted in transit; bot chats are not end-to-end encrypted). Bot tokens and message content are visible to Telegram.
- **Google Gemini API** (optional): message text and attached images are sent to Google's API when you use AI chat or `/enhance`. No other data is sent.
- **TempFile.org / Dropbox** (optional): APK files are uploaded only when you explicitly choose these delivery options after a build.

- **Other AI providers** (optional): with `/aimodel`, AI chat text and pictures go to the provider you set up (NVIDIA, OpenAI, Anthropic or OpenRouter) or to your own model's server. A local server such as Ollama keeps them on your network. Keys are kept in `~/.pdagent/credentials`, and a Telegram message carrying a key is deleted after it's saved.
- **Claude Code and Codex sign-in** (optional): the bot starts their own login on your PC and passes back the code or `http://localhost` address you paste. It only replays an address on your own PC to the port and path that login is waiting on, and never keeps the code.
- **Freefall and localdive** (optional): `/freefall` passes your provider key only to Freefall's own process for that run; Freefall sends screenshots to that provider. localdive keeps everything on your PC. Neither is ever started with a flag that skips its own confirmations.
- **Coding agents** (optional): prompts you send with `/codex`, `/claudecode`, `/agy` or `/appsend` go to that agent's provider (OpenAI, Anthropic, Google) through the agent's own sign-in on your PC, exactly as if you typed them on the PC.
- **cloudflared or Tailscale** (optional): `/remote` streams the screen through a Cloudflare quick tunnel, or your own Cloudflare tunnel or Tailscale if you choose one in `/remote setup` (a private Tailscale link is also the backup when the quick link is late or fails, once you set Tailscale up), to the browser that opens the one-time link. The viewer's Files panel reaches only your approved folders; Sound sends the PC's audio only while you have it on.
- **Unlock helper** (optional, not released yet): a separate Windows service with full rights that shows the lock screen and types a PIN there. It answers only programs of the user it was installed for, does nothing while the PC is unlocked, and stops after two wrong PINs. The PIN is taken only over the private Tailscale link from the PC's own Tailscale account, and is never saved, logged or sent anywhere else. Details: [helper/README.md](helper/README.md).

Nothing else leaves the machine.

---

## Coding agents and approvals

- Approval requests are tied to the Telegram user who started the agent; another user's tap does nothing, and each request is answered once.
- An unanswered request counts as Decline after `APPROVAL_TIMEOUT_MINUTES` (default 15). Requests still open when a turn ends or the bot stops are withdrawn and say nothing was done.
- "Always allow" and "allow for the session" options are never chosen, in protocols or in app windows. A window prompt is re-read just before the click, and nothing is clicked if it changed.
- Codex threads started from Telegram use `approvalPolicy: on-request` and `sandbox: workspace-write`. Claude Code runs in its `default` permission mode and loads a folder's project settings (which can run hooks) only if you already trusted that folder in Claude Code.
- Arguments typed in Telegram are never passed through a shell; text for `.cmd` launchers is refused if it contains characters `cmd.exe` would interpret.

---

## Credential Security

| Credential | Storage location | Permissions |
| :--- | :--- | :--- |
| Bot config (`TELEGRAM_BOT_TOKEN`, etc.) | `~/.pdagent/config` | User-readable only |
| OAuth tokens (Antigravity / Gemini CLI) | `~/.config/antigravity-chatbot/tokens.json` or `~/.config/pdagent-gemini/tokens.json` | `chmod 600` (Unix) / `icacls` restricted (Windows) |
| Dropbox access token | `~/.pdagent/credentials` or `~/.pdagent/.env` | User-readable only |

**Never commit** `.env` files, `~/.pdagent/config`, or any OAuth token file to version control.

---

## Deployment Hardening Checklist

- [ ] `AUTHORIZED_USER_IDS` contains only your own Telegram user ID(s)
- [ ] `APPROVED_DIRECTORIES` is scoped to the minimum directories the bot needs
- [ ] Bot token is not committed to version control or shared publicly
- [ ] OAuth token files are not world-readable (`chmod 600` on Unix)
- [ ] Bot is running as a regular user account, not as Administrator or root
- [ ] If exposing the bot on a shared network, firewall port 51121 (OAuth callback) from external access — it only needs to be reachable by `localhost`
- [ ] Auto-update is enabled (`AUTO_UPDATE_ENABLED=true`) so security patches apply automatically

---

## Known Limitations

- **Telegram as the transport layer**: the security of commands depends on Telegram's platform security. Use a bot token that is not shared with anyone else.
- **No multi-factor auth for commands**: anyone who gains control of an authorized Telegram account can send commands. Keep your Telegram account secured with a strong password and 2FA.
- **UI automation scope**: OCR and element-clicking commands act on whatever is visible on the screen at the time — they are not restricted to specific applications.

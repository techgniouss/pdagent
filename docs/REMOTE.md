# Live Remote Desktop (`/remote`)

Live browser-based remote control of the PC running `pdagent`. One Telegram
command returns a public HTTPS URL. Open it on your phone. You get a live
MJPEG stream of the desktop plus mouse + keyboard input from the browser.

No desktop client. No account at any third-party service. Works over mobile
data — the stream does NOT require the phone and PC to be on the same network.

---

## What it does

```
Telegram  ──/remote──▶  pdagent
                         ├── starts local aiohttp server on 127.0.0.1:<free port>
                         ├── spawns cloudflared quick-tunnel to that port
                         └── returns https://<random>.trycloudflare.com + QR

Phone browser ──https──▶ cloudflared ──ws──▶ aiohttp
                                             ├── frames   ─▶  mss/PIL/JPEG  (2–30 fps)
                                             └── input    ─▶  pyautogui     (mouse/keys)
```

- MJPEG-over-WebSocket video, separate WebSocket for input.
- Exact frame-diff: the raw screen bytes are hashed (xxhash, under 1 ms for
  1080p), so unchanged frames cost no encoding and even a one-character change
  is sent at once. A keyframe goes out every 5 s.
- Automatic quality: when the connection backs up, JPEG quality steps down
  (to 35 at the lowest) so the picture stays current, then climbs back to the
  quality you chose once frames flow freely.
- The stream pauses while the viewer page is hidden (phone locked or another
  app open) and resumes the moment you come back.
- Multi-monitor: switch screens from the viewer; clicks land on the screen
  you see.
- Only what changed: after the first whole picture, a frame carries just the
  parts of the screen that changed, so typing or a blinking cursor costs a
  few KB. A whole picture goes out when much changes at once.
- Window view: show only the app in front (it follows the app you switch to),
  plus a list of open apps to switch to.
- A warning in the viewer when Windows ignores taps: an administrator app in
  front while the bot isn't one, or a locked PC / UAC prompt.
- Files: browse your approved folders, download a file, send it to your
  Telegram chat, or add files from the phone.
- Sound (optional): hear the PC on the phone.
- Buttons under the message (Open inside Telegram, New link, Status, Stop)
  and, while a session runs, a **Remote** button next to the message box.

---

## Prerequisites

| Requirement | Why | How |
| :--- | :--- | :--- |
| Windows 10 / 11 | `pyautogui`, `mss` | — |
| Python 3.11+ | runtime | — |
| `cloudflared` binary | outbound HTTPS tunnel | `winget install Cloudflare.cloudflared` |

`cloudflared` is **not bundled**. Install it once. Test with `cloudflared --version`.

Firewall: cloudflared opens an **outbound** connection to Cloudflare's edge. No
inbound ports are needed. Corporate firewalls that strip outbound HTTPS may
block this; an exception for `*.cloudflare.com` is enough.

If the binary lives outside `PATH`, point the config at it:

```ini
# ~/.pdagent/config
[remote]
cloudflared_path = C:\tools\cloudflared\cloudflared.exe
```

---

## Your own fixed link (optional)

The default quick link needs no account but gets a new random address each
time and takes a few seconds to open. If you have a free Cloudflare or
Tailscale account you can use a fixed address that opens faster. Choose in
Telegram with `/remote setup` (or Menu → Screen → Remote link setup).
The one-time link codes and cookie work exactly the same in every mode.

| Mode | Address | What you need |
| :--- | :--- | :--- |
| Quick link (default) | new `*.trycloudflare.com` each time | `cloudflared` |
| My Cloudflare | your own hostname, e.g. `https://remote.example.com` | `cloudflared`, a Cloudflare account with a domain |
| Tailscale Funnel | `https://<pc>.<tailnet>.ts.net` | Tailscale on the PC, signed in; Funnel turned on for the PC |
| Tailscale private | `https://<pc>.<tailnet>.ts.net`, only on your devices | Tailscale on the PC and the phone, same account |

**Cloudflare:** in the Cloudflare dashboard open Zero Trust → Networks →
Tunnels and create a tunnel (Cloudflared). Copy the token from the install
command it shows, add a public hostname pointing at
`http://localhost:8765`, then in `/remote setup` tap Paste token and Set
address. The token is kept in `~/.pdagent/credentials`, the message that
carried it is deleted, and it reaches `cloudflared` through its environment,
never its command line. Use `[remote] port` to pick another local port.

**Tailscale:** the bot runs `tailscale funnel <port>` (or `tailscale serve
<port>` for private) in the foreground, so the address goes away when the
session ends. The first time, Tailscale may ask you to turn on Funnel or
HTTPS for the PC; the bot passes on the page it names. If you already serve
something of your own at the PC's address, the viewer uses port 8443 there.

---

## Tailscale as the backup

With the quick link, Tailscale is also the second way in. When Cloudflare's
link isn't online after about half a minute, or can't be made, the bot gives
you a private Tailscale link by itself and says why.

- It only happens when Tailscale is already set up on the PC. The bot never
  installs it, starts it, signs in or turns anything on without your tap.
- The link is private (`tailscale serve`, never Funnel): it opens only on
  devices in your own Tailscale network with the Tailscale app on.
- If Cloudflare's link comes online before you open the Tailscale one, you get
  that too. The first one you open stays; the other is closed at once. The
  idle limit starts when the bot stops waiting for Cloudflare's link.
- It also steps in when cloudflared is missing or doesn't start on the PC. The
  bot still offers to install cloudflared.
- `/remote status` shows which links are open. Stop closes all of them.
- Someone who chose another link in `/remote setup` keeps it; the backup
  belongs to the quick link only.

**Set it up from Telegram:** `/remote setup` → **Set up Tailscale**. Each page
shows the one step that is missing:

1. **Install** on the PC (winget). Windows asks for permission on the PC's
   screen, so someone has to press Yes there.
2. **Sign in:** the bot sends you Tailscale's sign-in page. Open it only
   yourself: whoever signs in there gets the PC in their account, and the page
   can go on working for days. The bot names the account as soon as somebody
   signed in, also up to an hour after it stopped waiting (until a restart), with a button to sign
   the PC out again. The pages for the next steps show the account too.
3. **Secure links:** approve one page of Tailscale's. The PC's name then goes
   into the public list of web certificates; the bot offers a plain name first.
4. **Your phone:** the Tailscale app, signed in to the same account and on.
   A phone runs one VPN at a time.

All of this works in your private chat with the bot only, one person at a time.

Turn the backup off on the last page, or with `[remote] tailscale_backup = false`.

---

## Unlocking a locked PC (not released yet)

With a small helper program on the PC, the viewer shows the lock screen of a
locked PC and a box for the Windows PIN. Without the helper everything is as
before, and the bot doesn't mention it.

- **Only over Tailscale private**, and only from the Tailscale account the PC is
  in. A PIN never goes through Cloudflare, Tailscale Funnel or Telegram.
- **Only digits**, and two wrong tries at most. Then somebody has to unlock the
  PC there, because Windows locks the PIN after more.
- Every try is told in the chat, so none goes unnoticed.
- The PIN is passed to Windows and never saved.
- **Turn it off** in `/remote setup` → **Unlock with PIN**, from anywhere. On
  again only with a Yes at the PC. Windows' Apps list removes it.

What the helper is and refuses to do: [helper/README.md](../helper/README.md).

---

## Quick start

1. In Telegram: `/remote`
2. Bot replies within 10–30 seconds with a message like the one below. If
   Cloudflare hasn't put the new address online by then, the bot says so, keeps
   the session open and sends the link as soon as it works:

   ```
   ✅ Remote desktop ready.
   Open: https://abcd-efgh-ijkl.trycloudflare.com
   ```

   and sends a QR-code photo you can scan from the phone's camera.
3. Open the URL on your phone. The viewer fills the screen with the live desktop.
4. Tap anywhere to left-click. Swipe to move the cursor without holding the
   mouse button down. Long-press, then release for right-click. Two-finger
   vertical swipe scrolls with larger wheel steps. Use the `drag` button when
   you want an intentional click-drag. Tap the `⌨︎ keys` button to bring up
   the keyboard.
5. When done, send `/stopremote` in Telegram (or just let the 15-minute idle
   timeout end the session).

Ask Gemini naturally if you prefer: *"open remote"*, *"let me control my pc
from my phone"*, *"share my screen"*. The AI replies with an inline-keyboard
approval button — it never starts the session directly.

---

## Mobile UX guide

Touching the picture (default):

| Gesture | Action |
| :--- | :--- |
| Tap | Left click where you tap (a ring shows where it landed) |
| Two quick taps | Double-click (the second tap reuses the first tap's spot, so Windows counts it) |
| Long-press, then release | Right click (the phone buzzes when the press is held long enough) |
| Long-press, then move | Drag: select text, move windows, resize |
| Swipe | Move the pointer without clicking |
| Two-finger swipe | Scroll, up/down and sideways |
| Two-finger tap | Right click |
| Pinch | Zoom the view 1×–3× around your fingers |

Toolbar buttons (each at least 44 px, with screen-reader labels):

| Button | Action |
| :--- | :--- |
| `⌨ Keys` | Opens the phone keyboard and a row of special keys: sticky Ctrl, Alt, Shift and Win (tap one, then a key or letter), Esc, Tab, Enter, Backspace, Delete, arrows, Home/End, PgUp/PgDn, F5, F11, and shortcuts for Copy, Paste, Cut, Undo, Select all, Save, Alt+Tab, Show desktop and Start |
| `Touchpad` | The whole screen becomes a laptop touchpad: move with one finger, tap to click, long-press to right-click, long-press then move to drag, two fingers to scroll, two-finger tap to right-click |
| `Right-click` | Next tap right-clicks |
| `Drag` | Every swipe drags (no long-press needed) |
| `1.0x` / `Pan` | Step through zoom levels; Pan lets one finger move the zoomed view |
| `Paste to PC` | Sends your phone's clipboard to the PC and pastes it (Ctrl+V). If the browser blocks clipboard access, a box opens to type or paste into |
| `Copy from PC` | Copies the PC's clipboard (up to 10,000 characters) to your phone, or shows it in a box to copy |
| `Screen 1/2` | Shown only with more than one monitor: switches which screen you see and control |
| `⚙` | Max quality, frame rate (5–30 fps) and sharpness (960–1920 px wide). Remembered on this phone |
| `End` | Asks once, then ends the whole session (tunnel and server), not just the page |

The bar at the top shows the round-trip time to the PC, frames per second,
frame size and the current JPEG quality.

Typing: words typed with predictive keyboards (Gboard, SwiftKey, iOS) reach
the PC when the keyboard commits them, usually at the space or when you tap a
suggestion. Backspace works even when the phone keyboard reports keys as
"Unidentified".

Inside Telegram ("Open inside Telegram"), the viewer opens full height, a
downward drag no longer closes it, Telegram asks before closing it, and taps
give haptic feedback. The phone screen stays on while the viewer is open.

Desktop browsers also work: mouse move, click and wheel (Ctrl+wheel zooms),
and keyboard shortcuts with Ctrl/Alt/Win are forwarded.

---

## Configuration reference

All variables live in `~/.pdagent/config` (INI) or as environment variables.

| Variable | Default | Range | Purpose |
| :--- | :--- | :--- | :--- |
| `REMOTE_ENABLED` | `true` | bool | Master switch. When `false`, `/remote` replies with a "disabled" message and no tunnel is spawned. |
| `REMOTE_AI_TOOLS_ENABLED` | `true` | bool | When `false`, Gemini's natural-language shortcuts for starting/stopping remote are disabled. `/remote` still works. |
| `REMOTE_BIND_HOST` | `127.0.0.1` | host | Local bind for the aiohttp server. Leave as `127.0.0.1`; cloudflared is the only ingress. |
| `REMOTE_IDLE_TIMEOUT_SECS` | `900` | ≥ 60 | Auto-end after this many seconds with nobody viewing and no input. |
| `REMOTE_MAX_SESSION_SECS` | `14400` | ≥ 600 | Auto-end after this many seconds in total, even while the viewer is open. |
| `REMOTE_DEFAULT_FPS` | `10` | 2..30 | Initial capture rate. |
| `REMOTE_JPEG_QUALITY` | `60` | 30..85 | Initial JPEG quality. |
| `REMOTE_MAX_WIDTH` | `1280` | 640..1920 | Downscale wider screens to this width before JPEG encode. |
| `CLOUDFLARED_PATH` | `""` | path | Override PATH lookup when the binary is not on `PATH`. |
| `REMOTE_TUNNEL` (`[remote] tunnel`) | `quick` | `quick`, `cloudflare`, `tailscale`, `tailscale-private` | Which link the phone uses. Set it with `/remote setup`. |
| `REMOTE_PUBLIC_URL` (`[remote] public_url`) | `""` | `https://host` | The hostname of your Cloudflare tunnel. |
| `cloudflare_tunnel_token` (credentials file) | `""` | token | Your Cloudflare tunnel token. |
| `REMOTE_PORT` (`[remote] port`) | `0` | 1024..65535 | Local port; `0` picks a free one (8765 for a Cloudflare tunnel). |
| `TAILSCALE_PATH` (`[remote] tailscale_path`) | `""` | path | Where `tailscale.exe` is, when not on `PATH`. |
| `REMOTE_TAILSCALE_BACKUP` (`[remote] tailscale_backup`) | `true` | bool | Also give a private Tailscale link when the quick link is late or fails (only if Tailscale is set up on the PC). |
| `REMOTE_MENU_BUTTON` (`[remote] menu_button`) | `true` | bool | The Remote button next to the message box while a session runs. |
| `REMOTE_CAPTURE` (`[remote] capture`) | `mss` | `mss`, `dxcam` | `dxcam` uses Windows' faster Desktop Duplication (install `pocket-desk-agent[remote]`). |
| `REMOTE_UPLOAD_MAX_MB` (`[remote] upload_max_mb`) | `100` | 1..2048 | Largest file the viewer can add to the PC. |

Changes take effect on next bot start.

---

## Security model

| Layer | What it does |
| :--- | :--- |
| Telegram allowlist | Only `AUTHORIZED_USER_IDS` can even call `/remote`. `safe_command` enforces this before anything else runs. |
| One-time link + cookie | Two separate 256-bit secrets. The `?t=` link code works for one browser load (link-preview crawlers don't use it up) and is swapped for the httpOnly `pdremote` cookie, whose value never appears in a URL. Sending `/remote` again issues a fresh link for the same session. The bot sends links with previews turned off. |
| Cookie binding | `/ws/video` and `/ws/input` require the cookie to equal the session token. The query token only works once; sharing the URL **after** it has been opened does not share the session. |
| Fingerprint | On first hit, `(User-Agent, sha256(remote IP))` is recorded. It is only a note for the log: phones change network and address in the middle of a session, so the cookie decides, and a browser without it gets 401. |
| Input rate limit | The server caps pointer moves and scrolling at 200/sec per session and drops the rest. Clicks and keys are never dropped. |
| Bind host | aiohttp binds `127.0.0.1`. cloudflared is the single ingress. |
| Remote button by the chat box | Its address has no code. The page signs in with the launch data Telegram signs with the bot token for your user id (checked with HMAC, under 10 minutes old, usable once), then gets the same cookie. |
| Files | Only your approved folders, never the bot's own or other credential folders, and no programs or scripts. Changes need the viewer's own origin. Telegram's downloader gets a link for one file that works once, for two minutes. |
| Teardown | `/remote stop`, idle timeout, or bot shutdown close every WebSocket, stop the aiohttp runner, stop the tunnel, put the chat's menu button back, and delete all session state. Stale tokens 404 afterwards. |
| AI safety | Gemini can only **request** a session via an inline-keyboard confirmation. It never starts or stops one directly and never sees the raw token. |

What a leaked URL can NOT do:

- It cannot bypass `AUTHORIZED_USER_IDS` — they control `/remote` creation in the first place.
- After the first browser has opened it, the code is used up; a second opener gets "Not found".
- After `/remote stop` or idle timeout, the URL is gone.

---

## Resource profile

Measured on a mid-range Windows laptop at defaults (10 fps, JPEG q 60, 1280 px):

| State | CPU | RAM delta | Notes |
| :--- | :--- | :--- | :--- |
| `/remote` never invoked | ~0 % | 0 MB | All heavy libs (aiohttp, mss, xxhash, qrcode) are lazy-imported. |
| Session up, screen idle | ~1 % | ~45 MB | Frame-diff skip keeps emission near zero while the screen is static. |
| Session up, continuous activity | 6–9 % | ~60 MB | mss BitBlt + JPEG encode. |

Tuning knobs when resources are tight:

- Drop `REMOTE_DEFAULT_FPS` to 5 — still usable for light interaction.
- Drop `REMOTE_MAX_WIDTH` to 960.
- Drop `REMOTE_JPEG_QUALITY` to 45 for smaller frames on slow links.

---

## Troubleshooting

`/remote` checks each step before it sends the link: that `cloudflared` starts,
that the screen can be seen, that the link opens, and that this viewer answers
behind it. When one fails, the message names the step and what to do.

**The page is black**
- The page now says why: the PC is locked or its screen is off, a part of the
  bot is missing, the browser dropped the sign-in, or the network blocks the
  live connection. "live" at the top left means a picture has arrived.

**`cloudflared not found`**
- In Telegram, `/remote` offers to install it. The bot asks winget for the
  single-file package first, which needs no permission prompt at the PC.
- Or install with `winget install Cloudflare.cloudflared`, or download from
  <https://developers.cloudflare.com/cloudflare-one/connections/connect-networks/downloads/>.
- If it is installed but not on `PATH`, set `CLOUDFLARED_PATH` in
  `~/.pdagent/config`.

**`cloudflared` is there but doesn't start**
- The message says what Windows reported (blocked by Windows Security or an
  app control rule, damaged file). `/remote` offers to install a fresh copy.

**The PC has other Cloudflare tunnels**
- The quick link runs with its own empty settings file
  (`~/.pdagent/cloudflared-quick.yml`), because rules in
  `~/.cloudflared/config.yml` would otherwise replace the viewer and the phone
  would get an empty page. Your own settings aren't changed.

**"Your link isn't online yet"**
- Cloudflare starts the addresses of new quick links late at times: from a few
  minutes to about 20
  ([cloudflare/cloudflared#1835](https://github.com/cloudflare/cloudflared/issues/1835)).
  It isn't your PC, phone or cloudflared version.
- Leave the session running. The bot looks every few seconds and sends the link
  when it opens. Sending `/remote` again keeps the same link, because a new one
  starts the wait over. The session's time limits start when the link works.
- After 45 minutes without an address the bot stops and says so.
- A fixed link of your own (above) doesn't have this wait.

**"Cloudflare isn't giving your network another quick link" (error 429)**
- Your network asked for many quick links in a short time. Cloudflare can
  refuse new ones for an hour or more. Wait, then send `/remote` once.

**URL never arrives, or the PC never connects to it**
- Cloudflare's connection uses port 7844. The bot tries UDP first and then
  TCP (HTTP/2). Check the firewall, security program, VPN or company proxy.
- Test manually: `cloudflared tunnel --url http://127.0.0.1:8000 --no-autoupdate`
  — you should see a `trycloudflare.com` URL within a few seconds.

**Video shows but clicks/keys do nothing**
- `pyautogui` fail-safe: if the mouse ever hits a screen corner, it pauses.
  You will also see a yellow overlay in the viewer. Move the cursor away from
  the corner.
- Focus problems: clicks into an elevated (UAC) window or the Windows login
  screen are blocked by Windows — this is by design, not a bug.

**Session ends almost immediately**
- Check `REMOTE_IDLE_TIMEOUT_SECS`. If set very low (e.g. 60), brief pauses
  will end the session.

**High CPU**
- Drop FPS / max width / quality as described above.
- Confirm the frame-diff skip is working: leave the desktop static — CPU
  should fall to ~1 % within a second or two.

**Sharing the URL with someone else doesn't work**
- That is by design. The session binds to the first browser that opens it.
  Start a fresh `/remote` for a new recipient.

---

## Sound (optional)

Tap **Sound** in the viewer to hear the PC. It needs the optional add-on on
the PC: `pip install "pocket-desk-agent[remote]"` (or `pip install
soundcard`). The sound is sent as 24 kHz mono (about 24 KB/s) and only while
Sound is on.

---

## Known limitations

- Files are moved with the Files panel, not by drag and drop.
- Clipboard is copied on request with the Paste to PC / Copy from PC
  buttons (text only), not synced automatically.
- UAC prompts, the lock screen and apps running as administrator (when the
  bot isn't) will not receive clicks (OS security boundary). The viewer says
  so when it happens.
- Games with anti-cheat may refuse synthetic input.
- A single authorized user can have at most one active session at a time.

---

## How to disable

Set in `~/.pdagent/config`:

```ini
REMOTE_ENABLED = false
```

and restart the bot. `/remote` then replies with a "disabled" message and no
server or tunnel is ever spawned.

To disable only Gemini's natural-language shortcut (but keep `/remote`
working):

```ini
REMOTE_AI_TOOLS_ENABLED = false
```

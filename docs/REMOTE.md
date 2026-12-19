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
CLOUDFLARED_PATH = C:\tools\cloudflared\cloudflared.exe
```

---

## Quick start

1. In Telegram: `/remote`
2. Bot replies within 5–10 seconds with a message like:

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
| `REMOTE_IDLE_TIMEOUT_SECS` | `900` | ≥ 60 | Auto-end after this many seconds of no input. |
| `REMOTE_MAX_SESSION_SECS` | `14400` | ≥ 600 | Auto-end after this many seconds in total, even while the viewer is open. |
| `REMOTE_DEFAULT_FPS` | `10` | 2..30 | Initial capture rate. |
| `REMOTE_JPEG_QUALITY` | `60` | 30..85 | Initial JPEG quality. |
| `REMOTE_MAX_WIDTH` | `1280` | 640..1920 | Downscale wider screens to this width before JPEG encode. |
| `CLOUDFLARED_PATH` | `""` | path | Override PATH lookup when the binary is not on `PATH`. |

Changes take effect on next bot start.

---

## Security model

| Layer | What it does |
| :--- | :--- |
| Telegram allowlist | Only `AUTHORIZED_USER_IDS` can even call `/remote`. `safe_command` enforces this before anything else runs. |
| One-time link + cookie | Two separate 256-bit secrets. The `?t=` link code works for one browser load (link-preview crawlers don't use it up) and is swapped for the httpOnly `pdremote` cookie, whose value never appears in a URL. Sending `/remote` again issues a fresh link for the same session. The bot sends links with previews turned off. |
| Cookie binding | `/ws/video` and `/ws/input` require the cookie to equal the session token. The query token only works once; sharing the URL **after** it has been opened does not share the session. |
| Fingerprint | On first hit, `(User-Agent, sha256(remote IP))` is recorded. Later WS upgrades must match — a different phone or a second browser is rejected with 401. |
| Input rate limit | The server caps mouse/key events at 200/sec per session. Overflow is dropped. |
| Bind host | aiohttp binds `127.0.0.1`. cloudflared is the single ingress. |
| Teardown | `/stopremote`, idle timeout, or bot shutdown close both WebSockets, stop the aiohttp runner, kill cloudflared, and delete all session state. Stale tokens 404 afterwards. |
| AI safety | Gemini can only **request** a session via an inline-keyboard confirmation. It never starts or stops one directly and never sees the raw token. |

What a leaked URL can NOT do:

- It cannot bypass `AUTHORIZED_USER_IDS` — they control `/remote` creation in the first place.
- After the first browser has opened it, the token is tied to that phone; a second opener gets 401.
- After `/stopremote` or idle timeout, the URL is gone.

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

**`cloudflared not found`**
- Install with `winget install Cloudflare.cloudflared`, or download from
  <https://developers.cloudflare.com/cloudflare-one/connections/connect-networks/downloads/>.
- If it is installed but not on `PATH`, set `CLOUDFLARED_PATH` in
  `~/.pdagent/config`.

**URL never arrives / times out after 25 s**
- Cloudflared's outbound HTTPS is blocked. Check corporate firewalls and
  proxies.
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

## Known limitations (v1)

- Audio is not streamed.
- File drag-and-drop between phone and PC is not supported.
- Clipboard is copied on request with the Paste to PC / Copy from PC
  buttons (text only), not synced automatically.
- UAC prompts and the Windows login screen will not receive clicks (OS
  security boundary).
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

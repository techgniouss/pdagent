"""Draw assets/architecture-light.svg and assets/architecture-dark.svg.

The README shows one or the other with <picture>, following GitHub's light
or dark theme. Edit the boxes below and run: python scripts/make_architecture_svg.py
"""

from __future__ import annotations

from pathlib import Path
from xml.sax.saxutils import escape

W, H = 1280, 940
FONT = "-apple-system, 'Segoe UI', Inter, 'Helvetica Neue', Arial, sans-serif"

THEMES = {
    "light": {
        "bg": "#f6f8fa", "panel": "#ffffff", "panel2": "#f0f4f8", "line": "#d0d7de", "text": "#1f2328",
        "muted": "#59636e", "arrow": "#8c959f", "pc": "#eef2ff", "pcline": "#c7d2fe", "chip": "#f6f8fa",
    },
    "dark": {
        "bg": "#0d1117", "panel": "#161b22", "panel2": "#1c2330", "line": "#30363d", "text": "#e6edf3",
        "muted": "#9198a1", "arrow": "#6e7681", "pc": "#131a2b", "pcline": "#2e3a66", "chip": "#21262d",
    },
}
ACCENT = {
    "ai": "#8b5cf6", "agents": "#f97316", "pc": "#3b82f6", "remote": "#14b8a6",
    "sched": "#eab308", "data": "#94a3b8", "tg": "#229ed9", "ok": "#22c55e", "no": "#ef4444",
}

CARDS = [
    # (key, title, subtitle, lines, chips)
    ("ai", "AI chat and computer use", "ai_router: tried in your order",
     ["Asks before it clicks, types", "or changes anything."],
     ["Gemini", "NVIDIA", "OpenAI", "Claude", "OpenRouter", "Your own model"]),
    ("agents", "Coding agents", "integrations/",
     ["Codex  ·  app-server", "Claude Code  ·  Agent SDK", "Antigravity  ·  agy acp",
      "Desktop apps  ·  /appsend"],
     ["Approve / Decline", "never Always allow"]),
    ("pc", "PC control", "handlers/ + FileManager",
     ["Files, only in approved folders", "Apps and windows, click by text", "Screenshots, keys, clipboard",
      "PC health, settings, media, lock"], []),
    ("remote", "Remote desktop", "remote/: viewer server on 127.0.0.1",
     ["Only changed parts are sent", "Touch, keys, apps, window view", "Files both ways, optional sound",
      "One-time link, then a cookie"], []),
    ("sched", "Schedules and watchers", "scheduler: saved to disk",
     ["Run later or on repeat", "Watch the screen for text", "Saved commands and recipes",
      "Survive a restart"], []),
    ("data", "Kept on your PC", "~/.pdagent/",
     ["Settings and the bot log", "Keys in a private credentials file", "Agent threads and schedules",
      "Nothing in the cloud"], []),
]


def text(x, y, s, size=13, weight=400, fill="text", anchor="start", t=None, family=FONT, opacity=None):
    color = t[fill] if fill in t else fill
    op = f' opacity="{opacity}"' if opacity is not None else ""
    return (f'<text x="{x}" y="{y}" font-family="{family}" font-size="{size}" font-weight="{weight}" '
            f'fill="{color}" text-anchor="{anchor}"{op}>{escape(s)}</text>')


def rect(x, y, w, h, fill, stroke=None, r=12, sw=1, dash=None, opacity=None):
    st = f' stroke="{stroke}" stroke-width="{sw}"' if stroke else ""
    da = f' stroke-dasharray="{dash}"' if dash else ""
    op = f' fill-opacity="{opacity}"' if opacity is not None else ""
    return f'<rect x="{x}" y="{y}" width="{w}" height="{h}" rx="{r}" fill="{fill}"{st}{da}{op}/>'


def chip(x, y, label, color, t, w=None):
    w = w or (len(label) * 7 + 18)
    return (rect(x, y, w, 22, color, r=11, opacity=0.16) + rect(x, y, w, 22, "none", color, r=11, sw=1)
            + text(x + w / 2, y + 15, label, 11.5, 600, color, "middle", t)), w


def arrow(x1, y1, x2, y2, t, both=False, dash=None, color=None):
    c = color or t["arrow"]
    da = f' stroke-dasharray="{dash}"' if dash else ""
    start = ' marker-start="url(#head)"' if both else ""
    return (f'<line x1="{x1}" y1="{y1}" x2="{x2}" y2="{y2}" stroke="{c}" stroke-width="2"{da}'
            f' marker-end="url(#head)"{start}/>')


def badge(x, y, n, t):
    return (f'<circle cx="{x}" cy="{y}" r="11" fill="{ACCENT["tg"]}"/>'
            + text(x, y + 4.5, str(n), 12, 700, "#ffffff", "middle", t))


def card(x, y, w, h, key, title, sub, lines, chips, t):
    c = ACCENT[key]
    out = [rect(x, y, w, h, t["panel"], t["line"]), f'<rect x="{x}" y="{y}" width="{w}" height="5" rx="2" fill="{c}"/>',
           f'<circle cx="{x + 18}" cy="{y + 27}" r="5" fill="{c}"/>',
           text(x + 30, y + 32, title, 14.5, 700, "text", t=t), text(x + 16, y + 52, sub, 11.5, 400, "muted", t=t,
                                                                     family="ui-monospace, SFMono-Regular, Menlo, Consolas, monospace")]
    yy = y + 76
    for line in lines:
        out.append(f'<circle cx="{x + 19}" cy="{yy - 4}" r="2" fill="{t["muted"]}"/>')
        out.append(text(x + 28, yy, line, 12.5, 400, "text", t=t))
        yy += 20
    cx, cy = x + 16, yy + 2
    for label in chips:
        w = len(label) * 6.6 + 18
        if cx + w > x + 228 - 10:
            cx, cy = x + 16, cy + 28
        svg, used = chip(cx, cy, label, c, t, w)
        out.append(svg)
        cx += used + 6
    return "\n".join(out)


def build(theme: str) -> str:
    t = THEMES[theme]
    o = [f'<svg xmlns="http://www.w3.org/2000/svg" width="{W}" height="{H}" viewBox="0 0 {W} {H}" role="img" '
         f'aria-label="How Pocket Desk Agent works: your phone talks to the bot on your PC through Telegram; '
         f'the bot runs AI, coding agents with approval buttons, PC control, remote desktop and schedules.">',
         f'<defs><marker id="head" viewBox="0 0 10 10" refX="8.5" refY="5" markerWidth="7" markerHeight="7" '
         f'orient="auto-start-reverse"><path d="M0,0 L10,5 L0,10 z" fill="{t["arrow"]}"/></marker></defs>',
         rect(0, 0, W, H, t["bg"], r=18)]
    o.append(text(40, 58, "How Pocket Desk Agent works", 26, 800, "text", t=t))
    o.append(text(40, 84, "The bot runs on your PC and only connects out to Telegram: no open ports, no account, "
                          "only your Telegram user.", 14, 400, "muted", t=t))

    # Phone
    px, py, pw, ph = 36, 120, 222, 620
    o.append(rect(px, py, pw, ph, t["panel"], t["line"], r=30, sw=1.5))
    o.append(rect(px + pw / 2 - 30, py + 12, 60, 6, t["line"], r=3))
    o.append(text(px + pw / 2, py + 46, "Your phone", 16, 700, "text", "middle", t))
    o.append(text(px + pw / 2, py + 66, "Telegram app", 12, 400, "muted", "middle", t))

    def phone_card(y, h, title, lines, color):
        out = [rect(px + 14, y, pw - 28, h, t["panel2"], t["line"], r=14),
               text(px + 28, y + 24, title, 13.5, 700, color if color.startswith("#") else "text", t=t)]
        yy = y + 46
        for line in lines:
            out.append(text(px + 28, yy, line, 12, 400, "muted", t=t))
            yy += 18
        return "\n".join(out)

    o.append(phone_card(py + 86, 124, "Chat and buttons", ["Type a message for the AI,", "or tap /menu: every feature", "as buttons, with a Guide."], ACCENT["tg"]))
    o.append(phone_card(py + 226, 150, "An agent asks first", ["\"Codex wants to run:", "npm test\""], ACCENT["agents"]))
    s1, _ = chip(px + 28, py + 316, "Approve", ACCENT["ok"], t, 82)
    s2, _ = chip(px + 118, py + 316, "Decline", ACCENT["no"], t, 82)
    o.append(s1 + s2)
    o.append(text(px + 28, py + 360, "Your tap answers it on the PC.", 12, 400, "muted", t=t))
    o.append(phone_card(py + 440, 140, "Remote desktop", ["See and control the PC in", "the browser or inside", "Telegram (Mini App)."], ACCENT["remote"]))

    # Telegram relay
    tx, ty, tw, th = 300, 186, 128, 300
    o.append(rect(tx, ty, tw, th, ACCENT["tg"], r=18, opacity=0.12) + rect(tx, ty, tw, th, "none", ACCENT["tg"], r=18, sw=1.5))
    o.append(f'<circle cx="{tx + tw / 2}" cy="{ty + 48}" r="22" fill="{ACCENT["tg"]}"/>')
    o.append(f'<path d="M{tx + 57},{ty + 49} l22,-10 l-6,22 l-5,-7 l-6,3 l1,-6 z" fill="#ffffff"/>')
    o.append(text(tx + tw / 2, ty + 96, "Telegram", 16, 700, "text", "middle", t))
    for i, line in enumerate(["Bot API relays", "your messages", "and button taps"]):
        o.append(text(tx + tw / 2, ty + 124 + i * 19, line, 12, 400, "muted", "middle", t))
    o.append(text(tx + tw / 2, ty + 214, "No Premium", 12, 600, "text", "middle", t))
    o.append(text(tx + tw / 2, ty + 232, "needed", 12, 600, "text", "middle", t))

    # Arrows phone <-> Telegram, Telegram <-> PC
    o.append(arrow(px + pw + 2, py + 148, tx - 4, py + 148, t, both=True))
    o.append(arrow(px + pw + 2, py + 300, tx - 4, py + 300, t, both=True))
    o.append(badge(px + pw + 23, py + 132, 1, t))
    o.append(badge(px + pw + 23, py + 284, 4, t))

    # PC container
    cx, cy, cw, ch = 490, 120, 754, 620
    o.append(rect(cx, cy, cw, ch, t["pc"], t["pcline"], r=22, sw=1.5))
    o.append(text(cx + 22, cy + 34, "Your Windows PC", 16, 700, "text", t=t))
    o.append(text(cx + 172, cy + 34, "pdagent  ·  Python, python-telegram-bot", 12.5, 400, "muted", t=t))

    o.append(arrow(cx - 2, ty + 112, tx + tw + 4, ty + 112, t, both=True))
    o.append(text((tx + tw + cx) / 2, ty + 96, "polls", 11.5, 600, "muted", "middle", t))
    o.append(text((tx + tw + cx) / 2, ty + 82, "bot", 11.5, 600, "muted", "middle", t))
    o.append(badge((tx + tw + cx) / 2, ty + 140, 2, t))

    # Gate and menu bars
    gx, gw = cx + 20, cw - 40
    o.append(rect(gx, cy + 52, gw, 40, t["panel"], t["line"], r=10))
    o.append(f'<rect x="{gx}" y="{cy + 52}" width="5" height="40" rx="2" fill="{ACCENT["ok"]}"/>')
    o.append(text(gx + 18, cy + 77, "Gatekeeper (safe_command)", 13.5, 700, "text", t=t))
    o.append(text(gx + 214, cy + 77, "only your Telegram account  ·  rate limits  ·  errors reported back", 12.5, 400, "muted", t=t))
    o.append(rect(gx, cy + 100, gw, 40, t["panel"], t["line"], r=10))
    o.append(f'<rect x="{gx}" y="{cy + 100}" width="5" height="40" rx="2" fill="{ACCENT["tg"]}"/>')
    o.append(text(gx + 18, cy + 125, "Menu and commands", 13.5, 700, "text", t=t))
    o.append(text(gx + 214, cy + 125, "89 commands in command_map  ·  button menu  ·  Guide and tour", 12.5, 400, "muted", t=t))
    o.append(badge(gx + gw - 14, cy + 72, 3, t))

    # Cards grid
    cwid, chei, gap = 228, 212, 13
    for i, (key, title, sub, lines, chips) in enumerate(CARDS):
        col, row = i % 3, i // 3
        x = gx + col * (cwid + gap)
        y = cy + 158 + row * (chei + gap)
        o.append(card(x, y, cwid, chei, key, title, sub, lines, chips, t))

    # Remote path from phone to the remote card (row 2, col 1), dashed, below Telegram
    ry = py + 512
    o.append(arrow(px + pw + 2, ry, gx - 4, ry, t, both=True, dash="6 5", color=ACCENT["remote"]))
    o.append(text(px + pw + 18, ry - 30, "one-time link through", 11.5, 600, "muted", t=t))
    o.append(text(px + pw + 18, ry - 14, "Cloudflare or Tailscale", 11.5, 600, "muted", t=t))
    o.append(badge(px + pw + 23, ry + 20, 5, t))

    # Outside services strip
    oy = cy + ch + 18
    o.append(text(cx + 4, oy + 18, "Leaves the PC only for what you turn on:", 12.5, 600, "muted", t=t))
    x = cx + 262
    for label, key in (("your AI provider", "ai"), ("agent sign-ins", "agents"), ("Cloudflare or Tailscale", "remote")):
        svg, used = chip(x, oy + 3, label, ACCENT[key], t)
        o.append(svg)
        x += used + 8

    # Legend
    ly = H - 132
    o.append(rect(36, ly, W - 72, 108, t["panel"], t["line"], r=14))
    steps = [
        ("You type or tap", "in Telegram."),
        ("The bot fetches it,", "outbound only."),
        ("It checks it's you,", "then runs it."),
        ("Agents ask first:", "Approve or Decline."),
        ("Remote desktop runs", "over a one-time link."),
    ]
    colw = (W - 72) / 5
    for i, (first, second) in enumerate(steps):
        x = 36 + i * colw + 30
        o.append(badge(x, ly + 32, i + 1, t))
        o.append(text(x + 20, ly + 37, first, 13, 600, "text", t=t))
        o.append(text(x + 20, ly + 56, second, 12.5, 400, "muted", t=t))
    o.append(text(W / 2, ly + 92, "An unanswered approval counts as Decline after 15 minutes, and the bot never chooses \"Always allow\".",
                  12, 400, "muted", "middle", t))
    o.append("</svg>")
    return "\n".join(o)


if __name__ == "__main__":
    root = Path(__file__).resolve().parents[1]
    for theme in THEMES:
        (root / "assets" / f"architecture-{theme}.svg").write_text(build(theme), encoding="utf-8")
        print("wrote", f"assets/architecture-{theme}.svg")

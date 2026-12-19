"""Optional connections to coding agents and desktop-control tools.

Each module here talks to one external tool through its official interface
(Codex's app-server, the Claude Agent SDK, Claude Code's Remote Control, the
Antigravity ``agy`` CLI, DeskDive) and is only used when that tool is
installed. Nothing here installs anything.

Every approval an agent asks for is sent to Telegram with Approve and Decline
buttons (see :mod:`approvals`); nothing is approved without a tap.
"""

# The unlock helper

A small Windows program that lets `/remote` show a locked PC's screen and enter
the PIN there. It's optional and a program of its own: the bot works without it.

Windows lets only its own LocalSystem account near the lock screen, so this runs
as a Windows service with full rights. That's why it is as small as it can be
and does nothing else.

## What it does, and what it refuses

- It answers one local pipe. Only programs of the Windows user it was installed
  for, in the session at the PC's screen, may use it. Nobody over a network.
- It knows five requests: how it stands, a picture of the lock screen, wake the
  screen, enter a PIN, turn itself off.
- It asks Windows before every single key whether the PC is locked and the lock
  screen is in front. It does nothing at a permission question (UAC), on an
  unlocked PC, or while another user is at the screen.
- It counts a try before the first digit is typed, and stops after two wrong
  ones until the PC is unlocked. (Windows wants a phrase after three, and a
  restart after more.) The count is kept where only administrators can write.
- It takes PINs of digits only, 4 to 64. It never stores or logs one, wipes it
  after use, and keeps its memory out of Windows' error reports.
- It starts when the bot needs it and ends two minutes after the last request.
  After a wrong PIN it stays, to notice the unlock at the PC.
- Turned off from the phone, it can be turned on again only at the PC.

It can't help when Windows wants Ctrl+Alt+Delete before signing in, or when
nobody is signed in at all (after a restart).

## How it's built

| File | What it is |
|---|---|
| `src/protocol.rs` | The messages, and memory that wipes itself |
| `src/rules.rs` | When something may be done; no Windows in it |
| `src/service.rs` | The service: who asks, the rules, the count |
| `src/screen.rs` | Its copy on the lock screen: picture and keys |
| `src/session.rs` | Is the PC locked, whose session is it, starting the copy |
| `src/install.rs` | On the PC and off again |
| `src/bin/lock_test.rs` | A test for one PC: can it work there at all? |

The bot's side is `pocket_desk_agent/remote/unlock.py` (the pipe),
`remote/unlock_web.py` (who may enter a PIN in the viewer) and
`handlers/unlock_setup.py` (the Telegram pages). The numbers in `protocol.rs`
must stay the same as in `unlock.py`; a test compares them.

```
cargo test --lib                                     # the rules and messages, on any system
cargo clippy --target x86_64-pc-windows-msvc --all-targets
cargo build --release                                # on Windows
```

The "Unlock helper" check on GitHub builds it on Windows and tries both programs
on a real lock screen, with a password of digits in place of a PIN.

## The lock screen test

`pdagent-lock-test.exe` answers whether this Windows lets the helper work. Start
it, press Yes when Windows asks, then OK. It locks the PC, takes pictures of the
lock screen, types two digits and deletes them (a PIN has at least four, so that
is never a try), and removes itself. It takes about half a minute. Then unlock
the PC as always. The result is a folder beside the program.

## Publishing a build

1. Attach `pdagent-unlock.exe` from the check's result to a GitHub release.
2. Put its version, address and SHA-256 into `RELEASE` in
   `pocket_desk_agent/remote/unlock.py`. From then on the bot offers it.

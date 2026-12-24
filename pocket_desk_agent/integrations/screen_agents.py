"""Freefall and localdive (optional, external): screen agents run from Telegram.

Both are separate open-source programs the user installs themselves:

* Freefall (github.com/walidboulanouar/freefall, MIT): voice and screen agent;
  its planner is a ``vendor:model`` string, so it uses the same AI settings as
  the bot (OpenAI, Claude, OpenRouter, Gemini API key, Ollama, LM Studio, or a
  ChatGPT plan through the Codex CLI).
* localdive (github.com/EschatiaLabs/localdive, Apache-2.0): fully local, on
  Ollama, with model profiles from tiny to max.

How a run goes, for both:

1. The user taps Approve in Telegram for that exact task (``approvals.offer``).
2. The program starts in its own safe mode first if the user chose Preview
   (``--dry-run``), or for real (``--live`` / no flag).
3. A question the program asks on its command line (anything ending in
   ``[y/N]``, ``(yes/no)``, ``Continue?`` and the like) comes to Telegram as
   Approve / Decline buttons; the answer is typed back. No answer in time
   means no. The bot never passes a flag that skips the program's own
   questions (``--yolo``, ``--allow-risky``, ``--yes``).
4. Questions a program only shows on the PC screen stay on the PC.

Only one run at a time; ``stop`` ends the run this bot started.
"""

from __future__ import annotations

import asyncio
import codecs
import logging
import os
import re
import subprocess
import time
from dataclasses import dataclass, field
from typing import Awaitable, Callable, Optional

from pocket_desk_agent.config import Config
from pocket_desk_agent.integrations import tools

logger = logging.getLogger(__name__)

RUN_TIMEOUT_SECS = 15 * 60
_OUTPUT_LIMIT = 20000
_ANSI = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
# A line that waits for an answer: "... [y/N]", "(yes/no)", "Continue?", "Proceed?"...
_QUESTION = re.compile(
    r"(\[(?:y/n|Y/n|y/N|Y/N|yes/no)\]|\((?:y/n|yes/no)\)|\b(?:confirm|continue|proceed|allow|approve)\b[^\n]*\?)\s*:?\s*$",
    re.IGNORECASE,
)
_FORBIDDEN_FLAGS = {"--yolo", "--allow-risky", "--yes", "-y"}

AskFn = Callable[[str], Awaitable[bool]]


@dataclass
class Agent:
    key: str
    label: str
    exe_names: tuple[str, ...]
    windows_globs: tuple[str, ...] = ()
    install_hint: str = ""

    def executable(self) -> Optional[str]:
        for name in self.exe_names:
            found = tools.which(name)
            if found:
                return found
        if os.name == "nt":
            import glob

            for pattern in self.windows_globs:
                hits = sorted(glob.glob(os.path.expandvars(pattern)))
                if hits:
                    return hits[-1]
        return None


FREEFALL = Agent(
    key="freefall",
    label="Freefall",
    exe_names=("freefall",),
    windows_globs=(
        r"%LOCALAPPDATA%\Programs\Freefall\freefall.exe",
        r"%PROGRAMFILES%\Freefall\freefall.exe",
        r"%PROGRAMFILES%\Freefall\bin\freefall.exe",
    ),
    install_hint=(
        "Freefall isn't installed. It's an optional, separate program (github.com/walidboulanouar/freefall, MIT). "
        "On Windows it's a preview: download Freefall-windows-x64.msi from its GitHub releases, check it against "
        "SHA256SUMS, install it, then restart the bot. It uses the AI you set up with /aimodel."
    ),
)
LOCALDIVE = Agent(
    key="localdive",
    label="localdive",
    exe_names=("localdive",),
    install_hint=(
        "localdive isn't installed. It's an optional, separate program (github.com/EschatiaLabs/localdive, "
        "Apache-2.0) that controls the screen with models running on this PC through Ollama, with nothing sent "
        "online. Install it from its GitHub page, run: localdive setup, then restart the bot."
    ),
)
AGENTS = {FREEFALL.key: FREEFALL, LOCALDIVE.key: LOCALDIVE}


# ── Freefall's model, from the bot's own AI settings ───────────────────
def freefall_provider() -> tuple[str, dict[str, str], str]:
    """(``vendor:model``, extra environment, note) for Freefall's planner.

    FREEFALL_PROVIDER (e.g. ``chatgpt:`` for a ChatGPT plan through the Codex
    CLI, or ``anthropic:claude-sonnet-4-5``) wins; otherwise the first set-up
    provider in the bot's own order that Freefall can use. Keys go only into
    Freefall's own process environment, never to disk.
    """
    override = os.getenv("FREEFALL_PROVIDER", "").strip()
    env: dict[str, str] = {}
    keys = {
        "openai": ("OPENAI_API_KEY", Config.OPENAI_API_KEY),
        "anthropic": ("ANTHROPIC_API_KEY", Config.ANTHROPIC_API_KEY),
        "openrouter": ("OPENROUTER_API_KEY", Config.OPENROUTER_API_KEY),
        "gemini": ("GEMINI_API_KEY", Config.GOOGLE_API_KEY),
    }
    if override:
        vendor = override.split(":", 1)[0]
        if vendor in keys and keys[vendor][1]:
            env[keys[vendor][0]] = keys[vendor][1]
        return override, env, "from FREEFALL_PROVIDER"
    for provider in Config.AI_PROVIDER_ORDER:
        if provider in ("openai", "anthropic", "openrouter") and keys[provider][1]:
            model = getattr(Config, f"{provider.upper()}_MODEL")
            env[keys[provider][0]] = keys[provider][1]
            return f"{provider}:{model}", env, ""
        if provider == "gemini" and Config.GEMINI_AUTH_MODE == "apikey" and Config.GOOGLE_API_KEY:
            env["GEMINI_API_KEY"] = Config.GOOGLE_API_KEY
            return f"gemini:{Config.GEMINI_MODEL}", env, ""
        if provider == "local" and Config.LOCAL_AI_MODEL:
            url = Config.LOCAL_AI_BASE_URL.rstrip("/")
            if url.endswith(":11434/v1"):
                return f"ollama:{Config.LOCAL_AI_MODEL}", env, ""
            if url.endswith(":1234/v1"):
                return f"lmstudio:{Config.LOCAL_AI_MODEL}", env, ""
            return (
                f"openai-compatible:{Config.LOCAL_AI_MODEL}", env,
                "Freefall reads this server's address from its own config.toml ([base_urls] openai-compatible).",
            )
    return "", env, (
        "Freefall needs an AI it can use: an OpenAI, Claude or OpenRouter key, a Gemini API key or your own model "
        "(set them in /aimodel), or FREEFALL_PROVIDER=chatgpt: to use your ChatGPT plan through the Codex CLI."
    )


def build_argv(agent: Agent, task: str, preview: bool) -> tuple[list[str], dict[str, str], str]:
    """The command line for one run, its extra environment, and a note for the user."""
    exe = agent.executable()
    if not exe:
        raise FileNotFoundError(agent.install_hint)
    # A task that starts with "-" must never be read as an option.
    task = task.strip().lstrip("-").strip()
    if not task:
        raise ValueError("Say what it should do.")
    env: dict[str, str] = {}
    note = ""
    if agent is FREEFALL:
        provider, env, note = freefall_provider()
        if not provider:
            raise ValueError(note)
        args = ["run", "--dry-run" if preview else "--live", f"--text={task}", f"--provider={provider}"]
    else:
        args = ["do", task] + (["--dry-run"] if preview else [])
    if _FORBIDDEN_FLAGS & set(args):  # never skip the program's own questions
        raise ValueError("refused a flag that skips confirmations")
    return tools.checked_argv(exe, args), env, note


def clean(text: str) -> str:
    return _ANSI.sub("", text).replace("\r", "")


def waiting_question(buffer: str) -> Optional[str]:
    """The question at the end of the output, when the program is waiting for an answer.

    A program waiting for typed input leaves its prompt without a line break
    (``Continue? [y/N] ``). A question that ends its line is only text, so it
    is never answered: an answer it didn't read would sit there and answer a
    later question by itself.
    """
    tail = clean(buffer).rstrip(" \t")
    if not tail or tail.endswith("\n"):
        return None
    last = tail.splitlines()[-1].strip()
    if last and _QUESTION.search(last):
        return last[-400:]
    return None


@dataclass
class Run:
    agent: Agent
    process: asyncio.subprocess.Process
    started: float = field(default_factory=time.time)
    output: str = ""
    answered: int = 0


_current: Optional[Run] = None


def running() -> Optional[Run]:
    return _current if _current is not None and _current.process.returncode is None else None


async def run(agent: Agent, task: str, preview: bool, ask: AskFn) -> str:
    """Run one task to the end, relaying the program's own questions through ``ask``."""
    global _current
    argv, extra_env, _note = build_argv(agent, task, preview)
    env = tools.child_env(extra_env)
    process = await asyncio.create_subprocess_exec(
        *argv,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
        env=env,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    current = Run(agent=agent, process=process)
    _current = current
    asked_at = -1
    received = 0  # bytes read in all; the kept output has a limit, so its length stops growing
    decoder = codecs.getincrementaldecoder("utf-8")("replace")
    try:
        deadline = time.time() + RUN_TIMEOUT_SECS
        while True:
            if time.time() > deadline:
                await tools.end_process(process)
                current.output += "\n(stopped: it was still working after 15 minutes)"
                break
            try:
                chunk = await asyncio.wait_for(process.stdout.read(1024), timeout=1.0)
            except asyncio.TimeoutError:
                chunk = None
            if chunk == b"":
                break
            if chunk:
                received += len(chunk)
                current.output = (current.output + decoder.decode(chunk))[-_OUTPUT_LIMIT:]
                continue
            # No new output for a second: is it waiting on a question?
            question = waiting_question(current.output)
            if question and received != asked_at:
                asked_at = received
                waited_from = time.time()
                approved = await ask(question)
                deadline += time.time() - waited_from  # your time to decide doesn't count
                current.answered += 1
                # Read anything it printed meanwhile: if it moved on, the
                # question wasn't waiting for an answer, so none is typed.
                try:
                    extra = await asyncio.wait_for(process.stdout.read(1024), timeout=0.2)
                except asyncio.TimeoutError:
                    extra = b""
                if extra:
                    received += len(extra)
                    current.output = (current.output + decoder.decode(extra))[-_OUTPUT_LIMIT:]
                    continue
                if process.returncode is None and process.stdin is not None:
                    try:
                        process.stdin.write(b"y\n" if approved else b"n\n")
                        await process.stdin.drain()
                    except (BrokenPipeError, ConnectionResetError):
                        pass
        await process.wait()
    finally:
        if _current is current:
            _current = None
    text = clean(current.output).strip()
    if len(text) > 3000:
        text = "…" + text[-3000:]
    code = process.returncode
    return text or (f"{agent.label} finished." if code == 0 else f"{agent.label} stopped (exit code {code}).")


async def stop() -> str:
    current = running()
    if current is None:
        return "No screen-agent task from here is running."
    await tools.end_process(current.process)
    return f"{current.agent.label} stopped."


async def check(agent: Agent) -> str:
    """``doctor`` output, short."""
    exe = agent.executable()
    if not exe:
        return agent.install_hint
    try:
        process = await asyncio.create_subprocess_exec(
            exe, "doctor", stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), env=tools.child_env(),
        )
        out, _ = await asyncio.wait_for(process.communicate(), 60)
    except (OSError, asyncio.TimeoutError) as exc:
        return f"{agent.label} doctor didn't run: {exc.__class__.__name__}"
    text = clean(out.decode("utf-8", "replace")).strip()
    return text[-1500:] or f"{agent.label} doctor printed nothing."


# ── localdive profile for this PC ──────────────────────────────────────
PROFILES = (
    ("max", "qwen3.5:27b: needs a 24 GB graphics card"),
    ("balanced", "qwen3.5:4b: needs 16 GB of memory"),
    ("tiny", "qwen3.5:2b: runs on the processor with 8 GB"),
)


def gpu_memory_gb() -> float:
    """Largest NVIDIA graphics card memory, in GB (0 when there's none or nvidia-smi is missing)."""
    exe = tools.which("nvidia-smi")
    if not exe:
        return 0.0
    try:
        done = subprocess.run(
            [exe, "--query-gpu=memory.total", "--format=csv,noheader,nounits"], capture_output=True, text=True,
            timeout=15, stdin=subprocess.DEVNULL, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        values = [float(v) for v in done.stdout.split() if v.replace(".", "", 1).isdigit()]
        return max(values) / 1024 if values else 0.0
    except (OSError, subprocess.TimeoutExpired, ValueError):
        return 0.0


def recommended_profile(gpu_gb: float, ram_gb: float) -> str:
    """The largest localdive profile this PC can run (its own hardware guide)."""
    if gpu_gb >= 23:
        return "max"
    if ram_gb >= 15:
        return "balanced"
    return "tiny"


def ram_gb() -> float:
    import psutil

    return psutil.virtual_memory().total / (1024 ** 3)


async def config_path(agent: Agent = LOCALDIVE) -> Optional[str]:
    exe = agent.executable()
    if not exe:
        return None
    try:
        process = await asyncio.create_subprocess_exec(
            exe, "config", "path", stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            env=tools.child_env(),
        )
        out, _ = await asyncio.wait_for(process.communicate(), 30)
    except (OSError, asyncio.TimeoutError):
        return None
    lines = [line.strip().strip('"') for line in clean(out.decode("utf-8", "replace")).splitlines() if line.strip()]
    path = lines[-1] if lines else ""
    # Only a full path to a .toml file is used, so nothing else is ever written.
    if not path.lower().endswith(".toml") or not os.path.isabs(path):
        return None
    return path


def set_profile_in(path: str, profile: str) -> None:
    """Set localdive's top-level ``profile = "..."`` in its TOML file, leaving the rest as it is."""
    if profile not in {p for p, _ in PROFILES}:
        raise ValueError("Unknown profile")
    text = ""
    if os.path.exists(path):
        with open(path, encoding="utf-8") as handle:
            text = handle.read()
    lines = text.splitlines()
    first_table = next((i for i, line in enumerate(lines) if line.lstrip().startswith("[")), len(lines))
    for i in range(first_table):
        if re.match(r"\s*profile\s*=", lines[i]):
            lines[i] = f'profile = "{profile}"'
            break
    else:
        lines.insert(0, f'profile = "{profile}"')
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "w", encoding="utf-8") as handle:
        handle.write("\n".join(lines) + "\n")


async def pull_models(profile: str) -> str:
    """``localdive models pull <profile>``: downloads that profile's models through Ollama."""
    exe = LOCALDIVE.executable()
    if not exe:
        return LOCALDIVE.install_hint
    process = await asyncio.create_subprocess_exec(
        exe, "models", "pull", profile, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        env=tools.child_env(),
    )
    try:
        out, _ = await asyncio.wait_for(process.communicate(), 3 * 60 * 60)
    except asyncio.TimeoutError:
        await tools.end_process(process)
        return "The download was still going after 3 hours, so it was stopped."
    text = clean(out.decode("utf-8", "replace")).strip()
    ok = process.returncode == 0
    return ("✅ Models downloaded. " if ok else "❌ The download didn't finish. ") + (text[-600:] if text else "")

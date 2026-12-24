"""A small JSON-RPC client over a child process's stdin/stdout.

Used for Codex's ``codex app-server`` and for Antigravity's ``agy acp``
(Agent Client Protocol). Both send newline-delimited JSON, can call back
into the client (approval requests), and stream notifications.

The child is started with an argument list, never through a shell.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import subprocess
from typing import Any, Awaitable, Callable, Optional

from pocket_desk_agent.integrations import tools

logger = logging.getLogger(__name__)

NotificationHandler = Callable[[str, dict], None]
RequestHandler = Callable[[str, dict], Awaitable[Any]]

_STREAM_LIMIT = 32 * 1024 * 1024  # one line can carry a large diff or file


class RpcError(RuntimeError):
    def __init__(self, message: str, code: Optional[int] = None, data: Any = None):
        super().__init__(message)
        self.code = code
        self.data = data


class StdioJsonRpc:
    def __init__(
        self,
        argv: list[str],
        *,
        cwd: Optional[str] = None,
        with_jsonrpc_field: bool = True,
        on_notification: Optional[NotificationHandler] = None,
        on_request: Optional[RequestHandler] = None,
        on_exit: Optional[Callable[[str], None]] = None,
        name: str = "agent",
    ) -> None:
        self.argv = argv
        self.cwd = cwd
        self.with_jsonrpc_field = with_jsonrpc_field
        self.on_notification = on_notification
        self.on_request = on_request
        self.on_exit = on_exit
        self.name = name
        self.proc: Optional[asyncio.subprocess.Process] = None
        self._next_id = 1
        self._pending: dict[Any, asyncio.Future] = {}
        self._reader: Optional[asyncio.Task] = None
        self._stderr_reader: Optional[asyncio.Task] = None
        self._write_lock = asyncio.Lock()
        self._tasks: set[asyncio.Task] = set()
        self.stderr_tail: list[str] = []

    @property
    def running(self) -> bool:
        return self.proc is not None and self.proc.returncode is None

    async def start(self) -> None:
        kwargs: dict[str, Any] = {}
        if os.name == "nt":
            kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        self.proc = await asyncio.create_subprocess_exec(
            *self.argv,
            cwd=self.cwd,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            limit=_STREAM_LIMIT,
            env=tools.child_env(coding_agent=True),  # without the bot's own keys
            **kwargs,
        )
        self._reader = asyncio.create_task(self._read_loop())
        self._stderr_reader = asyncio.create_task(self._read_stderr())

    async def close(self) -> None:
        proc = self.proc
        if proc is None:
            return
        try:
            await tools.end_process(proc)
        except Exception as exc:
            logger.debug("%s: could not end it: %s", self.name, exc)
        for task in (self._reader, self._stderr_reader):
            if task:
                task.cancel()
        self._fail_pending(RpcError(f"{self.name} stopped"))

    def _fail_pending(self, error: Exception) -> None:
        for future in self._pending.values():
            if not future.done():
                future.set_exception(error)
        self._pending.clear()

    async def _write(self, message: dict) -> None:
        if not self.running or self.proc is None or self.proc.stdin is None:
            raise RpcError(f"{self.name} is not running")
        if self.with_jsonrpc_field:
            message = {"jsonrpc": "2.0", **message}
        data = (json.dumps(message, ensure_ascii=False) + "\n").encode("utf-8")
        async with self._write_lock:
            self.proc.stdin.write(data)
            await self.proc.stdin.drain()

    async def request(self, method: str, params: Optional[dict] = None, timeout: Optional[float] = 120) -> Any:
        request_id = self._next_id
        self._next_id += 1
        future = asyncio.get_running_loop().create_future()
        self._pending[request_id] = future
        try:
            await self._write({"id": request_id, "method": method, "params": params or {}})
            if timeout is None:
                return await future
            return await asyncio.wait_for(future, timeout)
        finally:
            self._pending.pop(request_id, None)

    async def notify(self, method: str, params: Optional[dict] = None) -> None:
        message: dict[str, Any] = {"method": method}
        if params is not None:
            message["params"] = params
        await self._write(message)

    async def _respond(self, request_id: Any, method: str, params: dict) -> None:
        try:
            if self.on_request is None:
                raise RpcError(f"Unsupported request {method}", code=-32601)
            result = await self.on_request(method, params)
            await self._write({"id": request_id, "result": result})
        except RpcError as exc:
            await self._safe_write({"id": request_id, "error": {"code": exc.code or -32603, "message": str(exc)}})
        except Exception as exc:
            logger.exception("%s: handling %s failed", self.name, method)
            await self._safe_write({"id": request_id, "error": {"code": -32603, "message": str(exc)}})

    async def _safe_write(self, message: dict) -> None:
        try:
            await self._write(message)
        except Exception:
            pass

    def dispatch(self, message: dict) -> None:
        """Route one decoded message (public for tests)."""
        if "method" in message and "id" in message:
            # Answered in its own task: an approval can wait minutes for a tap,
            # and other messages (text, the interrupt reply) must keep flowing.
            task = asyncio.get_running_loop().create_task(
                self._respond(message["id"], str(message["method"]), message.get("params") or {})
            )
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)
        elif "method" in message:
            if self.on_notification is not None:
                try:
                    self.on_notification(str(message["method"]), message.get("params") or {})
                except Exception:
                    logger.exception("%s: notification handler failed", self.name)
        elif "id" in message:
            future = self._pending.get(message["id"])
            if future is None or future.done():
                return
            if "error" in message and message["error"]:
                error = message["error"] or {}
                future.set_exception(RpcError(str(error.get("message", "error")), error.get("code"), error.get("data")))
            else:
                future.set_result(message.get("result"))

    async def _read_loop(self) -> None:
        assert self.proc is not None and self.proc.stdout is not None
        try:
            while True:
                line = await self.proc.stdout.readline()
                if not line:
                    break
                try:
                    message = json.loads(line)
                except ValueError:
                    logger.debug("%s: non-JSON line: %r", self.name, line[:200])
                    continue
                if isinstance(message, dict):
                    self.dispatch(message)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("%s: reader stopped: %s", self.name, exc)
        finally:
            tail = " | ".join(self.stderr_tail[-3:])
            reason = f"{self.name} exited" + (f": {tail}" if tail else "")
            self._fail_pending(RpcError(reason))
            if self.on_exit is not None:
                try:
                    self.on_exit(reason)
                except Exception:
                    logger.exception("%s: exit handler failed", self.name)

    async def _read_stderr(self) -> None:
        assert self.proc is not None and self.proc.stderr is not None
        try:
            while True:
                line = await self.proc.stderr.readline()
                if not line:
                    break
                text = line.decode("utf-8", "replace").rstrip()
                if text:
                    self.stderr_tail.append(text[:300])
                    del self.stderr_tail[:-20]
                    logger.debug("%s stderr: %s", self.name, text[:300])
        except asyncio.CancelledError:
            raise
        except Exception:
            pass

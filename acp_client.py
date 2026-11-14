"""Antigravity CLI ACP (Agent Client Protocol) 常驻客户端与会话池管理。"""

from __future__ import annotations

import asyncio
import hashlib
import json
from collections.abc import AsyncGenerator
from dataclasses import dataclass, field
from typing import Any

from astrbot.api import logger

from .runtime import (
    ACTIVE_PROCS,
    DEFAULT_MODELS,
    build_agy_env,
    get_antigravity_settings,
    get_plugin_data_dir,
    resolve_agy_binary,
    sync_sandbox_settings,
)


@dataclass
class CachedSession:
    """缓存的 ACP 会话状态，用于跳过重复建连并增量发送消息。"""

    acp_session_id: str
    model_id: str
    system_hash: str
    first_msg_sig: str
    last_ctx_len: int
    tools_sig: str = ""
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)


class AcpClientManager:
    """管理单个常驻 `agy acp --stdio` 进程与多会话复用的异步客户端。"""

    def __init__(self) -> None:
        self._proc: asyncio.subprocess.Process | None = None
        self._reader_task: asyncio.Task[None] | None = None
        self._stderr_task: asyncio.Task[None] | None = None
        self._start_lock = asyncio.Lock()
        self._write_lock = asyncio.Lock()
        self._req_counter = 0
        self._pending: dict[str, asyncio.Future[dict[str, Any]]] = {}
        self._turn_queues: dict[str, asyncio.Queue[dict[str, Any]]] = {}
        self._turn_denied: dict[str, list[str]] = {}
        self._sessions: dict[str, CachedSession] = {}
        self._idle_session_id: str | None = None
        self._available_models: list[str] = []
        self._active_proxy: str = ""

    def is_running(self) -> bool:
        """检查底层 `agy acp` 常驻进程是否仍在运行。

        Returns:
            进程存在且未退出时返回 True。
        """
        return self._proc is not None and self._proc.returncode is None

    async def ensure_started(self, proxy_override: str = "") -> None:
        """确保 `agy acp` 常驻进程已启动并完成初始化握手。

        Args:
            proxy_override: 当前 Provider 配置的代理地址。

        Raises:
            RuntimeError: 当启动或 `initialize` 握手失败时抛出。
        """
        desired_proxy = proxy_override.strip() or str(
            get_antigravity_settings().get("proxy", "http://mihomo:7890")
        ).strip()

        async with self._start_lock:
            if self.is_running() and desired_proxy == self._active_proxy:
                return

            if self.is_running():
                logger.info("[Antigravity][ACP] 代理配置变更，重启常驻进程。")
                await self._shutdown_unlocked()

            sync_sandbox_settings()
            agy_bin = resolve_agy_binary()
            sandbox_dir = get_plugin_data_dir() / "sandbox"
            env = build_agy_env(desired_proxy)
            cfg = get_antigravity_settings()

            cmd = [
                str(agy_bin),
                "acp",
                "--stdio",
                "--disable-telemetry",
                "--include-default-customizations=false",
            ]
            if cfg.get("enable_sandbox_flag", True):
                cmd.append("--sandbox")

            proc = await asyncio.create_subprocess_exec(
                *cmd,
                cwd=str(sandbox_dir),
                env=env,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                limit=10 * 1024 * 1024,
            )
            self._proc = proc
            self._active_proxy = desired_proxy
            ACTIVE_PROCS.add(proc)

            self._reader_task = asyncio.create_task(self._read_loop(proc))
            self._stderr_task = asyncio.create_task(self._drain_stderr(proc))

            try:
                await asyncio.wait_for(
                    self._send_request(
                        "initialize",
                        {
                            "protocolVersion": 1,
                            "clientCapabilities": {
                                "fs": {"readTextFile": False, "writeTextFile": False},
                                "terminal": False,
                            },
                            "clientInfo": {"name": "astrbot-antigravity", "version": "0.2.0"},
                        },
                    ),
                    timeout=20.0,
                )
            except Exception:
                await self._shutdown_unlocked()
                raise

            logger.info("[Antigravity][ACP] 常驻服务已就绪 (proxy=%s)", desired_proxy or "direct")

    async def prewarm(self, proxy_override: str = "") -> None:
        """在后台预热 `agy acp` 进程并预先创建一个空闲会话，消除首轮延迟。

        Args:
            proxy_override: 可选代理地址覆盖。
        """
        try:
            await self.ensure_started(proxy_override)
            if not self._idle_session_id:
                self._idle_session_id = await self._create_acp_session()
                logger.debug("[Antigravity][ACP] 预热空闲会话完成: %s", self._idle_session_id)
        except Exception as exc:
            logger.warning("[Antigravity][ACP] 后台预热失败（不影响后续按需启动）: %s", exc)

    async def _create_acp_session(self) -> str:
        """向 ACP 服务端申请一个新会话并更新可用模型缓存。"""
        sandbox_dir = get_plugin_data_dir() / "sandbox"
        res = await asyncio.wait_for(
            self._send_request(
                "session/new",
                {"cwd": str(sandbox_dir), "mcpServers": []},
            ),
            timeout=25.0,
        )
        models_info = (res.get("models") or {}).get("availableModels") or []
        parsed_models = [
            str(m["modelId"])
            for m in models_info
            if isinstance(m, dict) and m.get("modelId")
        ]
        if parsed_models:
            self._available_models = parsed_models
        sid = str(res.get("sessionId") or "")
        if not sid:
            raise RuntimeError(f"ACP session/new 未返回 sessionId: {res}")
        return sid

    async def get_models(self, proxy_override: str = "") -> list[str]:
        """获取 ACP 服务端报告的可用模型列表。

        Args:
            proxy_override: 可选代理地址。

        Returns:
            可用模型 ID 列表。
        """
        try:
            await self.ensure_started(proxy_override)
            if not self._available_models and not self._idle_session_id:
                self._idle_session_id = await self._create_acp_session()
            return list(self._available_models) or list(DEFAULT_MODELS)
        except Exception as exc:
            logger.warning("[Antigravity][ACP] 获取模型列表失败，使用默认列表: %s", exc)
            return list(DEFAULT_MODELS)

    async def _send_request(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        """发送 JSON-RPC 2.0 请求并等待响应结果。"""
        if not self.is_running() or self._proc is None or self._proc.stdin is None:
            raise RuntimeError("ACP 常驻进程未运行")

        self._req_counter += 1
        req_id = str(self._req_counter)
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[dict[str, Any]] = loop.create_future()
        self._pending[req_id] = fut

        payload = json.dumps(
            {"jsonrpc": "2.0", "id": req_id, "method": method, "params": params},
            ensure_ascii=False,
        )
        try:
            async with self._write_lock:
                self._proc.stdin.write((payload + "\n").encode("utf-8"))
                await self._proc.stdin.drain()
            return await fut
        finally:
            self._pending.pop(req_id, None)

    async def _send_response(
        self, req_id: Any, result: dict[str, Any] | None = None, error: dict[str, Any] | None = None
    ) -> None:
        """回复由 ACP 服务端主动发起的 JSON-RPC 请求（如权限确认）。"""
        if not self.is_running() or self._proc is None or self._proc.stdin is None:
            return
        body: dict[str, Any] = {"jsonrpc": "2.0", "id": req_id}
        if error is not None:
            body["error"] = error
        else:
            body["result"] = result or {}
        raw = json.dumps(body, ensure_ascii=False)
        async with self._write_lock:
            self._proc.stdin.write((raw + "\n").encode("utf-8"))
            await self._proc.stdin.drain()

    async def _handle_permission_request(self, req_id: Any, params: dict[str, Any]) -> None:
        """处理 ACP 工具权限请求：仅当开启联网搜索时放行 `search_web` / `read_url_content`。"""
        sid = str(params.get("sessionId") or "")
        tool_call = params.get("toolCall") or {}
        tool_id = str(tool_call.get("name") or "").lower()
        kind = str(tool_call.get("kind") or "").lower()
        display_name = str(tool_call.get("title") or tool_call.get("name") or "未知操作")

        allow_web = bool(get_antigravity_settings().get("allow_web_search", True))
        allowed = allow_web and (
            tool_id in ("search_web", "read_url_content")
            or (
                kind == "fetch"
                and "browser" not in tool_id
                and "download" not in tool_id
            )
        )

        if not allowed:
            logger.warning("[Antigravity][ACP] 纯聊天模式已拒绝工具调用: %s (%s)", display_name, tool_id)
            if sid in self._turn_denied:
                self._turn_denied[sid].append(display_name)

        options = params.get("options") or []
        chosen_id = "allow" if allowed else "deny"
        target_kinds = ("allow_once", "allow") if allowed else ("reject_once", "deny")
        for opt in options:
            if isinstance(opt, dict) and opt.get("kind") in target_kinds and opt.get("optionId"):
                chosen_id = str(opt["optionId"])
                break
        await self._send_response(
            req_id,
            result={"outcome": {"outcome": "selected", "optionId": chosen_id}},
        )

    async def _read_loop(self, proc: asyncio.subprocess.Process) -> None:
        """持续读取 ACP stdout JSON-RPC 消息并路由到对应请求或流式队列。"""
        assert proc.stdout is not None
        try:
            while True:
                raw_line = await proc.stdout.readline()
                if not raw_line:
                    break
                line = raw_line.decode("utf-8", errors="replace").strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                except json.JSONDecodeError:
                    logger.debug("[Antigravity][ACP] 忽略非 JSON 行: %s", line[:200])
                    continue

                method = msg.get("method")
                msg_id = msg.get("id")

                # 服务端发起的请求（带 method 和 id）
                if method and msg_id is not None:
                    if method == "session/request_permission":
                        asyncio.create_task(
                            self._handle_permission_request(msg_id, msg.get("params") or {})
                        )
                    else:
                        await self._send_response(msg_id, result={})
                    continue

                # 服务端推送的流式通知
                if method == "session/update":
                    params = msg.get("params") or {}
                    sid = str(params.get("sessionId") or "")
                    q = self._turn_queues.get(sid)
                    if q is not None:
                        await q.put(params.get("update") or {})
                    continue

                # 对客户端请求的响应
                if msg_id is not None:
                    fut = self._pending.get(str(msg_id))
                    if fut is not None and not fut.done():
                        if "error" in msg:
                            fut.set_exception(RuntimeError(str(msg["error"])))
                        else:
                            fut.set_result(msg.get("result") or {})
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("[Antigravity][ACP] 读取循环异常退出: %s", exc)
        finally:
            err = RuntimeError("ACP 常驻进程连接已断开")
            for fut in list(self._pending.values()):
                if not fut.done():
                    fut.set_exception(err)
            for q in list(self._turn_queues.values()):
                await q.put({"sessionUpdate": "_acp_eof"})

    async def _drain_stderr(self, proc: asyncio.subprocess.Process) -> None:
        """消费 ACP 子进程 stderr 输出，避免管道缓冲区写满阻塞。"""
        if proc.stderr is None:
            return
        try:
            while True:
                line = await proc.stderr.readline()
                if not line:
                    break
                text = line.decode("utf-8", errors="replace").strip()
                if text:
                    logger.debug("[Antigravity][ACP][stderr] %s", text)
        except asyncio.CancelledError:
            raise
        except Exception:
            pass

    async def _acquire_session(
        self,
        cache_key: str,
        model_id: str,
        system_prompt: str,
        first_msg_sig: str,
        ctx_len: int,
    ) -> tuple[CachedSession, bool]:
        """获取可复用的 ACP 会话；若检测到重置或切换则创建新会话。

        Returns:
            `(CachedSession, is_new_session)` 元组。
        """
        sys_hash = hashlib.sha1(system_prompt.encode("utf-8")).hexdigest()[:12]
        cached = self._sessions.get(cache_key)

        can_reuse = (
            cached is not None
            and ctx_len > 0
            and cached.system_hash == sys_hash
            and cached.first_msg_sig == first_msg_sig
            and ctx_len >= cached.last_ctx_len
        )
        if can_reuse and cached is not None:
            if cached.model_id != model_id:
                await asyncio.wait_for(
                    self._send_request(
                        "session/set_model",
                        {"sessionId": cached.acp_session_id, "modelId": model_id},
                    ),
                    timeout=10.0,
                )
                cached.model_id = model_id
            return cached, False

        # 旧会话已重置或切人格，顺手关闭释放
        if cached is not None:
            self._sessions.pop(cache_key, None)
            try:
                await asyncio.wait_for(
                    self._send_request("session/close", {"sessionId": cached.acp_session_id}),
                    timeout=5.0,
                )
            except Exception:
                pass

        # 优先消费预热好的空闲会话，消除 3.5s 建连等待
        sid = self._idle_session_id
        self._idle_session_id = None
        if not sid:
            sid = await self._create_acp_session()

        await asyncio.wait_for(
            self._send_request(
                "session/set_model",
                {"sessionId": sid, "modelId": model_id},
            ),
            timeout=10.0,
        )

        new_cached = CachedSession(
            acp_session_id=sid,
            model_id=model_id,
            system_hash=sys_hash,
            first_msg_sig=first_msg_sig,
            last_ctx_len=ctx_len,
        )
        self._sessions[cache_key] = new_cached

        # 异步补充下一个空闲预热会话，供下一次 /reset 或新会话秒用
        asyncio.create_task(self._replenish_idle_session())
        return new_cached, True

    async def _replenish_idle_session(self) -> None:
        """在后台补充一个空闲预热会话。"""
        try:
            if self.is_running() and not self._idle_session_id:
                self._idle_session_id = await self._create_acp_session()
        except Exception:
            pass

    async def stream_prompt(
        self,
        *,
        cache_key: str,
        model_id: str,
        system_prompt: str,
        first_msg_sig: str,
        ctx_len: int,
        tools_sig: str,
        prompt_blocks_new: list[dict[str, Any]],
        prompt_blocks_reuse_with_tools: list[dict[str, Any]],
        prompt_blocks_reuse: list[dict[str, Any]],
        proxy_override: str,
        timeout_s: float,
    ) -> AsyncGenerator[dict[str, Any], None]:
        """执行一次 ACP `session/prompt` 调用并实时产出流式事件与最终用量。"""
        await self.ensure_started(proxy_override)
        cached, is_new = await self._acquire_session(
            cache_key=cache_key,
            model_id=model_id,
            system_prompt=system_prompt,
            first_msg_sig=first_msg_sig,
            ctx_len=ctx_len,
        )

        async with cached.lock:
            sid = cached.acp_session_id
            q: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
            self._turn_queues[sid] = q
            self._turn_denied[sid] = []
            if is_new:
                blocks = prompt_blocks_new
            elif tools_sig != cached.tools_sig:
                blocks = prompt_blocks_reuse_with_tools
            else:
                blocks = prompt_blocks_reuse
            prompt_task = asyncio.create_task(
                self._send_request(
                    "session/prompt",
                    {"sessionId": sid, "prompt": blocks},
                )
            )

            loop = asyncio.get_running_loop()
            deadline = loop.time() + timeout_s
            try:
                while not prompt_task.done():
                    remaining = deadline - loop.time()
                    if remaining <= 0:
                        raise TimeoutError(f"Antigravity ACP 执行超时（>{timeout_s}s）")
                    get_task = asyncio.create_task(q.get())
                    done, _ = await asyncio.wait(
                        {prompt_task, get_task},
                        timeout=remaining,
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                    if not done:
                        get_task.cancel()
                        raise TimeoutError(f"Antigravity ACP 执行超时（>{timeout_s}s）")
                    if get_task in done:
                        upd = get_task.result()
                        if upd.get("sessionUpdate") == "_acp_eof":
                            break
                        yield {"type": "update", "update": upd}
                    else:
                        get_task.cancel()

                # 清空队列中残留的增量通知
                while not q.empty():
                    upd = q.get_nowait()
                    if upd.get("sessionUpdate") != "_acp_eof":
                        yield {"type": "update", "update": upd}

                res = await prompt_task
                # 记录本次完成后的上下文长度与工具签名
                cached.last_ctx_len = ctx_len
                cached.tools_sig = tools_sig
                yield {
                    "type": "result",
                    "result": res,
                    "denied": list(self._turn_denied.get(sid) or []),
                }
            except Exception:
                prompt_task.cancel()
                # 若是会话本身失效则移除缓存，避免下次继续复用坏会话
                self._sessions.pop(cache_key, None)
                raise
            finally:
                self._turn_queues.pop(sid, None)
                self._turn_denied.pop(sid, None)

    async def _shutdown_unlocked(self) -> None:
        """关闭当前 ACP 常驻进程与后台任务（需在 `_start_lock` 或停用阶段调用）。"""
        for task in (self._reader_task, self._stderr_task):
            if task is not None and not task.done():
                task.cancel()
        self._reader_task = None
        self._stderr_task = None

        proc = self._proc
        self._proc = None
        self._sessions.clear()
        self._idle_session_id = None

        if proc is not None:
            ACTIVE_PROCS.discard(proc)
            if proc.returncode is None:
                try:
                    if proc.stdin is not None:
                        proc.stdin.close()
                except Exception:
                    pass
                try:
                    proc.terminate()
                    await asyncio.wait_for(proc.wait(), timeout=3.0)
                except Exception:
                    try:
                        proc.kill()
                        await proc.wait()
                    except Exception:
                        pass

    async def shutdown(self) -> None:
        """优雅关闭 ACP 常驻进程与所有缓存会话。"""
        async with self._start_lock:
            await self._shutdown_unlocked()


ACP_MANAGER = AcpClientManager()

"""Antigravity CLI AstrBot 插件入口。"""

from __future__ import annotations

import asyncio
import time
from typing import Any

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.star import Context, Star, register

from .acp_client import ACP_MANAGER
from .runtime import (
    PLUGIN_CONFIG,
    PLUGIN_NAME,
    get_antigravity_settings,
    resolve_agy_binary,
    sync_sandbox_settings,
    terminate_active_processes,
)

# 确保插件加载时立即向 AstrBot 注册 antigravity_cli 提供商适配器
adapter: Any = None
try:
    from . import adapter  # noqa: F401
except Exception as exc:
    logger.warning("[Antigravity] 导入 Provider 适配器失败: %s", exc)


@register(
    PLUGIN_NAME,
    "mmdong",
    "将 Google Antigravity CLI (agy) 注册为 AstrBot 纯聊天对话模型提供商",
    "0.4.6",
)
class AntigravityPlugin(Star):
    """管理 Antigravity CLI 常驻 ACP 服务、沙箱策略与诊断指令。"""

    def __init__(
        self,
        context: Context,
        config: dict[str, Any] | None = None,
    ) -> None:
        """初始化插件并同步运行时配置。

        Args:
            context: AstrBot 插件上下文。
            config: 插件配置字典。
        """
        super().__init__(context)
        PLUGIN_CONFIG.clear()
        if config:
            PLUGIN_CONFIG.update(config)
        self._prewarm_task: asyncio.Task[None] | None = None

    async def initialize(self) -> None:
        """插件初始化：生成纯聊天权限配置、热刷新已加载 Provider 实例并预热 ACP。"""
        settings_path = sync_sandbox_settings()
        # 若插件是在 AstrBot 运行期间热重载，自动刷新或补载 antigravity_cli Provider 实例
        pm = getattr(self.context, "provider_manager", None)
        if pm is not None and adapter is not None:
            inst_map = getattr(pm, "inst_map", None)
            get_merged = getattr(pm, "get_merged_provider_config", None)
            target_configs: dict[str, dict[str, Any]] = {}

            for raw_cfg in list(getattr(pm, "providers_config", []) or []):
                if not isinstance(raw_cfg, dict):
                    continue
                merged_cfg = get_merged(raw_cfg) if callable(get_merged) else raw_cfg
                if (
                    isinstance(merged_cfg, dict)
                    and merged_cfg.get("enable", False)
                    and merged_cfg.get("type") == "antigravity_cli"
                ):
                    pid = str(merged_cfg.get("id") or "")
                    existing = inst_map.get(pid) if isinstance(inst_map, dict) else None
                    if (
                        existing is None
                        or type(existing) is not adapter.ProviderAntigravityCLI
                    ):
                        cfg_copy = dict(raw_cfg)
                        cfg_copy.setdefault(
                            "enable", bool(merged_cfg.get("enable", False))
                        )
                        if pid:
                            target_configs[pid] = cfg_copy

            for inst in list(getattr(pm, "provider_insts", []) or []):
                cfg = getattr(inst, "provider_config", None)
                if (
                    isinstance(cfg, dict)
                    and cfg.get("type") == "antigravity_cli"
                    and type(inst) is not adapter.ProviderAntigravityCLI
                ):
                    pid = str(cfg.get("id") or "")
                    if pid and pid not in target_configs:
                        raw_cfg = pm.get_provider_config_by_id(
                            pid, merged=False
                        ) or dict(cfg)
                        target_configs[pid] = raw_cfg

            for pid, raw_cfg in target_configs.items():
                try:
                    await pm.reload(raw_cfg)
                    logger.info(
                        "[Antigravity] 已热刷新 Provider 实例: %s",
                        pid,
                    )
                except Exception as exc:
                    logger.warning("[Antigravity] 热刷新 Provider 实例失败: %s", exc)
        try:
            agy_bin = resolve_agy_binary()
            logger.info(
                "[Antigravity] 插件已就绪: bin=%s settings=%s",
                agy_bin,
                settings_path,
            )
            self._prewarm_task = asyncio.create_task(ACP_MANAGER.prewarm())
        except FileNotFoundError as exc:
            logger.warning("[Antigravity] 初始化警告: %s", exc)

    async def terminate(self) -> None:
        """插件卸载或重载时优雅关闭常驻 ACP 进程与活跃子进程。"""
        if self._prewarm_task is not None and not self._prewarm_task.done():
            self._prewarm_task.cancel()
        await ACP_MANAGER.shutdown()
        await terminate_active_processes()
        logger.info("[Antigravity] 插件已停用，ACP 常驻服务及活跃子进程已清理。")

    @filter.command("agy")
    async def agy_command(
        self,
        event: AstrMessageEvent,
        action: str = "status",
        target_model: str = "",
    ) -> Any:
        """诊断与查看 Antigravity CLI 状态：`/agy [status|models|test]`。

        Args:
            event: 当前消息事件。
            action: 子命令（`status`、`models` 或 `test`）。
            target_model: 额外参数（如测试时指定模型名）。
        """
        action = action.lower().strip()
        cfg = get_antigravity_settings()

        if action == "models":
            models = await ACP_MANAGER.get_models(
                str(cfg.get("proxy", "http://mihomo:7890"))
            )
            yield event.plain_result(
                "🤖 Antigravity CLI 可用模型：\n" + "\n".join(f"• {m}" for m in models)
            )
            return

        if action == "test":
            if adapter is None:
                yield event.plain_result("❌ Antigravity Provider 适配器未加载，请检查启动日志。")
                return
            model_name = target_model.strip()
            if not model_name:
                models = await ACP_MANAGER.get_models(
                    str(cfg.get("proxy", "http://mihomo:7890"))
                )
                model_name = models[0] if models else "gemini-4-hydrogen-low"
            yield event.plain_result(f"⏳ 正在通过 ACP 常驻服务测试 [{model_name}]...")
            provider = adapter.ProviderAntigravityCLI(
                {
                    "id": "antigravity_cli_diag",
                    "type": "antigravity_cli",
                    "model": model_name,
                    "proxy": cfg.get("proxy", "http://mihomo:7890"),
                    "timeout": cfg.get("timeout", 180),
                },
                {},
            )
            t0 = time.monotonic()
            try:
                resp = await provider.text_chat(prompt="请只回复：OK", model=model_name)
                cost = round(time.monotonic() - t0, 2)
                yield event.plain_result(
                    f"✅ Antigravity ACP 测试成功（{cost}s）\n"
                    f"• 模型: {model_name}\n"
                    f"• 回复: {resp.completion_text}"
                )
            except Exception as exc:
                yield event.plain_result(f"❌ Antigravity ACP 测试失败: {exc}")
            return

        try:
            bin_info = str(resolve_agy_binary())
        except FileNotFoundError as exc:
            bin_info = f"未找到 ({exc})"

        acp_state = "运行中（已预热）" if ACP_MANAGER.is_running() else "未启动（将在首次对话时启动）"
        web_state = "已开启（仅限 search_web / read_url_content）" if cfg.get("allow_web_search", True) else "已关闭"
        tools_state = "已开启" if cfg.get("enable_astrbot_tools", True) else "已关闭"
        yield event.plain_result(
            "🤖 Antigravity CLI 模型适配器状态\n"
            f"• 运行模式: 纯聊天（已禁止本地文件与命令执行）\n"
            f"• 联网搜索: {web_state}\n"
            f"• AstrBot 工具桥接: {tools_state}\n"
            f"• ACP 常驻进程: {acp_state}\n"
            f"• 可执行文件: {bin_info}\n"
            f"• 代理地址: {cfg.get('proxy', 'http://mihomo:7890')}\n"
            "• 可用命令: /agy status | /agy models | /agy test [模型]"
        )

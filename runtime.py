"""Antigravity CLI 运行时环境、沙箱目录与权限配置管理。"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
from pathlib import Path
from typing import Any

from astrbot.api import logger
from astrbot.core.utils.astrbot_path import get_astrbot_data_path

PLUGIN_NAME = "astrbot_plugin_antigravity"

DEFAULT_MODELS: list[str] = [
    "gemini-3.8-flash-high",
    "gemini-3.8-flash-medium",
    "gemini-3.8-flash-low",
    "claude-sonnet-4-6",
    "claude-opus-4-6-thinking",
    "gpt-oss-120b-medium",
]

PLUGIN_CONFIG: dict[str, Any] = {}
ACTIVE_PROCS: set[asyncio.subprocess.Process] = set()


def get_antigravity_settings() -> dict[str, Any]:
    """获取合并后的插件运行时配置字典。

    Returns:
        包含代理、推理强度、超时与权限设置的字典。
    """
    nested = PLUGIN_CONFIG.get("antigravity")
    if isinstance(nested, dict):
        return nested
    return PLUGIN_CONFIG


def get_plugin_data_dir() -> Path:
    """获取插件持久化数据根目录并确保子目录存在。

    Returns:
        `plugin_data/astrbot_plugin_antigravity` 目录的 Path 对象。
    """
    base_dir = Path(get_astrbot_data_path()) / "plugin_data" / PLUGIN_NAME
    for sub in ("bin", "home", "sandbox"):
        (base_dir / sub).mkdir(parents=True, exist_ok=True)
    return base_dir


def resolve_agy_binary(cli_path_override: str = "") -> Path:
    """定位 `agy` 可执行文件路径。

    Args:
        cli_path_override: 可选的手动指定路径。

    Returns:
        可用的 `agy` 二进制 Path 对象。

    Raises:
        FileNotFoundError: 当未找到可执行文件时抛出。
    """
    cfg_path = cli_path_override.strip() or str(
        get_antigravity_settings().get("cli_path", "")
    ).strip()
    if cfg_path:
        candidate = Path(cfg_path)
        if candidate.is_file():
            return candidate
        raise FileNotFoundError(f"配置的 agy 路径不存在: {candidate}")

    exe_name = "agy.exe" if os.name == "nt" else "agy"
    local_bin = get_plugin_data_dir() / "bin" / exe_name
    if local_bin.is_file():
        return local_bin

    found = shutil.which("agy")
    if found:
        return Path(found)

    raise FileNotFoundError(
        f"未找到 agy 可执行文件，请将其安装到 {local_bin} 或加入系统 PATH。"
    )


def build_agy_env(proxy_override: str = "") -> dict[str, str]:
    """构造供 `agy` 子进程使用的环境变量字典。

    Args:
        proxy_override: Provider 层配置的代理地址，优先于插件全局代理。

    Returns:
        包含 `HOME` 与代理变量的环境变量字典。
    """
    env = os.environ.copy()
    data_dir = get_plugin_data_dir()
    env["HOME"] = str(data_dir / "home")

    proxy = proxy_override.strip() or str(
        get_antigravity_settings().get("proxy", "http://mihomo:7890")
    ).strip()
    if proxy:
        env["HTTP_PROXY"] = proxy
        env["HTTPS_PROXY"] = proxy
        env["http_proxy"] = proxy
        env["https_proxy"] = proxy

    return env


def sync_sandbox_settings() -> Path:
    """生成纯聊天安全隔离所需的 `settings.json`（禁止一切本地工具，按配置决定是否放行联网读取）。

    Returns:
        生成的 `settings.json` 文件路径。
    """
    data_dir = get_plugin_data_dir()
    allow_web = bool(get_antigravity_settings().get("allow_web_search", True))
    allow_rules = ["read_url(*)"] if allow_web else []
    deny_rules = [
        "command(*)",
        "read_file(*)",
        "write_file(*)",
        "execute_url(*)",
        "download_url(*)",
        "mcp(*)",
    ]
    if not allow_web:
        deny_rules.append("read_url(*)")

    payload = {
        "permissions": {
            "allow": allow_rules,
            "deny": deny_rules,
        }
    }
    serialized = json.dumps(payload, ensure_ascii=False, indent=2)
    settings_path = data_dir / "settings.json"
    settings_path.write_text(serialized, encoding="utf-8")

    # 同步写入 HOME/.gemini/antigravity-cli/settings.json，供 agy acp 原生读取生效
    cli_settings_dir = data_dir / "home" / ".gemini" / "antigravity-cli"
    cli_settings_dir.mkdir(parents=True, exist_ok=True)
    (cli_settings_dir / "settings.json").write_text(serialized, encoding="utf-8")
    return settings_path


async def terminate_active_processes() -> None:
    """优雅终止所有仍在运行中的 `agy` 子进程。"""
    procs = list(ACTIVE_PROCS)
    for proc in procs:
        if proc.returncode is not None:
            continue
        try:
            proc.terminate()
            await asyncio.wait_for(proc.wait(), timeout=3.0)
        except Exception:
            try:
                proc.kill()
                await proc.wait()
            except Exception as exc:
                logger.debug("[Antigravity] 强制结束子进程异常: %s", exc)
    ACTIVE_PROCS.clear()

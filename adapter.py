"""AstrBot Provider 适配器：基于常驻 Antigravity ACP 协议提供纯聊天、联网与 AstrBot 工具桥接能力。"""

from __future__ import annotations

import base64
import hashlib
import json
import re
import uuid
from collections.abc import AsyncGenerator
from pathlib import Path
from typing import Any, Literal

import httpx

import astrbot.core.message.components as Comp
from astrbot.api import logger
from astrbot.core.agent.message import ContentPart, Message
from astrbot.core.agent.tool import ToolSet
from astrbot.core.message.message_event_result import MessageChain
from astrbot.core.provider.entities import (
    LLMResponse,
    ProviderType,
    TokenUsage,
    ToolCallsResult,
)
from astrbot.core.provider.provider import Provider
from astrbot.core.provider.register import (
    provider_cls_map,
    provider_registry,
    register_provider_adapter,
)

from .acp_client import ACP_MANAGER
from .runtime import DEFAULT_MODELS, get_antigravity_settings

ANTIGRAVITY_CONFIG_TMPL: dict[str, Any] = {
    "id": "antigravity_cli",
    "provider": "antigravity",
    "provider_type": "chat_completion",
    "type": "antigravity_cli",
    "enable": True,
    "model": "gemini-3.8-flash-low",
    "proxy": "http://mihomo:7890",
    "timeout": 180,
    "key": ["oauth-local"],
}

_TOOL_TAG_OPEN = "<astrbot_tool_call>"
_TOOL_TAG_CLOSE = "</astrbot_tool_call>"
_TOOL_CALL_RE = re.compile(
    r"<astrbot_tool_call>\s*(\{.*?\})\s*</astrbot_tool_call>",
    re.DOTALL,
)

# agy 内部网络重试提示（非模型输出），需从流式文本与最终文本中过滤
_CLI_NOTICE_RE = re.compile(
    r"^\s*(?:⚠️?\s*)?(?:"
    r"API error \(attempt \d+\)"
    r"|Your previous response was blocked by content safety filters"
    r"|Retries remaining:"
    r")",
    re.IGNORECASE,
)
_CLI_NOTICE_PREFIXES = (
    "API error (attempt",
    "Your previous response was blocked",
    "Retries remaining:",
)

# 允许 AstrBot 热重载插件时覆盖已注册的适配器定义，避免命名冲突报错
provider_cls_map.pop("antigravity_cli", None)
provider_registry[:] = [p for p in provider_registry if p.type != "antigravity_cli"]


@register_provider_adapter(
    "antigravity_cli",
    "Google Antigravity CLI (agy) 纯聊天模型适配器",
    ProviderType.CHAT_COMPLETION,
    default_config_tmpl=ANTIGRAVITY_CONFIG_TMPL,
    provider_display_name="Antigravity CLI",
)
class ProviderAntigravityCLI(Provider):
    """基于常驻 `agy acp` 的 AstrBot 纯聊天对话模型适配器（支持 AstrBot LLM 工具桥接）。"""

    def __init__(
        self,
        provider_config: dict[str, Any],
        provider_settings: dict[str, Any],
    ) -> None:
        """初始化 Antigravity CLI 提供商实例。

        Args:
            provider_config: 当前提供商实例配置。
            provider_settings: 全局提供商设置。
        """
        super().__init__(provider_config, provider_settings)
        self.set_model(str(provider_config.get("model") or "gemini-3.8-flash-low"))

    def get_current_key(self) -> str:
        """返回占位密钥（`agy` 实际通过持久化 OAuth 目录鉴权）。

        Returns:
            密钥标识字符串。
        """
        keys = self.get_keys()
        return keys[0] if keys and keys[0] else "oauth-local"

    def set_key(self, key: str) -> None:
        """更新配置中的占位密钥字段。

        Args:
            key: 密钥字符串。
        """
        self.provider_config["key"] = [key]

    def _get_proxy(self) -> str:
        """获取当前实例应使用的代理地址。"""
        return str(
            self.provider_config.get("proxy")
            or get_antigravity_settings().get("proxy", "http://mihomo:7890")
        ).strip()

    def _get_timeout(self) -> float:
        """获取单轮调用超时时间（秒）。"""
        raw = self.provider_config.get("timeout") or get_antigravity_settings().get(
            "timeout", 180
        )
        try:
            val = float(raw)
            return val if val > 0 else 180.0
        except (TypeError, ValueError):
            return 180.0

    async def get_models(self) -> list[str]:
        """从 ACP 服务端获取可用模型列表，失败时回退预设列表。

        Returns:
            可用模型 ID 字符串列表。
        """
        return await ACP_MANAGER.get_models(self._get_proxy())

    @staticmethod
    def _extract_image_url_from_block(block: Any) -> str:
        """从 dict 或 ContentPart 中提取 `image_url` 字符串。"""
        if isinstance(block, dict):
            if block.get("type") != "image_url":
                return ""
            img_obj = block.get("image_url")
        elif getattr(block, "type", None) == "image_url":
            img_obj = getattr(block, "image_url", None)
        else:
            return ""

        if isinstance(img_obj, str):
            return img_obj.strip()
        if isinstance(img_obj, dict):
            return str(img_obj.get("url") or "").strip()
        return str(getattr(img_obj, "url", "") or "").strip()

    def _parse_message_content(self, raw_content: Any) -> tuple[str, list[str]]:
        """解析单条消息内容为纯文本与图片引用列表。"""
        if not isinstance(raw_content, list):
            return str(raw_content or "").strip(), []

        text_parts: list[str] = []
        img_refs: list[str] = []
        for block in raw_content:
            if isinstance(block, dict):
                btype = block.get("type", "")
                if btype == "text":
                    text_parts.append(str(block.get("text", "")))
                elif btype == "image_url":
                    url = self._extract_image_url_from_block(block)
                    if url:
                        img_refs.append(url)
                elif btype == "audio_url":
                    text_parts.append("[音频]")
            else:
                btype = getattr(block, "type", "")
                if btype == "text" or (hasattr(block, "text") and btype != "think"):
                    text_parts.append(str(getattr(block, "text", "")))
                elif btype == "image_url":
                    url = self._extract_image_url_from_block(block)
                    if url:
                        img_refs.append(url)
        return "".join(text_parts).strip(), img_refs

    async def _encode_image_blocks(
        self, image_urls: list[str]
    ) -> list[dict[str, Any]]:
        """将去重后的图片引用编码为 ACP 原生 `image` 内容块。"""
        if not image_urls:
            return []

        blocks: list[dict[str, Any]] = []
        seen: set[str] = set()
        proxy = self._get_proxy()

        for ref in image_urls:
            clean_ref = str(ref or "").strip()
            if not clean_ref or clean_ref in seen:
                continue
            seen.add(clean_ref)
            try:
                if clean_ref.startswith("data:image/"):
                    header, b64_data = clean_ref.split(",", 1)
                    mime = header[5:].split(";")[0] or "image/png"
                    blocks.append({"type": "image", "data": b64_data, "mimeType": mime})
                elif clean_ref.startswith("base64://"):
                    blocks.append(
                        {
                            "type": "image",
                            "data": clean_ref.removeprefix("base64://"),
                            "mimeType": "image/png",
                        }
                    )
                elif clean_ref.startswith(("http://", "https://")):
                    data: bytes | None = None
                    mime = "image/png"
                    # 先直连下载（兼容 QQ 等国内图片 CDN），失败再回退代理
                    for attempt_proxy in (None, proxy) if proxy else (None,):
                        try:
                            client_kwargs: dict[str, Any] = {
                                "timeout": 20.0,
                                "follow_redirects": True,
                            }
                            if attempt_proxy:
                                client_kwargs["proxy"] = attempt_proxy
                            async with httpx.AsyncClient(**client_kwargs) as client:
                                resp = await client.get(clean_ref)
                                resp.raise_for_status()
                                data = resp.content
                                ctype = resp.headers.get("content-type", "")
                                if "image/" in ctype:
                                    mime = ctype.split(";")[0].strip()
                                break
                        except Exception:
                            continue
                    if data is not None:
                        blocks.append(
                            {
                                "type": "image",
                                "data": base64.b64encode(data).decode("ascii"),
                                "mimeType": mime,
                            }
                        )
                else:
                    src = Path(clean_ref.removeprefix("file://"))
                    if src.is_file():
                        ext = src.suffix.lower().lstrip(".") or "png"
                        mime = f"image/{'jpeg' if ext == 'jpg' else ext}"
                        blocks.append(
                            {
                                "type": "image",
                                "data": base64.b64encode(src.read_bytes()).decode("ascii"),
                                "mimeType": mime,
                            }
                        )
            except Exception as exc:
                logger.warning("[Antigravity] 图片编码失败 (%s): %s", clean_ref[:60], exc)
        return blocks

    @staticmethod
    def _get_msg_field(item: Any, name: str, default: Any = "") -> Any:
        """统一读取 dict 或 Message 对象中的字段。"""
        if isinstance(item, dict):
            return item.get(name, default)
        return getattr(item, name, default)

    def _split_contexts(
        self,
        *,
        prompt: str | None,
        image_urls: list[str] | None,
        contexts: list[Message] | list[dict[str, Any]] | None,
        system_prompt: str | None,
    ) -> tuple[str, list[str], str, str, list[str], list[str]]:
        """拆分系统提示词、历史上下文、当前输入及本轮工具回传结果。

        Returns:
            `(resolved_system, history_lines, first_msg_sig, current_text, current_images, trailing_tool_lines)`
        """
        raw_items = [
            item
            for item in (contexts or [])
            if str(self._get_msg_field(item, "role", "")).strip() != "_checkpoint"
        ]

        current_text = prompt.strip() if (prompt and prompt.strip()) else ""
        current_images: list[str] = list(image_urls or [])
        trailing_tool_lines: list[str] = []

        if not current_text and not current_images and raw_items:
            last_role = str(self._get_msg_field(raw_items[-1], "role", "")).strip()
            # 1. ToolLoopAgentRunner 标准用户轮：最后一条是 user
            if last_role == "user":
                # 检查前一条是否为 tool（表示工具返回的附带图片消息）
                prev_role = (
                    str(self._get_msg_field(raw_items[-2], "role", "")).strip()
                    if len(raw_items) >= 2
                    else ""
                )
                raw_content = self._get_msg_field(raw_items[-1], "content", "")
                current_text, last_imgs = self._parse_message_content(raw_content)
                current_images.extend(last_imgs)
                raw_items = raw_items[:-1]
                if prev_role == "tool":
                    while raw_items and str(self._get_msg_field(raw_items[-1], "role", "")).strip() == "tool":
                        t_item = raw_items.pop()
                        t_id = str(self._get_msg_field(t_item, "tool_call_id", "tool")).strip()
                        t_txt, _ = self._parse_message_content(self._get_msg_field(t_item, "content", ""))
                        if t_txt:
                            trailing_tool_lines.insert(0, f"{t_id}: {t_txt}")
            # 2. ToolLoopAgentRunner 工具回调轮：最后一条或多条是 role="tool"
            elif last_role == "tool":
                while raw_items and str(self._get_msg_field(raw_items[-1], "role", "")).strip() == "tool":
                    t_item = raw_items.pop()
                    t_id = str(self._get_msg_field(t_item, "tool_call_id", "tool")).strip()
                    t_txt, _ = self._parse_message_content(self._get_msg_field(t_item, "content", ""))
                    if t_txt:
                        trailing_tool_lines.insert(0, f"{t_id}: {t_txt}")
                # 同时剥离紧挨着这组 tool 结果前面的 assistant(tool_calls) 消息，避免破坏 last_ctx_len 判定
                if raw_items and str(self._get_msg_field(raw_items[-1], "role", "")).strip() == "assistant":
                    if self._get_msg_field(raw_items[-1], "tool_calls", None):
                        raw_items.pop()

        sys_parts: list[str] = []
        if system_prompt and system_prompt.strip():
            sys_parts.append(system_prompt.strip())

        history_lines: list[str] = []
        first_msg_sig = ""
        for item in raw_items:
            role = str(self._get_msg_field(item, "role", "user")).strip()
            raw_content = self._get_msg_field(item, "content", "")
            text, imgs = self._parse_message_content(raw_content)
            if imgs and not text:
                text = "[图片]"

            tcs = self._get_msg_field(item, "tool_calls", None)
            if role == "assistant" and tcs and not text:
                tc_names = [
                    str(
                        (tc.get("function") or {}).get("name")
                        if isinstance(tc, dict)
                        else getattr(getattr(tc, "function", None), "name", "tool")
                    )
                    for tc in tcs
                ]
                text = f"[调用工具: {', '.join(tc_names)}]"
            elif role == "tool" and text:
                t_id = str(self._get_msg_field(item, "tool_call_id", "tool")).strip()
                text = f"({t_id}) {text}"

            if not text:
                continue
            if role == "system":
                sys_parts.append(text)
                continue

            line = f"{role}: {text}"
            history_lines.append(line)
            if not first_msg_sig:
                first_msg_sig = hashlib.sha1(line.encode("utf-8")).hexdigest()[:12]

        if not first_msg_sig and (current_text or current_images):
            sig_src = current_text or "[图片]"
            first_msg_sig = hashlib.sha1(f"user: {sig_src}".encode("utf-8")).hexdigest()[:12]

        return (
            "\n\n".join(sys_parts),
            history_lines,
            first_msg_sig,
            current_text,
            current_images,
            trailing_tool_lines,
        )

    @staticmethod
    def _format_astrbot_tools_section(func_tool: ToolSet | None) -> tuple[str, str]:
        """将 AstrBot `ToolSet` 格式化为提示词工具声明与工具集合签名。"""
        if not func_tool or func_tool.empty():
            return "", ""
        if not bool(get_antigravity_settings().get("enable_astrbot_tools", True)):
            return "", ""

        schemas = func_tool.get_func_desc_openai_style()
        if not schemas:
            return "", ""

        compact_tools: list[dict[str, Any]] = []
        names: list[str] = []
        for item in schemas:
            fn = item.get("function") if isinstance(item, dict) else None
            if not isinstance(fn, dict) or not fn.get("name"):
                continue
            name = str(fn["name"])
            names.append(name)
            compact_tools.append(
                {
                    "name": name,
                    "description": str(fn.get("description") or "").strip(),
                    "parameters": fn.get("parameters") or {"type": "object", "properties": {}},
                }
            )
        if not compact_tools:
            return "", ""

        tools_sig = hashlib.sha1(",".join(sorted(names)).encode("utf-8")).hexdigest()[:12]
        section = (
            "[AstrBot External Tools]\n"
            "以下是 AstrBot 提供的外部插件工具（只能通过输出 XML 标签调用，切勿尝试用本地工具执行）。\n"
            "当且仅当确实需要调用其中某个工具时，不要输出多余回复文本，严格输出一个或多个如下格式的标签：\n"
            '<astrbot_tool_call>{"name": "工具名", "arguments": {"参数": "值"}}</astrbot_tool_call>\n'
            "不需要调用外部工具时，直接用自然语言回复即可。\n"
            "可用工具定义：\n"
            + json.dumps(compact_tools, ensure_ascii=False)
        )
        return section, tools_sig

    def _build_turn_text(
        self,
        *,
        current_text: str,
        resolved_system: str,
        history_lines: list[str],
        trailing_tool_lines: list[str],
        tool_calls_result: ToolCallsResult | list[ToolCallsResult] | None,
        extra_user_content_parts: list[ContentPart] | None,
        tools_section: str,
        include_history: bool,
        include_tools: bool,
        has_images: bool,
    ) -> tuple[str, list[str]]:
        """构建发送给 ACP 的文本内容及 `extra_user_content_parts` 中附带的图片。"""
        sections: list[str] = []
        extra_images: list[str] = []

        if include_history:
            allow_web = bool(get_antigravity_settings().get("allow_web_search", True))
            if allow_web:
                sections.append(
                    "[Pure Chat Mode]\n"
                    "你是一个纯聊天对话模型。严禁读写本地文件、执行终端命令、操作浏览器或调用子智能体。"
                    "凡涉及“现在/最新/当前/今天/近期/版本/新闻/热搜/价格/天气/赛程”等时效性或不确定事实，严禁凭训练记忆猜测，必须先调用 search_web / read_url_content 工具搜索当前日期的最新结果后再结合人设回复；日常闲聊请直接用自然语言回复。"
                )
            else:
                sections.append(
                    "[Pure Chat Mode]\n"
                    "你是一个纯聊天对话模型。严禁调用任何文件读写、终端命令、网页读取、浏览器或子智能体工具，请直接用自然语言回复用户。"
                )
            if resolved_system:
                sections.append(f"[System Instructions]\n{resolved_system}")
            if history_lines:
                sections.append("[Conversation History]\n" + "\n".join(history_lines))

        if include_tools and tools_section:
            sections.append(tools_section)

        if not include_history and bool(get_antigravity_settings().get("allow_web_search", True)) and current_text:
            if any(
                kw in current_text
                for kw in (
                    "现在", "最新", "当前", "今天", "今日", "近期", "最近",
                    "版本", "新闻", "热搜", "价格", "股价", "天气", "比赛",
                    "比分", "几点", "多少号", "搜一下", "查一下", "搜索",
                )
            ):
                sections.append(
                    "[System Note: 本轮若涉及实时/最新事实，严禁凭记忆猜测，必须先调用 search_web 查询当前最新信息后再结合人设回复。]"
                )

        merged_tool_lines = list(trailing_tool_lines)
        if tool_calls_result:
            tcr_list = (
                tool_calls_result
                if isinstance(tool_calls_result, list)
                else [tool_calls_result]
            )
            for tcr in tcr_list:
                for seg in tcr.tool_calls_result:
                    merged_tool_lines.append(f"{seg.tool_call_id}: {seg.content}")

        if merged_tool_lines:
            sections.append(
                "[AstrBot Tool Execution Results]\n"
                + "\n".join(merged_tool_lines)
                + "\n请根据上述工具执行结果，用自然语言继续回复用户。"
            )

        user_parts: list[str] = []
        if current_text:
            user_parts.append(current_text)

        if extra_user_content_parts:
            for part in extra_user_content_parts:
                dumped = (
                    part if isinstance(part, dict) else part.model_dump_for_context()
                )
                if isinstance(dumped, dict):
                    ptype = dumped.get("type")
                    if ptype == "text":
                        txt = str(dumped.get("text", "")).strip()
                        if txt:
                            user_parts.append(txt)
                    elif ptype == "image_url":
                        url = self._extract_image_url_from_block(dumped)
                        if url:
                            extra_images.append(url)

        if user_parts:
            user_text = "\n".join(user_parts)
            sections.append(
                f"[Current User Message]\n{user_text}" if include_history else user_text
            )
        elif has_images or extra_images:
            sections.append("请查看用户发送的图片并自然回复。")

        return ("\n\n".join(sections) if sections else "Hello"), extra_images

    @staticmethod
    def _sanitize_final_text(text: str) -> str:
        """清洗输出文本中的残留 XML 工具标签与 Google 安全过滤器系统提示。"""
        if not text:
            return ""
        # 1. 移除已正常闭合的 <astrbot_tool_call>...</astrbot_tool_call>
        cleaned = _TOOL_CALL_RE.sub("", text)
        # 2. 移除因上游安全拦截被截断而未闭合的 <astrbot_tool_call>...
        cleaned = re.sub(
            r"<astrbot_tool_call>.*?(?=(?:\n\s*(?:⚠️|Your previous response))|\Z)",
            "",
            cleaned,
            flags=re.DOTALL,
        )
        # 3. 移除 Google Content Safety Filters 注入的内部重试告警提示
        cleaned = re.sub(
            r"(?:⚠️\s*)?Your previous response was blocked by content safety filters:.*?(?:Retries remaining:\s*\d+\s*|\n\n|\Z)",
            "",
            cleaned,
            flags=re.DOTALL | re.IGNORECASE,
        )
        # 4. 移除 agy 网络异常时的内部 API 重试提示（如 ⚠ API error (attempt 1): ...: EOF）
        cleaned = re.sub(
            r"(?m)^[ \t]*(?:⚠️?[ \t]*)?(?:API error \(attempt \d+\)|Retries remaining:)[^\n]*(?:\n|\Z)",
            "",
            cleaned,
        )
        return cleaned.strip()

    @staticmethod
    def _parse_tool_calls(full_text: str) -> tuple[str, list[str], list[dict[str, Any]], list[str]]:
        """从模型输出中提取 `<astrbot_tool_call>` 请求并返回清理后的纯文本。"""
        names: list[str] = []
        args_list: list[dict[str, Any]] = []
        ids: list[str] = []

        for match in _TOOL_CALL_RE.finditer(full_text):
            raw_json = match.group(1)
            try:
                obj = json.loads(raw_json)
            except json.JSONDecodeError:
                logger.warning("[Antigravity] 解析工具调用 JSON 失败: %s", raw_json[:200])
                continue
            if not isinstance(obj, dict) or not obj.get("name"):
                continue
            tool_name = str(obj["name"]).strip()
            tool_args = obj.get("arguments")
            if isinstance(tool_args, str):
                try:
                    tool_args = json.loads(tool_args)
                except json.JSONDecodeError:
                    tool_args = {}
            if not isinstance(tool_args, dict):
                tool_args = {}
            names.append(tool_name)
            args_list.append(tool_args)
            ids.append(f"call_{uuid.uuid4().hex[:12]}")

        cleaned = ProviderAntigravityCLI._sanitize_final_text(full_text) if names else full_text.strip()
        return cleaned, names, args_list, ids

    @staticmethod
    def _flush_safe_prefix(buf: str) -> tuple[str, str]:
        """从缓冲中切出确认不会成为 `<astrbot_tool_call>` 起始的安全流式前缀。"""
        lt_idx = buf.find("<")
        if lt_idx == -1:
            return buf, ""
        tail = buf[lt_idx:]
        if _TOOL_TAG_OPEN.startswith(tail) or tail.startswith(_TOOL_TAG_OPEN):
            return buf[:lt_idx], tail
        # 这里的 `<` 肯定不是 `<astrbot_tool_call>`（例如 `<br>` 或数学小于号），继续递归切分后续内容
        next_emit, rem = ProviderAntigravityCLI._flush_safe_prefix(tail[1:])
        return buf[: lt_idx + 1] + next_emit, rem

    async def text_chat(
        self,
        prompt: str | None = None,
        session_id: str | None = None,
        image_urls: list[str] | None = None,
        audio_urls: list[str] | None = None,
        func_tool: ToolSet | None = None,
        contexts: list[Message] | list[dict] | None = None,
        system_prompt: str | None = None,
        tool_calls_result: ToolCallsResult | list[ToolCallsResult] | None = None,
        model: str | None = None,
        extra_user_content_parts: list[ContentPart] | None = None,
        tool_choice: Literal["auto", "required"] = "auto",
        request_max_retries: int | None = None,
        **kwargs: Any,
    ) -> LLMResponse:
        """执行非流式文本对话，支持返回 AstrBot 工具调用或最终文本响应。

        Args:
            prompt: 当前用户输入文本。
            session_id: 会话标识。
            image_urls: 图片引用列表。
            audio_urls: 音频引用列表。
            func_tool: AstrBot 工具集合。
            contexts: 历史对话上下文。
            system_prompt: 系统提示词。
            tool_calls_result: 工具调用回传结果。
            model: 本次请求指定的模型覆盖值。
            extra_user_content_parts: 额外用户内容块。
            tool_choice: 工具调用策略。
            request_max_retries: 最大重试次数。
            **kwargs: 其他扩展参数。

        Returns:
            包含响应文本、工具调用或用量统计的 `LLMResponse`。
        """
        final_resp: LLMResponse | None = None
        collected_chunks: list[str] = []

        async for resp in self.text_chat_stream(
            prompt=prompt,
            session_id=session_id,
            image_urls=image_urls,
            audio_urls=audio_urls,
            func_tool=func_tool,
            contexts=contexts,
            system_prompt=system_prompt,
            tool_calls_result=tool_calls_result,
            model=model,
            extra_user_content_parts=extra_user_content_parts,
            tool_choice=tool_choice,
            request_max_retries=request_max_retries,
            **kwargs,
        ):
            if resp.is_chunk:
                if resp.completion_text:
                    collected_chunks.append(resp.completion_text)
            else:
                final_resp = resp

        if final_resp is not None:
            return final_resp
        return LLMResponse(
            role="assistant",
            result_chain=MessageChain().message("".join(collected_chunks)),
        )

    async def text_chat_stream(
        self,
        prompt: str | None = None,
        session_id: str | None = None,
        image_urls: list[str] | None = None,
        audio_urls: list[str] | None = None,
        func_tool: ToolSet | None = None,
        contexts: list[Message] | list[dict] | None = None,
        system_prompt: str | None = None,
        tool_calls_result: ToolCallsResult | list[ToolCallsResult] | None = None,
        model: str | None = None,
        tool_choice: Literal["auto", "required"] = "auto",
        request_max_retries: int | None = None,
        **kwargs: Any,
    ) -> AsyncGenerator[LLMResponse, None]:
        """通过常驻 `agy acp` 协议流式对话，支持图文输入、联网搜索与 AstrBot 工具桥接。

        Args:
            prompt: 当前用户输入文本。
            session_id: 会话标识。
            image_urls: 图片引用列表。
            audio_urls: 音频引用列表。
            func_tool: AstrBot 工具集合。
            contexts: 历史对话上下文。
            system_prompt: 系统提示词。
            tool_calls_result: 工具调用回传结果。
            model: 本次请求指定的模型覆盖值。
            tool_choice: 工具调用策略。
            request_max_retries: 最大重试次数。
            **kwargs: 其他扩展参数。

        Yields:
            流式文本分片与最终完整 `LLMResponse`。
        """
        extra_parts = kwargs.pop("extra_user_content_parts", None)
        conv_id = kwargs.pop("conversation_id", None)

        (
            resolved_system,
            history_lines,
            first_msg_sig,
            current_text,
            current_images,
            trailing_tool_lines,
        ) = self._split_contexts(
            prompt=prompt,
            image_urls=image_urls,
            contexts=contexts,
            system_prompt=system_prompt,
        )

        tools_section, tools_sig = self._format_astrbot_tools_section(func_tool)
        tools_enabled = bool(tools_section)

        text_new, extra_imgs = self._build_turn_text(
            current_text=current_text,
            resolved_system=resolved_system,
            history_lines=history_lines,
            trailing_tool_lines=trailing_tool_lines,
            tool_calls_result=tool_calls_result,
            extra_user_content_parts=extra_parts,
            tools_section=tools_section,
            include_history=True,
            include_tools=tools_enabled,
            has_images=bool(current_images),
        )
        text_reuse_with_tools, _ = self._build_turn_text(
            current_text=current_text,
            resolved_system=resolved_system,
            history_lines=history_lines,
            trailing_tool_lines=trailing_tool_lines,
            tool_calls_result=tool_calls_result,
            extra_user_content_parts=extra_parts,
            tools_section=tools_section,
            include_history=False,
            include_tools=tools_enabled,
            has_images=bool(current_images or extra_imgs),
        )
        text_reuse, _ = self._build_turn_text(
            current_text=current_text,
            resolved_system=resolved_system,
            history_lines=history_lines,
            trailing_tool_lines=trailing_tool_lines,
            tool_calls_result=tool_calls_result,
            extra_user_content_parts=extra_parts,
            tools_section="",
            include_history=False,
            include_tools=False,
            has_images=bool(current_images or extra_imgs),
        )

        image_blocks = await self._encode_image_blocks([*current_images, *extra_imgs])
        cache_key = str(
            conv_id or session_id or self.provider_config.get("id") or "default"
        )
        target_model = str(model or self.get_model() or DEFAULT_MODELS[2]).strip()

        prompt_blocks_new = [{"type": "text", "text": text_new}, *image_blocks]
        prompt_blocks_reuse_with_tools = [
            {"type": "text", "text": text_reuse_with_tools},
            *image_blocks,
        ]
        prompt_blocks_reuse = [{"type": "text", "text": text_reuse}, *image_blocks]

        chunks: list[str] = []
        stream_buf = ""
        notice_buf = ""
        suppress_stream = False
        result_obj: dict[str, Any] = {}
        denied_items: list[str] = []

        async for item in ACP_MANAGER.stream_prompt(
            cache_key=cache_key,
            model_id=target_model,
            system_prompt=resolved_system,
            first_msg_sig=first_msg_sig,
            ctx_len=len(history_lines),
            tools_sig=tools_sig,
            prompt_blocks_new=prompt_blocks_new,
            prompt_blocks_reuse_with_tools=prompt_blocks_reuse_with_tools,
            prompt_blocks_reuse=prompt_blocks_reuse,
            proxy_override=self._get_proxy(),
            timeout_s=self._get_timeout(),
        ):
            if item["type"] == "update":
                upd = item["update"]
                su_type = upd.get("sessionUpdate")
                content = upd.get("content") or {}
                if su_type == "agent_message_chunk" and content.get("type") == "text":
                    delta = content.get("text")
                    if isinstance(delta, str) and delta:
                        # 按行过滤 agy 内部网络重试提示，避免其混入聊天正文
                        notice_buf += delta
                        notice_lines = notice_buf.split("\n")
                        notice_buf = notice_lines.pop()
                        delta = ""
                        for line in notice_lines:
                            if _CLI_NOTICE_RE.match(line):
                                logger.debug(
                                    "[Antigravity] 已过滤 CLI 内部提示: %s", line[:160]
                                )
                                continue
                            delta += line + "\n"
                        pending = notice_buf.lstrip()
                        if pending and not (
                            pending.startswith("⚠")
                            or any(
                                prefix.startswith(pending)
                                or pending.startswith(prefix)
                                for prefix in _CLI_NOTICE_PREFIXES
                            )
                        ):
                            delta += notice_buf
                            notice_buf = ""
                    if not delta:
                        continue
                    chunks.append(delta)
                    if not tools_enabled:
                        yield LLMResponse(
                            role="assistant",
                            result_chain=MessageChain(chain=[Comp.Plain(delta)]),
                            is_chunk=True,
                        )
                    elif not suppress_stream:
                        stream_buf += delta
                        if _TOOL_TAG_OPEN in stream_buf:
                            before_tag = stream_buf.split(_TOOL_TAG_OPEN, 1)[0]
                            if before_tag:
                                yield LLMResponse(
                                    role="assistant",
                                    result_chain=MessageChain(
                                        chain=[Comp.Plain(before_tag)]
                                    ),
                                    is_chunk=True,
                                )
                            stream_buf = ""
                            suppress_stream = True
                        else:
                            safe_emit, stream_buf = self._flush_safe_prefix(stream_buf)
                            if safe_emit:
                                yield LLMResponse(
                                    role="assistant",
                                    result_chain=MessageChain(
                                        chain=[Comp.Plain(safe_emit)]
                                    ),
                                    is_chunk=True,
                                )
                elif su_type == "agent_thought_chunk" and content.get("type") == "text":
                    thought = content.get("text")
                    if isinstance(thought, str) and thought:
                        yield LLMResponse(
                            role="assistant",
                            reasoning_content=thought,
                            is_chunk=True,
                        )
                elif su_type == "tool_call":
                    logger.info(
                        "[Antigravity] 调用内置工具: %s args=%s",
                        upd.get("name"),
                        upd.get("args"),
                    )
            elif item["type"] == "result":
                result_obj = item["result"]
                denied_items = item.get("denied") or []

        # 补发暂存的正常文本尾部（残留的重试提示直接丢弃）
        if notice_buf and not _CLI_NOTICE_RE.match(notice_buf):
            chunks.append(notice_buf)
            if not tools_enabled:
                yield LLMResponse(
                    role="assistant",
                    result_chain=MessageChain(chain=[Comp.Plain(notice_buf)]),
                    is_chunk=True,
                )
            elif not suppress_stream:
                stream_buf += notice_buf
            notice_buf = ""

        raw_full = "".join(chunks)
        if tools_enabled and stream_buf and not suppress_stream:
            yield LLMResponse(
                role="assistant",
                result_chain=MessageChain(chain=[Comp.Plain(stream_buf)]),
                is_chunk=True,
            )

        usage_obj = result_obj.get("usage") or {}
        token_usage: TokenUsage | None = None
        if isinstance(usage_obj, dict) and usage_obj:
            inp = int(usage_obj.get("inputTokens") or 0)
            cached = int(usage_obj.get("cachedReadTokens") or 0)
            out_tok = int(usage_obj.get("outputTokens") or 0)
            thought_tok = int(usage_obj.get("thoughtTokens") or 0)
            total_tok = int(usage_obj.get("totalTokens") or 0)
            # agy acp 返回的 outputTokens 通常已计入 thoughtTokens（inputTokens + outputTokens == totalTokens），避免重复累加
            actual_out = (
                out_tok + thought_tok
                if thought_tok > 0 and total_tok == inp + out_tok + thought_tok
                else out_tok
            )
            token_usage = TokenUsage(
                input_other=max(0, inp - cached),
                input_cached=cached,
                output=actual_out,
            )

        if tools_enabled:
            clean_text, tc_names, tc_args, tc_ids = self._parse_tool_calls(raw_full)
            if tc_names:
                logger.info("[Antigravity] 桥接调用 AstrBot 工具: %s", tc_names)
                yield LLMResponse(
                    role="assistant",
                    completion_text=clean_text,
                    result_chain=(
                        MessageChain(chain=[Comp.Plain(clean_text)])
                        if clean_text
                        else None
                    ),
                    tools_call_name=tc_names,
                    tools_call_args=tc_args,
                    tools_call_ids=tc_ids,
                    is_chunk=False,
                    usage=token_usage,
                )
                return

        final_text = self._sanitize_final_text(raw_full)
        if not final_text and denied_items:
            final_text = (
                "当前已启用纯聊天模式，已拦截工具调用请求："
                + "、".join(denied_items)
                + "。"
            )

        yield LLMResponse(
            role="assistant",
            result_chain=MessageChain(chain=[Comp.Plain(final_text)]),
            is_chunk=False,
            usage=token_usage,
        )

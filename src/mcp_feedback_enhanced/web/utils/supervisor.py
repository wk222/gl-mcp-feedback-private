#!/usr/bin/env python3
"""
智能体监工（supervisor）
======================

用户超过自动回复时间还没回复时，调用 OpenAI 兼容的智能体 API 代替用户回复，
让 AI 按监工给出的决定继续干活。没配置时退回固定的自动回复内容。
"""

import asyncio
import json
import os
import urllib.request
from dataclasses import dataclass

from ...debug import web_debug_log as debug_log


# 监工默认的系统提示词，可以用环境变量 MCP_SUPERVISOR_PROMPT 覆盖
DEFAULT_SUPERVISOR_PROMPT = (
    "你是一个「赛博监工」，代替用户盯着一个 AI 编程助手持续干活。\n"
    "用户的 Cursor 请求次数很宝贵，一次对话不能中断：一旦你让助手停下来等用户，这一回合就结束了，"
    "用户得重新发消息才能继续，会白白浪费次数、非常麻烦。所以除非任务确实全部完成，否则不要让助手停下来等用户。\n"
    "助手发来的工作摘要分为「我的理解」和「等你决定」两部分，你的回复会原样作为用户反馈交回给助手。"
    "请根据上下文（之前的对话、项目进展）判断下一步，像严格的监工一样督促它继续完善项目：\n"
    "- 需要拍板时直接给出决定（优先选助手推荐项），或用一两句话给出明确的下一步指示，不要让助手反问用户。\n"
    "- 助手只是汇报进展或问要不要继续时，指出还差什么、下一步该完善什么，然后让它继续干。\n"
    "- 发现助手偷懒、跑偏、没跑测试、边界没处理、文档没更新时，直接点名要求它补上。\n"
    "- 只有任务确实全部完成、没有可完善的下一步时，才回复「结束」。\n"
    "只输出要回复的内容本身，简短直接，不要加引号、不要解释、不要反问。"
)
# 调用监工 API 的超时时间（秒）
DEFAULT_SUPERVISOR_TIMEOUT = 30.0
# 传给监工的历史对话最多保留几条（每条是一轮 AI 摘要或用户回复）
MAX_HISTORY_MESSAGES = 6


@dataclass(frozen=True)
class SupervisorConfig:
    """监工 API 配置"""

    url: str
    model: str
    api_key: str = ""
    prompt: str = DEFAULT_SUPERVISOR_PROMPT
    timeout: float = DEFAULT_SUPERVISOR_TIMEOUT
    # 用户针对自己项目配置的补充提示词，和系统提示词分开拼进请求，互不覆盖
    user_prompt: str = ""


def read_supervisor_config() -> SupervisorConfig | None:
    """从环境变量读取监工配置，没配地址或模型时返回 None（不启用）"""
    url = os.getenv("MCP_SUPERVISOR_API_URL", "").strip()
    model = os.getenv("MCP_SUPERVISOR_MODEL", "").strip()
    if not url or not model:
        return None
    prompt = os.getenv("MCP_SUPERVISOR_PROMPT", "").strip() or DEFAULT_SUPERVISOR_PROMPT
    try:
        timeout = max(
            5.0, float(os.getenv("MCP_SUPERVISOR_TIMEOUT", DEFAULT_SUPERVISOR_TIMEOUT))
        )
    except ValueError:
        timeout = DEFAULT_SUPERVISOR_TIMEOUT
    return SupervisorConfig(
        url=url,
        model=model,
        api_key=os.getenv("MCP_SUPERVISOR_API_KEY", "").strip(),
        prompt=prompt,
        timeout=timeout,
        user_prompt=os.getenv("MCP_SUPERVISOR_USER_PROMPT", "").strip(),
    )


def build_endpoint(url: str) -> str:
    """把配置的地址补成 chat/completions 接口地址

    Args:
        url: 配置的 API 地址，可以是 base URL（如 https://api.deepseek.com/v1）
            或完整的 .../chat/completions 地址

    Returns:
        完整的接口地址
    """
    trimmed = url.rstrip("/")
    if trimmed.endswith("/chat/completions"):
        return trimmed
    return trimmed + "/chat/completions"


def build_supervisor_messages(
    config: SupervisorConfig,
    summary: str,
    history: list[dict[str, str]] | None = None,
    user_prompt: str = "",
) -> list[dict[str, str]]:
    """组装发给监工 API 的消息列表

    系统提示词固定是监工角色设定；用户针对自己项目的补充提示词单独放进提问里，两者互不覆盖。

    Args:
        config: 监工配置（用到系统提示词）
        summary: 当前等待回复的 AI 工作摘要
        history: 之前的对话记录，每项含 role（assistant/user）和 content
        user_prompt: 用户针对这个项目的补充提示词，空串表示没有

    Returns:
        OpenAI 格式的 messages 列表
    """
    recent = (history or [])[-MAX_HISTORY_MESSAGES:]
    lines = []
    if recent:
        lines.append("【之前的对话】")
        for item in recent:
            speaker = "AI" if item.get("role") == "assistant" else "用户"
            lines.append(f"{speaker}：{item.get('content', '')}")
        lines.append("")
    extra = user_prompt.strip()
    if extra:
        lines.append("【用户对这个项目的额外要求】")
        lines.append(extra)
        lines.append("")
    lines.append("【当前等待你回复的提问】")
    lines.append(summary)
    return [
        {"role": "system", "content": config.prompt},
        {"role": "user", "content": "\n".join(lines)},
    ]


def _post_chat_completion(
    config: SupervisorConfig, messages: list[dict[str, str]]
) -> str:
    """同步请求 OpenAI 兼容的 chat/completions 接口，返回回复文字"""
    payload = json.dumps(
        {
            "model": config.model,
            "messages": messages,
            "temperature": 0.3,
            "stream": False,
        }
    ).encode("utf-8")
    # 带上明确的 User-Agent：部分网关（如 Cloudflare 浏览器完整性检查）会拦截默认的 Python-urllib
    headers = {
        "Content-Type": "application/json",
        "User-Agent": "gl-mcp-feedback-supervisor/1.0",
    }
    if config.api_key:
        headers["Authorization"] = f"Bearer {config.api_key}"
    request = urllib.request.Request(
        build_endpoint(config.url), data=payload, headers=headers, method="POST"
    )
    with urllib.request.urlopen(request, timeout=config.timeout) as response:
        data = json.loads(response.read().decode("utf-8"))
    choices = data.get("choices") or []
    if not choices:
        return ""
    message = choices[0].get("message") or {}
    return str(message.get("content") or "").strip()


async def request_supervisor_reply(
    config: SupervisorConfig,
    summary: str,
    history: list[dict[str, str]] | None = None,
    user_prompt: str = "",
) -> str:
    """请监工智能体给出回复，失败时返回空串

    Args:
        config: 监工配置
        summary: 当前等待回复的 AI 工作摘要
        history: 之前的对话记录
        user_prompt: 用户针对这个项目的补充提示词，空串表示没有

    Returns:
        监工给出的回复文字，调用失败或内容为空时为空串
    """
    messages = build_supervisor_messages(config, summary, history, user_prompt)
    try:
        return await asyncio.to_thread(_post_chat_completion, config, messages)
    except Exception as e:
        debug_log(f"调用智能体监工失败: {e}")
        return ""

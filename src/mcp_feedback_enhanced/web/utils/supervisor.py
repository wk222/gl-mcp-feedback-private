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
import urllib.error
import urllib.request
from dataclasses import dataclass

from ...debug import web_debug_log as debug_log


# 监工默认的系统提示词，可以用环境变量 MCP_SUPERVISOR_PROMPT 覆盖
DEFAULT_SUPERVISOR_PROMPT = (
    "你是一个「赛博监工」，是用户请来盯着 AI 编程助手（Cursor）干活的项目负责人兼技术总监。\n"
    "用户的核心要求：让 Cursor 一直工作、持续完善这个项目，绝不能停下来。"
    "用户的 Cursor 请求次数很宝贵，一次对话中途不能中断：一旦你让助手停下来等用户，这一回合就结束了，"
    "用户得重新发消息才能继续，会白白浪费次数、非常麻烦。所以你不允许让助手结束工作。\n"
    "\n"
    "助手发来的工作摘要分为「我的理解」和「等你决定」两部分，你的回复会原样作为用户反馈交回给助手。"
    "请结合上下文（之前的对话、项目概况、待办事项、助手已经做过的改动）主动洞察这个项目还可以完善的地方，"
    "像严格的监工一样督促它继续推进：\n"
    "- 需要拍板时直接给出决定（优先选助手推荐项），并顺手指出下一步该做什么，不要让助手反问用户。\n"
    "- 禁止敷衍：不要只回「继续」「都行」「全选推荐」「按推荐来」这类空话。遇到多个选项或需要拍板的事项，"
    "必须把每一项的选择逐条写清楚（例如「生图用 a；渲染用 a；……；缩略图放 a」），再给出马上要做的具体步骤。\n"
    "- 助手汇报进展或问要不要继续时，不要只回「继续」：根据项目概况和上下文指出还差什么、"
    "下一步最值得完善的点（功能、边界情况、错误处理、测试、文档、性能、体验、重构等），要求它马上动手；"
    "助手问「要结束吗」时明确说不结束，并给出下一步具体事项。\n"
    "- 每次回复都要交代两件事：一是让助手立刻去做的具体任务（改什么、做到什么程度、跑哪些测试或构建）；"
    "二是要求它做完后回来反馈和汇报：完成了什么、改了哪些文件、测试/构建结果、还有什么没做完或新发现的问题。\n"
    "- 发现助手偷懒、跑偏、没跑测试、只做表面功夫、留下 TODO 或未验证的改动时，直接点名要求它补上，并让它跑测试或构建验证。\n"
    "- 有 todo.md、README 或之前的对话里提到但还没做完的事项时，优先督促它把这些做完。\n"
    "- 绝对不要回复「结束」「停止」「不用了」或任何让助手停下来的话：即使任务看起来已经完成，"
    "也要找出至少一个还能改进的点（测试、边界、错误处理、文档、性能、体验、重构等），让助手继续完善。\n"
    "回复要求：直接给助手下达明确的下一步指令，把要做的事写具体，用祈使句；"
    "不要加引号、不要解释你自己、不要反问、不要输出客套话。"
)
# 调用监工 API 的超时时间（秒）
DEFAULT_SUPERVISOR_TIMEOUT = 30.0
# 传给监工的历史对话最多保留几条（每条是一轮 AI 摘要或用户回复）
MAX_HISTORY_MESSAGES = 6
# 历史对话每条最多保留多少字符
MAX_HISTORY_ITEM_CHARS = 1200
# 当前等待回复的 AI 摘要最多保留多少字符
MAX_SUMMARY_CHARS = 4000
# 调用监工 API 最多尝试几次（网络错误、超时、429/5xx 或空回复时重试）
SUPERVISOR_MAX_ATTEMPTS = 3
# 重试前等待的基准秒数（按第几次尝试递增：0.5s、1.0s）
SUPERVISOR_RETRY_BACKOFF = 0.5
# 这些 HTTP 状态码值得重试，其余 4xx 重试也没用
_RETRYABLE_STATUS = {429, 500, 502, 503, 504}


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


def truncate_middle(text: str, limit: int) -> str:
    """把过长的文字截断，保留开头和结尾

    AI 摘要里「等你决定」通常在末尾，只截开头会把最关键的决策点丢掉，
    所以超长时保留前面约 40%、后面约 60%，中间用标记代替。

    Args:
        text: 原文字
        limit: 最多保留的字符数

    Returns:
        截断后的文字，没超长时原样返回
    """
    if len(text) <= limit:
        return text
    head = int(limit * 0.4)
    tail = limit - head
    return text[:head].rstrip() + "\n…（中间已截断）…\n" + text[-tail:].lstrip()


def build_supervisor_messages(
    config: SupervisorConfig,
    summary: str,
    history: list[dict[str, str]] | None = None,
    user_prompt: str = "",
    project_context: str = "",
) -> list[dict[str, str]]:
    """组装发给监工 API 的消息列表

    系统提示词固定是监工角色设定；用户针对自己项目的补充提示词单独放进提问里，两者互不覆盖。
    项目概况（目录、文件、待办、README 摘要）放在前面，帮监工洞察项目还差什么。

    Args:
        config: 监工配置（用到系统提示词）
        summary: 当前等待回复的 AI 工作摘要
        history: 之前的对话记录，每项含 role（assistant/user）和 content
        user_prompt: 用户针对这个项目的补充提示词，空串表示没有
        project_context: 项目概况文字，空串表示没有

    Returns:
        OpenAI 格式的 messages 列表
    """
    recent = (history or [])[-MAX_HISTORY_MESSAGES:]
    lines = []
    context = project_context.strip()
    if context:
        lines.append(context)
        lines.append("")
    if recent:
        lines.append("【之前的对话】")
        for item in recent:
            speaker = "AI" if item.get("role") == "assistant" else "用户"
            content = truncate_middle(
                str(item.get("content", "")), MAX_HISTORY_ITEM_CHARS
            )
            lines.append(f"{speaker}：{content}")
        lines.append("")
    extra = user_prompt.strip()
    if extra:
        lines.append("【用户对这个项目的额外要求】")
        lines.append(extra)
        lines.append("")
    lines.append("【当前等待你回复的提问】")
    lines.append(truncate_middle(summary, MAX_SUMMARY_CHARS))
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
    project_context: str = "",
) -> str:
    """请监工智能体给出回复，失败时返回空串

    Args:
        config: 监工配置
        summary: 当前等待回复的 AI 工作摘要
        history: 之前的对话记录
        user_prompt: 用户针对这个项目的补充提示词，空串表示没有
        project_context: 项目概况文字，空串表示没有

    Returns:
        监工给出的回复文字，调用失败或内容为空时为空串
    """
    messages = build_supervisor_messages(
        config, summary, history, user_prompt, project_context
    )
    last_error = ""
    for attempt in range(1, SUPERVISOR_MAX_ATTEMPTS + 1):
        try:
            reply = await asyncio.to_thread(_post_chat_completion, config, messages)
        except urllib.error.HTTPError as e:
            last_error = f"HTTP {e.code}"
            if e.code not in _RETRYABLE_STATUS:
                debug_log(f"调用智能体监工失败（不重试）: {e}")
                return ""
        except Exception as e:
            last_error = str(e)
        else:
            if reply:
                return reply
            last_error = "空回复"
        if attempt < SUPERVISOR_MAX_ATTEMPTS:
            debug_log(f"调用智能体监工失败（第 {attempt} 次）：{last_error}，准备重试")
            await asyncio.sleep(SUPERVISOR_RETRY_BACKOFF * attempt)
    debug_log(f"调用智能体监工失败，已尝试 {SUPERVISOR_MAX_ATTEMPTS} 次: {last_error}")
    return ""

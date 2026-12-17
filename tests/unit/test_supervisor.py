#!/usr/bin/env python3
"""
智能体监工测试
==============

用户超时未回复时，可以调用 OpenAI 兼容的智能体 API 代替用户回复。
这里验证配置读取、接口地址拼接、提示词组装、正常解析响应，以及出错时安静地返回空串（退回固定自动回复）。
"""

import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from mcp_feedback_enhanced.web.utils.supervisor import (
    DEFAULT_SUPERVISOR_PROMPT,
    DEFAULT_SUPERVISOR_TIMEOUT,
    SupervisorConfig,
    build_endpoint,
    build_supervisor_messages,
    read_supervisor_config,
    request_supervisor_reply,
    truncate_middle,
)


class FakeSupervisorHandler(BaseHTTPRequestHandler):
    """替身：记下收到的请求，按设定返回 OpenAI 格式的响应或报错"""

    def do_POST(self) -> None:
        server = self.server
        length = int(self.headers.get("Content-Length", "0"))
        body = json.loads(self.rfile.read(length).decode("utf-8"))
        server.requests.append(
            {
                "path": self.path,
                "auth": self.headers.get("Authorization"),
                "user_agent": self.headers.get("User-Agent"),
                "body": body,
            }
        )
        if server.fail_times > 0:
            server.fail_times -= 1
            self.send_response(server.fail_status)
            self.end_headers()
            self.wfile.write(b'{"error": "boom"}')
            return
        if server.status != 200:
            self.send_response(server.status)
            self.end_headers()
            self.wfile.write(b'{"error": "boom"}')
            return
        reply = server.reply_queue.pop(0) if server.reply_queue else server.reply
        payload = json.dumps(
            {"choices": [{"message": {"role": "assistant", "content": reply}}]}
        ).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, *args) -> None:
        pass


@pytest.fixture()
def fake_api():
    """起一个本地假接口，模拟 OpenAI 兼容的 chat/completions"""
    server = HTTPServer(("127.0.0.1", 0), FakeSupervisorHandler)
    server.requests = []  # type: ignore[attr-defined]
    server.reply = "继续"  # type: ignore[attr-defined]
    server.status = 200  # type: ignore[attr-defined]
    server.fail_times = 0  # type: ignore[attr-defined]
    server.fail_status = 500  # type: ignore[attr-defined]
    server.reply_queue = []  # type: ignore[attr-defined]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()


class TestConfig:
    def test_returns_none_without_url_or_model(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("MCP_SUPERVISOR_API_URL", raising=False)
        monkeypatch.delenv("MCP_SUPERVISOR_MODEL", raising=False)

        assert read_supervisor_config() is None

        monkeypatch.setenv("MCP_SUPERVISOR_API_URL", "https://api.example.com/v1")
        assert read_supervisor_config() is None

    def test_reads_all_fields_from_env(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("MCP_SUPERVISOR_API_URL", "https://api.example.com/v1")
        monkeypatch.setenv("MCP_SUPERVISOR_MODEL", "deepseek-chat")
        monkeypatch.setenv("MCP_SUPERVISOR_API_KEY", "sk-test")
        monkeypatch.setenv("MCP_SUPERVISOR_PROMPT", "自定义监工提示词")
        monkeypatch.setenv("MCP_SUPERVISOR_USER_PROMPT", "项目专属要求")
        monkeypatch.setenv("MCP_SUPERVISOR_TIMEOUT", "12")

        config = read_supervisor_config()

        assert config == SupervisorConfig(
            url="https://api.example.com/v1",
            model="deepseek-chat",
            api_key="sk-test",
            prompt="自定义监工提示词",
            timeout=12.0,
            user_prompt="项目专属要求",
        )

    def test_defaults_when_optional_fields_missing_or_invalid(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("MCP_SUPERVISOR_API_URL", "https://api.example.com/v1")
        monkeypatch.setenv("MCP_SUPERVISOR_MODEL", "m")
        monkeypatch.delenv("MCP_SUPERVISOR_API_KEY", raising=False)
        monkeypatch.setenv("MCP_SUPERVISOR_PROMPT", "   ")
        monkeypatch.setenv("MCP_SUPERVISOR_TIMEOUT", "abc")

        config = read_supervisor_config()

        assert config is not None
        assert config.api_key == ""
        assert config.prompt == DEFAULT_SUPERVISOR_PROMPT
        assert config.user_prompt == ""
        assert config.timeout == DEFAULT_SUPERVISOR_TIMEOUT

    def test_default_prompt_is_a_cyber_supervisor(self) -> None:
        assert "赛博监工" in DEFAULT_SUPERVISOR_PROMPT
        assert "次数" in DEFAULT_SUPERVISOR_PROMPT
        assert "中断" in DEFAULT_SUPERVISOR_PROMPT
        assert "完善" in DEFAULT_SUPERVISOR_PROMPT
        assert "洞察" in DEFAULT_SUPERVISOR_PROMPT
        # 不允许让助手结束
        assert "绝对不要回复「结束」" in DEFAULT_SUPERVISOR_PROMPT
        assert "让助手继续完善" in DEFAULT_SUPERVISOR_PROMPT
        # 禁止「全选推荐」这类敷衍回复，要求布置任务并让助手做完反馈和汇报
        assert "全选推荐" in DEFAULT_SUPERVISOR_PROMPT
        assert "反馈和汇报" in DEFAULT_SUPERVISOR_PROMPT


class TestEndpointAndMessages:
    def test_endpoint_appends_chat_completions(self) -> None:
        assert (
            build_endpoint("https://api.example.com/v1")
            == "https://api.example.com/v1/chat/completions"
        )
        assert (
            build_endpoint("https://api.example.com/v1/")
            == "https://api.example.com/v1/chat/completions"
        )

    def test_endpoint_keeps_full_address(self) -> None:
        full = "https://api.example.com/v1/chat/completions"
        assert build_endpoint(full) == full

    def test_messages_include_history_and_summary(self) -> None:
        config = SupervisorConfig(url="http://x", model="m", prompt="监工提示")
        history = [
            {"role": "assistant", "content": "之前的问题"},
            {"role": "user", "content": "之前的回复"},
        ]

        messages = build_supervisor_messages(config, "## 等你决定\n继续吗？", history)

        assert messages[0] == {"role": "system", "content": "监工提示"}
        content = messages[1]["content"]
        assert "AI：之前的问题" in content
        assert "用户：之前的回复" in content
        assert "## 等你决定\n继续吗？" in content

    def test_history_is_capped(self) -> None:
        config = SupervisorConfig(url="http://x", model="m")
        history = [{"role": "user", "content": f"第 {i} 条"} for i in range(20)]

        content = build_supervisor_messages(config, "当前问题", history)[1]["content"]

        assert "第 0 条" not in content
        assert "第 19 条" in content

    def test_user_prompt_does_not_override_the_system_prompt(self) -> None:
        config = SupervisorConfig(url="http://x", model="m", prompt="监工提示")

        messages = build_supervisor_messages(
            config, "## 等你决定\n继续吗？", user_prompt="这个项目优先保证测试通过"
        )

        assert messages[0] == {"role": "system", "content": "监工提示"}
        content = messages[1]["content"]
        assert "【用户对这个项目的额外要求】" in content
        assert "这个项目优先保证测试通过" in content
        assert "## 等你决定\n继续吗？" in content

    def test_empty_user_prompt_is_omitted(self) -> None:
        config = SupervisorConfig(url="http://x", model="m")

        content = build_supervisor_messages(config, "当前问题", user_prompt="  ")[1][
            "content"
        ]

        assert "【用户对这个项目的额外要求】" not in content

    def test_project_context_comes_before_history(self) -> None:
        config = SupervisorConfig(url="http://x", model="m")

        content = build_supervisor_messages(
            config,
            "当前问题",
            history=[{"role": "assistant", "content": "之前的问题"}],
            project_context="【项目概况】\n项目目录：/tmp/demo",
        )[1]["content"]

        assert "【项目概况】" in content
        assert content.index("【项目概况】") < content.index("【之前的对话】")


class TestProjectPrompt:
    def test_reads_prompt_file_from_project_directory(self, tmp_path) -> None:
        from mcp_feedback_enhanced.web.main import read_project_supervisor_prompt

        (tmp_path / "gl-mcp-feedback.supervisor.md").write_text(
            "这个项目是 FastAPI 服务，优先保证测试通过", encoding="utf-8"
        )

        assert (
            read_project_supervisor_prompt(str(tmp_path), "环境变量里的默认")
            == "这个项目是 FastAPI 服务，优先保证测试通过"
        )

    def test_falls_back_to_default_when_file_missing_or_blank(self, tmp_path) -> None:
        from mcp_feedback_enhanced.web.main import read_project_supervisor_prompt

        assert read_project_supervisor_prompt(str(tmp_path), "默认要求") == "默认要求"

        (tmp_path / "gl-mcp-feedback.supervisor.md").write_text(
            "   \n", encoding="utf-8"
        )
        assert read_project_supervisor_prompt(str(tmp_path), "默认要求") == "默认要求"

    def test_project_context_lists_files_todo_and_readme(self, tmp_path) -> None:
        from mcp_feedback_enhanced.web.main import build_supervisor_project_context

        (tmp_path / "src").mkdir()
        (tmp_path / "a.py").write_text("print(1)", encoding="utf-8")
        (tmp_path / "todo.md").write_text("- 补单元测试\n- 写文档", encoding="utf-8")
        (tmp_path / "README.md").write_text("# Demo 项目\n这是说明", encoding="utf-8")
        (tmp_path / "node_modules").mkdir()
        (tmp_path / ".git").mkdir()

        context = build_supervisor_project_context(str(tmp_path))

        assert "【项目概况】" in context
        assert "src/" in context
        assert "a.py" in context
        assert "【待办（todo.md）】" in context
        assert "补单元测试" in context
        assert "【README 摘要（README.md）】" in context
        assert "Demo 项目" in context
        assert "node_modules" not in context
        assert ".git" not in context

    def test_project_context_truncates_and_handles_missing_directory(
        self, tmp_path
    ) -> None:
        from mcp_feedback_enhanced.web.main import (
            PROJECT_CONTEXT_MAX_TODO_CHARS,
            build_supervisor_project_context,
        )

        (tmp_path / "todo.md").write_text("待办" * 2000, encoding="utf-8")

        context = build_supervisor_project_context(str(tmp_path))

        assert "已截断" in context
        assert len(context) < PROJECT_CONTEXT_MAX_TODO_CHARS + 200

        missing = tmp_path / "not-exist"
        assert build_supervisor_project_context(str(missing)) == ""


class TestRequestReply:
    async def test_calls_chat_completions_and_returns_reply(self, fake_api) -> None:
        port = fake_api.server_address[1]
        fake_api.reply = "按方案 A 做"
        config = SupervisorConfig(
            url=f"http://127.0.0.1:{port}/v1", model="fake-model", api_key="sk-test"
        )

        reply = await request_supervisor_reply(
            config,
            "## 等你决定\n选 A 还是 B？",
            [{"role": "assistant", "content": "之前"}],
            user_prompt="别动数据库迁移",
            project_context="【项目概况】\n项目目录：/tmp/demo",
        )

        assert reply == "按方案 A 做"
        assert len(fake_api.requests) == 1
        request = fake_api.requests[0]
        assert request["path"] == "/v1/chat/completions"
        assert request["auth"] == "Bearer sk-test"
        assert request["user_agent"] == "gl-mcp-feedback-supervisor/1.0"
        assert request["body"]["model"] == "fake-model"
        user_content = request["body"]["messages"][1]["content"]
        assert "选 A 还是 B？" in user_content
        assert "别动数据库迁移" in user_content
        assert "【项目概况】" in user_content

    async def test_returns_empty_string_on_http_error(
        self, fake_api, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            "mcp_feedback_enhanced.web.utils.supervisor.SUPERVISOR_RETRY_BACKOFF", 0
        )
        port = fake_api.server_address[1]
        fake_api.status = 500
        config = SupervisorConfig(url=f"http://127.0.0.1:{port}/v1", model="m")

        assert await request_supervisor_reply(config, "问题") == ""
        # 5xx 会重试，最多尝试 3 次
        assert len(fake_api.requests) == 3

    async def test_retries_on_server_error_then_succeeds(
        self, fake_api, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            "mcp_feedback_enhanced.web.utils.supervisor.SUPERVISOR_RETRY_BACKOFF", 0
        )
        port = fake_api.server_address[1]
        fake_api.fail_times = 2
        fake_api.reply = "按方案 A 做"
        config = SupervisorConfig(url=f"http://127.0.0.1:{port}/v1", model="m")

        reply = await request_supervisor_reply(config, "问题")

        assert reply == "按方案 A 做"
        assert len(fake_api.requests) == 3

    async def test_does_not_retry_on_client_error(
        self, fake_api, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            "mcp_feedback_enhanced.web.utils.supervisor.SUPERVISOR_RETRY_BACKOFF", 0
        )
        port = fake_api.server_address[1]
        fake_api.fail_times = 1
        fake_api.fail_status = 400
        config = SupervisorConfig(url=f"http://127.0.0.1:{port}/v1", model="m")

        assert await request_supervisor_reply(config, "问题") == ""
        assert len(fake_api.requests) == 1

    async def test_retries_on_empty_reply(
        self, fake_api, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            "mcp_feedback_enhanced.web.utils.supervisor.SUPERVISOR_RETRY_BACKOFF", 0
        )
        port = fake_api.server_address[1]
        fake_api.reply_queue = ["", "  ", "第二次终于有内容"]
        config = SupervisorConfig(url=f"http://127.0.0.1:{port}/v1", model="m")

        assert await request_supervisor_reply(config, "问题") == "第二次终于有内容"
        assert len(fake_api.requests) == 3

    def test_truncates_long_history_and_summary_but_keeps_tail(self) -> None:
        assert truncate_middle("短文本", 10) == "短文本"
        config = SupervisorConfig(url="http://x", model="m")
        long_history = "A" * 5000
        summary = "B" * 10000 + "\n## 等你决定\n选 A 还是 B？"

        content = build_supervisor_messages(
            config,
            summary,
            history=[{"role": "assistant", "content": long_history}],
        )[1]["content"]

        assert "中间已截断" in content
        # 摘要末尾的决策点必须保留下来
        assert "## 等你决定\n选 A 还是 B？" in content
        # 历史每条被截断到上限附近
        assert "A" * 2000 not in content
        assert len(content) < 8000

    async def test_returns_empty_string_when_unreachable(self) -> None:
        config = SupervisorConfig(url="http://127.0.0.1:9/v1", model="m", timeout=1.0)

        assert await request_supervisor_reply(config, "问题") == ""

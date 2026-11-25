"""晨报开发模型路由回归；无真实网络或付费调用。"""
import json

import pytest
import respx

from app.morning_report.config import MRSettings
from app.morning_report.services.llm_router import dev_client


@pytest.mark.parametrize("override", [None, "fixture-morning-model"], ids=["default", "env-override"])
def test_morning_client_sends_selected_model(monkeypatch, override):
    if override is None:
        monkeypatch.delenv("PH_MR_DASHSCOPE_MODEL", raising=False)
        expected = MRSettings.model_fields["dashscope_model"].default
    else:
        monkeypatch.setenv("PH_MR_DASHSCOPE_MODEL", override)
        expected = override
    monkeypatch.delenv("PH_MR_DASHSCOPE_BASE_URL", raising=False)
    monkeypatch.setenv("DASHSCOPE_API_KEY", "test-key")
    settings = MRSettings()
    assert settings.dashscope_model == expected
    client = dev_client(settings)
    with respx.mock() as mock:
        route = mock.post("https://dashscope.aliyuncs.com/compatible-mode/v1/chat/completions").respond(
            200, json={"id": "test", "object": "chat.completion", "created": 0,
                       "model": expected, "choices": [{"index": 0, "finish_reason": "stop",
                       "message": {"role": "assistant", "content": "{}"}}]})
        assert client.chat([{"role": "user", "content": "test"}], json_mode=True).content == "{}"
        body = json.loads(route.calls[0].request.content)
        assert body["model"] == expected
        assert body["enable_thinking"] is False
        assert body["response_format"] == {"type": "json_object"}

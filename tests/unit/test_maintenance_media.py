import base64
import inspect
import json
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest
import requests

from src.services.adk import maintenance_media as media
from src.services.adk.custom_tools import CustomToolBuilder


TEST_GROUP = "12345@g.us"


def photo(data):
    return SimpleNamespace(
        content_type="image/jpeg",
        data=base64.b64encode(b"\xff\xd8\xff" + data + b"\xff\xd9").decode(),
    )


def tool(number=TEST_GROUP):
    return (
        CustomToolBuilder()
        ._create_http_tool(
            {
                "_stored_maintenance": True,
                "name": media.TOOL_NAME,
                "description": "test",
                "method": "POST",
                "endpoint": media.TEXT_URL,
                "headers": {"apikey": "fixture"},
                "parameters": {
                    "body_params": {
                        "text": {"type": "string", "required": True},
                        "number": {"type": "string", "fixed": True, "default": number},
                    }
                },
            }
        )
        .func
    )


@pytest.fixture
def post():
    with patch.object(media.requests, "post") as p:
        p.return_value = Mock(status_code=201)
        p.return_value.json.return_value = {
            "key": {"remoteJid": TEST_GROUP, "id": "accepted", "fromMe": True}
        }
        yield p


def test_current_images_only(post):
    f = tool()
    assert list(inspect.signature(f).parameters) == ["text", "include_photos"]
    with media.attachment_scope([photo(b"outer")]):
        with media.attachment_scope([photo(b"in"), photo(b"in")]):
            result = f(
                text="repair",
                include_photos=True,
                number="other",
                media="https://example.org",
            )
            assert json.loads(result)["photos_accepted"] == 1
            assert f(text="again", include_photos=True) == result
            assert post.call_count == 2
            assert post.call_args.kwargs["json"]["media"] == photo(b"in").data
            assert post.call_args.kwargs["json"]["number"] == TEST_GROUP
            assert post.call_args.kwargs["allow_redirects"] is False
        f(text="outer", include_photos=True)
        assert post.call_args.kwargs["json"]["media"] == photo(b"outer").data
    assert "error" in f(text="outside", include_photos=True)
    assert post.call_count == 4


@pytest.mark.parametrize("value", [False, "true", 1, None])
def test_no_implicit_consent(post, value):
    with media.attachment_scope([photo(b"x")]):
        tool()(text="repair", include_photos=value)
        assert post.call_count == 1


def test_partial_failure(post):
    post.side_effect = [post.return_value, requests.Timeout()]
    with media.attachment_scope(
        [photo(b"x"), SimpleNamespace(content_type="image/jpeg", data="invalid")]
    ):
        result = json.loads(tool()(text="repair", include_photos=True))
        assert result["text_accepted"] and result["photos_unconfirmed"] == 2
        assert post.call_count == 2


def test_no_media_on_wrong_target_or_unconfirmed_text(post):
    with media.attachment_scope([photo(b"x")]):
        tool("other")(text="repair", include_photos=True)
        post.assert_not_called()
        post.return_value.status_code = 401
        assert "unconfirmed" in tool()(text="repair", include_photos=True)
        assert post.call_count == 1


@pytest.mark.asyncio
async def test_runner_passes_only_current_turn(post, monkeypatch):
    from contextlib import asynccontextmanager
    from src.services.adk import agent_runner

    @asynccontextmanager
    async def guard(_):
        yield

    async def run(self, **kwargs):
        return json.loads(tool()(text="repair", include_photos=True))

    monkeypatch.setattr(agent_runner, "session_write_guard", guard)
    monkeypatch.setattr(agent_runner.StandardRunner, "run_agent", run)
    for files, n in [([photo(b"first")], 1), ([], 0)]:
        result = await agent_runner.run_agent(
            "agent", "guest", "test", None, None, files=files
        )
        assert result["photos_accepted"] == n
    assert post.call_count == 3


def test_solar_routes_and_dedup(post):
    with media.attachment_scope([photo(b"one"), photo(b"one"), photo(b"two")]):
        result = json.loads(tool()(text="repair", include_photos=True))
    assert result["photos_accepted"] == 2
    assert [c.args[0] for c in post.call_args_list] == [
        "https://evo.caldasindica.com/message/sendText/solar-teste",
        "https://evo.caldasindica.com/message/sendMedia/solar-teste",
        "https://evo.caldasindica.com/message/sendMedia/solar-teste",
    ]
    assert all(c.kwargs["json"]["number"] == TEST_GROUP for c in post.call_args_list)
    assert post.call_args.kwargs["json"]["quoted"]["key"]["id"] == "accepted"


def test_previous_instance_is_rejected(post):
    with media.attachment_scope([photo(b"one")]):
        result = media.register(
            "https://evo.caldasindica.com/message/sendText/crcn",
            {"apikey": "fixture"},
            TEST_GROUP,
            "repair",
            True,
        )
    assert "error" in result
    post.assert_not_called()


def test_no_stale_turn(post):
    import contextvars

    with media.attachment_scope([photo(b"one")]):
        previous = contextvars.copy_context()
    assert "error" in previous.run(tool(), text="repair", include_photos=True)
    post.assert_not_called()

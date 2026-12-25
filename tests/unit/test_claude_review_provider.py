"""ClaudeReviewProvider with a stand-in client: no network, no database."""

import json
from typing import Any

import anthropic
import httpx2
import pytest
from anthropic.types.beta import BetaMessage

from app.integrations.review.claude_provider import ClaudeReviewProvider
from app.integrations.review.provider import ReviewUnavailableError

INCIDENT = {
    "id": "6f1c1f0e-0000-4000-8000-000000000001",
    "title": "Smoke from a shop",
    "description": "Thick smoke coming out of a shop on the main road",
    "category_slug": "fire",
    "photo_url": "https://res.cloudinary.com/demo/image/upload/inzar/incidents/x/photo.jpg",
}
CATEGORY = {"slug": "fire", "name": "Fire", "require_manual_review": False, "urgency": "high"}


def _message(text: str | None, stop_reason: str = "end_turn") -> BetaMessage:
    content = [{"type": "text", "text": text}] if text is not None else []
    return BetaMessage.model_validate(
        {
            "id": "msg_test",
            "type": "message",
            "role": "assistant",
            "model": "claude-opus-5-5",
            "content": content,
            "stop_reason": stop_reason,
            "stop_sequence": None,
            "usage": {"input_tokens": 10, "output_tokens": 5},
        }
    )


class _FakeMessages:
    def __init__(self, result: BetaMessage | Exception) -> None:
        self.result = result
        self.calls: list[dict[str, Any]] = []

    async def create(self, **kwargs: Any) -> BetaMessage:
        self.calls.append(kwargs)
        if isinstance(self.result, Exception):
            raise self.result
        return self.result


class _FakeClient:
    def __init__(self, result: BetaMessage | Exception) -> None:
        self.messages = _FakeMessages(result)
        self.beta = self


def _provider(result: BetaMessage | Exception) -> tuple[ClaudeReviewProvider, _FakeMessages]:
    client = _FakeClient(result)
    provider = ClaudeReviewProvider(
        api_key="test",
        model="claude-opus-5-5",
        effort="medium",
        timeout_seconds=5,
        client=client,  # type: ignore[arg-type]
    )
    return provider, client.messages


async def test_approval_is_marked_as_ai_reviewed() -> None:
    verdict = json.dumps({"decision": "approved", "reason": "Smoke and flames are visible."})
    provider, messages = _provider(_message(verdict))

    decision = await provider.review(INCIDENT, CATEGORY)

    assert decision.decision == "approved"
    assert decision.ai_reviewed is True
    assert decision.reason == "Smoke and flames are visible."

    request = messages.calls[0]
    assert request["model"] == "claude-opus-5-5"
    assert request["fallbacks"] == "default"
    assert request["output_config"]["format"]["type"] == "json_schema"
    image = request["messages"][0]["content"][0]
    assert image == {"type": "image", "source": {"type": "url", "url": INCIDENT["photo_url"]}}
    # The reporter's text is passed as data inside tags, after the photo.
    assert "<description>" in request["messages"][0]["content"][1]["text"]


async def test_rejection_keeps_the_reason_for_the_reporter() -> None:
    verdict = json.dumps({"decision": "rejected", "reason": "The photo shows a meme, not a fire."})
    provider, _ = _provider(_message(verdict))

    decision = await provider.review(INCIDENT, CATEGORY)

    assert decision.decision == "rejected"
    assert decision.reason == "The photo shows a meme, not a fire."


async def test_refusal_goes_to_a_moderator() -> None:
    provider, _ = _provider(_message(None, stop_reason="refusal"))

    decision = await provider.review(INCIDENT, CATEGORY)

    assert decision.decision == "needs_review"
    assert decision.ai_reviewed is False


async def test_unreadable_verdict_goes_to_a_moderator() -> None:
    provider, _ = _provider(_message("not json"))

    decision = await provider.review(INCIDENT, CATEGORY)

    assert decision.decision == "needs_review"
    assert decision.ai_reviewed is False


async def test_manual_review_category_skips_the_model() -> None:
    provider, messages = _provider(_message("{}"))

    decision = await provider.review(INCIDENT, {**CATEGORY, "require_manual_review": True})

    assert decision.decision == "needs_review"
    assert messages.calls == []


async def test_missing_photo_goes_to_a_moderator() -> None:
    provider, messages = _provider(_message("{}"))

    decision = await provider.review({**INCIDENT, "photo_url": None}, CATEGORY)

    assert decision.decision == "needs_review"
    assert messages.calls == []


async def test_connection_error_is_retryable() -> None:
    request = httpx2.Request("POST", "https://api.anthropic.com/v1/messages")
    provider, _ = _provider(anthropic.APIConnectionError(request=request))

    with pytest.raises(ReviewUnavailableError):
        await provider.review(INCIDENT, CATEGORY)


async def test_bad_request_goes_to_a_moderator() -> None:
    request = httpx2.Request("POST", "https://api.anthropic.com/v1/messages")
    response = httpx2.Response(400, request=request)
    error = anthropic.BadRequestError("Could not fetch image", response=response, body=None)
    provider, _ = _provider(error)

    decision = await provider.review(INCIDENT, CATEGORY)

    assert decision.decision == "needs_review"

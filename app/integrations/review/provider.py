from abc import ABC, abstractmethod
from typing import Any, Literal

from pydantic import BaseModel

from app.core.config import settings


class ReviewUnavailableError(Exception):
    """The reviewer could not reach a decision this time; the job should retry."""


class ReviewDecision(BaseModel):
    decision: Literal["approved", "needs_review", "rejected"]
    reason: str | None = None
    # True only when a model actually looked at the photo and description.
    # Policy decisions (auto-approve, manual mode) leave it False so the app
    # never shows "AI reviewed" for a report nobody reviewed.
    ai_reviewed: bool = False


class BaseReviewProvider(ABC):
    @abstractmethod
    async def review(
        self,
        incident_data: dict[str, Any],
        category_data: dict[str, Any],
        review_mode: str = "auto_approve",
    ) -> ReviewDecision:
        """Evaluate incident and return a ReviewDecision.

        incident_data: id, title, description, category_slug, photo_url (may be None)
        category_data: slug, name, require_manual_review, urgency
        """


class StubReviewProvider(BaseReviewProvider):
    async def review(
        self,
        incident_data: dict[str, Any],
        category_data: dict[str, Any],
        review_mode: str = "auto_approve",
    ) -> ReviewDecision:
        # If category explicitly mandates manual review, prioritize that
        if category_data.get("require_manual_review", False):
            return ReviewDecision(
                decision="needs_review",
                reason="Category requires mandatory moderator review",
            )

        # Respect the global review_mode
        if review_mode == "manual":
            return ReviewDecision(
                decision="needs_review",
                reason="System set to manual review mode",
            )

        # Default auto_approve mode
        return ReviewDecision(
            decision="approved",
            reason="Auto-approved by default policy",
        )


class FakeReviewProvider(BaseReviewProvider):
    def __init__(
        self,
        default_decision: Literal["approved", "needs_review", "rejected"] = "approved",
        fail_with_error: bool = False,
        ai_reviewed: bool = False,
    ) -> None:
        self.default_decision = default_decision
        self.fail_with_error = fail_with_error
        self.ai_reviewed = ai_reviewed
        self.calls: list[dict[str, Any]] = []

    async def review(
        self,
        incident_data: dict[str, Any],
        category_data: dict[str, Any],
        review_mode: str = "auto_approve",
    ) -> ReviewDecision:
        self.calls.append({"incident": incident_data, "category": category_data})
        if self.fail_with_error:
            raise ReviewUnavailableError("Review provider service unavailable")
        return ReviewDecision(
            decision=self.default_decision,
            reason="Fake review decision",
            ai_reviewed=self.ai_reviewed,
        )


_claude_provider: BaseReviewProvider | None = None


def get_review_provider() -> BaseReviewProvider:
    """The configured reviewer. The Claude one is reused so its HTTP pool is too."""
    global _claude_provider
    if settings.REVIEW_PROVIDER == "claude" and settings.ANTHROPIC_API_KEY:
        if _claude_provider is None:
            from app.integrations.review.claude_provider import ClaudeReviewProvider

            _claude_provider = ClaudeReviewProvider(
                api_key=settings.ANTHROPIC_API_KEY,
                model=settings.REVIEW_MODEL,
                effort=settings.REVIEW_EFFORT,
                timeout_seconds=settings.REVIEW_TIMEOUT_SECONDS,
            )
        return _claude_provider
    return StubReviewProvider()

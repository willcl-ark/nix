"""Shared domain exceptions for the Ralph review engine."""


class StaleReview(Exception):
    """The review no longer targets the current pull request head."""


class InvalidReview(ValueError):
    """Structured review output violated the expected schema or invariants."""


class ToolFailure(Exception):
    """Failure known by an evidence tool, independent of model interpretation."""

    def __init__(self, outcome, message):
        super().__init__(message)
        self.outcome = outcome


class AgyError(RuntimeError):
    """Failure running an Antigravity CLI stage."""

    def __init__(self, message, *, exit_code=None, detail=None):
        super().__init__(message)
        self.exit_code = exit_code
        self.detail = detail or message

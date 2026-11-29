"""Exceptions whose message is shown to the Discord user as an error embed."""


class UserError(Exception):
    """An expected failure with a user-facing message (facts only, one sentence)."""

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message

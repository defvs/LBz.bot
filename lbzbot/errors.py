"""Exceptions whose message is shown to the Discord user as an error embed."""


class UserError(Exception):
    """An expected failure with a user-facing message (facts only, one sentence)."""

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


TOKEN_REQUIRED = "Connect your ListenBrainz account with /login to use this."


class TokenRequired(UserError):
    """A ListenBrainz endpoint needs the invoking user's own token and none was given."""

    def __init__(self, message: str = TOKEN_REQUIRED) -> None:
        super().__init__(message)

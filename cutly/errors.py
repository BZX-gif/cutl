"""User-facing error types.

Every failure path in CUTLY raises one of these (or a subclass) with a
message written for the person using the app — what went wrong and what
they can do about it.  The UI and CLI display ``user_message`` verbatim;
nothing fails silently.
"""


class CutlyError(Exception):
    """Base class. ``user_message`` is safe to show to the user."""

    def __init__(self, user_message: str, *, detail: str = ""):
        super().__init__(user_message)
        self.user_message = user_message
        self.detail = detail

    def __str__(self) -> str:  # pragma: no cover - trivial
        if self.detail:
            return f"{self.user_message} ({self.detail})"
        return self.user_message


class FFmpegNotFoundError(CutlyError):
    """FFmpeg (required for all media work) could not be located."""


class UnsupportedMediaError(CutlyError):
    """The file is not a supported / recognisable media file."""


class CorruptMediaError(CutlyError):
    """The file looks like media but cannot be decoded / has no video."""


class ValidationError(CutlyError):
    """User input or a clip list failed validation."""


class InsufficientSpaceError(CutlyError):
    """Not enough free disk space for the requested work."""


class InsufficientMemoryError(CutlyError):
    """Available RAM is too low for the requested operation/profile."""


class AnalysisError(CutlyError):
    """Scene/audio analysis failed."""


class RenderError(CutlyError):
    """FFmpeg rendering failed.  Never raised after a fake 'success'."""


class ProjectError(CutlyError):
    """Project save/load/recovery problem."""


class SpeechUnavailableError(CutlyError):
    """Optional speech recognition is not installed/usable.  Core editing
    never depends on this."""


class CancelledError(CutlyError):
    """The user (or shutdown) cancelled the operation."""

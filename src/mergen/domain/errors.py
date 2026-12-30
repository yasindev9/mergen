"""Structured error hierarchy for mergen."""

from __future__ import annotations


class EngineError(Exception):
    """Base error carrying a machine-readable short code."""

    code: str = "engine_error"

    def __init__(self, message: str, *, code: str | None = None) -> None:
        super().__init__(message)
        if code is not None:
            self.code = code
        self.message = message


class ConfigError(EngineError):
    code = "config_error"


class ManifestError(EngineError):
    code = "manifest_invalid"


class AdapterBlockedError(EngineError):
    code = "adapter_blocked"


class AdapterTransientError(EngineError):
    code = "adapter_transient"


class RecordValidationError(EngineError):
    code = "record_invalid"


class StorageError(EngineError):
    code = "storage_error"


class ReadOnlyViolationError(EngineError):
    code = "read_only_violation"


class NotApplicableError(EngineError):
    code = "not_applicable"


class NotFoundError(EngineError):
    code = "not_found"

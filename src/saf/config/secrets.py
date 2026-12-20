"""Secret references.

A secret in ``config.yaml`` is never a literal. It is either ``{env: NAME}`` or
``{file: /path}``. Only the gateway resolves secret references, so the agent
process never sees the value.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, model_validator

# Keys whose values must never be literal strings anywhere in the config.
SECRET_KEY_HINTS = ("api_key", "apikey", "token", "password", "secret", "private_key")


class SecretError(ValueError):
    pass


class SecretRef(BaseModel):
    """``{env: NAME}`` or ``{file: /path/to/secret}``."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    env: str | None = None
    file: str | None = None

    @model_validator(mode="after")
    def _exactly_one(self) -> SecretRef:
        if (self.env is None) == (self.file is None):
            raise ValueError("a secret reference needs exactly one of `env` or `file`")
        return self

    def describe(self) -> str:
        return f"env:{self.env}" if self.env else f"file:{self.file}"

    def resolve(self) -> str:
        if self.env:
            value = os.environ.get(self.env)
            if not value:
                raise SecretError(f"environment variable {self.env} is not set")
            return value
        assert self.file is not None
        path = Path(self.file).expanduser()
        try:
            value = path.read_text().strip()
        except OSError as e:
            raise SecretError(f"cannot read secret file {path}: {e}") from e
        if not value:
            raise SecretError(f"secret file {path} is empty")
        return value

    def is_available(self) -> bool:
        try:
            self.resolve()
        except SecretError:
            return False
        return True


def find_literal_secrets(data: Any, path: str = "") -> list[str]:
    """Return config paths that hold a literal string under a secret-looking key."""
    found: list[str] = []
    if isinstance(data, dict):
        for key, value in data.items():
            here = f"{path}.{key}" if path else str(key)
            lowered = str(key).lower()
            if isinstance(value, str) and lowered.endswith(SECRET_KEY_HINTS):
                found.append(here)
            else:
                found.extend(find_literal_secrets(value, here))
    elif isinstance(data, list):
        for i, item in enumerate(data):
            found.extend(find_literal_secrets(item, f"{path}[{i}]"))
    return found

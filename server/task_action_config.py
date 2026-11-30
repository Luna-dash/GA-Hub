"""Validation models for the administrator-owned scheduled action registry file."""
from __future__ import annotations

import re
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

ACTION_ID_PATTERN = re.compile(r"[a-zA-Z0-9_-]{1,64}\Z")


class ActionParameter(BaseModel):
    model_config = ConfigDict(extra="forbid")
    label: str = ""
    kind: Literal["text", "integer", "choice"] = "text"
    choices: list[str] = Field(default_factory=list)

    def parse(self, value: object) -> str:
        if not isinstance(value, str) or not value or len(value) > 2048 or "\x00" in value:
            raise ValueError("expected a nonempty argument of at most 2048 characters")
        if self.kind == "choice" and value not in self.choices:
            raise ValueError("argument must be one of the registered choices")
        if self.kind == "integer" and not re.fullmatch(r"-?[0-9]{1,18}", value):
            raise ValueError("argument must be an integer")
        return value


class ActionRegistration(BaseModel):
    model_config = ConfigDict(extra="forbid")
    label: str
    executable: Path
    cwd: Path
    argv: list[str] = Field(default_factory=list, max_length=64)
    parameters: dict[str, ActionParameter] = Field(default_factory=dict, max_length=32)
    timeout_seconds: int = Field(default=60, ge=1, le=3600)

    @field_validator("executable", "cwd")
    @classmethod
    def absolute_path(cls, path: Path) -> Path:
        if not path.is_absolute():
            raise ValueError("registry paths must be absolute")
        return path

    def command(self, args: dict[str, str]) -> list[str]:
        if set(args) != set(self.parameters):
            raise ValueError("arguments must match the registered parameter names")
        # Only entire argv elements can be replaced. Positional values are
        # never reparsed by Gyra; registry authors must use safe CLI positions.
        values = {key: spec.parse(args[key]) for key, spec in self.parameters.items()}
        if any(not ACTION_ID_PATTERN.fullmatch(key) or "{" + key + "}" not in self.argv for key in values):
            raise ValueError("invalid parameter declarations in action registry")
        return [str(self.executable), *(values.get(token[1:-1], token) if token.startswith("{") and token.endswith("}") else token for token in self.argv)]

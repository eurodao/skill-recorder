from __future__ import annotations

from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from .learning_modes import LearningMode, required_roles_for


class SettingsError(Exception):
    """Invalid recorder settings."""


class RoleSettings(BaseModel):
    """Settings for one stream, keyed by role in RecorderSettings."""

    model_config = ConfigDict(extra="forbid")

    topic: str
    type: str
    rate_hz: float | None = None
    count: int | None = None
    dropped: int | None = None
    encoding: str | None = None
    latched: bool | None = None
    qos: str | None = None


class RecorderSettings(BaseModel):
    """Declarative Skill Recorder configuration."""

    model_config = ConfigDict(extra="forbid")

    # The required learning mode is written to the manifest.
    learning_mode: LearningMode
    output_root: str | None = None
    storage_id: str = "mcap"
    compression: str = "zstd_fast"
    roles: dict[str, RoleSettings]
    clock: dict[str, object] = Field(default_factory=dict)
    frames: dict[str, object] = Field(default_factory=dict)
    audio: dict[str, object] = Field(default_factory=dict)
    qos_profile_overrides_path: str | None = None
    max_bag_duration: float | None = None
    max_bag_size: int | None = None
    node_name: str = "skill_recorder"

    @property
    def required_roles(self) -> list[str]:
        return sorted(required_roles_for(self.learning_mode))

    @model_validator(mode="after")
    def _require_checklist_roles(self) -> RecorderSettings:
        """Reject settings that omit a role required by the learning mode."""
        required = required_roles_for(self.learning_mode)
        missing = required - set(self.roles)
        if missing:
            raise ValueError(
                f"Recorder settings for learning mode {self.learning_mode!r} are missing roles {sorted(missing)} "
                f"(required: {sorted(required)}, configured: {sorted(self.roles)})"
            )
        return self

    @classmethod
    def from_yaml(cls, path: str | Path) -> RecorderSettings:
        """Load recorder settings from YAML and report invalid fields with the file path."""
        import yaml

        p = Path(path)
        data = yaml.safe_load(p.read_text(encoding="utf-8"))
        try:
            return cls.model_validate(data)
        except ValidationError as exc:
            fields = [
                ".".join(str(x) for x in (err.get("loc") or ()))
                for err in exc.errors()
                if err.get("loc")
            ]
            detail = f"Unknown or invalid fields: {fields}" if fields else str(exc)
            raise SettingsError(f"Recorder settings validation failed for {p}: {detail}") from exc
        except Exception as exc:
            raise SettingsError(f"Recorder settings validation failed for {p}: {exc}") from exc

    def topics(self) -> list[str]:
        """Topics to pass to the underlying recorder, deduplicated in role order."""
        return list(dict.fromkeys(role.topic for role in self.roles.values()))

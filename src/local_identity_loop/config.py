"""Runtime configuration. Credentials stay in environment variables."""
import json
import os
from dataclasses import dataclass, field
from pathlib import Path


def get_data_dir(override=None) -> Path:
    direct = override or os.getenv("LOCAL_IDENTITY_DATA_DIR")
    if direct:
        return Path(direct).expanduser()
    base = os.getenv("XDG_DATA_HOME") or "~/.local/share"
    return Path(base).expanduser() / "local-identity-loop"


@dataclass
class PresenceConfig:
    provider: str = "lan"
    base_url: str = ""
    bearer_env: str = "HA_TOKEN"
    entities: dict[str, str] = field(default_factory=dict)


@dataclass
class GalleryConfig:
    models_dir: str = ""
    allow_auto_learn: bool = False
    preferred: list[str] = field(default_factory=list)


@dataclass
class EnrollmentConfig:
    stationary_prefixes: list[str] = field(default_factory=list)
    schedules: list[dict] = field(default_factory=list)
    window: int = 180


@dataclass
class GuardConfig:
    allowlist: list[str] = field(default_factory=list)
    visual_unlock: bool = False


@dataclass
class LockConfig:
    actuator: str = "dry_run"
    entity_id: str = ""
    confirm: bool = True


@dataclass
class ScorecardConfig:
    enabled: bool = True
    dedup_seconds: int = 90


@dataclass
class RTSPConfig:
    url_env: str = "CAMERA_URL"
    pin_file: str = "camera.pin"


@dataclass
class WebhookConfig:
    url_env: str = "ENROLL_WEBHOOK_URL"


@dataclass
class LoopConfig:
    data_dir: Path = field(default_factory=get_data_dir)
    presence: PresenceConfig = field(default_factory=PresenceConfig)
    gallery: GalleryConfig = field(default_factory=GalleryConfig)
    auto_enroll: EnrollmentConfig = field(default_factory=EnrollmentConfig)
    guard: GuardConfig = field(default_factory=GuardConfig)
    lock: LockConfig = field(default_factory=LockConfig)
    scorecard: ScorecardConfig = field(default_factory=ScorecardConfig)
    rtsp: RTSPConfig = field(default_factory=RTSPConfig)
    webhook: WebhookConfig = field(default_factory=WebhookConfig)


def load_config(path=None) -> LoopConfig:
    if path is None:
        return LoopConfig()
    path = Path(path)
    content = path.read_text(encoding="utf-8")
    if path.suffix.lower() in {".yaml", ".yml"}:
        try:
            import yaml
        except ImportError:
            raise ImportError("Install local-identity-loop[yaml] or use JSON") from None
        try:
            data = yaml.safe_load(content)
        except Exception as exc:
            raise ValueError("Invalid YAML configuration") from exc
    else:
        try:
            data = json.loads(content)
        except ValueError as exc:
            raise ValueError("Invalid JSON configuration") from exc
    if data is not None and not isinstance(data, dict):
        raise ValueError("Configuration root must be a mapping")
    sections = dict(data or {})
    config = LoopConfig(get_data_dir(sections.pop("data_dir", None)))
    for key, values in sections.items():
        if key not in LoopConfig.__dataclass_fields__:
            raise ValueError(f"Unknown section {key}")
        if not isinstance(values, dict):
            raise ValueError(f"Section {key} must be a mapping")
        try:
            setattr(config, key, type(getattr(config, key))(**values))
        except TypeError as exc:
            raise ValueError(f"Invalid settings in section {key}") from exc
    return config

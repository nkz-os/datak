"""Application configuration using pydantic-settings."""

from functools import lru_cache
from pathlib import Path
from typing import Any

import yaml  # type: ignore
from pydantic import BaseModel, Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

# Local store: how long a shutdown waits for queued readings to be stored. Keep it below the
# time the container runtime waits before killing the process (10 s for `docker stop`).
LOCAL_STORE_STOP_DRAIN_S_DEFAULT = 6.0
LOCAL_STORE_STOP_DRAIN_S_MAX = 600.0
# Settings whose given value was not valid and was replaced by the default; reported at start.
CONFIG_FALLBACKS: list[dict[str, Any]] = []


class DeviceMeasurement(BaseModel):
    """One measurement a platform Device accepts (from the datalogger config JSON)."""

    key: str
    sdmAttribute: str = ""  # noqa: N815 - name fixed by the platform JSON
    unit: str = ""
    # statistic -> MQTT key, e.g. {"mean": "t", "min": "tMin"}; empty = legacy single value
    statistics: dict[str, str] = {}


class DeviceRoute(BaseModel):
    """A platform Device this gateway may publish to, with its exact MQTT topic."""

    externalId: str  # noqa: N815 - name fixed by the platform JSON
    name: str = ""
    topic: str
    measurements: list[DeviceMeasurement] = []
    # Window length chosen on the platform; None = use the gateway-wide interval.
    windowSeconds: int | None = Field(default=None, ge=60, le=86400)  # noqa: N815


MODBUS_KEYS = (
    "round_budget_ms",
    "transaction_timeout_ms",
    "quarantine_max_s",
    "gateway_settle_ms",
    "read_only_endpoints",
)


class Settings(BaseSettings):
    """Application settings loaded from environment and config file."""

    model_config = SettingsConfigDict(
        env_prefix="DATAK_",
        env_nested_delimiter="__",
        extra="ignore",
    )

    # Gateway
    gateway_name: str = "DaTaK-Gateway"
    log_level: str = "INFO"
    data_dir: Path = Path("data")

    # Database (SQLite)
    database_url: str = "sqlite+aiosqlite:///data/gateway.db"
    database_echo: bool = False

    # InfluxDB
    influxdb_url: str = "http://localhost:8086"
    influxdb_token: str = "datak-dev-token"
    influxdb_org: str = "datak"
    influxdb_bucket: str = "sensors"
    influxdb_retention_days: int = 30

    # MQTT
    mqtt_broker: str = "localhost"
    mqtt_port: int = 1883
    mqtt_client_id: str = "datak-gateway"
    mqtt_username: str | None = None
    mqtt_password: str | None = None

    display_timezone: str = "UTC"

    # Digital Twin (MQTT)
    digital_twin_enabled: bool = False
    digital_twin_host: str = ""
    digital_twin_port: int = 8883
    digital_twin_topic: str = ""
    digital_twin_username: str | None = None
    digital_twin_password: str | None = None
    digital_twin_entity_type: str = "Device"
    # Platform Devices this gateway may publish to (one topic each). When empty,
    # the legacy single ``digital_twin_topic`` is used for every sensor.
    digital_twin_devices: list[DeviceRoute] = []
    # Add a "TimeInstant" field to each payload. Leave off unless the platform's
    # IoT Agent is configured to honour it; otherwise it is ignored.
    digital_twin_send_timestamp: bool = False
    # Northbound aggregation. 0 = publish every reading as it arrives. N > 0 = one
    # message per Device per N-second window aligned to the clock: each key is the
    # mean of the window's samples and TimeInstant is the window end. Raw readings
    # stay in the local store either way.
    digital_twin_publish_interval_s: int = Field(default=0, ge=0, le=3600)
    # SDM attributes (or platform keys) sent as the window's last value instead of
    # the mean: running counters, where a mean across a rollover is meaningless.
    digital_twin_last_value_attributes: list[str] = []
    # Windows waiting to be confirmed by the broker (kept on disk, see services/outbox.py).
    # The rate, in messages per second, is also the ceiling of live data.
    digital_twin_outbox_rate: int = Field(default=2, ge=1, le=50)
    digital_twin_outbox_max_days: int = Field(default=7, ge=1, le=365)
    digital_twin_outbox_max_mb: int = Field(default=100, ge=1)

    # Security
    production: bool = False  # when True, reject insecure default secrets at startup
    jwt_secret: str = "CHANGE-ME-IN-PRODUCTION"
    jwt_algorithm: str = "HS256"
    token_expire_minutes: int = 1440

    # API
    api_host: str = "0.0.0.0"
    api_port: int = 8000
    api_cors_origins: list[str] = ["http://localhost:5173", "http://localhost:3000"]

    # Reports
    reports_enabled: bool = True
    reports_output_dir: Path = Path("data/exports")

    # Metrics
    metrics_enabled: bool = True
    metrics_port: int = 9100

    # Modbus bus scheduling (see app/drivers/modbus_bus.py for the contract)
    modbus_round_budget_ms: int = 1000  # max worst-case bus time per polling round
    modbus_transaction_timeout_ms: int = 250  # default per-transaction deadline
    modbus_quarantine_max_s: int = 60  # backoff cap for unresponsive slaves
    modbus_gateway_settle_ms: int = 0  # pause after a failed transaction (slow gateways)
    # "host:port" of Modbus-TCP endpoints DaTaK must never write to (see modbus_bus.py)
    modbus_read_only_endpoints: list[str] = Field(default_factory=list)

    # Seconds a shutdown waits for readings still queued for the local store. Raise it together
    # with the container's stop grace period. A value that is not a number in (0, 600] is
    # replaced by the default and reported: a typo must not stop the logger from starting.
    local_store_stop_drain_s: float = LOCAL_STORE_STOP_DRAIN_S_DEFAULT

    @field_validator("local_store_stop_drain_s", mode="before")
    @classmethod
    def _drain_or_default(cls, v: Any) -> float:
        try:
            value = float(v)
        except (TypeError, ValueError):
            value = float("nan")
        if not 0 < value <= LOCAL_STORE_STOP_DRAIN_S_MAX:  # also False for NaN
            CONFIG_FALLBACKS.append(
                {"setting": "local_store_stop_drain_s", "given": str(v)[:40], "used": LOCAL_STORE_STOP_DRAIN_S_DEFAULT}
            )
            return LOCAL_STORE_STOP_DRAIN_S_DEFAULT
        return value

    @field_validator("data_dir", "reports_output_dir", mode="before")
    @classmethod
    def ensure_path(cls, v: Any) -> Path:
        """Convert string to Path."""
        return Path(v) if isinstance(v, str) else v

    @classmethod
    def from_yaml(cls, config_path: Path) -> "Settings":
        """Load settings from YAML config file."""
        print(f"DEBUG: Loading config from {config_path.absolute()}")
        if not config_path.exists():
            print("DEBUG: Config file not found, using defaults")
            return cls()

        with open(config_path) as f:
            config = yaml.safe_load(f) or {}

        cls._validate_modbus_section(config.get("modbus"))

        # Flatten nested config to match env var style
        flat_config: dict[str, Any] = {}

        def flatten(data: dict, prefix: str = "") -> None:
            for key, value in data.items():
                full_key = f"{prefix}{key}" if prefix else key
                if isinstance(value, dict):
                    flatten(value, f"{full_key}_")
                else:
                    flat_config[full_key] = value

        flatten(config)
        # Drop empty placeholder values so DATAK_* env vars can supply secrets
        # without being silently overridden by the yaml's blank fields.
        clean_config = {k: v for k, v in flat_config.items() if v not in (None, "")}
        settings = cls(**clean_config)
        settings._validate_runtime_secrets()
        return settings

    @classmethod
    def _validate_modbus_section(cls, modbus: Any) -> None:
        """A misspelt key would silently drop the read-only protection: fail startup."""
        if modbus is None:
            return
        if not isinstance(modbus, dict):
            raise ValueError("config 'modbus' must be a mapping")
        unknown = sorted(str(k) for k in modbus if k not in MODBUS_KEYS)
        if unknown:
            raise ValueError(
                f"unknown key(s) under 'modbus': {', '.join(unknown)} "
                f"(allowed: {', '.join(MODBUS_KEYS)})"
            )
        if "read_only_endpoints" in modbus and not isinstance(modbus["read_only_endpoints"], list):
            raise ValueError(
                "modbus.read_only_endpoints must be an explicit list "
                "(use [] for none, or leave the key out), got "
                f"{modbus['read_only_endpoints']!r}"
            )

    def _validate_runtime_secrets(self) -> None:
        if self.digital_twin_enabled and not self.digital_twin_password:
            raise ValueError(
                "digital_twin.enabled=true but no MQTT password configured. "
                "Set env var DATAK_DIGITAL_TWIN_PASSWORD (yaml field must stay empty)."
            )

        # In production, refuse to boot with insecure default secrets.
        if self.production:
            insecure: list[str] = []
            if not self.jwt_secret or self.jwt_secret == "CHANGE-ME-IN-PRODUCTION":
                insecure.append("jwt_secret (set DATAK_JWT_SECRET)")
            if not self.influxdb_token or self.influxdb_token == "datak-dev-token":
                insecure.append("influxdb_token (set DATAK_INFLUXDB_TOKEN)")
            if insecure:
                raise ValueError(
                    "production=true but insecure default secrets detected: "
                    + "; ".join(insecure)
                )

    def save_to_yaml(self, path: Path | None = None) -> None:
        """Save current settings to YAML config file.

        Secrets (jwt_secret, influxdb_token, mqtt/digital_twin passwords) are
        never persisted: they must come from environment variables on each boot
        (env-first). Pass ``path`` to write elsewhere (used by tests).
        """
        if path is None:
            path = Path("configs/gateway.yaml")
            if not path.exists():
                path = Path("/app/configs/gateway.yaml")

        # Build dict
        config = {
            "gateway": {
                "name": self.gateway_name,
                "log_level": self.log_level,
                "data_dir": str(self.data_dir),
            },
            "database": {
                "url": self.database_url,
                "echo": self.database_echo,
            },
            "influxdb": {
                "url": self.influxdb_url,
                "token": None,  # secret: set via DATAK_INFLUXDB_TOKEN
                "org": self.influxdb_org,
                "bucket": self.influxdb_bucket,
                "retention_days": self.influxdb_retention_days,
            },
            "mqtt": {
                "broker": self.mqtt_broker,
                "port": self.mqtt_port,
                "client_id": self.mqtt_client_id,
                "username": self.mqtt_username,
                "password": None,  # secret: set via DATAK_MQTT_PASSWORD
            },
            "digital_twin": {
                "enabled": self.digital_twin_enabled,
                "host": self.digital_twin_host,
                "port": self.digital_twin_port,
                "topic": self.digital_twin_topic,
                "username": self.digital_twin_username,
                "password": None,  # secret: set via DATAK_DIGITAL_TWIN_PASSWORD
                "entity_type": self.digital_twin_entity_type,
                "devices": [d.model_dump() for d in self.digital_twin_devices],
                "send_timestamp": self.digital_twin_send_timestamp,
                "publish_interval_s": self.digital_twin_publish_interval_s,
                "last_value_attributes": list(self.digital_twin_last_value_attributes),
                "outbox_rate": self.digital_twin_outbox_rate,
                "outbox_max_days": self.digital_twin_outbox_max_days,
                "outbox_max_mb": self.digital_twin_outbox_max_mb,
            },
            "security": {
                "jwt_secret": None,  # secret: set via DATAK_JWT_SECRET
                "jwt_algorithm": self.jwt_algorithm,
                "token_expire_minutes": self.token_expire_minutes,
            },
            "api": {
                "host": self.api_host,
                "port": self.api_port,
                "cors_origins": self.api_cors_origins,
            },
            "reports": {
                "enabled": self.reports_enabled,
                "output_dir": str(self.reports_output_dir),
            },
            "metrics": {
                "enabled": self.metrics_enabled,
                "port": self.metrics_port,
            },
            "modbus": {
                "round_budget_ms": self.modbus_round_budget_ms,
                "transaction_timeout_ms": self.modbus_transaction_timeout_ms,
                "quarantine_max_s": self.modbus_quarantine_max_s,
                "gateway_settle_ms": self.modbus_gateway_settle_ms,
                "read_only_endpoints": list(self.modbus_read_only_endpoints),
            },
        }

        with open(path, 'w') as f:
            yaml.dump(config, f, default_flow_style=False)

        # Clear cache so next get_settings() reloads
        get_settings.cache_clear()


@lru_cache
def get_settings() -> Settings:
    """Get cached settings instance."""
    # Try multiple paths for robustness
    possible_paths = [Path("/app/configs/gateway.yaml"), Path("configs/gateway.yaml")]
    for path in possible_paths:
        if path.exists():
             return Settings.from_yaml(path)

    print("DEBUG: No config file found in search paths")
    return Settings.from_yaml(Path("configs/gateway.yaml"))

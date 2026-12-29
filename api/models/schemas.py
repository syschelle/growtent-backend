from datetime import date
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


class StrictModel(BaseModel):
    """Base model for API request bodies that rejects unexpected fields."""

    model_config = ConfigDict(extra="forbid")


class TentPayload(StrictModel):
    name: str = Field(min_length=1, max_length=200)
    source_url: str = Field(min_length=1, max_length=2048)
    rtsp_url: str | None = Field(default=None, max_length=2048)
    shelly_main_user: str | None = Field(default=None, max_length=200)
    shelly_main_password: str | None = Field(default=None, max_length=512)
    shelly_main_password_clear: bool = False
    backend_write_enabled: bool = False
    backend_controller_url: str | None = Field(default=None, max_length=2048)
    backend_hmac_secret: str | None = None
    backend_hmac_secret_clear: bool = False
    heap_alert_enabled: bool = True
    growlight_power_alert_enabled: bool = False
    growlight_power_drop_w: float = Field(default=20.0, ge=1.0, le=1000.0)
    pot_strains: dict[str, str] = Field(default_factory=dict)
    soil_sensors: list[str] = Field(default_factory=list, max_length=3)

    @field_validator("name", "source_url", "rtsp_url", "shelly_main_user", "backend_controller_url", mode="before")
    @classmethod
    def strip_optional_strings(cls, value):
        if value is None:
            return None
        return str(value).strip()

    @field_validator("pot_strains", mode="before")
    @classmethod
    def normalize_pot_strains(cls, value):
        if not isinstance(value, dict):
            return {}
        return {
            f"pot{idx}": str(value.get(f"pot{idx}") or "").strip()
            for idx in range(1, 4)
        }

    @field_validator("soil_sensors", mode="before")
    @classmethod
    def normalize_soil_sensors(cls, value):
        if value is None:
            return ["", "", ""]
        if isinstance(value, str):
            value = [item.strip() for item in value.splitlines()]
        if not isinstance(value, list):
            return ["", "", ""]
        slots = [str(item or "").strip() for item in value[:3]]
        return (slots + ["", "", ""])[:3]


class CameraPoint(StrictModel):
    x: float = Field(ge=0, le=1, allow_inf_nan=False)
    y: float = Field(ge=0, le=1, allow_inf_nan=False)


class CameraPositionsPayload(StrictModel):
    pot1: CameraPoint | None = None
    pot2: CameraPoint | None = None
    pot3: CameraPoint | None = None


class GrowProfilePatch(StrictModel):
    targetTemperature: float | None = None
    targetVPD: float | None = None
    currentPhase: int | None = None
    floweringStart: str | None = None
    dryingStart: str | None = None

    @model_validator(mode="after")
    def validate_patch(self):
        from services.grow_write_service import validate_patch_values

        payload = self.model_dump(exclude_unset=True)
        validate_patch_values(payload)
        return self


class PhaseProfileSnapshot(StrictModel):
    currentPhase: Literal[1, 2, 3]
    floweringStart: str | None
    dryingStart: str | None


class PhaseTransitionRequest(StrictModel):
    revision: str = Field(pattern=r"^[a-f0-9]{64}$")
    expected_profile: PhaseProfileSnapshot
    on_time: str | None = Field(default=None, pattern=r"^(?:[01][0-9]|2[0-3]):[0-5][0-9]$")
    off_time: str | None = Field(default=None, pattern=r"^(?:[01][0-9]|2[0-3]):[0-5][0-9]$")
    patch: GrowProfilePatch
    confirmed: Literal[True]

    @model_validator(mode="after")
    def validate_transition(self):
        patch = self.patch.model_dump(exclude_unset=True)
        phase = patch.get("currentPhase")
        if phase not in (1, 2, 3) or set(patch) - {"currentPhase", "floweringStart", "dryingStart"}:
            raise ValueError("A valid phase is required.")
        if phase == 2 and not patch.get("floweringStart"):
            raise ValueError("A flowering date is required.")
        if phase == 3:
            if not patch.get("dryingStart") or self.on_time is not None or self.off_time is not None:
                raise ValueError("Drying requires a date and disabled light schedules.")
        elif not self.on_time or not self.off_time or self.on_time == self.off_time:
            raise ValueError("Two different light times are required.")
        return self


def normalize_flowering_weeks(value: str | None) -> str | None:
    """Store a language-independent flowering duration category."""
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError("flowering time must be short, medium or long")
    value = value.strip().casefold()
    aliases = {"": "", "short": "short", "kurz": "short", "medium": "medium", "mittel": "medium", "long": "long", "lang": "long"}
    if value not in aliases:
        raise ValueError("flowering time must be short, medium or long")
    return aliases[value]


class StrainPayload(StrictModel):
    name: str = Field(min_length=1, max_length=200)
    genetics: Literal["Sativa", "Indica", "Sativa-hybrid", "Indica-hybrid", "50/50"]
    thc: str = Field(default="", max_length=100)
    cbd: str = Field(default="", max_length=100)
    effects: str = Field(default="", max_length=2000)
    aroma: str = Field(default="", max_length=2000)
    flowering_weeks: str | None = Field(default=None, max_length=12)

    @field_validator("flowering_weeks", mode="before")
    @classmethod
    def validate_flowering_weeks(cls, value):
        return normalize_flowering_weeks(value)

    @field_validator(
        "name",
        "thc",
        "cbd",
        "effects",
        "aroma",
        mode="before",
    )
    @classmethod
    def strip_strings(cls, value):
        if value is None:
            return ""
        return str(value).strip()

    @field_validator("genetics", mode="before")
    @classmethod
    def normalize_genetics(cls, value):
        normalized = str(value or "").strip().casefold()
        if normalized == "sativa":
            return "Sativa"
        if normalized == "indica":
            return "Indica"
        compact = normalized.replace(" ", "").replace("_", "-")
        if normalized in {"sativa-hybrid", "sativa hybrid"}:
            return "Sativa-hybrid"
        if normalized in {"indica-hybrid", "indica hybrid"}:
            return "Indica-hybrid"
        if compact in {"50/50", "50-50", "50:50", "5050"} or "balanced" in normalized:
            return "50/50"
        return value


class IrrigationPlanPayload(StrictModel):
    expected_revision: int = Field(ge=0, le=4294967295, strict=True)
    enabled: bool = Field(strict=True)
    every_n_days: int = Field(ge=1, le=366, strict=True)
    offset_after_light_on_min: int = Field(ge=0, le=24 * 60, strict=True)
    last_run_date: date | None = None


class ManualIrrigationPayload(StrictModel):
    command_id: str = Field(pattern=r"^[0-9a-f]{32}$")


class ExhaustVpdPlanPayload(StrictModel):
    enabled: bool = False
    min_vpd_kpa: float = Field(default=0.6, ge=0, le=10)
    hysteresis_kpa: float = Field(default=0.05, ge=0, le=10)


class AirSensorSettings(StrictModel):
    enabled: bool = False
    host: str | None = Field(default=None, max_length=255)

    @field_validator("host", mode="before")
    @classmethod
    def strip_host(cls, value):
        if value is None:
            return None
        value = str(value).strip()
        return value or None


class AirSensorCurrent(BaseModel):
    enabled: bool
    configured: bool
    ok: bool
    cached: bool
    temperature_c: float | None = None
    humidity_percent: float | None = None
    sds_p1: float | None = None
    sds_p2: float | None = None
    age_seconds: int | None = None
    software_version: str | None = None
    last_success_at: str | None = None
    last_error: str | None = None


class AuthPayload(StrictModel):
    enabled: bool = False
    username: str | None = None
    password: str | None = None
    twofa_enabled: bool | None = None


class LoginPayload(StrictModel):
    username: str
    password: str
    token: str | None = None
    recovery_code: str | None = None

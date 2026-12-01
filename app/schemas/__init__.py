"""Every request/response shape, importable as `from app.schemas import ...`."""

from app.schemas.auth import RefreshRequest, TokenResponse, UserRegister
from app.schemas.device import DeviceRegister, DeviceResponse
from app.schemas.health import HealthResponse, ReadyResponse
from app.schemas.profile import MeResponse, ProfileResponse, ProfileUpdate
from app.schemas.settings import SettingsResponse, SettingsUpdate

__all__ = [
    "DeviceRegister",
    "DeviceResponse",
    "HealthResponse",
    "MeResponse",
    "ProfileResponse",
    "ProfileUpdate",
    "ReadyResponse",
    "RefreshRequest",
    "SettingsResponse",
    "SettingsUpdate",
    "TokenResponse",
    "UserRegister",
]

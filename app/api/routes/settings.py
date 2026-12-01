"""
GET / PATCH /settings (under /api/v1): the account's language and push preferences.
The theme is NOT here: it's per device and stays on the phone.
"""

from fastapi import APIRouter

from app.api.deps import SettingsServiceDep
from app.schemas import SettingsResponse, SettingsUpdate

router = APIRouter(prefix="/settings", tags=["Settings"])


@router.get("", response_model=SettingsResponse)
async def read_settings(service: SettingsServiceDep):
    return await service.get()


@router.patch("", response_model=SettingsResponse)
async def update_settings(body: SettingsUpdate, service: SettingsServiceDep):
    """Send only what changed, e.g. `{"pushLikes": false}` or `{"language": "fr"}`."""
    return await service.update(body)

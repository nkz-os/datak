"""Platform link routes for the logger's own web interface.

Pairing and unpairing need an administrator; the status needs any logged-in user.
The pairing code and everything the platform answers stay out of responses, logs
and the audit row: the audit row records THAT a pairing happened, never its body.
"""

from typing import Any

import structlog
from fastapi import APIRouter, HTTPException, Request, Response, status
from pydantic import BaseModel, Field

from app.api.deps import AdminUser, CurrentUser, DbSession
from app.models.audit import AuditAction, AuditLog
from app.services.platform_client import PlatformError
from app.services.platform_link import InstallIdError, platform_link

router = APIRouter(prefix="/platform-link", tags=["Platform link"])
logger = structlog.get_logger()

# Platform-side failures: only these three strings reach the browser as 502; anything else is "unreachable".
# Local refusals answer 409 (install_id_invalid, storage_failed).
_PAIR_ERRORS = ("pairing_failed", "mqtt_username_mismatch")


class PairRequest(BaseModel):
    platform_url: str = Field(max_length=2048)
    code: str = Field(max_length=256, repr=False)


async def _audit(db: DbSession, request: Request, user_id: int, action: AuditAction) -> None:
    try:
        db.add(
            AuditLog(
                user_id=user_id,
                action=action.value,
                resource_type="platform_link",
                ip_address=request.client.host if request.client else None,
            )
        )
        await db.commit()
    except Exception as exc:
        await db.rollback()
        logger.error("Audit row for the platform link not written", error_type=type(exc).__name__)


@router.post("/pair")
async def pair(body: PairRequest, request: Request, db: DbSession, user: AdminUser) -> dict[str, Any]:
    try:
        await platform_link.pair(body.platform_url, body.code)
    except ValueError:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="The platform address must start with https://",
        ) from None
    except InstallIdError:
        # A local refusal, not the platform's: 409 with its own fixed detail.
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="install_id_invalid") from None
    except PlatformError as exc:
        if exc.status is None and exc.error == "storage_failed":
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="storage_failed") from None
        detail = exc.error if exc.error in _PAIR_ERRORS else "unreachable"
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=detail) from None
    await _audit(db, request, user.id, AuditAction.PLATFORM_PAIR)
    return platform_link.status()


@router.get("")
async def get_status(_user: CurrentUser) -> dict[str, Any]:
    return platform_link.status()


@router.delete("", status_code=status.HTTP_204_NO_CONTENT)
async def unpair(request: Request, db: DbSession, user: AdminUser) -> Response:
    await platform_link.unpair()
    await _audit(db, request, user.id, AuditAction.PLATFORM_UNPAIR)
    return Response(status_code=status.HTTP_204_NO_CONTENT)

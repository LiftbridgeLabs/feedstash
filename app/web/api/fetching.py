"""For admins: whether accounts on a shared server may fetch at private addresses (Settings → Admin)."""

from dataclasses import asdict

from fastapi import APIRouter, Depends, HTTPException

from app.db.models import User
from app.errors import Conflict
from app.services import fetch_policy
from app.web.deps import DatabaseDep, SessionUserDep, SettingsDep, not_managed
from app.web.schemas import FetchingIn, FetchingOut

router = APIRouter(prefix="/api/admin/fetching", dependencies=[Depends(not_managed)])


def _admin(user: User) -> None:
    if not user.is_admin:
        raise HTTPException(status_code=403, detail="Only admins can change what the server fetches")


@router.get("", response_model=FetchingOut)
def get_fetching(user: SessionUserDep, db: DatabaseDep, settings: SettingsDep) -> FetchingOut:
    _admin(user)
    return FetchingOut(**asdict(fetch_policy.current(db, settings)))


@router.put("", response_model=FetchingOut)
def put_fetching(body: FetchingIn, user: SessionUserDep, db: DatabaseDep, settings: SettingsDep) -> FetchingOut:
    _admin(user)
    if settings.fetch_public_only is not None:
        raise Conflict("The server's FETCH_PUBLIC_ONLY setting decides this, so it can't be changed here")
    fetch_policy.set_allow_private(db, body.allow_private)
    return FetchingOut(**asdict(fetch_policy.current(db, settings)))

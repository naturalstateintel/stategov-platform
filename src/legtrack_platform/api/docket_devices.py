"""The Docket push registration (contract 4.10). App product state, no accounts.

A device is an Expo push token plus followed item and body ids and an alert
prefs blob. The device id returned by POST is the only handle to change it, so
the app keeps it private. Rows live in the ``docket_app`` schema, apart from
the substrate's legislative tables.
"""

from __future__ import annotations

import re
import uuid
from datetime import UTC, datetime
from typing import Annotated, Any

from fastapi import APIRouter, Body, Depends, Response
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy import delete, select

from ..docket.alerts import DEFAULT_PREFS
from ..docket.app_state import AppDevice, AppFollow
from ..docket.models import LocalAgendaItem, LocalBody
from .docket import DbSession, _bad, _check_zip, _err, _iso, _parse_uuid, rate_limit

router = APIRouter(prefix="/docket", tags=["docket"], dependencies=[Depends(rate_limit)])

MAX_FOLLOWS = 500
JsonBody = Annotated[Any, Body()]
_TOKEN = re.compile(r"^Expo(?:nent)?PushToken\[[A-Za-z0-9_\-:.]{8,160}\]$")


class Prefs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    tonight: bool | None = None
    decided: bool | None = None
    big_items: bool | None = None
    big_item_min_cents: int | None = Field(default=None, ge=0, le=10**13)


class DeviceIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expo_token: str
    platform: str | None = Field(default=None, pattern="^(ios|android)$")
    zip: str | None = None
    prefs: Prefs | None = None
    item_ids: list[str] = Field(default_factory=list)
    body_ids: list[str] = Field(default_factory=list)


class DevicePatch(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expo_token: str | None = None
    zip: str | None = None
    prefs: Prefs | None = None


class FollowsIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    item_ids: list[str] = Field(default_factory=list)
    body_ids: list[str] = Field(default_factory=list)


def _parse(model: type[BaseModel], data: Any) -> Any:
    """Validate a JSON body, answering with the contract's 400 shape, not FastAPI's 422."""
    try:
        return model.model_validate(data)
    except ValidationError as exc:
        first = exc.errors()[0]
        where = ".".join(str(p) for p in first.get("loc", ())) or "body"
        raise _bad(f"{where}: {first.get('msg', 'invalid')}") from None


def _token(value: str) -> str:
    if not _TOKEN.match(value or ""):
        raise _bad("expo_token is not an Expo push token.")
    return value


async def _ids(db, model, values: list[str]) -> tuple[set[uuid.UUID], list[str]]:
    """(ids that exist, ids that do not). Unknown ids are skipped, not an error,
    so one stale follow on the phone does not block saving the rest."""
    ids = {_parse_uuid(v) for v in values}
    found: set[uuid.UUID] = set()
    if ids:
        found = set((await db.execute(select(model.id).where(model.id.in_(ids)))).scalars())
    return found, sorted(str(i) for i in ids - found)


async def _set_follows(
    db, device: AppDevice, item_ids: list[str], body_ids: list[str]
) -> list[str]:
    """Replace the device's follows; returns the ids that were ignored."""
    if len(item_ids) + len(body_ids) > MAX_FOLLOWS:
        raise _bad(f"Follow at most {MAX_FOLLOWS} items and bodies.")
    items, missing_items = await _ids(db, LocalAgendaItem, item_ids)
    bodies, missing_bodies = await _ids(db, LocalBody, body_ids)
    current = {
        (f.kind, f.target_id): f
        for f in (
            await db.execute(select(AppFollow).where(AppFollow.device_id == device.id))
        ).scalars()
    }
    wanted = {("item", i) for i in items} | {("body", b) for b in bodies}
    # Keep existing rows so their created_at (when the follow started) survives.
    for key, row in current.items():
        if key not in wanted:
            await db.delete(row)
    for kind, target in wanted - set(current):
        db.add(AppFollow(device_id=device.id, kind=kind, target_id=target))
    return missing_items + missing_bodies


async def _device_out(db, device: AppDevice, ignored: list[str] | None = None) -> dict[str, Any]:
    follows = (
        (await db.execute(select(AppFollow).where(AppFollow.device_id == device.id)))
        .scalars()
        .all()
    )
    return {
        "id": str(device.id),
        "platform": device.platform,
        "zip": device.zip,
        "prefs": {**DEFAULT_PREFS, **(device.prefs or {})},
        "item_ids": sorted(str(f.target_id) for f in follows if f.kind == "item"),
        "body_ids": sorted(str(f.target_id) for f in follows if f.kind == "body"),
        "ignored_ids": ignored or [],
        "active": device.disabled_at is None,
        "created_at": _iso(device.created_at),
        "updated_at": _iso(device.updated_at),
        "last_seen_at": _iso(device.last_seen_at),
    }


def _merge_prefs(old: dict | None, new: Prefs | None) -> dict:
    out = dict(old or {})
    if new is not None:
        out.update(new.model_dump(exclude_unset=True))
    return out


async def _get(db, device_id: str) -> AppDevice:
    """The device, marked as seen: any call from the app is a check-in."""
    device = await db.get(AppDevice, _parse_uuid(device_id))
    if device is None:
        raise _err(404, "not_found", "No device with that id.")
    device.last_seen_at = datetime.now(UTC)
    return device


@router.post("/devices", status_code=201)
async def register_device(db: DbSession, response: Response, data: JsonBody = None) -> dict:
    payload = _parse(DeviceIn, data)
    token = _token(payload.expo_token)
    zip_code = _check_zip(payload.zip) if payload.zip else None
    device = (
        await db.execute(select(AppDevice).where(AppDevice.expo_token == token))
    ).scalar_one_or_none()
    if device is None:
        device = AppDevice(expo_token=token, prefs={})
        db.add(device)
    else:
        # The same token registering again (a reinstall): reuse the row.
        response.status_code = 200
        device.disabled_at = None
        device.disabled_reason = None
    device.platform = payload.platform
    device.zip = zip_code
    device.last_seen_at = datetime.now(UTC)
    device.prefs = _merge_prefs(device.prefs, payload.prefs)
    await db.flush()
    ignored = await _set_follows(db, device, payload.item_ids, payload.body_ids)
    await db.commit()
    await db.refresh(device)
    response.headers["Cache-Control"] = "no-store"
    return await _device_out(db, device, ignored)


@router.get("/devices/{device_id}")
async def get_device(device_id: str, db: DbSession, response: Response) -> dict:
    response.headers["Cache-Control"] = "no-store"
    device = await _get(db, device_id)
    await db.commit()
    await db.refresh(device)
    return await _device_out(db, device)


@router.patch("/devices/{device_id}")
async def update_device(
    device_id: str, db: DbSession, response: Response, data: JsonBody = None
) -> dict:
    payload = _parse(DevicePatch, data)
    device = await _get(db, device_id)
    fields = payload.model_fields_set
    if "expo_token" in fields and payload.expo_token is not None:
        device.expo_token = _token(payload.expo_token)
        device.disabled_at = None
        device.disabled_reason = None
    if "zip" in fields:
        device.zip = _check_zip(payload.zip) if payload.zip else None
    if "prefs" in fields:
        device.prefs = _merge_prefs(device.prefs, payload.prefs)
    await db.commit()
    await db.refresh(device)
    response.headers["Cache-Control"] = "no-store"
    return await _device_out(db, device)


@router.put("/devices/{device_id}/follows")
async def put_follows(
    device_id: str, db: DbSession, response: Response, data: JsonBody = None
) -> dict:
    payload = _parse(FollowsIn, data)
    device = await _get(db, device_id)
    ignored = await _set_follows(db, device, payload.item_ids, payload.body_ids)
    await db.commit()
    await db.refresh(device)
    response.headers["Cache-Control"] = "no-store"
    return await _device_out(db, device, ignored)


@router.delete("/devices/{device_id}", status_code=204)
async def delete_device(device_id: str, db: DbSession) -> Response:
    device = await _get(db, device_id)
    await db.execute(delete(AppFollow).where(AppFollow.device_id == device.id))
    await db.delete(device)
    await db.commit()
    return Response(status_code=204)

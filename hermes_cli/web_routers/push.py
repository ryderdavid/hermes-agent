"""Push REST (``docs/push-protocol.md``): what this gateway can send, and the device registry."""

from __future__ import annotations

from typing import Any, Optional

from fastapi import APIRouter, Body, HTTPException, Response

from hermes_cli.web_routers._common import scoped_to_thread

router = APIRouter()


def _push():
    from gateway.push.service import get_push
    return get_push()


@router.get("/api/push")
async def push_info(profile: Optional[str] = None):
    return await scoped_to_thread(profile, lambda: _push().info())


@router.put("/api/push/devices/{device_id}")
async def push_register(device_id: str, body: Any = Body(...), profile: Optional[str] = None):
    from gateway.push.registry import BadDevice
    from gateway.push.service import Unavailable
    try:
        return {"device": await scoped_to_thread(profile, lambda: _push().register(device_id, body))}
    except BadDevice as error:
        raise HTTPException(status_code=400, detail=str(error))
    except Unavailable as error:
        raise HTTPException(status_code=409, detail=str(error))


@router.delete("/api/push/devices/{device_id}", status_code=204)
async def push_unregister(device_id: str, profile: Optional[str] = None):
    await scoped_to_thread(profile, lambda: _push().unregister(device_id))
    return Response(status_code=204)

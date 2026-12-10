"""Self-build REST (``docs/self-build-protocol.md`` §6), behind the dashboard's auth like every
``/api/*`` route: the run list for a client with no socket open, and a build's APK bytes."""

from __future__ import annotations

from typing import Optional

from fastapi import APIRouter, HTTPException
from fastapi.responses import FileResponse

from hermes_cli.web_routers._common import scoped_to_thread

router = APIRouter()
APK_MEDIA_TYPE = "application/vnd.android.package-archive"


def _service():
    from gateway.selfbuild.service import get_service
    return get_service()


@router.get("/api/selfbuild/runs")
async def selfbuild_runs(limit: int = 50, include_closed: bool = True, profile: Optional[str] = None):
    """Same body as ``selfbuild.list``."""
    return await scoped_to_thread(profile, lambda: _service().list(limit, include_closed))


@router.get("/api/selfbuild/builds/{build_id}/apk")
async def selfbuild_apk(build_id: str, profile: Optional[str] = None):
    path = await scoped_to_thread(profile, lambda: _service().apk_path(build_id))
    if path is None:
        raise HTTPException(status_code=404, detail="This build has no APK")
    return FileResponse(path, media_type=APK_MEDIA_TYPE, filename=f"{build_id}.apk")

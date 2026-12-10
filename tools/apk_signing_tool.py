"""``sign_apk``: get an unsigned Android release APK signed without the key reaching the session.

OpenSpec change ``apk-signing-helper``. The session names an APK inside its own project or scratch;
the gateway copies and checks it (allow-listed package, version not older than the last signing),
asks the owner, then signs with the key from the macOS Keychain (``agent/apk_signer.py``). The result
carries only package, version, output path and digests; failures are fixed reasons.
"""

import json
import logging
from pathlib import Path

from tools.registry import registry

logger = logging.getLogger(__name__)

SIGN_APK_SCHEMA = {
    "name": "sign_apk",
    "description": (
        "Sign an unsigned Android release APK with the owner's release key. Use this after a release build "
        "(for example app/build/outputs/apk/release/app-release-unsigned.apk) instead of looking for a keystore "
        "or key.properties: those are deliberately out of your reach. The owner approves each signing. On success "
        "the signed APK is written next to the input as <name>-signed.apk and the result gives its path, package, "
        "version and SHA-256 digests. Only allow-listed apps are signed, and never at a lower version code than "
        "the last signed one."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "path": {"type": "string", "description": "The unsigned .apk file, inside this session's project or scratch."},
        },
        "required": ["path"],
    },
}

_BYPASS_REFUSAL = "signing needs your approval, which is off for this session"


def _fail(reason: str, **extra) -> str:
    return json.dumps({"success": False, "error": reason, **extra}, ensure_ascii=False)


def _approvals_bypassed() -> bool:
    """``/yolo``, ``approvals.mode: off`` and unattended turns would auto-approve: signing refuses instead."""
    from tools import approval_context
    from tools.approval import _yolo_active

    if _yolo_active() or approval_context._get_approval_mode() == "off":
        return True
    return approval_context._is_cron_approval_context() or approval_context._is_unattended_platform_approval_context()


def _check_available() -> bool:
    from agent.apk_signer import signing_available

    return signing_available()


def _handle(args, task_id=None):
    from agent.apk_signer import ApkSigner, SigningError, load_signing_config, signed_output_path
    from tools.approval import request_tool_approval
    from tools.approval_context import get_current_session_key
    from tools.file_tools_paths import _resolve_path_for_task
    from tools.scope_broker import enforce_path_access

    raw = str(args.get("path") or "").strip()
    if not raw:
        return _fail("path is required")
    cfg = load_signing_config()
    if cfg is None:
        return _fail("APK signing is not configured")

    target = Path(str(_resolve_path_for_task(raw, task_id)))
    for path, mode in ((target, "read"), (signed_output_path(target), "write")):
        _, scope_err = enforce_path_access(str(path), task_id=task_id, operation="sign_apk", access_mode=mode)
        if scope_err is not None:
            return scope_err
    if _approvals_bypassed():
        return _fail(_BYPASS_REFUSAL)

    signer = ApkSigner(cfg)
    try:
        prepared = signer.prepare(target)
    except SigningError as exc:
        logger.info("sign_apk refused: %s (%s)", exc.reason, exc.detail)
        return _fail(exc.public)

    approval = request_tool_approval(
        "sign_apk", prepared.describe(),
        rule_key=f"sign_apk:{prepared.info.package}:{prepared.info.version_code}:{prepared.input_sha256[:16]}")
    if not approval.get("approved"):
        signer.discard(prepared)
        result = {"success": False, "error": "signing was not approved"}
        for key in ("status", "message", "approval_pending"):
            if approval.get(key) is not None:
                result[key] = approval[key]
        return json.dumps(result, ensure_ascii=False)

    try:
        signed = signer.sign(prepared, origin="session", session=get_current_session_key(""))
    except SigningError as exc:
        logger.warning("sign_apk failed: %s (%s)", exc.reason, exc.detail)
        return _fail(exc.public)
    return json.dumps({"success": True, **signed}, ensure_ascii=False)


registry.register(name="sign_apk", toolset="apk_signing", schema=SIGN_APK_SCHEMA, handler=_handle,
                  check_fn=_check_available, emoji="🔏")

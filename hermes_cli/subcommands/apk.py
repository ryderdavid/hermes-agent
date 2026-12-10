"""``hermes apk sign``: sign an unsigned Android release APK from Terminal (OpenSpec apk-signing-helper).

Same signer, checks and ledger as the ``sign_apk`` tool (``agent/apk_signer.py``), without an approval
card: the owner is the one running it. The key comes from the macOS Keychain; nothing secret is printed.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

from hermes_cli.subcommands._shared import add_json_flag


def _cmd_apk_sign(args) -> int:
    from agent.apk_signer import SigningError, sign_apk

    try:
        result = sign_apk(Path(args.apk).expanduser().absolute(), origin="terminal")
    except SigningError as exc:
        if args.json:
            print(json.dumps({"success": False, "error": exc.public}))
        else:
            print(f"Not signed: {exc.public}", file=sys.stderr)
            if exc.detail:
                print(f"  ({exc.detail})", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps({"success": True, **result}))
    else:
        resign = " (re-sign of an already signed version)" if result["resign"] else ""
        print(f"Signed {result['package']} {result['version_name']} "
              f"(versionCode {result['version_code']}){resign}\n"
              f"  {result['output']}\n"
              f"  APK SHA-256:         {result['apk_sha256']}\n"
              f"  Certificate SHA-256: {result['cert_sha256']}")
    return 0


def build_apk_parser(subparsers) -> None:
    """Attach the ``apk`` subcommand to ``subparsers``."""
    apk_parser = subparsers.add_parser(
        "apk", help="Android APK helpers (signing)",
        description="Android APK helpers. Signing uses the apk_signing config and the macOS Keychain.")
    actions = apk_parser.add_subparsers(dest="apk_action", required=True)
    sign_parser = actions.add_parser(
        "sign", help="Sign an unsigned release APK with the configured key",
        description="Sign an allow-listed app's unsigned release APK and write <name>-signed.apk next to it. "
            "Refuses unknown packages and version codes lower than the last signed one. "
            "Exit 0: signed; 1: refused or failed.")
    sign_parser.add_argument("apk", metavar="APK", help="The unsigned .apk file")
    add_json_flag(sign_parser, "Print one JSON object on stdout")
    sign_parser.set_defaults(func=_cmd_apk_sign)

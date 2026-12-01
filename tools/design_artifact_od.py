"""Open Design daemon client for ``design_artifact_export`` (read, export, restore; never delete).

The Mac deployment (``~/Code/HomeAgentic/open-design/deployment``) runs the daemon inside a Colima
container with no published port; loopback requests inside the container need no token. The client
therefore runs a tiny ``node`` fetch script through the configured exec prefix (default
``docker --context colima-open-design exec -i open-design``), exactly the access path the stdio MCP
server uses. No credential is read, passed or stored.

Only four daemon routes are used, all of them the ones the Open Design web UI itself calls:

- ``GET  /api/projects/<p>/files``                                project file inventory (name, size, mtime)
- ``GET  /api/projects/<p>/files/<entry>/versions``              entry-file version history
- ``POST /api/projects/<p>/export/html``                          standalone HTML of the CURRENT entry
- ``POST /api/projects/<p>/files/<entry>/versions/<v>/restore``   copy an older version to a new head

Config (``config.yaml``)::

    design_artifacts:
      enabled: true                       # opt-in; the tool is hidden until set
      open_design:
        command: [/opt/homebrew/bin/docker, --context, colima-open-design, exec, -i, open-design]
        daemon_url: http://127.0.0.1:7456
        allowed_projects: ["hermes-*"]    # optional fnmatch scope; empty = any valid id
"""

from __future__ import annotations

import fnmatch
import json
import subprocess
import urllib.parse
from dataclasses import dataclass
from typing import Any, Optional, Sequence

from tools.design_artifact_store import ExportRejected

DEFAULT_COMMAND = ("/opt/homebrew/bin/docker", "--context", "colima-open-design", "exec", "-i", "open-design")
DEFAULT_DAEMON_URL = "http://127.0.0.1:7456"
_TIMEOUT_S = 90
_MAX_STDOUT = 16 * 1024 * 1024

# Runs inside the container. argv[1] is JSON [method, url, body|null]; prints one JSON envelope.
_FETCH_JS = r"""
const [method, url, body] = JSON.parse(process.argv[1]);
(async () => {
  const r = await fetch(url, {method, headers: {'content-type': 'application/json'},
                              body: body == null ? undefined : JSON.stringify(body)});
  const text = await r.text();
  process.stdout.write(JSON.stringify({status: r.status,
    external: r.headers.get('x-open-design-external-dependencies'), body: text}));
})().catch(e => { process.stdout.write(JSON.stringify({status: 0, error: String(e)})); process.exit(3); });
"""


@dataclass
class OdVersion:
    id: str
    version: int
    current: bool
    source: str
    content_digest: str


@dataclass
class OdFile:
    name: str
    size: int
    mtime: float


@dataclass
class OdExport:
    html: str
    external_dependencies: Optional[int]


def design_config() -> dict[str, Any]:
    from hermes_cli.config import load_config_readonly
    section = load_config_readonly().get("design_artifacts")
    return section if isinstance(section, dict) else {}


class OpenDesignClient:
    def __init__(self, command: Sequence[str] = DEFAULT_COMMAND, daemon_url: str = DEFAULT_DAEMON_URL,
                 allowed_projects: Sequence[str] = ()) -> None:
        self.command = [str(part) for part in command]
        self.daemon_url = daemon_url.rstrip("/")
        self.allowed_projects = [str(p) for p in allowed_projects if p]

    @classmethod
    def from_config(cls, cfg: Optional[dict[str, Any]] = None) -> OpenDesignClient:
        od = (cfg if cfg is not None else design_config()).get("open_design") or {}
        command = od.get("command") or DEFAULT_COMMAND
        if not isinstance(command, (list, tuple)) or not all(isinstance(p, str) for p in command):
            raise ExportRejected("config_invalid", "design_artifacts.open_design.command must be a list of strings")
        return cls(command, str(od.get("daemon_url") or DEFAULT_DAEMON_URL), od.get("allowed_projects") or ())

    # -- scope ---------------------------------------------------------------------------------------

    def check_scope(self, project_id: str) -> None:
        if self.allowed_projects and not any(fnmatch.fnmatchcase(project_id, p) for p in self.allowed_projects):
            raise ExportRejected("project_out_of_scope", f"Open Design project {project_id} is outside "
                                 "design_artifacts.open_design.allowed_projects", project_id=project_id)

    # -- transport -----------------------------------------------------------------------------------

    def _call(self, method: str, path: str, body: Optional[dict[str, Any]] = None) -> dict[str, Any]:
        payload = json.dumps([method, self.daemon_url + path, body])
        try:
            proc = subprocess.run([*self.command, "node", "-e", _FETCH_JS, payload], stdin=subprocess.DEVNULL,
                                  capture_output=True,
                                  timeout=_TIMEOUT_S, check=False)
        except FileNotFoundError as exc:
            raise ExportRejected("open_design_unreachable", f"Open Design exec command not found: {exc}") from exc
        except subprocess.TimeoutExpired as exc:
            raise ExportRejected("open_design_unreachable", "Open Design did not answer in time") from exc
        out = proc.stdout[:_MAX_STDOUT]
        try:
            envelope = json.loads(out.decode("utf-8"))
        except ValueError as exc:
            err = proc.stderr.decode("utf-8", "replace").strip()[-300:]
            raise ExportRejected("open_design_unreachable", f"Open Design is not reachable ({err or proc.returncode})"
                                 ) from exc
        if envelope.get("status", 0) == 0:
            raise ExportRejected("open_design_unreachable", f"Open Design is not reachable: {envelope.get('error')}")
        return envelope

    @staticmethod
    def _api_error(envelope: dict[str, Any]) -> tuple[str, str]:
        try:
            err = json.loads(envelope.get("body") or "{}").get("error") or {}
        except ValueError:
            err = {}
        if isinstance(err, dict):
            return str(err.get("code") or envelope.get("status")), str(err.get("message") or "")[:300]
        return str(envelope.get("status")), str(err)[:300]

    @staticmethod
    def _q(value: str) -> str:
        return "/".join(urllib.parse.quote(seg, safe="") for seg in value.split("/"))

    # -- routes --------------------------------------------------------------------------------------

    def files(self, project_id: str) -> list[OdFile]:
        """Every project file the daemon lists (it skips dotfiles, sidecars and dependency trees)."""
        env = self._call("GET", f"/api/projects/{self._q(project_id)}/files")
        if env["status"] != 200:
            code, msg = self._api_error(env)
            raise ExportRejected("open_design_error", f"Open Design file list failed: {code} {msg}",
                                 od_status=env["status"], od_code=code)
        out = []
        for f in json.loads(env["body"]).get("files") or []:
            if isinstance(f, dict) and isinstance(f.get("name"), str) and f.get("type", "file") == "file":
                out.append(OdFile(f["name"], int(f.get("size") or 0), float(f.get("mtime") or 0)))
        return out

    def versions(self, project_id: str, entry: str) -> list[OdVersion]:
        env = self._call("GET", f"/api/projects/{self._q(project_id)}/files/{self._q(entry)}/versions")
        if env["status"] != 200:
            code, msg = self._api_error(env)
            raise ExportRejected("open_design_error", f"Open Design versions failed: {code} {msg}",
                                 od_status=env["status"], od_code=code)
        data = json.loads(env["body"])
        return [OdVersion(str(v.get("id")), int(v.get("version") or 0), bool(v.get("current")),
                          str(v.get("source") or ""), str(v.get("contentDigest") or ""))
                for v in data.get("versions") or []]

    def export_html(self, project_id: str, entry: str, title: str) -> OdExport:
        env = self._call("POST", f"/api/projects/{self._q(project_id)}/export/html",
                         {"fileName": entry, "title": title})
        if env["status"] != 200:
            code, msg = self._api_error(env)
            raise ExportRejected("open_design_export_failed", f"Open Design export failed: {code} {msg}",
                                 od_status=env["status"], od_code=code)
        external = str(env.get("external") or "")
        return OdExport(env["body"], int(external) if external.isdigit() else None)

    def restore(self, project_id: str, entry: str, version_id: str) -> OdVersion:
        env = self._call("POST", f"/api/projects/{self._q(project_id)}/files/{self._q(entry)}/versions/"
                         f"{self._q(version_id)}/restore", {})
        if env["status"] != 200:
            code, msg = self._api_error(env)
            raise ExportRejected("open_design_error", f"Open Design restore failed: {code} {msg}",
                                 od_status=env["status"], od_code=code)
        v = json.loads(env["body"]).get("version") or {}
        if not v.get("id"):
            raise ExportRejected("open_design_error", "Open Design restored the file but recorded no version")
        return OdVersion(str(v["id"]), int(v.get("version") or 0), bool(v.get("current", True)),
                         str(v.get("source") or ""), str(v.get("contentDigest") or ""))

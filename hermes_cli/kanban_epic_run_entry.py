"""Starting an epic run from the owner's chat: the chat agent's tools and ``/epic start`` (hermes-agent-dkt.41).

Design Decisions 2 and 14 of ``beads-epic-runner``; the kickoff itself is
``kanban_epic_run_start`` (proposal, digest, bound confirmation). This module binds it to a chat:

* :func:`propose_for_chat` builds the proposal from the chat agent's inputs (``propose_run``),
  records it as the chat's **pending** proposal for that epic and returns it in plain words with
  its digest. A chat has one pending proposal per epic: a new proposal (an edited term) replaces
  the one before, so the earlier digest can no longer be confirmed and the person must say yes
  again.
* :func:`confirm_for_chat` confirms the pending proposal whose digest the person saw, with the
  chat's origin (session id and resolved profile home). ``confirm_start`` re-reads Beads and the
  branch first; a change refuses with ``proposal_changed``, and the new proposal becomes the
  pending one, to show and ask again. A proposal made in the same agent turn is refused: the
  person has not answered it yet.
* Pending proposals are JSON files under the board root's ``epic-proposals/`` folder, one per
  chat (home + session) and epic. They hold the inputs, so the confirmation rebuilds exactly the
  proposal that was shown, plus that proposal, to say what changed.

Refusals come back as plain sentences (:func:`refusal_text`). Nothing here starts a run without
a digest the person saw.
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import time
from pathlib import Path
from typing import Any, Iterable, Mapping, Optional

from hermes_cli import kanban_epic_run_start as start

PENDING_DIR = "epic-proposals"
SHORT_DIGEST = 12
INPUT_KEYS = ("repo_path", "fork_branch", "staging_target", "deploy_grant", "default_route",
              "route_overrides", "criteria", "scopes", "required", "width_limit", "change_dir",
              "unresolved")

_WHERE = {"checkout": "on a checkout", "staging": "on staging"}
_TERMS = {
    "epic_title": "the epic's title", "epic_text": "the epic's description, design or notes",
    "repo": "the repository, fork branch, branch head or staging target",
    "deploy_grant": "the deploy grant", "routes": "the worker routes",
    "required": "the required issues, their descriptions, criteria, probes or scopes",
    "outside_dependencies": "dependencies outside the run", "width": "the expected width",
    "unresolved": "the unresolved choices", "card_limits": "the card limits",
    "beads": "the Beads location", "snapshot": "the OpenSpec change or snapshot inputs",
}


class EntryError(ValueError):
    """The chat cannot propose or confirm (no repository named, no stored session...)."""


# --------------------------------------------------------------------------
# Pending proposals: one per chat and epic
# --------------------------------------------------------------------------

def _chat_file(board_root: str, origin: Mapping, epic_id: str) -> Path:
    key = hashlib.sha256("\0".join((origin["home"], origin["session_id"], epic_id)).encode()).hexdigest()[:32]
    return Path(board_root) / PENDING_DIR / f"{key}.json"


def _write_json(path: Path, data: Mapping) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(data, sort_keys=True), encoding="utf-8")
    os.replace(tmp, path)


def save_pending(board_root: str, origin: Mapping, inputs: Mapping, proposal: Mapping, *,
                 turn_id: str = "") -> None:
    """Record ``proposal`` as the chat's pending proposal for its epic, replacing any earlier one."""
    _write_json(_chat_file(board_root, origin, proposal["epic_id"]), {
        "digest": proposal["digest"], "epic_id": proposal["epic_id"], "origin": dict(origin),
        "inputs": dict(inputs), "proposal": dict(proposal), "turn_id": turn_id or "",
        "created_at": int(time.time())})


def _pending_records(board_root: str, home: str, session_ids: Iterable[str]) -> list[dict]:
    folder = Path(board_root) / PENDING_DIR
    ids = set(session_ids)
    out = []
    for path in sorted(folder.glob("*.json")) if folder.is_dir() else []:
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        origin = record.get("origin") or {}
        if origin.get("home") == home and origin.get("session_id") in ids:
            record["_path"] = str(path)
            out.append(record)
    return out


def find_pending(board_root: str, home: str, session_ids: Iterable[str], digest: str) -> Optional[dict]:
    """The chat's pending proposal whose digest starts with ``digest`` (at least
    :data:`SHORT_DIGEST` characters), or ``None``."""
    digest = (digest or "").strip().lower()
    if len(digest) < SHORT_DIGEST:
        return None
    found = [r for r in _pending_records(board_root, home, session_ids) if str(r.get("digest")).startswith(digest)]
    return found[0] if len(found) == 1 else None


def _drop_pending(record: Mapping) -> None:
    try:
        Path(record["_path"]).unlink()
    except (KeyError, OSError):
        pass


# --------------------------------------------------------------------------
# Inputs
# --------------------------------------------------------------------------

def _current_branch(repo: str) -> Optional[str]:
    try:
        proc = subprocess.run(["git", "-C", repo, "symbolic-ref", "--quiet", "--short", "HEAD"],
                              capture_output=True, text=True, timeout=30, stdin=subprocess.DEVNULL, check=False)
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    return (proc.stdout or "").strip() or None


def resolve_inputs(inputs: Mapping, *, cwd: Optional[str] = None) -> dict:
    """Fill the defaults a chat may leave out: the repository (the chat's working directory), the
    fork branch (the repository's current branch) and a change folder relative to the repository.
    A missing change folder becomes a blocking unresolved choice, shown in the proposal."""
    out = {k: inputs[k] for k in INPUT_KEYS if inputs.get(k) is not None}
    repo = out.get("repo_path") or cwd
    if not repo:
        raise EntryError("Name the repository that holds the epic's Beads issues.")
    repo = str(Path(str(repo)).expanduser().resolve())
    if not Path(repo).is_dir():
        raise EntryError(f"The repository {repo} does not exist on this machine.")
    out["repo_path"] = repo
    if not out.get("fork_branch"):
        branch = _current_branch(repo)
        if not branch:
            raise EntryError(f"{repo} is not on a branch; name the fork branch the run should integrate into.")
        out["fork_branch"] = branch
    if out.get("change_dir"):
        change = Path(str(out["change_dir"])).expanduser()
        out["change_dir"] = str((change if change.is_absolute() else Path(repo) / change).resolve())
    questions = [dict(q) for q in out.get("unresolved") or [] if q.get("key") != "no_change_dir"]
    if not out.get("change_dir"):
        questions.append({"key": "no_change_dir", "blocking": True,
                          "question": "No OpenSpec change folder is named for the run's frozen snapshot."})
    out["unresolved"] = questions
    return out


# --------------------------------------------------------------------------
# Plain words
# --------------------------------------------------------------------------

def short(digest: str) -> str:
    return str(digest)[:SHORT_DIGEST]


def _route(route: Optional[Mapping]) -> str:
    return f"{route['provider']} / {route['model']}" if route else "none chosen"


def _probe(probe: Optional[Mapping]) -> str:
    if not probe:
        return "no probe yet"
    where = _WHERE.get(probe["where"]) or f"as an observation by {probe.get('observer') or 'owner'}"
    command = f" (`{probe['command']}`)" if probe.get("command") else ""
    return f"probe: {probe['check']}{command}, expects {probe['expected']}, runs {where}"


def _text_sizes(source: Any) -> str:
    """How much Beads text a worker is given, e.g. "description 1,234 characters; no design; no notes".
    A proposal saved before these were terms shows "no ..." for each."""
    source = source if isinstance(source, Mapping) else {}
    parts = []
    for field in start.ISSUE_TEXT_FIELDS:
        n = len(str(source.get(field) or "").strip())
        parts.append(f"{field} {n:,} character{'' if n == 1 else 's'}" if n else f"no {field}")
    return "; ".join(parts)


def format_proposal(proposal: Mapping) -> str:
    """The proposal in plain words, for the chat to show the person as it is."""
    repo = proposal["repo"]
    width = proposal["width"]
    blocking = [q for q in proposal["unresolved"] if q["blocking"]]
    lines = [
        f"Proposal to run epic {proposal['epic_id']} ({proposal['epic_title'] or 'untitled'}).",
        f"Repository: {repo['path']}" + (f" ({repo['identity']})" if repo.get("identity") else "") + ".",
        f"Fork branch: {repo['fork_branch']} at {repo['base_sha'][:12]}.",
        f"Staging: {repo.get('staging_target') or 'none named'}; deploy to staging "
        + ("granted." if proposal["deploy_grant"] else "not granted."),
        f"Worker route: {_route(proposal['routes']['default'])}.",
        f"OpenSpec change: {proposal['snapshot'].get('change_dir') or 'none named'}.",
        f"Epic text every worker is given: {_text_sizes(proposal.get('epic_text'))}.",
        f"Required issues ({len(proposal['required'])}):",
    ]
    for req in proposal["required"]:
        extra = [f"scope {', '.join(req['scope'])}" if req["scope"] else "no scope (runs alone)"]
        if req["route_override"]:
            extra.append(f"route {_route(req['route'])}")
        if req["depends_on"]:
            extra.append(f"waits on {', '.join(req['depends_on'])}")
        lines.append(f"  {req['issue_id']}: {req['title']} ({'; '.join(extra)})")
        lines.append(f"    Beads text: {_text_sizes(req)}")
        lines.extend(f"    - {c['text']}: {_probe(c['probe'])}" for c in req["criteria"])
        if not req["criteria"]:
            lines.append("    - no acceptance criteria")
    why = "; ".join(r["detail"] for r in width["reasons"]) or "nothing limits it"
    lines.append(f"Expected width: {width['expected']} of {width['limit']} at once"
                 + (f" ({', '.join(width['start_now'])})" if width["start_now"] else "") + f". Why: {why}.")
    if proposal["unresolved"]:
        lines.append("Unresolved:")
        lines.extend(f"  - {'must be settled before the run can start' if q['blocking'] else 'noted'}: "
                     f"{q['question']}" for q in proposal["unresolved"])
    else:
        lines.append("Unresolved: none.")
    lines.append(f"Digest: {short(proposal['digest'])}.")
    lines.append("This cannot start until the choices marked 'must be settled' are answered." if blocking
                 else "Nothing starts until you confirm this exact proposal.")
    return "\n".join(lines)


def changed_terms(before: Optional[Mapping], after: Mapping) -> list[str]:
    """What differs between the proposal a person saw and the new one, in words."""
    if not before:
        return []
    return [_TERMS.get(k, k) for k in sorted(set(before) | set(after))
            if k != "digest" and before.get(k) != after.get(k)]


def refusal_text(refused: start.StartRefused, *, epic_id: str, before: Optional[Mapping] = None) -> str:
    """A kickoff refusal in plain words."""
    if refused.reason == "run_unfinished":
        return (f"The run did not start: epic {epic_id} already has an unfinished run, "
                f"{refused.run_id} ({refused.run_status}). Use that run (/epic status) instead of starting another.")
    if refused.reason == "proposal_changed":
        what = changed_terms(before, refused.proposal or {})
        because = f" ({', '.join(what)})" if what else ""
        return ("The run did not start: the proposal changed since it was shown" + because + ", so that "
                "confirmation no longer applies. Here is the new proposal; it needs a new yes.")
    if refused.reason == "unresolved":
        blocking = [q["question"] for q in (refused.proposal or {}).get("unresolved", []) if q["blocking"]]
        return "The run did not start: these must be settled first:\n" + "\n".join(f"  - {q}" for q in blocking)
    return f"The run did not start: {refused}"


# --------------------------------------------------------------------------
# Propose and confirm
# --------------------------------------------------------------------------

def _check_origin(origin: Mapping) -> dict:
    session_id, home = origin.get("session_id"), origin.get("home")
    if not session_id:
        raise EntryError("This chat has no stored session, so a run could not name it as its origin.")
    if not home:
        raise EntryError("This chat's profile home is unknown.")
    return {"session_id": str(session_id), "home": str(Path(str(home)).expanduser().resolve())}


def propose_for_chat(conn, *, board_root: str, origin: Mapping, epic_id: str, cwd: Optional[str] = None,
                     revise: Optional[str] = None, session_ids: Iterable[str] = (), turn_id: str = "",
                     reader: Any = None, **inputs: Any) -> dict:
    """Build and record this chat's proposal for ``epic_id``. ``revise`` names an earlier proposal of
    this chat (its digest) whose inputs the given ones replace. Returns ``{"outcome": "proposed",
    "digest", "short_digest", "blocking", "proposal", "text"}`` or a refusal (``outcome`` ``refused``)."""
    origin = _check_origin(origin)
    epic_id = str(epic_id or "").strip()
    if revise:
        base = find_pending(board_root, origin["home"], {origin["session_id"], *session_ids}, revise)
        if base is None:
            return _refused("unknown_proposal", _unknown_text(revise))
        epic_id = epic_id or base["epic_id"]
        if base["epic_id"] != epic_id:
            return _refused("unknown_proposal", f"Proposal {short(revise)} is for epic {base['epic_id']}, "
                            f"not {epic_id}.")
        inputs = {**base["inputs"], **{k: v for k, v in inputs.items() if v is not None}}
    if not epic_id:
        raise EntryError("Name the epic to run.")
    resolved = resolve_inputs(inputs, cwd=cwd)
    try:
        proposal = start.propose_run(conn, epic_id=epic_id, reader=reader, **resolved)
    except start.StartRefused as refused:
        return _refused(refused.reason, refusal_text(refused, epic_id=epic_id), run_id=refused.run_id)
    save_pending(board_root, origin, resolved, proposal, turn_id=turn_id)
    return _proposed(proposal)


def confirm_for_chat(conn, *, board_root: str, origin: Mapping, digest: str, session_ids: Iterable[str] = (),
                     turn_id: str = "", reader: Any = None) -> dict:
    """Confirm the chat's pending proposal whose digest the person saw. Returns ``{"outcome":
    "started", "run_id", "text"}``, or a refusal; a ``proposal_changed`` refusal carries the new
    proposal (now the pending one) to show and ask again."""
    origin = _check_origin(origin)
    record = find_pending(board_root, origin["home"], {origin["session_id"], *session_ids}, digest)
    if record is None:
        return _refused("unknown_proposal", _unknown_text(digest))
    if turn_id and record.get("turn_id") == turn_id:
        return _refused("not_answered", "The run did not start: this proposal was made in this same turn, so the "
                        "person has not answered it. Show it to them and wait for their yes.")
    try:
        run_id = start.confirm_start(conn, confirmed_digest=record["digest"], origin=origin,
                                     board_root=board_root, epic_id=record["epic_id"], reader=reader,
                                     **record["inputs"])
    except start.StartRefused as refused:
        text = refusal_text(refused, epic_id=record["epic_id"], before=record.get("proposal"))
        out = _refused(refused.reason, text, run_id=refused.run_id)
        if refused.reason == "proposal_changed" and refused.proposal:
            save_pending(board_root, origin, record["inputs"], refused.proposal)
            new = _proposed(refused.proposal)
            out.update({k: new[k] for k in ("digest", "short_digest", "blocking", "proposal")})
            out["text"] += "\n\n" + new["text"]
        return out
    except start.ProposalError as exc:
        return _refused("invalid", f"The run did not start: {exc}.")
    _drop_pending(record)
    return {"ok": True, "outcome": "started", "run_id": run_id, "epic_id": record["epic_id"],
            "text": (f"Run {run_id} started for epic {record['epic_id']} from the proposal you confirmed "
                     f"({short(record['digest'])}). To see its progress, type /epic status in this chat; it is "
                     "a chat command, not a terminal or `hermes` CLI command.")}


def _proposed(proposal: Mapping) -> dict:
    blocking = [q["question"] for q in proposal["unresolved"] if q["blocking"]]
    return {"ok": True, "outcome": "proposed", "epic_id": proposal["epic_id"], "digest": proposal["digest"],
            "short_digest": short(proposal["digest"]), "blocking": blocking, "proposal": dict(proposal),
            "text": format_proposal(proposal)}


def _refused(reason: str, text: str, **extra: Any) -> dict:
    return {"ok": False, "outcome": "refused", "reason": reason, "text": text,
            **{k: v for k, v in extra.items() if v is not None}}


def _unknown_text(digest: str) -> str:
    return (f"The run did not start: {short(digest or '?') or '?'} is not the latest proposal shown in this chat. "
            "It was replaced by a newer proposal, or it was never made here. Show the latest proposal and "
            "confirm its digest.")


# --------------------------------------------------------------------------
# /epic start <epic> [repo]
# --------------------------------------------------------------------------

def start_command(args: str, *, origin: Mapping, cwd: Optional[str] = None, session_ids: Iterable[str] = (),
                  db_path: Optional[Path] = None) -> str:
    """``/epic start <epic> [repo]``: the proposal for the chat, with the defaults this chat can fill,
    on the current board. The chat agent fills probes, routes and scopes from here (``revise``)."""
    from hermes_cli import kanban_db as kb
    from hermes_cli.kanban_db_connect import connect_closing
    from hermes_cli.kanban_epic_snapshot import board_root_for_db
    words = (args or "").split()
    if not words:
        return "Usage: /epic start <epic> [repo path]"
    epic_id, repo = words[0], (words[1] if len(words) > 1 else None)
    path = Path(db_path) if db_path is not None else kb.kanban_db_path()
    try:
        with connect_closing(path) as conn:
            result = propose_for_chat(conn, board_root=str(board_root_for_db(path)), origin=origin,
                                      epic_id=epic_id, cwd=cwd, repo_path=repo, session_ids=session_ids)
    except (EntryError, start.ProposalError) as exc:
        return f"No proposal: {exc}"
    if result["outcome"] != "proposed":
        return result["text"]
    return (result["text"] + "\n\nTell me what to change (probes, routes, scopes, staging), or say "
            f"\"confirm {result['short_digest']}\" to start exactly this.")


__all__ = [
    "INPUT_KEYS",
    "PENDING_DIR",
    "EntryError",
    "changed_terms",
    "confirm_for_chat",
    "find_pending",
    "format_proposal",
    "propose_for_chat",
    "refusal_text",
    "resolve_inputs",
    "save_pending",
    "start_command",
]

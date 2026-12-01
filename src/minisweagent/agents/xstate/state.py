"""Model-owned part of the state: ```state``` patches, validation and rendering of the state block."""

import json
import re
from dataclasses import dataclass, field

STATUSES = ("todo", "in_progress", "done", "blocked")
MAX_STR = 300
MAX_CMD = 1000
MAX_LIST_ITEMS = 10
PATCH_RE = re.compile(r"```state[ \t]*\n(.*?)```", re.S)
ID_RE = re.compile(r"[A-Za-z][\w\-]{0,15}")
HANDLE_RE = re.compile(r"H\d+")


@dataclass
class ModelState:
    requirements: dict = field(default_factory=dict)
    """id -> {"text": str, "status": str}"""
    code: dict = field(default_factory=dict)
    """handle id -> why it matters"""
    findings: list = field(default_factory=list)
    rejected: list = field(default_factory=list)
    next: str = ""
    facts: list = field(default_factory=list)
    verify_cmd: str = ""
    repro_cmd: str = ""


def extract_patches(text: str) -> list[str]:
    return [m.group(1).strip() for m in PATCH_RE.finditer(text or "")]


def _string(value, where: str, errors: list[str], limit: int = MAX_STR) -> str | None:
    if not isinstance(value, str):
        errors.append(f"{where}: expected a string")
        return None
    value = value.strip()
    if len(value) > limit:
        errors.append(f"{where}: longer than {limit} characters")
        return None
    return value


def _string_list(value, where: str, errors: list[str]) -> list[str] | None:
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, list):
        errors.append(f"{where}: expected a list of strings")
        return None
    if len(value) > MAX_LIST_ITEMS:
        errors.append(f"{where}: at most {MAX_LIST_ITEMS} items per block")
        return None
    out = []
    for i, item in enumerate(value):
        s = _string(item, f"{where}[{i}]", errors)
        if s is None:
            return None
        out.append(s)
    return out


def _object(value, where: str, errors: list[str]) -> dict | None:
    if not isinstance(value, dict):
        errors.append(f"{where}: expected an object")
        return None
    return value


def apply_patch(state: ModelState, raw: str, handle_ids: set[str]) -> tuple[list[str], list[str]]:
    """Validate the whole patch, then apply it. Returns (changed keys, errors); nothing is applied on error."""
    try:
        patch = json.loads(raw)
    except json.JSONDecodeError as e:
        return [], [f"invalid JSON: {e.msg} (line {e.lineno}, column {e.colno})"]
    if not isinstance(patch, dict):
        return [], ["the state block must be a JSON object"]
    errors: list[str] = []
    ops: list[tuple] = []
    for key, value in patch.items():
        if key == "requirements":
            reqs = _object(value, "requirements", errors) or {}
            for rid, req in reqs.items():
                where = f"requirements.{rid}"
                if not ID_RE.fullmatch(str(rid)):
                    errors.append(f"{where}: ids are short names such as R1")
                    continue
                if req is None:
                    ops.append(("req", rid, None))
                    continue
                if isinstance(req, str):
                    req = {"status": req}
                req = _object(req, where, errors)
                if req is None:
                    continue
                unknown = set(req) - {"text", "status"}
                if unknown:
                    errors.append(f"{where}: unknown fields {sorted(unknown)}")
                    continue
                text = _string(req["text"], f"{where}.text", errors) if "text" in req else None
                status = req.get("status", "todo" if rid not in state.requirements else None)
                if status is not None and status not in STATUSES:
                    errors.append(f"{where}.status: must be one of {', '.join(STATUSES)}")
                    continue
                if rid not in state.requirements and not text:
                    errors.append(f"{where}: a new requirement needs a text")
                    continue
                ops.append(("req", rid, {"text": text, "status": status}))
        elif key == "notes":
            notes = _object(value, "notes", errors) or {}
            for sub, item in notes.items():
                if sub in ("findings", "rejected"):
                    items = None if item is None else _string_list(item, f"notes.{sub}", errors)
                    if item is None or items is not None:
                        ops.append(("list", sub, items))
                elif sub == "next":
                    s = "" if item is None else _string(item, "notes.next", errors)
                    if s is not None:
                        ops.append(("scalar", "next", s))
                else:
                    errors.append(f"notes.{sub}: unknown field (allowed: findings, rejected, next)")
        elif key == "code":
            code = _object(value, "code", errors) or {}
            for hid, why in code.items():
                if not HANDLE_RE.fullmatch(str(hid)) or hid not in handle_ids:
                    errors.append(f"code.{hid}: unknown handle (known: {', '.join(sorted(handle_ids)) or 'none yet'})")
                    continue
                s = None if why is None else _string(why, f"code.{hid}", errors)
                if why is None or s is not None:
                    ops.append(("code", hid, s))
        elif key == "env":
            env = _object(value, "env", errors) or {}
            for sub, item in env.items():
                if sub in ("verify_cmd", "repro_cmd"):
                    s = "" if item is None else _string(item, f"env.{sub}", errors, MAX_CMD)
                    if s is not None:
                        ops.append(("scalar", sub, s))
                elif sub == "facts":
                    items = None if item is None else _string_list(item, "env.facts", errors)
                    if item is None or items is not None:
                        ops.append(("list", "facts", items))
                else:
                    errors.append(f"env.{sub}: unknown field (allowed: verify_cmd, repro_cmd, facts)")
        else:
            errors.append(f"unknown key '{key}' (allowed: requirements, notes, code, env)")
    if errors:
        return [], errors
    changed = []
    for op, name, value in ops:
        if op == "req":
            if value is None:
                state.requirements.pop(name, None)
            else:
                old = state.requirements.get(name, {})
                state.requirements[name] = {
                    "text": value["text"] or old.get("text", ""),
                    "status": value["status"] or old.get("status", "todo"),
                }
            changed.append(f"requirements.{name}")
        elif op == "list":
            current = getattr(state, name)
            if value is None:
                current.clear()
            else:
                current.extend(v for v in value if v not in current)
            changed.append(name)
        elif op == "scalar":
            setattr(state, name, value)
            changed.append(name)
        elif op == "code":
            if value is None:
                state.code.pop(name, None)
            else:
                state.code[name] = value
            changed.append(f"code.{name}")
    return changed, []


def render_state(
    state: ModelState,
    *,
    compaction: int,
    call: int,
    env_lines: list[str],
    check_lines: list[str],
    diff_stat: str,
    diff: str,
    untracked: list[str],
    handle_lines: list[str],
    working_set: list[str],
    max_items: int,
) -> str:
    lines = [
        f"<xstate compaction={compaction} call={call}>",
        "Earlier messages were removed to save context. This block replaces them and is rebuilt at every "
        "compaction. Sections marked (yours) come from your state blocks; everything else comes from executing commands.",
        "",
        "## Requirements (yours)",
    ]
    if state.requirements:
        lines += [f"- {rid} [{r['status']}] {r['text']}" for rid, r in state.requirements.items()]
    else:
        lines.append("- (none recorded)")
    lines += ["", "## Notes (yours)"]
    for name in ("findings", "rejected"):
        items = getattr(state, name)[-max_items:]
        if items:
            lines.append(f"{name}:")
            lines += [f"- {x}" for x in items]
    if state.next:
        lines.append(f"next: {state.next}")
    if not (state.findings or state.rejected or state.next):
        lines.append("- (none recorded)")
    lines += ["", "## Environment"] + [f"- {x}" for x in env_lines]
    lines += [f"- {x}" for x in state.facts[-max_items:]]
    lines += ["", "## Latest checks"] + (check_lines or ["- (no test results yet)"])
    lines += ["", "## Edits vs base commit"]
    if diff.strip():
        lines += [diff_stat.rstrip(), "```diff", diff.rstrip(), "```"]
    else:
        lines.append("- (no changes to tracked files)")
    if untracked:
        lines.append("untracked files: " + ", ".join(untracked))
    lines += ["", "## Code handles (`xs show <id>` prints the current content)"]
    lines += handle_lines or ["- (none)"]
    if working_set:
        lines += ["", "## Working set (current file content)"] + working_set
    lines.append("</xstate>")
    return "\n".join(lines)

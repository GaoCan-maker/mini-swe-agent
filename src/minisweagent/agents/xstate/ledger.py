"""Message helpers, command classification and read-command parsing."""

import copy
import json
import posixpath
import re
import shlex

TEST_RE = re.compile(
    r"\b(pytest|py\.test|go test|cargo test|npm (run )?test|pnpm (run )?test|yarn (run )?test|jest|vitest|mocha|"
    r"tox|nox|unittest|stestr|phpunit|rspec|mvn (-q )?test|gradlew? test|ctest|make test|dotnet test|bun test|"
    r"deno test|mix test)\b"
)
EDIT_RE = re.compile(
    r"(cat\s*>{1,2}\s*\S+\s*<<|sed -i|perl -p?i|apply_patch|git apply|patch -p|tee \S+\s*<<|"
    r"\.write_text\(|open\([^)]*['\"]w['\"])",
    re.S,
)
READ_RE = re.compile(r"^\s*(cd \S+ && )?(cat|sed -n|head|tail|nl|awk 'NR)\b")
SEARCH_RE = re.compile(r"^\s*(cd \S+ && )?(grep|rg|find|ls|tree|git grep)\b")
RUN_RE = re.compile(r"^\s*(?:cd \S+ && )?(?:\S+=\S+ )*(python3?|node|go run|ruby|bash|sh)\s+(\S+)")
XS_RE = re.compile(r"^\s*xs(\s+[\w.\-/:]+)*\s*$")

_READ_PATTERNS = [
    (re.compile(r"^sed\s+-n\s+['\"]?(\d+),(\d+)p['\"]?\s+(\S+)$"), ("start", "end", "path")),
    (
        re.compile(r"^(?:nl\s+-ba|cat\s+-n)\s+(\S+)\s*\|\s*sed\s+-n\s+['\"]?(\d+),(\d+)p['\"]?$"),
        ("path", "start", "end"),
    ),
    (re.compile(r"^awk\s+['\"]NR\s*>=\s*(\d+)\s*&&\s*NR\s*<=\s*(\d+)['\"]\s+(\S+)$"), ("start", "end", "path")),
    (re.compile(r"^head\s+-n\s*(\d+)\s+(\S+)$"), ("end", "path")),
    (re.compile(r"^head\s+-(\d+)\s+(\S+)$"), ("end", "path")),
    (re.compile(r"^(?:cat|nl\s+-ba|cat\s+-n)\s+(\S+)\s*\|\s*head\s+-n?\s*(\d+)$"), ("path", "end")),
    (re.compile(r"^(?:cat(?:\s+-n)?|nl\s+-ba)\s+(\S+)$"), ("path",)),
]


def classify(command: str) -> str:
    if XS_RE.match(command):
        return "xs"
    if "COMPLETE_TASK_AND_SUBMIT_FINAL_OUTPUT" in command:
        return "submit"
    if EDIT_RE.search(command):
        return "edit"
    if TEST_RE.search(command):
        return "test"
    if READ_RE.search(command):
        return "read"
    if SEARCH_RE.search(command):
        return "search"
    if RUN_RE.search(command):
        return "run"
    return "other"


def run_target(command: str) -> str | None:
    m = RUN_RE.search(command)
    return m.group(2) if m else None


def _unquote(token: str) -> str:
    try:
        parts = shlex.split(token)
    except ValueError:
        return token
    return parts[0] if len(parts) == 1 else token


def parse_reads(command: str, cwd: str) -> list[tuple[str, int, int | None]]:
    """Return (absolute path, first line, last line or None for the whole file) for each file read."""
    if "<<" in command:
        return []
    reads = []
    base = cwd or "/"
    for segment in re.split(r"\s*(?:&&|\|\||;)\s*", command):
        segment = re.sub(r"\s*2>\S+", "", segment.strip())
        if not segment:
            continue
        m = re.match(r"^cd\s+(\S+)$", segment)
        if m:
            base = posixpath.normpath(posixpath.join(base, _unquote(m.group(1))))
            continue
        for pattern, names in _READ_PATTERNS:
            m = pattern.match(segment)
            if not m:
                continue
            fields = dict(zip(names, m.groups()))
            path = _unquote(fields["path"])
            if path.startswith("-") or "*" in path or path.startswith("/dev/") or path.startswith("/tmp/.xs"):
                break
            start = int(fields.get("start") or 1)
            end = int(fields["end"]) if fields.get("end") else None
            reads.append((posixpath.normpath(posixpath.join(base, path)), start, end))
            break
    return reads


def is_assistant(msg: dict) -> bool:
    return msg.get("role") == "assistant" or msg.get("object") == "response"


def msg_text(msg: dict) -> str:
    if msg.get("type") == "function_call_output":
        return msg.get("output") or ""
    if msg.get("object") == "response":
        parts = []
        for item in msg.get("output", []):
            if item.get("type") == "message":
                parts += [c.get("text", "") for c in item.get("content", []) if isinstance(c, dict)]
        return "\n".join(parts)
    content = msg.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(c.get("text", "") for c in content if isinstance(c, dict))
    return ""


def msg_chars(msg: dict) -> int:
    n = len(msg_text(msg)) + len(msg.get("reasoning_content") or "")
    for tc in msg.get("tool_calls") or []:
        function = tc.get("function", {}) if isinstance(tc, dict) else {}
        n += len(json.dumps(function.get("arguments", "")))
    if msg.get("object") == "response":
        n += sum(
            len(item.get("arguments", "")) for item in msg.get("output", []) if item.get("type") == "function_call"
        )
    return n


def append_text(msg: dict, text: str) -> None:
    if msg.get("type") == "function_call_output":
        msg["output"] = (msg.get("output") or "") + text
        return
    content = msg.get("content")
    if isinstance(content, list):
        texts = [c for c in content if isinstance(c, dict) and "text" in c]
        if texts:
            texts[-1]["text"] += text
            return
        content.append({"type": "text", "text": text})
        return
    msg["content"] = (content or "") + text


def without_text(msg: dict, text: str) -> dict:
    msg = copy.deepcopy(msg)
    if msg.get("type") == "function_call_output":
        msg["output"] = (msg.get("output") or "").replace(text, "")
    elif isinstance(msg.get("content"), str):
        msg["content"] = msg["content"].replace(text, "")
    elif isinstance(msg.get("content"), list):
        for c in msg["content"]:
            if isinstance(c, dict) and "text" in c:
                c["text"] = c["text"].replace(text, "")
    return msg


def segment_turns(indices: list[int], messages: list[dict]) -> list[list[int]]:
    """Group message indices into turns that each start with an assistant message."""
    turns: list[list[int]] = []
    for i in indices:
        if is_assistant(messages[i]) or not turns:
            turns.append([i])
        else:
            turns[-1].append(i)
    return turns

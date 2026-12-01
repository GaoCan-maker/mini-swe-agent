"""Helper programs compiled from the trajectory (`xs verify`, `xs repro`) and test-output summaries."""

import hashlib
import re
from dataclasses import dataclass, field

LOG_DIR = "/tmp/.xs/logs"
RC_MARK = "__XS_RC="
_TRAILING_FILTER = re.compile(r"\s*(?:2>&1\s*)?\|\s*(?:tail|head|grep|sed|less|more|cat|cut|awk|tee)\b[^|]*$")
_TRAILING_ECHO = re.compile(r"\s*;\s*echo\b[^;|&]*\$\?[^;|&]*$")


@dataclass
class TestSummary:
    framework: str
    passed: int | None = None
    failed: int = 0
    failing: list[str] = field(default_factory=list)
    detail: list[str] = field(default_factory=list)
    note: str = ""

    def short(self) -> str:
        parts = [] if self.passed is None else [f"{self.passed} passed"]
        parts.append(f"{self.failed} failed")
        if self.note:
            parts.append(self.note)
        return ", ".join(parts)


@dataclass
class Program:
    name: str
    command: str
    qualified_call: int
    seconds: float
    valid: bool = True
    runs: int = 0
    last: TestSummary | None = None
    last_digest: str = ""


def clean_command(command: str) -> str:
    """Drop trailing output filters (`| tail -50`, `; echo rc=$?`) so the program sees the full output."""
    command = command.strip()
    while True:
        new = _TRAILING_ECHO.sub("", _TRAILING_FILTER.sub("", command)).rstrip()
        if new == command:
            return command
        command = new


def wrap(command: str, log_path: str) -> str:
    return (
        f"mkdir -p {LOG_DIR} && ( {command} ) > {log_path} 2>&1; __xs_rc=$?; "
        f"cat {log_path}; echo; echo {RC_MARK}$__xs_rc"
    )


def split_rc(output: str) -> tuple[str, int | None]:
    m = re.search(rf"\n?{RC_MARK}(-?\d+)\s*$", output)
    if not m:
        return output, None
    return output[: m.start()], int(m.group(1))


def digest(text: str) -> str:
    return hashlib.sha1(text.encode("utf-8", errors="replace")).hexdigest()[:10]


def _dedup(items: list[str]) -> list[str]:
    seen, out = set(), []
    for x in items:
        x = x.strip()
        if x and x not in seen:
            seen.add(x)
            out.append(x)
    return out


def _lines_after(text: str, pattern: str, n: int = 6) -> list[str]:
    lines = text.splitlines()
    for i, line in enumerate(lines):
        if re.search(pattern, line):
            return [x for x in lines[i : i + n + 1] if x.strip()][: n + 1]
    return []


def _pytest(text: str) -> TestSummary | None:
    summaries = re.findall(
        r"((?:\d+ (?:failed|passed|errors?|skipped|xfailed|xpassed|deselected|warnings?|rerun)(?:, )?)+) in [\d.]+s",
        text,
    )
    if not summaries:
        if re.search(r"no tests ran in [\d.]+s", text):
            return TestSummary("pytest", 0, 0, note="no tests ran")
        return None
    counts: dict[str, int] = {}
    for n, kind in re.findall(r"(\d+) (\w+)", summaries[-1]):
        counts["error" if kind.startswith("error") else kind] = int(n)
    failing = _dedup(re.findall(r"^(?:FAILED|ERROR) (\S+)", text, re.M))
    lines = text.splitlines()
    detail = []
    for i, line in enumerate(lines):
        if re.match(r"^E\s{2,}", line):
            detail = [x for x in lines[i : i + 6] if re.match(r"^E\s", x)]
            break
    if not detail:
        detail = [x for x in lines if re.match(r"^(?:FAILED|ERROR) ", x)][:1]
    return TestSummary(
        "pytest", counts.get("passed", 0), counts.get("failed", 0) + counts.get("error", 0), failing, detail
    )


def _cargo(text: str) -> TestSummary | None:
    results = re.findall(r"test result: (?:ok|FAILED)\. (\d+) passed; (\d+) failed", text)
    if not results:
        return None
    failing = _dedup(re.findall(r"^test (\S+) \.\.\. FAILED", text, re.M))
    return TestSummary(
        "cargo",
        sum(int(a) for a, _ in results),
        sum(int(b) for _, b in results),
        failing,
        _lines_after(text, r"panicked at", 3),
    )


def _jest(text: str) -> TestSummary | None:
    lines = re.findall(r"^Tests:\s+(.+)$", text, re.M)
    if not lines:
        return None
    line = lines[-1]
    failed = re.search(r"(\d+) failed", line)
    passed = re.search(r"(\d+) passed", line)
    failing = _dedup(x for x in re.findall(r"^\s*● (.+)$", text, re.M) if not x.startswith("Console"))
    return TestSummary(
        "jest",
        int(passed.group(1)) if passed else 0,
        int(failed.group(1)) if failed else 0,
        failing,
        _lines_after(text, r"^\s*● (?!Console)", 6)[1:],
    )


def _vitest(text: str) -> TestSummary | None:
    lines = re.findall(r"^\s*Tests\s+(.*\d+ (?:passed|failed).*)$", text, re.M)
    if not lines:
        return None
    line = lines[-1]
    failed = re.search(r"(\d+) failed", line)
    passed = re.search(r"(\d+) passed", line)
    failing = _dedup(re.findall(r"^\s*(?:FAIL|×|✗)\s+(.+)$", text, re.M))
    return TestSummary(
        "vitest",
        int(passed.group(1)) if passed else 0,
        int(failed.group(1)) if failed else 0,
        failing,
        _lines_after(text, r"(AssertionError|Error:)", 4),
    )


def _mocha(text: str) -> TestSummary | None:
    passing = re.findall(r"^\s*(\d+) passing", text, re.M)
    failing_n = re.findall(r"^\s*(\d+) failing", text, re.M)
    if not passing and not failing_n:
        return None
    failing = _dedup(re.findall(r"^\s+\d+\) (.+)$", text, re.M))
    return TestSummary(
        "mocha",
        int(passing[-1]) if passing else 0,
        int(failing_n[-1]) if failing_n else 0,
        failing,
        _lines_after(text, r"(AssertionError|Error:)", 4),
    )


def _unittest(text: str) -> TestSummary | None:
    ran = re.findall(r"^Ran (\d+) tests? in", text, re.M)
    if not ran:
        return None
    total = int(ran[-1])
    failed_line = re.search(r"^FAILED \(([^)]*)\)", text, re.M)
    failed = sum(int(x) for x in re.findall(r"(?:failures|errors)=(\d+)", failed_line.group(1))) if failed_line else 0
    failing = _dedup(re.findall(r"^(?:FAIL|ERROR): (.+)$", text, re.M))
    detail = [x for x in text.splitlines() if re.match(r"^\w*(Error|Exception)\b", x)][:3]
    return TestSummary("unittest", max(total - failed, 0), failed, failing, detail)


def _go(text: str) -> TestSummary | None:
    fails = _dedup(re.findall(r"^\s*--- FAIL: (\S+)", text, re.M))
    passes = re.findall(r"^\s*--- PASS: (\S+)", text, re.M)
    ok_packages = re.findall(r"^ok\s+(\S+)", text, re.M)
    failed_packages = _dedup(re.findall(r"^FAIL\s+(\S+)", text, re.M))
    if not (fails or passes or ok_packages or failed_packages):
        return None
    notes = []
    if ok_packages or failed_packages:
        notes.append(f"{len(ok_packages)} packages ok, {len(failed_packages)} packages FAIL")
    if re.search(r"\[(?:build|setup) failed\]", text):
        notes.append("build failed")
    detail = _lines_after(text, r"^\s*--- FAIL: ", 5)[1:] or _lines_after(text, r"(panic:|\.go:\d+:)", 4)
    return TestSummary(
        "go",
        len(passes) if passes else None,
        len(fails) or len(failed_packages),
        fails or failed_packages,
        detail,
        "; ".join(notes),
    )


PARSERS = (_pytest, _cargo, _jest, _vitest, _mocha, _unittest, _go)


def parse_test_output(text: str) -> TestSummary | None:
    for parser in PARSERS:
        summary = parser(text or "")
        if summary is not None:
            return summary
    return None


def _join(items: list[str], n: int = 8) -> str:
    return ", ".join(items[:n]) + (f" (+{len(items) - n} more)" if len(items) > n else "")


def summarize_test(
    name: str, cur: TestSummary, prev: TestSummary | None, log_path: str, rc: int | None, seconds: float
) -> str:
    lines = [f"xs {name}: {cur.short()} (rc={rc}, {seconds:.1f}s)"]
    if prev is not None:
        fixed = [x for x in prev.failing if x not in cur.failing]
        new = [x for x in cur.failing if x not in prev.failing]
        if fixed:
            lines.append("now passing: " + _join(fixed))
        if new:
            lines.append("newly failing: " + _join(new))
        if not fixed and not new:
            lines.append("same failing set as the previous run")
    if cur.failing:
        lines.append("failing: " + _join(cur.failing))
    if cur.detail:
        lines.append("first failure:")
        lines += ["  " + d[:200] for d in cur.detail[:6]]
    lines.append(f"full log: {log_path}")
    return "\n".join(lines)


def summarize_run(name: str, body: str, changed: bool | None, log_path: str, rc: int | None, seconds: float) -> str:
    tail = [x[:200] for x in body.rstrip().splitlines()[-20:]]
    status = "" if changed is None else ("; output changed since the last run" if changed else "; output unchanged")
    return "\n".join([f"xs {name}: rc={rc} ({seconds:.1f}s){status}", *tail, f"full log: {log_path}"])

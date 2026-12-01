"""Executable-state agent: cache-aligned compaction of the history into an execution-grounded state block.

The prompt is laid out as  [system, task] | state block | window.  The window only grows between compactions,
so the provider's prefix cache keeps hitting. At a compaction, the window is replaced by a state block built from
executed facts (git diff, test results, code handles), the model's own ```state``` patches, and helper programs
(`xs verify`, `xs repro`, `xs show`) that are qualified by a trial run before the model can rely on them.
"""

import math
import posixpath
import re
import shlex
import time
from collections import Counter
from dataclasses import asdict, dataclass

from minisweagent import Environment, Model
from minisweagent.agents.default import DefaultAgent
from minisweagent.agents.xstate.config import XStateAgentConfig
from minisweagent.agents.xstate.ledger import (
    append_text,
    classify,
    is_assistant,
    msg_chars,
    msg_text,
    parse_reads,
    run_target,
    segment_turns,
    without_text,
)
from minisweagent.agents.xstate.programs import (
    LOG_DIR,
    Program,
    TestSummary,
    clean_command,
    digest,
    parse_test_output,
    split_rc,
    summarize_run,
    summarize_test,
    wrap,
)
from minisweagent.agents.xstate.state import ModelState, apply_patch, extract_patches, render_state
from minisweagent.exceptions import LimitsExceeded, TimeExceeded

_BEGIN = "__XS_BEGIN__"
_SPLIT = "__XS_SPLIT__"
_FILE = "__XS_FILE__"


@dataclass
class Handle:
    id: str
    path: str
    start: int
    end: int | None
    reads: int = 1
    last_call: int = 0
    anchor: str = ""


@dataclass
class RawTest:
    command: str
    summary: TestSummary
    fingerprint: str | None


class XStateAgent(DefaultAgent):
    def __init__(self, model: Model, env: Environment, *, config_class: type = XStateAgentConfig, **kwargs):
        super().__init__(model, env, config_class=config_class, **kwargs)
        note = self.config.xstate.system_note
        if note and note not in self.config.system_template:
            self.config.system_template = self.config.system_template.rstrip("\n") + "\n\n" + note + "\n"
        self._reset()

    def _reset(self) -> None:
        self.state = ModelState()
        self.handles: dict[tuple, Handle] = {}
        self.programs: dict[str, Program] = {}
        self.compactions: list[dict] = []
        self.xs_stats: Counter = Counter()
        self._state_idx: int | None = None
        self._kept: list[int] = []
        self._notices: dict[int, str] = {}
        self._pending = False
        self._calls_at_compaction = 0
        self._last_state_tokens = 0
        self._ctx_tokens: list[int] = []
        self._growth: list[int] = []
        self._just_compacted = False
        self._root: str | None = None
        self._base: str | None = None
        self._repo_ready = False
        self._fp: str | None = None
        self._last_raw_test: RawTest | None = None
        self._last_run_cmd: str | None = None
        self._checks: list[str] = []
        self._attempted: set[tuple[str, str]] = set()
        self._log_seq = 0

    def run(self, task: str = "", **kwargs) -> dict:
        self._reset()
        return super().run(task, **kwargs)

    # ------------------------------------------------------------------ context

    def _tokens(self, chars: int) -> int:
        return int(chars / self.config.xstate.chars_per_token)

    def _visible(self) -> list[int]:
        n = len(self.messages)
        if self._state_idx is None:
            indices = range(2, n)
        else:
            indices = [*self._kept, *range(self._state_idx + 1, n)]
        return [i for i in indices if self.messages[i].get("role") != "exit"]

    def context_messages(self) -> list[dict]:
        """The messages sent to the model: [system, task] | state block | window."""
        out = list(self.messages[:2])
        if self._state_idx is not None:
            out.append(self.messages[self._state_idx])
        for i in self._visible():
            msg = self.messages[i]
            if i in self._notices and self._state_idx is not None and i < self._state_idx:
                msg = without_text(msg, self._notices[i])
            out.append(msg)
        return out

    def _window_tokens(self) -> int:
        return self._tokens(sum(msg_chars(self.messages[i]) for i in self._visible()))

    def query(self) -> dict:
        if 0 < self.config.step_limit <= self.n_calls or 0 < self.config.cost_limit <= self.cost:
            raise LimitsExceeded(
                {
                    "role": "exit",
                    "content": "LimitsExceeded",
                    "extra": {"exit_status": "LimitsExceeded", "submission": ""},
                }
            )
        if 0 < self.config.wall_time_limit_seconds <= int(time.time() - self._start_time):
            raise TimeExceeded(
                {
                    "role": "exit",
                    "content": "TimeExceeded",
                    "extra": {"exit_status": "TimeExceeded", "submission": ""},
                }
            )
        if not self._repo_ready:
            self._init_repo()
        self.n_calls += 1
        context = self.context_messages()
        tokens = self._tokens(sum(msg_chars(m) for m in context))
        if self._ctx_tokens and not self._just_compacted:
            self._growth.append(max(tokens - self._ctx_tokens[-1], 0))
        self._just_compacted = False
        self._ctx_tokens.append(tokens)
        message = self.model.query(context)
        self.cost += message.get("extra", {}).get("cost", 0.0)
        self.add_messages(message)
        return message

    # --------------------------------------------------------------- execution

    def execute_actions(self, message: dict) -> list[dict]:
        actions = message.get("extra", {}).get("actions", [])
        outputs = []
        for action in actions:
            if classify(action.get("command", "")) == "xs":
                outputs.append(self._xs_command(action["command"]))
            else:
                outputs.append(self.env.execute(action))
        observations = self.add_messages(
            *self.model.format_observation_messages(message, outputs, self.get_template_vars())
        )
        self._after_step(message, actions, outputs, observations)
        return observations

    def _sh(self, command: str, timeout: int | None = None) -> tuple[str, int | None, float]:
        """Run a harness-side command. Its output is never shown to the model unless we put it there."""
        self.xs_stats["harness_commands"] += 1
        start = time.time()
        action = {"command": f"echo {_BEGIN}; {command}"}
        try:
            out = self.env.execute(action, timeout=timeout) if timeout else self.env.execute(action)
        except TypeError:
            out = self.env.execute(action)
        except Exception as e:  # environment failures must not kill the agent
            return f"{type(e).__name__}: {e}", None, time.time() - start
        text = out.get("output", "") or ""
        text = text.split(_BEGIN + "\n", 1)[-1] if _BEGIN in text else text
        return text, out.get("returncode"), time.time() - start

    def _cwd(self) -> str:
        return getattr(getattr(self.env, "config", None), "cwd", "") or self._root or "/"

    def _rel(self, path: str) -> str:
        if self._root and path.startswith(self._root.rstrip("/") + "/"):
            return path[len(self._root.rstrip("/")) + 1 :]
        return path

    def _init_repo(self) -> None:
        self._repo_ready = True
        out, rc, _ = self._sh("git rev-parse --show-toplevel 2>/dev/null && git rev-parse HEAD 2>/dev/null")
        lines = [x.strip() for x in out.strip().splitlines() if x.strip()]
        if rc == 0 and len(lines) >= 2:
            self._root, self._base = lines[-2], lines[-1]
            self._fp = self._fingerprint()

    def _fingerprint(self) -> str | None:
        if not self._root:
            return None
        root = shlex.quote(self._root)
        out, _, _ = self._sh(
            f"cd {root} && {{ git status --porcelain=v1 -uall; git diff {self._base}; }} 2>/dev/null | cksum"
        )
        return out.strip() or None

    # ------------------------------------------------------------- after step

    def _after_step(self, message: dict, actions: list[dict], outputs: list[dict], observations: list[dict]) -> None:
        xs = self.config.xstate
        receipts: list[str] = []
        ran_test = False
        for action, output in zip(actions, outputs):
            command = action.get("command", "")
            kind = classify(command)
            if kind == "xs":
                ran_test = ran_test or output.get("extra", {}).get("xs_program") == "verify"
            elif kind == "read":
                self._register_reads(command)
            elif kind == "test":
                ran_test = True
                summary = parse_test_output(output.get("output", "") or "")
                if summary is not None:
                    self._last_raw_test = RawTest(clean_command(command), summary, None)
                    self._add_check(f"call {self.n_calls} `{clean_command(command)[:120]}`", summary)
            elif kind == "run":
                self._last_run_cmd = command

        fingerprint = self._fingerprint()
        changed_repo = fingerprint is not None and fingerprint != self._fp
        self._fp = fingerprint
        if self._last_raw_test is not None and self._last_raw_test.fingerprint is None:
            self._last_raw_test.fingerprint = fingerprint

        for raw in extract_patches(msg_text(message)):
            changed, errors = apply_patch(self.state, raw, {h.id for h in self.handles.values()})
            if errors:
                self.xs_stats["patches_rejected"] += 1
                receipts.append("[xstate] state block rejected, nothing was applied: " + "; ".join(errors[:5]))
                continue
            self.xs_stats["patches_applied"] += 1
            receipts.append(f"[xstate] state updated: {', '.join(changed)}")
            for name in ("verify", "repro"):
                cmd = getattr(self.state, f"{name}_cmd")
                if f"{name}_cmd" in changed and cmd:
                    receipts.append(self._qualify(name, cmd))
                    ran_test = ran_test or name == "verify"

        verify = self.programs.get("verify")
        if (
            changed_repo
            and xs.ambient_verify
            and not ran_test
            and verify is not None
            and verify.valid
            and verify.seconds <= xs.ambient_verify_max_seconds
        ):
            self.xs_stats["ambient_verify"] += 1
            text, _ = self._run_program("verify")
            receipts.append("[xstate] automatic verify after the repository changed:\n" + text)
            ran_test = True

        if observations and receipts:
            append_text(observations[-1], "\n\n" + "\n".join(receipts))

        if self._pending:
            self._compact()
            return
        since = self.n_calls - self._calls_at_compaction
        k_star = self.k_star()
        due = self._window_tokens() >= xs.min_window_tokens and since >= k_star
        calm = not changed_repo or ran_test
        if due and (calm or since >= xs.force_factor * k_star) and self._worth_compacting() and observations:
            notice = "\n\n" + xs.notice
            append_text(observations[-1], notice)
            self._notices[len(self.messages) - 1] = notice
            self._pending = True

    def _register_reads(self, command: str) -> None:
        for path, start, end in parse_reads(command, self._cwd()):
            key = (path, start, end)
            handle = self.handles.get(key)
            if handle is None:
                handle = Handle(f"H{len(self.handles) + 1}", path, start, end, reads=0)
                self.handles[key] = handle
            handle.reads += 1
            handle.last_call = self.n_calls

    def _add_check(self, source: str, summary: TestSummary) -> None:
        line = f"- {source}: {summary.short()}"
        if summary.failing:
            line += "; failing: " + ", ".join(summary.failing[:6])
        if summary.detail:
            line += "\n  " + "\n  ".join(d[:200] for d in summary.detail[:4])
        self._checks = (self._checks + [line])[-4:]

    # ------------------------------------------------------------------ programs

    def _exec_wrapped(self, name: str, command: str) -> tuple[str, int | None, float, str]:
        self._log_seq += 1
        log_path = f"{LOG_DIR}/{name}-{self._log_seq}.log"
        out, _, seconds = self._sh(wrap(command, log_path), timeout=self.config.xstate.program_timeout)
        body, rc = split_rc(out)
        return body, rc, seconds, log_path

    def _qualify(self, name: str, command: str) -> str:
        """Trial-run a command and register it as a program only if the run is usable."""
        command = clean_command(command)
        self._attempted.add((name, command))
        self.xs_stats[f"qualify_{name}"] += 1
        body, rc, seconds, log_path = self._exec_wrapped(name, command)
        if rc is None:
            self.xs_stats[f"qualify_{name}_failed"] += 1
            return f"[xstate] `xs {name}` not registered: the trial run of `{command}` did not finish"
        if name == "verify":
            summary = parse_test_output(body)
            if summary is None:
                self.xs_stats["qualify_verify_failed"] += 1
                return (
                    f"[xstate] `xs verify` not registered: no test summary found in the output of `{command}` "
                    f"(rc={rc}); keep running it directly"
                )
            last = self._last_raw_test
            if (
                last is not None
                and last.command == command
                and last.fingerprint is not None
                and last.fingerprint == self._fp
                and set(last.summary.failing) != set(summary.failing)
            ):
                self.xs_stats["qualify_verify_failed"] += 1
                return f"[xstate] `xs verify` not registered: the trial run of `{command}` disagrees with your last run"
            self.programs["verify"] = Program("verify", command, self.n_calls, seconds, last=summary)
            self._add_check(f"call {self.n_calls} xs verify (trial)", summary)
            return f"[xstate] registered `xs verify` -> `{command}` (trial run: {summary.short()}, {seconds:.1f}s)"
        self.programs[name] = Program(name, command, self.n_calls, seconds, last_digest=digest(body))
        return f"[xstate] registered `xs {name}` -> `{command}` (trial run: rc={rc}, {seconds:.1f}s, log {log_path})"

    def _run_program(self, name: str) -> tuple[str, int]:
        program = self.programs.get(name)
        if program is None:
            return (
                f"xs {name}: no program registered. Set one with a state block, for example "
                f'{{"env": {{"{name}_cmd": "<command>"}}}}.',
                1,
            )
        if not program.valid:
            return f"xs {name}: disabled after a failure; run `{program.command}` directly.", 1
        body, rc, seconds, log_path = self._exec_wrapped(name, program.command)
        program.runs += 1
        self.xs_stats[f"run_{name}"] += 1
        if rc is None:
            program.valid = False
            self.xs_stats[f"deopt_{name}"] += 1
            return f"xs {name}: program failed (did not finish); run `{program.command}` directly.", 1
        if name == "verify":
            summary = parse_test_output(body)
            if summary is None:
                program.valid = False
                self.xs_stats["deopt_verify"] += 1
                tail = "\n".join(body.rstrip().splitlines()[-15:])
                return (
                    f"xs verify: program failed (no test summary in the output); raw command: `{program.command}`\n"
                    f"{tail}\nfull log: {log_path}",
                    1,
                )
            text = summarize_test(name, summary, program.last, log_path, rc, seconds)
            program.last = summary
            program.seconds = seconds
            self._add_check(f"call {self.n_calls} xs verify", summary)
            return text, 0
        new_digest = digest(body)
        text = summarize_run(name, body, new_digest != program.last_digest, log_path, rc, seconds)
        program.last_digest = new_digest
        return text, 0

    def _xs_command(self, command: str) -> dict:
        args = command.split()[1:]
        extra = {"xs_program": args[0] if args else "help"}
        if args and args[0] in ("verify", "repro") and len(args) == 1:
            text, rc = self._run_program(args[0])
        elif args and args[0] == "show" and len(args) == 2:
            text, rc = self._show(args[1])
        else:
            text, rc = "usage: xs verify | xs repro | xs show <handle or path:start-end>", 2
        return {"output": text + "\n", "returncode": rc, "exception_info": "", "extra": extra}

    # -------------------------------------------------------------- code regions

    def _read_files(self, paths: list[str]) -> dict[str, list[str]]:
        if not paths:
            return {}
        script = "; ".join(
            f"echo {_FILE} {shlex.quote(p)}; cat -- {shlex.quote(p)} 2>/dev/null | head -n 5000" for p in paths
        )
        out, _, _ = self._sh(script)
        files: dict[str, list[str]] = {}
        current = None
        for line in out.split("\n"):
            if line.startswith(_FILE + " "):
                current = line[len(_FILE) + 1 :]
                files[current] = []
            elif current is not None:
                files[current].append(line)
        return {p: lines[:-1] if lines and lines[-1] == "" else lines for p, lines in files.items()}

    def _region(self, handle: Handle, lines: list[str]) -> tuple[int, int] | None:
        if not lines:
            return None
        start = handle.start
        end = handle.end if handle.end is not None else len(lines)
        if handle.anchor:
            hits = [i for i, line in enumerate(lines) if line.strip() == handle.anchor]
            if len(hits) == 1:
                shift = hits[0] + 1 - start
                start, end = start + shift, end + shift
        start = max(1, min(start, len(lines)))
        end = max(start, min(end, len(lines)))
        if end - start + 1 > self.config.xstate.max_region_lines:
            return None
        return start, end

    def _format_region(self, handle: Handle, lines: list[str], start: int, end: int) -> str:
        body = [f"{n:>6}  {lines[n - 1]}" for n in range(start, end + 1)]
        handle.start, handle.end = start, end if handle.end is not None else None
        handle.anchor = next((x.strip() for x in lines[start - 1 : end] if x.strip()), "")
        return "\n".join(body)

    def _show(self, target: str) -> tuple[str, int]:
        handle = next((h for h in self.handles.values() if h.id == target), None)
        if handle is None:
            m = re.fullmatch(r"(.+?)(?::(\d+)-(\d+))?", target)
            path = posixpath.normpath(posixpath.join(self._cwd(), m.group(1)))
            start, end = (int(m.group(2)), int(m.group(3))) if m.group(2) else (1, None)
            self._register_reads(f"sed -n '{start},{end}p' {path}" if end else f"cat {path}")
            handle = self.handles[(path, start, end)]
        lines = self._read_files([handle.path]).get(handle.path, [])
        if not lines:
            return f"xs show: cannot read {handle.path}", 1
        region = self._region(handle, lines)
        if region is None:
            limit = self.config.xstate.max_region_lines
            return f"xs show: {handle.id} spans more than {limit} lines; use `sed -n 'A,Bp' {handle.path}`", 1
        start, end = region
        text = self._format_region(handle, lines, start, end)
        self.xs_stats["show"] += 1
        return f"{handle.id} {self._rel(handle.path)} L{start}-{end}\n{text}", 0

    # -------------------------------------------------------------- compaction

    def k_star(self) -> int:
        """Compaction interval minimizing cached reads plus the one-off rewrite of the state (square-root rule)."""
        xs = self.config.xstate
        recent = self._growth[-xs.growth_window :]
        g = max(sum(recent) / len(recent), 1.0) if recent else 1500.0
        s = self._last_state_tokens or 0.6 * xs.state_budget_tokens
        h = xs.cache_hit_price
        k = math.sqrt(2 * (1 - h) * s / (h * g))
        return int(min(max(round(k), xs.min_interval), xs.max_interval))

    def _kept_turns(self) -> list[int]:
        keep = self.config.xstate.keep_recent_turns
        if keep <= 0:
            return []
        turns = [t for t in segment_turns(self._visible(), self.messages) if is_assistant(self.messages[t[0]])]
        return [i for turn in turns[-keep:] for i in turn]

    def _worth_compacting(self) -> bool:
        xs = self.config.xstate
        kept = self._tokens(sum(msg_chars(self.messages[i]) for i in self._kept_turns()))
        state = self._last_state_tokens or int(0.6 * xs.state_budget_tokens)
        return self._window_tokens() > state + kept + xs.min_gain_tokens

    def _repo_facts(self) -> dict:
        facts = {"stat": "", "diff": "", "untracked": [], "files": set()}
        if not self._root:
            return facts
        out, _, _ = self._sh(
            f"cd {shlex.quote(self._root)} && git diff {self._base} --stat=120 2>/dev/null; echo {_SPLIT}; "
            f"git diff {self._base} -U3 2>/dev/null; echo {_SPLIT}; "
            "git ls-files --others --exclude-standard 2>/dev/null | head -n 50"
        )
        parts = out.split(_SPLIT + "\n")
        if len(parts) == 3:
            facts["stat"], facts["diff"] = parts[0], parts[1]
            facts["untracked"] = [x for x in parts[2].splitlines() if x.strip()]
            facts["files"] = set(re.findall(r"^diff --git a/(\S+) b/", parts[1], re.M))
        return facts

    def _truncate_diff(self, diff: str, budget_chars: int) -> str:
        out, used = [], 0
        for block in re.split(r"(?=^diff --git )", diff, flags=re.M):
            if not block.strip():
                continue
            if used + len(block) <= budget_chars:
                out.append(block)
                used += len(block)
                continue
            header = re.match(r"diff --git a/(\S+)", block)
            name = header.group(1) if header else "?"
            room = max(budget_chars - used, 0)
            out.append(
                block[:room].rsplit("\n", 1)[0]
                + f"\n... diff of {name} truncated; see `git diff {self._base} -- {name}`\n"
            )
            used = budget_chars
        return "".join(out)

    def _reaccess(self, handle: Handle, facts: dict) -> float:
        xs = self.config.xstate
        rel = self._rel(handle.path)
        if rel in facts["files"]:
            return xs.reaccess_edited
        if self._checks and posixpath.basename(rel) in self._checks[-1]:
            return xs.reaccess_failure
        if handle.id in self.state.code:
            return xs.reaccess_noted
        return xs.reaccess_base

    def _working_set(self, facts: dict) -> list[tuple[Handle, str]]:
        """Keep a region's content iff p * (h*L + s) > h * s * R  (re-access cost vs. cached re-reads)."""
        xs = self.config.xstate
        candidates = sorted(self.handles.values(), key=lambda hd: (-self._reaccess(hd, facts), -hd.last_call))[
            : xs.working_set_candidates
        ]
        files = self._read_files(sorted({hd.path for hd in candidates}))
        h = xs.cache_hit_price
        mean_context = sum(self._ctx_tokens) / len(self._ctx_tokens) if self._ctx_tokens else 0
        remaining = max(10, self.n_calls)
        scored = []
        seen_regions = set()
        for hd in candidates:
            lines = files.get(hd.path) or []
            region = self._region(hd, lines)
            if region is None or (hd.path, region) in seen_regions:
                continue
            seen_regions.add((hd.path, region))
            text = self._format_region(hd, lines, *region)
            s = max(self._tokens(len(text)), 1)
            p = self._reaccess(hd, facts)
            if p * (h * mean_context + s) > h * s * remaining:
                scored.append((p / s, hd, text))
        budget = xs.working_set_budget_tokens
        chosen = []
        for _, hd, text in sorted(scored, key=lambda x: -x[0]):
            s = self._tokens(len(text))
            if s <= budget:
                chosen.append((hd, text))
                budget -= s
        return chosen

    def _env_lines(self) -> list[str]:
        lines = []
        if self._root:
            lines.append(f"repo root: {self._root} (base commit {self._base[:12]})")
        else:
            lines.append("repo root: unknown (not a git repository); edits are not tracked")
        for name in ("verify", "repro"):
            p = self.programs.get(name)
            if p is None:
                continue
            if p.valid:
                lines.append(
                    f"`xs {name}` runs `{p.command}` (registered at call {p.qualified_call}, {p.seconds:.0f}s)"
                )
            else:
                lines.append(f"`xs {name}` is disabled after a failure; its command was `{p.command}`")
        return lines

    def _handle_lines(self, shown: set[str]) -> list[str]:
        xs = self.config.xstate
        ordered = sorted(self.handles.values(), key=lambda hd: (hd.id not in shown, -hd.last_call))
        lines = []
        for hd in ordered[: xs.max_handles_listed]:
            span = f"L{hd.start}-{hd.end}" if hd.end is not None else "whole file"
            line = f"- {hd.id} {self._rel(hd.path)} {span}"
            if hd.id in self.state.code:
                line += f" -- {self.state.code[hd.id]}"
            if hd.id in shown:
                line += " [content below]"
            lines.append(line)
        if len(ordered) > xs.max_handles_listed:
            lines.append(f"- ... {len(ordered) - xs.max_handles_listed} older handles omitted")
        return lines

    def _infer_programs(self, facts: dict) -> list[str]:
        notes = []

        def missing(name: str) -> bool:
            return name not in self.programs or not self.programs[name].valid

        last_test = self._last_raw_test
        if missing("verify") and last_test is not None and ("verify", last_test.command) not in self._attempted:
            notes.append(self._qualify("verify", last_test.command))
        run_cmd = self._last_run_cmd or ""
        target = run_target(run_cmd)
        if missing("repro") and target and ("repro", clean_command(run_cmd)) not in self._attempted:
            if self._rel(posixpath.normpath(posixpath.join(self._cwd(), target))) in facts["untracked"]:
                notes.append(self._qualify("repro", run_cmd))
        return notes

    def _render(self, facts: dict, working_set: list[tuple[Handle, str]], diff_chars: int) -> str:
        blocks = [f"--- {hd.id} {self._rel(hd.path)} ---\n{text}" for hd, text in working_set]
        return render_state(
            self.state,
            compaction=len(self.compactions) + 1,
            call=self.n_calls,
            env_lines=self._env_lines(),
            check_lines=self._checks,
            diff_stat=facts["stat"],
            diff=self._truncate_diff(facts["diff"], diff_chars),
            untracked=facts["untracked"][:20],
            handle_lines=self._handle_lines({hd.id for hd, _ in working_set}),
            working_set=blocks,
            max_items=self.config.xstate.max_note_items,
        )

    def _compact(self) -> None:
        xs = self.config.xstate
        before = self._window_tokens()
        facts = self._repo_facts()
        inferred = self._infer_programs(facts)
        working_set = self._working_set(facts)
        diff_chars = int(xs.diff_budget_tokens * xs.chars_per_token)
        text = self._render(facts, working_set, diff_chars)
        while self._tokens(len(text)) > xs.state_budget_tokens and (working_set or diff_chars > 500):
            if working_set:
                working_set = working_set[:-1]
            else:
                diff_chars //= 2
            text = self._render(facts, working_set, diff_chars)
        kept = self._kept_turns()
        hidden = [i for i in self._visible() if i not in kept]
        for i in hidden:
            self.messages[i].setdefault("extra", {})["xs_hidden"] = True
        self.add_messages(
            self.model.format_message(role="user", content=text, extra={"xs_state": len(self.compactions) + 1})
        )
        self._state_idx = len(self.messages) - 1
        self._kept = kept
        self._pending = False
        self._calls_at_compaction = self.n_calls
        self._last_state_tokens = self._tokens(len(text))
        self._just_compacted = True
        self.xs_stats["compactions"] += 1
        self.compactions.append(
            {
                "call": self.n_calls,
                "window_tokens_before": before,
                "state_tokens": self._last_state_tokens,
                "kept_tokens": self._tokens(sum(msg_chars(self.messages[i]) for i in kept)),
                "hidden_messages": len(hidden),
                "working_set": [hd.id for hd, _ in working_set],
                "k_star": self.k_star(),
                "programs": inferred,
            }
        )

    # ------------------------------------------------------------ serialization

    def serialize(self, *extra_dicts) -> dict:
        xstate = {
            "compactions": self.compactions,
            "stats": dict(self.xs_stats),
            "programs": {name: asdict(p) for name, p in self.programs.items()},
            "model_state": asdict(self.state),
            "handles": [asdict(h) for h in self.handles.values()],
        }
        return super().serialize({"info": {"xstate": xstate}}, *extra_dicts)

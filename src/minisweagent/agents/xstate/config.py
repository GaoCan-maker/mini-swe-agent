from pydantic import BaseModel

from minisweagent.agents.default import AgentConfig

SYSTEM_NOTE = """{% raw %}## Context compaction

To save context, this harness periodically replaces older messages with an <xstate> block. The block is built from what your commands did (the git diff against the starting commit, test results, the code locations you read, listed as handles H1, H2, ...) plus notes you write yourself. Anything that only appears in your own reasoning is dropped at compaction, so record conclusions as you reach them by adding a fenced block to your response text (not inside a command):

```state
{"requirements": {"R1": {"text": "short requirement", "status": "todo"}},
 "notes": {"findings": ["..."], "rejected": ["approach: why it failed"], "next": "..."},
 "code": {"H3": "why this code matters"},
 "env": {"verify_cmd": "command that runs the relevant tests", "repro_cmd": "command that runs your reproduction script"}}
```

Include only keys that changed. Lists are appended to, null deletes a key, and status is one of todo, in_progress, done, blocked. Setting verify_cmd or repro_cmd registers the command after one trial run.

Helper commands (each must be the whole command, not chained with other commands):
- `xs verify` runs the registered test command and prints a pass/fail summary and the path of the full log
- `xs repro` runs the registered reproduction command
- `xs show H3` prints the current content of a code handle{% endraw %}"""

NOTICE = (
    "[xstate] Compaction is due: after your next response, the history before it will be replaced by a state block. "
    "In your next response, also write a ```state``` block with anything you still need that is not in the diff, "
    "the test results or the code handles: requirements and their status, findings, rejected approaches, "
    "the next step, and why a handle matters."
)


class XStateSettings(BaseModel):
    min_window_tokens: int = 20000
    """No compaction while the visible history is smaller than this (estimated tokens)."""
    state_budget_tokens: int = 8000
    """Upper bound for the rendered state block."""
    working_set_budget_tokens: int = 3500
    """Part of the state budget for code content (the working set)."""
    diff_budget_tokens: int = 2500
    """Part of the state budget for the diff against the base commit."""
    keep_recent_turns: int = 2
    """Turns (assistant message plus its observations) kept verbatim after a compaction."""
    cache_hit_price: float = 0.1
    """Price of a cached input token relative to an uncached one."""
    min_interval: int = 4
    """Lower bound for the number of model calls between two compactions."""
    max_interval: int = 40
    """Upper bound for the computed compaction interval K*."""
    force_factor: float = 2.0
    """Compact without waiting for a calm step once this many times K* calls have passed."""
    growth_window: int = 10
    """Number of recent calls used to estimate context growth per call."""
    min_gain_tokens: int = 2000
    """Compact only if the visible history exceeds the new state plus kept turns by this much."""
    ambient_verify: bool = True
    """Run `xs verify` automatically after a step that changed the repository."""
    ambient_verify_max_seconds: float = 30.0
    """Skip automatic verification if the last verify run took longer than this."""
    program_timeout: int = 300
    """Timeout in seconds for helper programs and their qualification runs."""
    working_set_candidates: int = 12
    """Number of code handles considered for the working set at each compaction."""
    max_handles_listed: int = 25
    max_note_items: int = 12
    max_region_lines: int = 400
    """Whole-file handles longer than this are listed but never put in the working set."""
    chars_per_token: float = 3.5
    reaccess_edited: float = 0.9
    """Estimated probability that code in an edited file is needed again."""
    reaccess_failure: float = 0.7
    """... code in a file named in the latest failing check."""
    reaccess_noted: float = 0.6
    """... code the model annotated in its state."""
    reaccess_base: float = 0.15
    """... any other code that was read."""
    system_note: str = SYSTEM_NOTE
    """Appended to the system template. Set to an empty string to disable."""
    notice: str = NOTICE
    """Appended to the observation of the step after which compaction happens."""


class XStateAgentConfig(AgentConfig):
    xstate: XStateSettings = XStateSettings()

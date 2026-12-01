import subprocess
import sys

import pytest

from minisweagent.agents.xstate import XStateAgent
from minisweagent.agents.xstate.ledger import classify, msg_text, parse_reads, segment_turns
from minisweagent.agents.xstate.programs import clean_command, parse_test_output, split_rc
from minisweagent.agents.xstate.state import ModelState, apply_patch, extract_patches
from minisweagent.environments.local import LocalEnvironment
from minisweagent.models.test_models import DeterministicModel, make_output

# --- state patches ---


def test_patch_appends_lists_and_deletes_with_null():
    state = ModelState()
    changed, errors = apply_patch(
        state,
        '{"requirements": {"R1": {"text": "cache equivalent paths"}}, "notes": {"findings": ["a"], "next": "fix"}}',
        set(),
    )
    assert not errors
    assert changed == ["requirements.R1", "findings", "next"]
    assert state.requirements["R1"] == {"text": "cache equivalent paths", "status": "todo"}
    _, errors = apply_patch(state, '{"requirements": {"R1": "done"}, "notes": {"findings": ["b", "a"]}}', set())
    assert not errors
    assert state.requirements["R1"]["status"] == "done"
    assert state.findings == ["a", "b"]
    _, errors = apply_patch(state, '{"requirements": {"R1": null}, "notes": {"findings": null}}', set())
    assert not errors
    assert state.requirements == {} and state.findings == []


def test_invalid_patch_applies_nothing():
    state = ModelState()
    changed, errors = apply_patch(state, '{"notes": {"next": "x"}, "plan": "y", "code": {"H9": "z"}}', {"H1"})
    assert changed == []
    assert any("unknown key 'plan'" in e for e in errors)
    assert any("code.H9: unknown handle" in e for e in errors)
    assert state.next == ""
    _, errors = apply_patch(state, '{"requirements": {"R2": {"status": "finished"}}}', set())
    assert errors
    _, errors = apply_patch(state, "{not json", set())
    assert errors[0].startswith("invalid JSON")


def test_extract_patches():
    text = 'THOUGHT\n```state\n{"notes": {"next": "a"}}\n```\nmore\n```state\n{}\n```'
    assert extract_patches(text) == ['{"notes": {"next": "a"}}', "{}"]


# --- command parsing ---


@pytest.mark.parametrize(
    ("command", "expected"),
    [
        ("cat src/a.py", [("/repo/src/a.py", 1, None)]),
        ("cd /repo/src && sed -n '10,40p' a.py", [("/repo/src/a.py", 10, 40)]),
        ("nl -ba src/a.py | sed -n '5,9p'", [("/repo/src/a.py", 5, 9)]),
        ("head -n 30 /etc/x.conf 2>/dev/null", [("/etc/x.conf", 1, 30)]),
        ("cat a.py && cat b.py", [("/repo/a.py", 1, None), ("/repo/b.py", 1, None)]),
        ("cat > a.py <<'EOF'\nx\nEOF", []),
        ("cat /dev/null", []),
    ],
)
def test_parse_reads(command, expected):
    assert parse_reads(command, "/repo") == expected


def test_classify():
    assert classify("xs verify") == "xs"
    assert classify("xs show H3") == "xs"
    assert classify("xs verify && ls") != "xs"
    assert classify("cd /app && go test ./evaluator 2>&1 | tail -30") == "test"
    assert classify("cat > a.py <<'EOF'\nx\nEOF") == "edit"
    assert classify("python reproduce.py") == "run"


def test_clean_command():
    assert clean_command("cd /app && go test ./... 2>&1 | tail -n 50") == "cd /app && go test ./..."
    assert clean_command("pytest -q tests/x.py | head -100 | grep FAIL") == "pytest -q tests/x.py"
    assert clean_command("pytest -q; echo rc=$?") == "pytest -q"
    assert clean_command("pytest -q || true") == "pytest -q || true"


def test_split_rc():
    assert split_rc("log line\n\n__XS_RC=1\n") == ("log line\n", 1)
    assert split_rc("killed") == ("killed", None)


# --- test output parsing ---


def test_parse_pytest():
    out = (
        "F.\n=================================== FAILURES ===================================\n"
        "E       assert 2 == 3\nE        +  where 2 = add(1, 2)\n"
        "=========================== short test summary info ============================\n"
        "FAILED test_a.py::test_add - assert 2 == 3\n1 failed, 1 passed in 0.05s\n"
    )
    s = parse_test_output(out)
    assert (s.framework, s.passed, s.failed, s.failing) == ("pytest", 1, 1, ["test_a.py::test_add"])
    assert s.detail[0].startswith("E       assert 2 == 3")


def test_parse_go():
    out = (
        '--- FAIL: TestRequireModulePath (0.00s)\n    require_test.go:211: expected "demo" got ""\n'
        "FAIL\nFAIL\tgithub.com/abs-lang/abs/evaluator\t0.120s\nok  \tgithub.com/abs-lang/abs/parser\t(cached)\n"
    )
    s = parse_test_output(out)
    assert s.framework == "go"
    assert s.failing == ["TestRequireModulePath"]
    assert "1 packages ok, 1 packages FAIL" in s.note
    assert "require_test.go:211" in s.detail[0]


def test_parse_jest_and_cargo():
    jest = "  ● Suite › renders\n\n    expect(received).toBe(expected)\n\nTests:       1 failed, 41 passed, 42 total\n"
    s = parse_test_output(jest)
    assert (s.framework, s.passed, s.failed, s.failing) == ("jest", 41, 1, ["Suite › renders"])
    cargo = "test a::b ... FAILED\nthread 'a::b' panicked at src/a.rs:3:5\ntest result: FAILED. 7 passed; 1 failed;"
    s = parse_test_output(cargo)
    assert (s.framework, s.passed, s.failed, s.failing) == ("cargo", 7, 1, ["a::b"])
    assert parse_test_output("hello world") is None


def test_segment_turns_starts_with_assistant():
    messages = [
        {"role": "system"},
        {"role": "user"},
        {"role": "assistant"},
        {"role": "tool"},
        {"role": "tool"},
        {"role": "assistant"},
        {"role": "user"},
    ]
    assert segment_turns(list(range(2, 7)), messages) == [[2, 3, 4], [5, 6]]


# --- end to end ---


class RecordingModel(DeterministicModel):
    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.seen: list[list[dict]] = []

    def query(self, messages, **kwargs):
        self.seen.append([dict(m) for m in messages])
        return super().query(messages, **kwargs)


def _repo(path):
    path.mkdir()
    (path / "a.py").write_text("def add(a, b):\n    return a - b\n")
    (path / "test_a.py").write_text("from a import add\n\n\ndef test_add():\n    assert add(1, 2) == 3\n")
    (path / ".gitignore").write_text("__pycache__/\n.pytest_cache/\n")
    for cmd in (
        ["git", "init", "-q"],
        ["git", "add", "."],
        ["git", "-c", "user.email=a@b.c", "-c", "user.name=n", "commit", "-qm", "init"],
    ):
        subprocess.run(cmd, cwd=path, check=True)


@pytest.mark.skipif(sys.platform == "win32", reason="needs a POSIX shell")
def test_end_to_end_compaction(tmp_path):
    repo = tmp_path / "repo"
    _repo(repo)
    pytest_cmd = f"{sys.executable} -m pytest -q -p no:cacheprovider test_a.py"
    patch = (
        '```state\n{"notes": {"findings": ["add() subtracts instead of adding"]}, '
        '"code": {"H1": "the buggy function"}, "env": {"verify_cmd": "' + pytest_cmd + '"}}\n```'
    )
    model = RecordingModel(
        outputs=[
            make_output("STEP-ONE read the code", [{"command": "cat a.py"}]),
            make_output("STEP-TWO run the tests", [{"command": pytest_cmd + " 2>&1 | tail -20"}]),
            make_output("STEP-THREE record findings\n" + patch, [{"command": "sed -n '1,2p' a.py"}]),
            make_output("STEP-FOUR fix", [{"command": "printf 'def add(a, b):\\n    return a + b\\n' > a.py"}]),
            make_output("STEP-FIVE verify", [{"command": "xs verify"}]),
            make_output("STEP-SIX show", [{"command": "xs show H1"}]),
            make_output("done", [{"command": "echo COMPLETE_TASK_AND_SUBMIT_FINAL_OUTPUT"}]),
        ]
    )
    agent = XStateAgent(
        model,
        LocalEnvironment(cwd=str(repo), env={"PYTHONDONTWRITEBYTECODE": "1"}),
        system_template="You are a helpful assistant.",
        instance_template="Fix {{task}}",
        cost_limit=0,
        xstate={
            "min_window_tokens": 1,
            "min_interval": 3,
            "max_interval": 3,
            "keep_recent_turns": 1,
            "min_gain_tokens": -(10**6),
        },
    )
    info = agent.run("add()")
    assert info["exit_status"] == "Submitted"
    assert "## Context compaction" in agent.messages[0]["content"]

    assert len(agent.compactions) == 1 and agent.compactions[0]["call"] == 4
    assert agent.programs["verify"].valid
    third_obs = msg_text(agent.messages[7])
    assert "registered `xs verify`" in third_obs and "Compaction is due" in third_obs
    fourth_obs = msg_text(agent.messages[9])
    assert "automatic verify" in fourth_obs and "1 passed" in fourth_obs

    context = model.seen[4]
    assert len(context) == 5
    state = msg_text(context[2])
    assert state.startswith("<xstate compaction=1 call=4>")
    assert "add() subtracts instead of adding" in state
    assert "H1 a.py whole file -- the buggy function" in state
    assert "+    return a + b" in state
    assert "1 passed" in state
    assert msg_text(context[3]) == "STEP-FOUR fix"
    assert not any("STEP-ONE" in msg_text(m) or "STEP-THREE" in msg_text(m) for m in context)

    verify_obs = msg_text(model.seen[5][-1])
    assert "xs verify: 1 passed, 0 failed" in verify_obs
    show_obs = msg_text(model.seen[6][-1])
    assert "return a + b" in show_obs
    assert agent.messages[2]["extra"]["xs_hidden"]
    data = agent.serialize()
    assert data["info"]["xstate"]["stats"]["compactions"] == 1

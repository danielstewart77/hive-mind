"""The time the harness gives a mind's memory entry is set by the tracked install
step, and a check names every mind where it differs. The real functions are run on
real settings files in a temporary folder."""
from __future__ import annotations

import json
import tomllib
from pathlib import Path

import pytest

from minds.harness import prompt_hooks as ph

CLAUDE = {"hooks": {"UserPromptSubmit": [{"hooks": [
    {"type": "command", "command": "bash /m/x/.claude/hooks/contextual_retrieval.sh --standing 0 2", "timeout": 5},
    {"type": "command", "command": "bash /m/x/.claude/hooks/contextual_retrieval.sh --memory", "timeout": 5},
    {"type": "command", "command": "bash /m/x/.claude/hooks/prose_reminder.sh"}]}]}, "model": "keep-me"}

CODEX = '''model = "keep-me"

[[hooks.UserPromptSubmit]]

[[hooks.UserPromptSubmit.hooks]]
type = "command"
command = "bash /m/x/.codex/hooks/contextual_retrieval.sh --standing 0 2"
timeout = 5

[[hooks.UserPromptSubmit.hooks]]
type = "command"
command = "bash /m/x/.codex/hooks/contextual_retrieval.sh --memory"
timeout = 5

[[hooks.UserPromptSubmit.hooks]]
type = "command"
command = "bash /m/x/.codex/hooks/prose_reminder.sh"
'''


def _mind(tmp_path, name="x", claude=CLAUDE, codex=CODEX):
    m = tmp_path / name
    (m / ".claude").mkdir(parents=True)
    (m / ".codex").mkdir()
    (m / ".claude/settings.json").write_text(json.dumps(claude, indent=2) + "\n")
    (m / ".codex/config.toml").write_text(codex)
    return m


def _claude_times(m):
    hooks = json.loads((m / ".claude/settings.json").read_text())["hooks"]["UserPromptSubmit"][0]["hooks"]
    return [h.get("timeout") for h in hooks]


def _codex_times(m):
    groups = tomllib.loads((m / ".codex/config.toml").read_text())["hooks"]["UserPromptSubmit"]
    return [h.get("timeout") for g in groups for h in g.get("hooks", [])]


def test_installing_sets_the_memory_entry_timeout_and_touches_no_other_entry(tmp_path):
    m = _mind(tmp_path)

    assert ph.set_memory_timeout(m, "claude") and ph.set_memory_timeout(m, "codex")

    assert _claude_times(m) == [5, ph.MEMORY_TIMEOUT_SECONDS, None]
    assert _codex_times(m) == [5, ph.MEMORY_TIMEOUT_SECONDS, None]
    assert json.loads((m / ".claude/settings.json").read_text())["model"] == "keep-me"
    assert 'model = "keep-me"' in (m / ".codex/config.toml").read_text()


def test_an_entry_with_no_timeout_at_all_is_given_one(tmp_path):
    claude = json.loads(json.dumps(CLAUDE))
    del claude["hooks"]["UserPromptSubmit"][0]["hooks"][1]["timeout"]
    codex = CODEX.replace('--memory"\ntimeout = 5', '--memory"')
    m = _mind(tmp_path, claude=claude, codex=codex)

    ph.set_memory_timeout(m, "claude")
    ph.set_memory_timeout(m, "codex")

    assert _claude_times(m)[1] == ph.MEMORY_TIMEOUT_SECONDS
    assert _codex_times(m)[1] == ph.MEMORY_TIMEOUT_SECONDS


def test_the_check_names_each_mind_whose_timeout_differs_and_not_one_that_is_right(tmp_path):
    _mind(tmp_path, "stale")
    right = _mind(tmp_path, "right")
    ph.set_memory_timeout(right, "claude")
    ph.set_memory_timeout(right, "codex")

    found = ph.timeout_drift(tmp_path)

    assert [f.split(":")[0] for f in found] == ["stale/claude", "stale/codex"]
    assert "is 5" in found[0] and "must be 200" in found[0]


def test_a_mind_whose_settings_cannot_take_the_timeout_is_reported_and_the_file_left_alone(tmp_path):
    m = _mind(tmp_path, claude={"hooks": {"UserPromptSubmit": []}})
    before = (m / ".claude/settings.json").read_text()

    with pytest.raises(ValueError, match="no memory entry"):
        ph.set_memory_timeout(m, "claude")
    assert (m / ".claude/settings.json").read_text() == before
    assert "no memory entry" in ph.timeout_drift(tmp_path)[0]


def test_the_install_command_sets_it_and_says_so_when_it_cannot(tmp_path, capsys):
    _mind(tmp_path, "good")
    _mind(tmp_path, "bad", claude={"hooks": {}})

    code = ph.main(["--minds-dir", str(tmp_path), "--install"])
    out = capsys.readouterr().out

    assert code == 1
    assert "ERROR: the memory timeout was NOT set for bad claude" in out
    assert _claude_times(tmp_path / "good")[1] == ph.MEMORY_TIMEOUT_SECONDS
    assert _codex_times(tmp_path / "bad")[1] == ph.MEMORY_TIMEOUT_SECONDS    # the others still done


def test_a_dry_run_changes_nothing_and_warns_about_the_timeout(tmp_path, capsys):
    m = _mind(tmp_path)

    ph.main(["--minds-dir", str(tmp_path)])

    assert "WARNING: x/claude: memory entry timeout is 5" in capsys.readouterr().out
    assert _claude_times(m)[1] == 5


def test_the_timeout_the_install_sets_is_the_one_the_program_needs():
    import importlib.util
    spec = importlib.util.spec_from_file_location("_c", ph.SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    assert ph.MEMORY_TIMEOUT_SECONDS >= mod.MAX_DEADLINE_SECONDS + 10
    assert mod.HARNESS_LIMIT_SECONDS == ph.MEMORY_TIMEOUT_SECONDS


def test_a_codex_file_the_edit_would_break_is_put_back_exactly_and_the_failure_says_so(tmp_path):
    # The limit line sits before the command line: the edit would add a second limit, the
    # file would no longer be valid settings, and the install must restore it, not leave it.
    broken = CODEX.replace(
        'command = "bash /m/x/.codex/hooks/contextual_retrieval.sh --memory"\ntimeout = 5',
        'timeout = 5\ncommand = "bash /m/x/.codex/hooks/contextual_retrieval.sh --memory"')
    m = _mind(tmp_path, codex=broken)
    before = (m / ".codex/config.toml").read_text()

    with pytest.raises(ValueError, match="left as it was"):
        ph.set_memory_timeout(m, "codex")

    assert (m / ".codex/config.toml").read_text() == before


def test_a_hook_entry_that_runs_a_file_that_is_not_there_is_named_by_mind_and_fails_the_command(
        tmp_path, capsys):
    m = _mind(tmp_path, "x")
    for kind, name in (("claude", "settings.json"),):
        p = m / ".claude" / name
        p.write_text(p.read_text().replace("/m/x/.claude", f"/usr/src/app/minds/xx/.claude"))
    good = _mind(tmp_path, "good")
    for p in (good / ".claude/settings.json", good / ".codex/config.toml"):
        p.write_text(p.read_text().replace("/m/x/", "/usr/src/app/minds/good/"))
    (good / ".claude/hooks").mkdir(); (good / ".codex/hooks").mkdir()
    for n in ("contextual_retrieval.sh", "prose_reminder.sh"):
        (good / ".claude/hooks" / n).write_text("")
        (good / ".codex/hooks" / n).write_text("")

    found = ph.path_drift(tmp_path)
    code = ph.main(["--minds-dir", str(tmp_path)])

    assert found and all(f.startswith("x/claude") for f in found)
    assert "/usr/src/app/minds/xx/.claude/hooks/contextual_retrieval.sh" in found[0]
    assert code == 1 and "ERROR: x/claude: a hook entry runs a file that is not there" in capsys.readouterr().out

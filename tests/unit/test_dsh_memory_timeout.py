"""The tracked dsh install step puts the memory entry's timeout, and the tracked
memory program, into a mind that already has a hook file, and a check names every
mind where either differs. The real functions run on real files in a temporary folder."""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from minds.harness import dsh_hooks as dh

ROOT = Path(__file__).resolve().parents[2]


def _mind(tmp_path, name, memory_command, timeout=None, extra=True):
    home = tmp_path / name / ".dsh"
    (home / "hooks").mkdir(parents=True)
    entry = {"type": "command", "command": memory_command}
    if timeout is not None:
        entry["timeout"] = timeout
    config = {"custom": {"keep": True}, "hooks": {"UserPromptSubmit": [
        {"hooks": [{"type": "command", "command": "bash t/time_inject.sh", "timeout": 10}]},
        {"hooks": [entry]},
        {"hooks": [{"type": "command", "command": "bash t/rotation_fire.sh", "timeout": 320}]}]}}
    (home / "hooks.json").write_text(json.dumps(config, indent=2) + "\n")
    (home / "hooks/contextual_retrieval.py").write_text("an old hand-kept copy\n")
    return home


def _times(home):
    return dh.memory_timeouts(json.loads((home / "hooks.json").read_text()))


@pytest.mark.parametrize("command", [
    "python3 /m/x/.dsh/hooks/contextual_retrieval.py",       # the program called directly
    "bash /m/x/.dsh/hooks/contextual_retrieval.sh"])         # through the older shell wrapper
def test_installing_into_an_existing_hook_file_sets_only_the_memory_entry_timeout(tmp_path, command):
    home = _mind(tmp_path, "x", command, timeout=15)
    before = json.loads((home / "hooks.json").read_text())

    result = dh.install_memory_entry("x", tmp_path)

    after = json.loads((home / "hooks.json").read_text())
    assert _times(home) == [dh.MEMORY_TIMEOUT_SECONDS] and result["hook_file_changed"]
    after["hooks"]["UserPromptSubmit"][1]["hooks"][0]["timeout"] = 15
    assert after == before                                  # every other setting is as it was


def test_an_entry_with_no_timeout_is_given_one_and_a_file_already_right_is_not_rewritten(tmp_path):
    home = _mind(tmp_path, "x", "python3 /m/x/.dsh/hooks/contextual_retrieval.py")
    dh.install_memory_entry("x", tmp_path)
    assert _times(home) == [dh.MEMORY_TIMEOUT_SECONDS]

    again = dh.install_memory_entry("x", tmp_path)

    assert again["hook_file_changed"] is False and again["files_replaced"] == []


def test_installing_replaces_an_old_memory_program_keeping_it_and_runs_through_a_wrapper(tmp_path):
    home = _mind(tmp_path, "x", "bash /m/x/.dsh/hooks/contextual_retrieval.sh", timeout=None)

    result = dh.install_memory_entry("x", tmp_path)

    tracked = dh.SCRIPTS_DIR / "contextual_retrieval.py"
    assert (home / "hooks/contextual_retrieval.py").read_bytes() == tracked.read_bytes()
    kept = list((home / "hooks").glob("contextual_retrieval.py.before-install-*"))
    assert [p.read_text() for p in kept] == ["an old hand-kept copy\n"]
    assert set(result["files_replaced"]) == set(dh.MEMORY_PROGRAM_FILES)


def test_the_check_names_each_mind_with_the_wrong_timeout_or_an_old_program_and_not_a_right_one(tmp_path):
    _mind(tmp_path, "old", "bash /m/old/.dsh/hooks/contextual_retrieval.sh", timeout=None)
    _mind(tmp_path, "slow", "python3 /m/slow/.dsh/hooks/contextual_retrieval.py", timeout=15)
    _mind(tmp_path, "right", "python3 /m/right/.dsh/hooks/contextual_retrieval.py")
    dh.install_memory_entry("right", tmp_path)
    dh.install_memory_entry("slow", tmp_path)
    (tmp_path / "slow/.dsh/hooks.json").write_text(
        (tmp_path / "slow/.dsh/hooks.json").read_text().replace('"timeout": 200', '"timeout": 15'))

    timeouts = dh.timeout_drift(tmp_path)
    programs = dh.program_drift(tmp_path)

    assert sorted(t.split(":")[0] for t in timeouts) == ["old", "slow"]
    assert "is 15" in [t for t in timeouts if t.startswith("slow")][0]
    assert [p.split(":")[0] for p in programs] == ["old"]


def test_a_mind_whose_hook_file_cannot_take_the_timeout_is_refused_by_name_and_left_alone(tmp_path):
    home = tmp_path / "bare" / ".dsh"
    home.mkdir(parents=True)
    (home / "hooks.json").write_text('{"hooks": {"UserPromptSubmit": []}}\n')
    before = (home / "hooks.json").read_text()

    with pytest.raises(ValueError, match="no memory entry"):
        dh.install_memory_entry("bare", tmp_path)
    assert (home / "hooks.json").read_text() == before and not (home / "hooks").exists()
    assert "no memory entry" in dh.timeout_drift(tmp_path)[0]


def test_the_command_exits_with_an_error_naming_the_mind_it_could_not_fix(tmp_path):
    home = tmp_path / "bare" / ".dsh"
    home.mkdir(parents=True)
    (home / "hooks.json").write_text('{"hooks": {}}\n')

    run = subprocess.run([sys.executable, "-m", "minds.harness.dsh_hooks", "--mind", "bare",
                          "--out", str(tmp_path), "--memory-entry-only"],
                         capture_output=True, text=True, cwd=ROOT)

    assert run.returncode == 3
    assert "ERROR: bare: the memory program and its timeout were NOT brought up to date" in run.stderr


def test_the_command_check_lists_drift_and_exits_one_and_a_clean_folder_exits_zero(tmp_path):
    _mind(tmp_path, "x", "python3 /m/x/.dsh/hooks/contextual_retrieval.py", timeout=15)
    cmd = [sys.executable, "-m", "minds.harness.dsh_hooks", "--out", str(tmp_path), "--check"]

    stale = subprocess.run(cmd, capture_output=True, text=True, cwd=ROOT)
    dh.install_memory_entry("x", tmp_path)
    clean = subprocess.run(cmd, capture_output=True, text=True, cwd=ROOT)

    assert stale.returncode == 1 and "WARNING: x: memory entry timeout is 15" in stale.stdout
    assert clean.returncode == 0 and clean.stdout == ""


def test_the_full_install_into_an_existing_file_sets_the_timeout_too(tmp_path):
    home = _mind(tmp_path, "x", "python3 /m/x/.dsh/hooks/contextual_retrieval.py", timeout=15)

    dh.write_hooks("x", tmp_path)

    assert _times(home) == [dh.MEMORY_TIMEOUT_SECONDS]


def test_the_timeout_dsh_gets_is_the_same_as_claude_and_codex_get_and_the_programs_need():
    from minds.harness import prompt_hooks
    assert dh.MEMORY_TIMEOUT_SECONDS == prompt_hooks.MEMORY_TIMEOUT_SECONDS
    assert dict(g for grp in dh.EVENTS["UserPromptSubmit"] for g in grp)[
        "contextual_retrieval.py"] == dh.MEMORY_TIMEOUT_SECONDS


def _app_mind(tmp_path, name, folder):
    """A mind whose entries name `folder` under the minds folder, as a container sees it."""
    home = tmp_path / name / ".dsh"
    (home / "hooks").mkdir(parents=True)
    cmd = lambda f: f"python3 /usr/src/app/minds/{folder}/.dsh/hooks/{f}"      # noqa: E731
    (home / "hooks.json").write_text(json.dumps({"hooks": {"UserPromptSubmit": [
        {"hooks": [{"type": "command", "command": cmd("contextual_retrieval.py")}]},
        {"hooks": [{"type": "command", "command": cmd("rotation_fire.py"), "timeout": 320}]}]}},
        indent=2) + "\n")
    return home


def test_a_hook_entry_pointing_at_a_folder_that_does_not_exist_fails_the_check_and_the_install(
        tmp_path):
    _app_mind(tmp_path, "sprocket", "sprkcket")          # the misspelt folder
    _app_mind(tmp_path, "fine", "fine")
    for f in ("contextual_retrieval.py", "rotation_fire.py"):
        (tmp_path / "fine/.dsh/hooks" / f).write_text("")
    dh.install_memory_entry("fine", tmp_path)
    dh.install_programs("fine", tmp_path)

    drift = dh.path_drift(tmp_path)
    check = subprocess.run([sys.executable, "-m", "minds.harness.dsh_hooks", "--out", str(tmp_path),
                            "--check"], capture_output=True, text=True, cwd=ROOT)
    install = subprocess.run([sys.executable, "-m", "minds.harness.dsh_hooks", "--mind", "sprocket",
                              "--out", str(tmp_path), "--memory-entry-only"],
                             capture_output=True, text=True, cwd=ROOT)

    assert [d.split(":")[0] for d in drift] == ["sprocket", "sprocket"]     # one line per entry
    assert "minds/sprkcket/.dsh/hooks/contextual_retrieval.py" in drift[0]
    assert check.returncode == 1 and "sprocket: a hook entry runs a file that is not there" in check.stdout
    assert "fine:" not in check.stdout
    assert install.returncode == 3
    assert "ERROR: sprocket: a hook entry runs a file that is not there" in install.stderr
    # and the spelling is not rewritten behind anyone's back
    assert "sprkcket" in (tmp_path / "sprocket/.dsh/hooks.json").read_text()


def test_a_full_install_that_is_refused_leaves_the_mind_exactly_as_it_was(tmp_path):
    home = tmp_path / "bare" / ".dsh"
    home.mkdir(parents=True)
    (home / "hooks.json").write_text(json.dumps({"hooks": {"UserPromptSubmit": [], "Stop": [
        {"hooks": [{"type": "command", "command": "python3 /x/rotation_check.py"}]}]}}) + "\n")
    before = (home / "hooks.json").read_text()

    with pytest.raises(ValueError, match="nothing was written"):
        dh.write_hooks("bare", tmp_path)

    assert (home / "hooks.json").read_text() == before and not (home / "hooks").exists()


def test_the_check_names_a_mind_whose_program_is_old_even_when_its_timeout_is_right(tmp_path):
    home = _mind(tmp_path, "old", "python3 /m/old/.dsh/hooks/contextual_retrieval.py", timeout=200)

    timeouts, programs = dh.timeout_drift(tmp_path), dh.program_drift(tmp_path)

    assert timeouts == []                                   # nothing wrong with the limit
    assert len(programs) == 1 and programs[0].startswith("old: its memory program is not the tracked copy")


# Outside the five approved behaviours: requirement 19, that a mind running an older
# copy of a tracked program can be seen by a check.
def _programs_mind(tmp_path, name, rotation_text):
    home = _app_mind(tmp_path, name, name)
    folder = home / "hooks"
    cmd = lambda f: f"python3 /usr/src/app/minds/{name}/.dsh/hooks/{f}"      # noqa: E731
    (home / "hooks.json").write_text(json.dumps({"hooks": {
        "Stop": [{"hooks": [{"type": "command", "command": cmd("auto_remember.py")},
                            {"type": "command", "command": cmd("rotation_check.py")}]}],
        "UserPromptSubmit": [{"hooks": [{"type": "command", "command": cmd("contextual_retrieval.py")}]}]}}))
    dh.install_memory_entry(name, tmp_path)
    for f in ("auto_remember.py", "dsh_transcript.py"):
        (folder / f).write_text("an old copy\n")
    (folder / "rotation_check.py").write_text(rotation_text)
    return folder


def test_the_check_names_an_old_reader_saver_and_rotation_check_and_the_install_brings_them_up(tmp_path):
    folder = _programs_mind(tmp_path, "sprocket", "an old rotation check\n")

    before = dh.program_report(tmp_path)[0]
    result = dh.install_programs("sprocket", tmp_path)
    after = dh.program_report(tmp_path)[0]

    assert sorted(line.split(":")[1].split(" in ")[0].strip() for line in before) == [
        "auto_remember.py", "dsh_transcript.py", "rotation_check.py"]
    assert len(result["files_replaced"]) == 3 and after == []
    assert (folder / "rotation_check.py").read_bytes() == (dh.SCRIPTS_DIR / "rotation_check.py").read_bytes()


def test_a_rotation_check_held_on_purpose_is_named_as_held_and_is_not_replaced(tmp_path):
    folder = _programs_mind(tmp_path, "bob", "the edge repository's own rotation check\n")

    wrong, held = dh.program_report(tmp_path)
    result = dh.install_programs("bob", tmp_path)

    assert not any("rotation_check.py" in line for line in wrong)
    assert any("rotation_check.py" in line and "held on purpose" in line for line in held)
    assert (folder / "rotation_check.py").read_text() == "the edge repository's own rotation check\n"
    assert (folder / "dsh_transcript.py").read_bytes() == (dh.SCRIPTS_DIR / "dsh_transcript.py").read_bytes()
    assert any("rotation_check.py" in k for k in result["held_not_touched"])

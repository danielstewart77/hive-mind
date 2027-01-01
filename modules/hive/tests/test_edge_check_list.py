"""The edge check's list is put right for a committed rename, row by row.

The Done-means of story 1056: after a mind is renamed on the hive site the
check for out-of-date copies reads its files under the new folder with nobody
editing the list, and no row of the list names a folder that no longer exists.
The rows the rewrite puts right are tested here against the list as it stands —
the real rows of the Torque rename of 5 December 2026, the real shape of the
Hex rows Daniel set aside — by importing the module and calling it. The write
and commit into the edge working copy the running check reads is not wrapped
here: a test of it would write where the running system reads every time the
suite runs (the test standard's rule for code whose job is to write into
production), so that half is verified by running and stands reported
unprotected by design.
"""
import json

import edge_check_list

HIVE_DIR = "~/Storage/Dev/hive_mind"


def _row(staged, source, host, path, mind):
    return {"staged": staged, "source": source, "host": host, "path": path, "mind": mind}


def _list_as_it_stands_at_the_rename():
    """The list as it stands at the moment of a rename: the four rows of the
    Mind renamed on 5 December 2026 with their folder segment as the list held
    it then (the folder the hand fix of that December found), beside rows the
    rename must never touch — a set-aside Mind's on its own machine, a local
    row, and another Mind's row under the hive folder."""
    return {
        "targets": [
            _row("minds/harness/dsh_hook_scripts/dsh_transcript.py", "hive", "local",
                 f"{HIVE_DIR}/minds/torque/.dsh/role-hooks/dsh_transcript.py", "TORQUE"),
            _row("minds/harness/dsh_hook_scripts/save_notes.py", "hive", "local",
                 f"{HIVE_DIR}/minds/torque/.dsh/hooks/save_notes.py", "TORQUE"),
            _row("minds/harness/dsh_hook_scripts/dsh_transcript.py", "hive", "local",
                 f"{HIVE_DIR}/minds/torque/.dsh/hooks/dsh_transcript.py", "TORQUE"),
            _row("minds/harness/dsh_hook_scripts/auto_remember.py", "hive", "local",
                 f"{HIVE_DIR}/minds/torque/.dsh/hooks/auto_remember.py", "TORQUE"),
            _row("dsh/rotation_check.py", "hive", "${HEX_HOST}",
                 "~/hive-edge-mind-hex/minds/hex/.dsh/hooks/rotation_check.py", "HEX"),
            _row("claude/rotation_check.py", "local", "local",
                 "~/.claude/hooks/rotation_check.py", "SKIPPY"),
            _row("minds/harness/dsh_hook_scripts/dsh_transcript.py", "hive", "local",
                 f"{HIVE_DIR}/minds/nagatha/.dsh/hooks/dsh_transcript.py", "NAGATHA"),
        ],
        "hive_dir": HIVE_DIR,
    }


def _text(manifest):
    return json.dumps(manifest, indent=2, ensure_ascii=False) + "\n"


def test_the_renamed_minds_rows_under_the_hive_folder_carry_the_new_folder_and_label_and_every_other_row_is_left():
    manifest = _list_as_it_stands_at_the_rename()
    before = json.loads(_text(manifest))
    rewritten, changed, left_alone, refusal = edge_check_list.rewrite(_text(manifest), "torque", "torq")
    assert refusal == ""
    assert changed == 4
    assert left_alone == []
    after = json.loads(rewritten)
    # The four rows of the renamed Mind name the new folder and the label with
    # it, in the order the list held them.
    renamed_rows = [row for row in after["targets"] if "/minds/" in row["path"]
                    and row["path"].split("/minds/")[1].split("/")[0] in ("torque", "torq")]
    assert len(renamed_rows) == 4
    for row in renamed_rows:
        assert "/minds/torq/" in row["path"]
        assert row["mind"] == "TORQ"
    # Every other row of the list is the same row it was: the set-aside Mind's,
    # the local one, and the other Mind's under the hive folder.
    untouched = [row for row in after["targets"] if row not in renamed_rows]
    assert len(untouched) == len(before["targets"]) - 4
    for row, was in zip(untouched, [row for row in before["targets"] if row["mind"] != "TORQUE"]):
        assert row == was
    # The rewritten list is the same JSON at the same shape — two-space indent,
    # one trailing newline — so a commit in the working copy carries the rows
    # and nothing else.
    assert json.dumps(after, indent=2, ensure_ascii=False) + "\n" == rewritten
    assert len(after["targets"]) == len(before["targets"])


def test_a_row_naming_the_old_folder_outside_the_hive_folder_is_left_alone_and_named():
    manifest = {
        "targets": [
            _row("minds/harness/dsh_hook_scripts/save_notes.py", "hive", "local",
                 "~/Storage/Dev/hive_mind_other/minds/torque/.dsh/hooks/save_notes.py", "TORQUE"),
            _row("minds/harness/dsh_hook_scripts/dsh_transcript.py", "hive", "local",
                 f"{HIVE_DIR}/minds/nagatha/.dsh/hooks/dsh_transcript.py", "NAGATHA"),
        ],
        "hive_dir": HIVE_DIR,
    }
    foreign = manifest["targets"][0]["path"]
    rewritten, changed, left_alone, refusal = edge_check_list.rewrite(_text(manifest), "torque", "torq")
    assert refusal == ""
    # The row naming the old folder is another machine's copy, whose folder this
    # site's rename does not move: it is left exactly as it is and named for the
    # record, and no row under the hive folder changed.
    assert changed == 0
    assert left_alone == [foreign]
    assert json.loads(rewritten)["targets"][0] == manifest["targets"][0]


def test_a_list_the_check_does_not_read_is_refused_and_never_rewritten():
    shapes = [
        ("not JSON at all", "{not json"),
        ("not a JSON object", "[1, 2, 3]"),
        ("targets is not a list", json.dumps({"targets": 42, "hive_dir": HIVE_DIR})),
        ("a row is not a dict", json.dumps({"targets": [42], "hive_dir": HIVE_DIR})),
        ("no hive folder", json.dumps({"targets": []})),
    ]
    for name, text in shapes:
        rewritten, changed, left_alone, refusal = edge_check_list.rewrite(text, "torque", "torq")
        assert rewritten == text, name
        assert changed == 0, name
        assert left_alone == [], name
        assert refusal != "", name
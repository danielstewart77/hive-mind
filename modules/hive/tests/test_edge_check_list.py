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
import os

import edge_check_list

HIVE_DIR = "~/Storage/Dev/hive_mind"


def _row(staged, source, host, path, mind):
    return {"staged": staged, "source": source, "host": host, "path": path, "mind": mind}


def _list_as_it_stands_at_the_rename():
    """The list as it stands at the moment of a rename: the four rows of the
    Mind renamed on 5 December 2026 with their folder segment as the list held
    it then (the folder the hand fix of that December found), beside rows the
    rename must never touch — a folder whose name merely contains the old
    Mind's as a substring, a set-aside Mind's on its own machine, a local row,
    and another Mind's row under the hive folder. The manifest carries the
    real list's own extra top-level key."""
    return {
        "_comment": ["Where each staged hook is installed, machine-readable."],
        "targets": [
            _row("minds/harness/dsh_hook_scripts/dsh_transcript.py", "hive", "local",
                 f"{HIVE_DIR}/minds/torque/.dsh/role-hooks/dsh_transcript.py", "TORQUE"),
            _row("minds/harness/dsh_hook_scripts/save_notes.py", "hive", "local",
                 f"{HIVE_DIR}/minds/torque/.dsh/hooks/save_notes.py", "TORQUE"),
            _row("minds/harness/dsh_hook_scripts/dsh_transcript.py", "hive", "local",
                 f"{HIVE_DIR}/minds/torque/.dsh/hooks/dsh_transcript.py", "TORQUE"),
            _row("minds/harness/dsh_hook_scripts/auto_remember.py", "hive", "local",
                 f"{HIVE_DIR}/minds/torque/.dsh/hooks/auto_remember.py", "TORQUE"),
            _row("minds/harness/dsh_hook_scripts/save_notes.py", "hive", "local",
                 f"{HIVE_DIR}/minds/torque_backup/.dsh/hooks/save_notes.py", "TORQUE_BACKUP"),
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
    # it, in the order the list held them, and every other field of each is
    # the field it was: the commit carries the rows and nothing else.
    renamed_rows = [row for row in after["targets"] if "/minds/" in row["path"]
                    and row["path"].split("/minds/")[1].split("/")[0] in ("torque", "torq")]
    assert len(renamed_rows) == 4
    original_rows = [row for row in before["targets"] if row["mind"] == "TORQUE"]
    assert len(original_rows) == 4
    for row, was in zip(renamed_rows, original_rows):
        assert row["path"] == was["path"].replace("/minds/torque/", "/minds/torq/")
        assert row["mind"] == "TORQ"
        assert {k: v for k, v in row.items() if k not in ("path", "mind")} == \
               {k: v for k, v in was.items() if k not in ("path", "mind")}
    # Every other row of the list is the same row it was — the look-alike
    # folder's, the set-aside Mind's, the local one, and the other Mind's under
    # the hive folder — and the manifest's own extra key is the key it was.
    untouched = [row for row in after["targets"] if row not in renamed_rows]
    assert len(untouched) == len(before["targets"]) - 4
    for row, was in zip(untouched, [row for row in before["targets"] if row["mind"] != "TORQUE"]):
        assert row == was
    assert set(after) == set(before)
    assert after["_comment"] == before["_comment"]
    # The rewritten list is the same JSON at the same shape — two-space indent,
    # one trailing newline — so a commit in the working copy carries the rows
    # and nothing else.
    assert json.dumps(after, indent=2, ensure_ascii=False) + "\n" == rewritten
    assert len(after["targets"]) == len(before["targets"])


def test_rows_naming_the_old_mind_that_are_not_this_machines_are_left_alone_and_named():
    manifest = {
        "targets": [
            # Another machine's copy of the hive: the old folder outside this
            # hive's folder entirely.
            _row("minds/harness/dsh_hook_scripts/save_notes.py", "hive", "local",
                 "~/Storage/Dev/hive_mind_other/minds/torque/.dsh/hooks/save_notes.py", "TORQUE"),
            # The old folder under this hive's folder as written, but the row
            # is read on another machine, where ~ means that machine's own.
            _row("minds/harness/dsh_hook_scripts/dsh_transcript.py", "hive", "${MIRROR_HOST}",
                 f"{HIVE_DIR}/minds/torque/.dsh/hooks/dsh_transcript.py", "TORQUE"),
            # A folder whose name merely contains the old Mind's as a
            # substring, on another machine: another folder's, not the old
            # Mind's, and not named on the record.
            _row("minds/harness/dsh_hook_scripts/save_notes.py", "hive", "local",
                 "~/Storage/Dev/hive_mind_other/minds/torque_backup/.dsh/hooks/save_notes.py",
                 "TORQUE_BACKUP"),
            _row("minds/harness/dsh_hook_scripts/dsh_transcript.py", "hive", "local",
                 f"{HIVE_DIR}/minds/nagatha/.dsh/hooks/dsh_transcript.py", "NAGATHA"),
        ],
        "hive_dir": HIVE_DIR,
    }
    foreign = manifest["targets"][0]["path"]
    mirror = manifest["targets"][1]["path"]
    lookalike = manifest["targets"][2]["path"]
    rewritten, changed, left_alone, refusal = edge_check_list.rewrite(_text(manifest), "torque", "torq")
    assert refusal == ""
    # Both rows naming the old Mind are rows this machine does not read: each
    # is left exactly as it is and named for the record, and no row changed.
    # The look-alike folder's row is not named — the record names the old
    # Mind's folder, and a folder that merely contains the name is another
    # folder's.
    assert changed == 0
    assert left_alone == [foreign, mirror]
    assert lookalike not in left_alone
    assert json.loads(rewritten)["targets"] == manifest["targets"]


def test_a_row_already_under_the_new_folder_carries_the_new_label():
    manifest = {
        "targets": [
            # The path was put right by hand; the label of the old Mind is all
            # that is left of the old name.
            _row("minds/harness/dsh_hook_scripts/auto_remember.py", "hive", "local",
                 f"{HIVE_DIR}/minds/torq/.dsh/hooks/auto_remember.py", "TORQUE"),
        ],
        "hive_dir": HIVE_DIR,
    }
    path = manifest["targets"][0]["path"]
    rewritten, changed, left_alone, refusal = edge_check_list.rewrite(_text(manifest), "torque", "torq")
    assert refusal == ""
    assert changed == 1
    assert left_alone == []
    row = json.loads(rewritten)["targets"][0]
    assert row["path"] == path
    assert row["mind"] == "TORQ"


def test_a_stranded_rewrite_of_another_mind_is_recognised_by_its_shape_and_no_other_change_is():
    """A step that died before committing its rewrite leaves the change
    uncommitted in the working copy, and it blocks every later rename until
    someone commits or discards it by hand. A later run commits the change
    when it is the shape of a rewrite — a `minds/<old>` folder segment
    renamed, the row's label with it when the label named the old Mind,
    every other field of every row the field it was, and only rows the
    rewrite itself touches — under the hive folder on this machine; a change
    of any other shape is a change of someone's own, and is never this
    step's to commit."""
    manifest = {
        "targets": [
            _row("minds/harness/dsh_hook_scripts/save_notes.py", "hive", "local",
                 f"{HIVE_DIR}/minds/hatch/.dsh/hooks/save_notes.py", "HATCH"),
            _row("minds/harness/dsh_hook_scripts/auto_remember.py", "hive", "local",
                 f"{HIVE_DIR}/minds/nagatha/.dsh/hooks/auto_remember.py", "NAGATHA"),
            _row("claude/rotation_check.py", "local", "${HEX_HOST}",
                 "~/hive-edge-mind-hex/minds/hex/.dsh/hooks/rotation_check.py", "HEX"),
        ],
        "hive_dir": HIVE_DIR,
    }
    head = _text(manifest)
    # The stranded rewrite of an earlier hatch -> scratch rename: exactly
    # the shape rewrite() itself leaves, label and all.
    stranded = edge_check_list.rewrite(head, "hatch", "scratch")[0]
    assert json.loads(stranded)["targets"][0]["path"] == \
        f"{HIVE_DIR}/minds/scratch/.dsh/hooks/save_notes.py"
    assert json.loads(stranded)["targets"][0]["mind"] == "SCRATCH"
    assert edge_check_list._is_stranded_rewrite(head, stranded)
    # The same rows as they stand, changed in no way at all, is no change.
    assert not edge_check_list._is_stranded_rewrite(head, head)
    # A folder segment renamed anywhere but after a `minds` segment is not
    # the shape of a rewrite.
    elsewhere = head.replace("/minds/hatch/.dsh/", "/minds/hatch/.dshx/")
    assert not edge_check_list._is_stranded_rewrite(head, elsewhere)
    # A change of another field of a row — the staged program, the host — is
    # someone's own change, not a rewrite's shape.
    other_field = head.replace('"source": "hive"', '"source": "hive-external"', 1)
    assert not edge_check_list._is_stranded_rewrite(head, other_field)
    # A folder segment renamed on a row the rewrite does not touch — on
    # another machine's host — is not a rewrite's shape either.
    foreign = head.replace("~/hive-edge-mind-hex/minds/hex/", "~/hive-edge-mind-hex/minds/hex2/")
    assert not edge_check_list._is_stranded_rewrite(head, foreign)
    # Two segments of one path moved is not the shape of a rewrite.
    two_segments = head.replace("/minds/hatch/.dsh/hooks/", "/minds/scratch/.dshx/hooks/")
    assert not edge_check_list._is_stranded_rewrite(head, two_segments)


def test_the_stranded_rewrite_check_refuses_every_change_a_rewrite_does_not_make():
    """Minor 5 of the re-review: the test of the stranded-rewrite check
    exercised only half its guards — four deliberate breaks of the check
    still passed it, because the change in each case was also caught by
    another branch or failed two checks at once, and the row-count check
    was never met. Each guard below is exercised on its own: a partial
    rewrite, another field of a row whose path moved, a row under the hive
    folder read on another machine, a row outside the hive folder on this
    one, and a list whose rows are not the committed list's rows. The test
    fails if the check accepts a change the rewrite does not make, and the
    half-right shape — a path already put right, the label the only thing
    left of the old name — is recognised."""
    manifest = {
        "targets": [
            _row("minds/harness/dsh_hook_scripts/save_notes.py", "hive", "local",
                 f"{HIVE_DIR}/minds/hatch/.dsh/hooks/save_notes.py", "HATCH"),
            _row("minds/harness/dsh_hook_scripts/dsh_transcript.py", "hive", "local",
                 f"{HIVE_DIR}/minds/hatch/.dsh/hooks/dsh_transcript.py", "HATCH"),
            # Under this hive's folder but read on another machine: this
            # side cannot judge its path, and the rewrite never touches it.
            _row("minds/harness/dsh_hook_scripts/auto_remember.py", "hive", "${MIRROR_HOST}",
                 f"{HIVE_DIR}/minds/mirror/.dsh/hooks/auto_remember.py", "MIRROR"),
            # Outside this hive's folder on this machine: another folder's.
            _row("minds/harness/dsh_hook_scripts/auto_remember.py", "hive", "local",
                 "~/Storage/Dev/hive_mind_other/minds/zed/.dsh/hooks/auto_remember.py", "ZED"),
        ],
        "hive_dir": HIVE_DIR,
    }
    head = _text(manifest)
    # The shape a later run commits: a real stranded rewrite of the earlier
    # hatch -> scratch rename, every row of the old Mind renamed the same
    # way, labels with them.
    stranded = edge_check_list.rewrite(head, "hatch", "scratch")[0]
    assert edge_check_list._is_stranded_rewrite(head, stranded)
    # A partial rewrite — only one of the two hatch rows renamed — is not
    # what a rewrite leaves: every local hive row of the old Mind is renamed.
    partial = json.loads(head)
    partial["targets"][0]["path"] = partial["targets"][0]["path"].replace(
        "/minds/hatch/", "/minds/scratch/")
    partial["targets"][0]["mind"] = "SCRATCH"
    assert not edge_check_list._is_stranded_rewrite(head, _text(partial))
    # Another field of a row whose path moved — here the host of the second
    # row — is not the rewrite's shape: the rewrite changes path and label
    # and nothing else.
    moved_and_other = json.loads(head)
    moved_and_other["targets"][0]["path"] = moved_and_other["targets"][0]["path"].replace(
        "/minds/hatch/", "/minds/scratch/")
    moved_and_other["targets"][0]["mind"] = "SCRATCH"
    moved_and_other["targets"][1]["path"] = moved_and_other["targets"][1]["path"].replace(
        "/minds/hatch/", "/minds/scratch/")
    moved_and_other["targets"][1]["mind"] = "SCRATCH"
    moved_and_other["targets"][1]["host"] = "${MIRROR_HOST}"
    assert not edge_check_list._is_stranded_rewrite(head, _text(moved_and_other))
    # A folder segment renamed on a row under the hive folder that the check
    # reads on another machine: not this side's to rewrite, and the rewrite
    # leaves it alone.
    remote_row = json.loads(head)
    remote_row["targets"][2]["path"] = remote_row["targets"][2]["path"].replace(
        "/minds/mirror/", "/minds/mirror2/")
    assert not edge_check_list._is_stranded_rewrite(head, _text(remote_row))
    # A folder segment renamed on a row outside the hive folder on this
    # machine: another folder's, and the rewrite leaves it alone.
    outside_hive = json.loads(head)
    outside_hive["targets"][3]["path"] = outside_hive["targets"][3]["path"].replace(
        "/minds/zed/", "/minds/zed2/")
    assert not edge_check_list._is_stranded_rewrite(head, _text(outside_hive))
    # A list that is not the committed list's rows — a row added — is not
    # the shape, whatever the rows that differ from the committed list look
    # like.
    added = json.loads(head)
    added["targets"].append(_row(
        "minds/harness/dsh_hook_scripts/save_notes.py", "hive", "local",
        f"{HIVE_DIR}/minds/newcomer/.dsh/hooks/save_notes.py", "NEWCOMER"))
    assert not edge_check_list._is_stranded_rewrite(head, _text(added))
    # The half-right shape is the shape rewrite's own branch leaves: the
    # path already names the new folder and the label is the only thing left
    # of the old Mind.
    half_right_head = _text({
        "targets": [_row("minds/harness/dsh_hook_scripts/auto_remember.py", "hive", "local",
                         f"{HIVE_DIR}/minds/torq/.dsh/hooks/auto_remember.py", "TORQUE")],
        "hive_dir": HIVE_DIR,
    })
    half_right = edge_check_list.rewrite(half_right_head, "torque", "torq")[0]
    assert json.loads(half_right)["targets"][0]["mind"] == "TORQ"
    assert edge_check_list._is_stranded_rewrite(half_right_head, half_right)
    # A label merely re-cased on a row whose path did not move is the
    # operator's own edit, not a rename: a Mind is never renamed to its own
    # case variant, however the rewrite's half-right branch would read it.
    recased_head = _text({
        "targets": [_row("minds/harness/dsh_hook_scripts/save_notes.py", "hive", "local",
                         f"{HIVE_DIR}/minds/hatch/.dsh/hooks/save_notes.py", "Hatch")],
        "hive_dir": HIVE_DIR,
    })
    recased = json.loads(recased_head)
    recased["targets"][0]["mind"] = "HATCH"
    assert not edge_check_list._is_stranded_rewrite(recased_head, _text(recased))


def test_the_operators_own_label_edit_and_hand_folder_fixes_are_never_a_stranded_rewrite():
    """Major 2 of the re-review: the old check accepted any change of a
    local hive row's `mind` label and any one folder segment moved on any
    row, so a rename with no row of its own committed the operator's own
    uncommitted edits of the list on the branch the check reads, under the
    message that they were a stranded rewrite of an earlier Mind rename. The
    check now accepts only what `rewrite` itself would leave for some old and
    new taken from the differing rows, and both reproductions below are
    refused: they are a change of someone's own, and block the step until
    they are committed or discarded by hand."""
    manifest = {
        "targets": [
            _row("minds/harness/dsh_hook_scripts/save_notes.py", "hive", "local",
                 f"{HIVE_DIR}/minds/hatch/.dsh/hooks/save_notes.py", "HATCH"),
            _row("minds/harness/dsh_hook_scripts/auto_remember.py", "hive", "local",
                 f"{HIVE_DIR}/minds/bob/.dsh/hooks/auto_remember.py", "BOB"),
            _row("claude/rotation_check.py", "local", "local",
                 "~/.claude/hooks/rotation_check.py", "SKIPPY"),
        ],
        "hive_dir": HIVE_DIR,
    }
    head = _text(manifest)
    # A label edited on a Mind the rewrite does not rename — the operator's
    # own edit, and never this step's to commit.
    label_edit = json.loads(head)
    label_edit["targets"][0]["mind"] = "Hatch the reviewer"
    assert not edge_check_list._is_stranded_rewrite(head, _text(label_edit))
    # Folder segments corrected by hand to two different new folders: a real
    # rewrite renames every row of one Mind the same way, and no single old
    # and new produces this change.
    hand_fixed = json.loads(head)
    hand_fixed["targets"][0]["path"] = hand_fixed["targets"][0]["path"].replace(
        "/minds/hatch/", "/minds/hatchling/")
    hand_fixed["targets"][1]["path"] = hand_fixed["targets"][1]["path"].replace(
        "/minds/bob/", "/robert/")
    assert not edge_check_list._is_stranded_rewrite(head, _text(hand_fixed))
    # The same rows with every row of one Mind renamed the same way —
    # exactly what rewrite leaves, label and all — is the shape a later run
    # recognises and commits.
    stranded = edge_check_list.rewrite(head, "hatch", "scratch")[0]
    assert edge_check_list._is_stranded_rewrite(head, stranded)


def test_an_index_lock_is_cleared_only_when_it_has_stood_still_a_minute_and_a_young_one_stands(tmp_path):
    """Minor 4 of the re-review: the clearing removed `.git/index.lock`
    whenever it found it, without checking it was stale — and its premise,
    that this is the only writer that kills git here, does not hold in the
    operator's own working copy, where the operator's git, an editor's git
    integration or a status refresh can hold the lock at that moment:
    deleting a live lock makes that git's own commit fail. The function is
    given the working copy as its argument, so the test gives it a folder of
    its own — no git repository is made and nothing is written where the
    running system reads — and the clock is injected. A lock that has stood
    still for at least the threshold is a dead one: cleared, and the clearing
    said. A younger lock may be held by a git still running: it stands, the
    step refuses, and the refusal says so."""
    root = tmp_path
    (root / ".git").mkdir()
    lock = root / ".git" / "index.lock"
    now = 100000.0
    # No lock at all: nothing to clear and nothing refused.
    assert edge_check_list._clear_stale_index_lock(root, now=now) == ("", "")
    # A lock that has just been made may be a git still holding it: it
    # stands, and the step refuses and says so.
    lock.write_text("")
    os.utime(lock, (now - 1.0, now - 1.0))
    note, refusal = edge_check_list._clear_stale_index_lock(root, now=now)
    assert note == ""
    assert refusal != ""
    assert lock.exists()
    # A lock that has stood still for exactly the threshold is a dead one:
    # cleared, and the clearing said.
    stood = now - edge_check_list._STALE_INDEX_LOCK_SECONDS
    os.utime(lock, (stood, stood))
    note, refusal = edge_check_list._clear_stale_index_lock(root, now=now)
    assert refusal == ""
    assert "cleared" in note
    assert not lock.exists()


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
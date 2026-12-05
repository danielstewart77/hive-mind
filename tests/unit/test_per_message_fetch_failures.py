"""A message whose fetches fail reaches the mind with the failure named in plain
words; one whose fetches work gets no error text (story 949).

The program under test is the tracked copy for each kind of mind, run as the
real file against a real local HTTP server standing in for the memory store,
the one place the process stops being ours. What is asserted is the context
the program produced, which is what the mind receives.
"""
from __future__ import annotations

import importlib.util
import json
import os
import re
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
COPIES = {
    "dsh": ROOT / "minds" / "harness" / "dsh_hook_scripts" / "contextual_retrieval.py",
    "claude-codex": ROOT / "minds" / "harness" / "prompt_hook_scripts" / "contextual_retrieval.py",
}
KEY = "a-key-that-must-never-appear"


class _Store:
    """The memory store: each route answers with a status and a body."""

    def __init__(self, routes):
        self.routes, self.seen = routes, []
        outer = self

        class H(BaseHTTPRequestHandler):
            def _go(self):
                n = int(self.headers.get("Content-Length") or 0)
                self.rfile.read(n)
                outer.seen.append(self.path.split("?")[0])
                status, body = outer.routes.get(self.path.split("?")[0], (200, {}))
                data = json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            do_GET = do_POST = _go

            def log_message(self, *a):
                pass

        self.server = HTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.server.server_port}"

    def __enter__(self):
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        return self

    def __exit__(self, *exc):
        self.server.shutdown()
        self.server.server_close()


WORKING = {
    "/memory/list": (200, {"entries": [{"content": "Never guess.", "mind_id": "m1"}]}),
    "/memory/retrieve": (200, {"memories": [{"content": "likes tea", "mind_id": "m1",
                                             "score": 0.9, "debug": {"bucket": "cosine"}}]}),
    "/graph/query": (200, {"results": []}),
}


@pytest.fixture(params=sorted(COPIES))
def hook(request, tmp_path, monkeypatch):
    path = COPIES[request.param]
    for var in ("LUCENT_URL", "LUCENT_URL_SELF", "LUCENT_BEARER_TOKEN", "MIND_KEY", "MIND_KEY_FILE", "MIND_ID"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("MIND_ROOT", str(tmp_path))
    monkeypatch.setenv("MIND_ID", "m1")
    monkeypatch.setenv("LUCENT_BEARER_TOKEN", KEY)
    monkeypatch.syspath_prepend(str(path.parent))
    sys.modules.pop("hive_mind_env", None)
    spec = importlib.util.spec_from_file_location(f"_hook_{request.param}", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    yield module
    sys.modules.pop("hive_mind_env", None)


def _run(hook, monkeypatch, store, prompt="what is Maurice doing?"):
    monkeypatch.setenv("LUCENT_URL", store.url)
    monkeypatch.setenv("LUCENT_URL_SELF", store.url)
    return hook.format_injection(prompt)


def test_a_refused_rules_fetch_names_the_missing_rules_and_why_in_that_message(hook, monkeypatch):
    routes = {**WORKING, "/memory/list": (403, {"detail": "Invalid token"})}
    with _Store(routes) as store:
        context = _run(hook, monkeypatch, store)

    assert "your behaviour rules" in context
    assert "refused this mind's key" in context and "Invalid token" in context
    assert "Say so to the user" in context
    leaked = KEY in context   # a failure prints this flag, never the text that might hold a key
    assert not leaked
    # The fetches that worked still arrive.
    assert "likes tea" in context


def test_each_failed_fetch_is_named_on_its_own_in_one_notice(hook, monkeypatch):
    routes = {**WORKING, "/memory/retrieve": (500, {"detail": "boom"}),
              "/graph/query": (200, {"unexpected": True})}
    with _Store(routes) as store:
        context = _run(hook, monkeypatch, store)

    assert context.count("<memory-read-failure>") == 1
    assert "the memory search against the user's message" in context
    assert "the lookup of the people the message names" in context
    assert "your behaviour rules" not in context
    assert "Never guess." in context


def test_fetches_that_work_add_no_error_text(hook, monkeypatch):
    with _Store(WORKING) as store:
        context = _run(hook, monkeypatch, store)

    assert "memory-read-failure" not in context
    assert context.startswith("<standing-rules>\n- Never guess.\n</standing-rules>")


def test_a_store_that_honestly_has_nothing_is_not_reported_as_a_failure(hook, monkeypatch):
    routes = {"/memory/list": (200, {"entries": []}),
              "/memory/retrieve": (200, {"memories": []}),
              "/graph/query": (200, {"results": []})}
    with _Store(routes) as store:
        context = _run(hook, monkeypatch, store)

    assert context == ""


def test_a_store_that_cannot_be_reached_is_named_and_the_message_still_composes(hook, monkeypatch):
    monkeypatch.setenv("LUCENT_URL", "http://127.0.0.1:9")
    monkeypatch.setenv("LUCENT_URL_SELF", "http://127.0.0.1:9")

    context = hook.format_injection("hello there")

    assert "could not be reached" in context and "your behaviour rules" in context
    leaked = KEY in context   # a failure prints this flag, never the text that might hold a key
    assert not leaked


def test_a_mind_with_no_key_is_told_so_not_left_to_work_without_its_rules(hook, monkeypatch):
    monkeypatch.delenv("LUCENT_BEARER_TOKEN", raising=False)
    monkeypatch.delenv("MIND_KEY", raising=False)
    monkeypatch.delenv("MIND_KEY_FILE", raising=False)
    monkeypatch.setenv("LUCENT_URL", "http://127.0.0.1:9")
    monkeypatch.setenv("LUCENT_URL_SELF", "http://127.0.0.1:9")

    context = hook.format_injection("hello there")

    assert "no key to present" in context


def test_a_mind_with_no_identity_is_told_its_own_rules_were_not_looked_for(hook, monkeypatch):
    monkeypatch.delenv("MIND_ID", raising=False)
    with _Store(WORKING) as store:
        context = _run(hook, monkeypatch, store)

    assert "no identity set" in context and "your behaviour rules" in context


def test_the_program_reports_before_its_own_time_runs_out(hook, monkeypatch):
    """The clock is injected: with no time left, nothing is asked and each
    fetch is named as not made, rather than the program being stopped silent."""
    now = {"t": 100.0}
    budget = hook.Budget(10, clock=lambda: now["t"])
    now["t"] += 11
    with _Store(WORKING) as store:
        monkeypatch.setenv("LUCENT_URL", store.url)
        monkeypatch.setenv("LUCENT_URL_SELF", store.url)
        context = hook.format_injection("what is Maurice doing?", budget=budget)
        asked = list(store.seen)

    assert asked == []
    assert "ran out of its own time" in context
    assert hook.DEADLINE_SECONDS < hook.HARNESS_LIMIT_SECONDS


def test_the_installed_copies_that_differ_from_the_tracked_one_are_named(tmp_path):
    from minds.harness import prompt_hooks

    fresh, old = tmp_path / "ada", tmp_path / "bob"
    prompt_hooks.install(fresh, "claude")
    prompt_hooks.install(old, "codex")
    (old / ".codex" / "hooks" / "contextual_retrieval.py").write_text("# an older copy\n")

    assert prompt_hooks.drifted(tmp_path) == ["bob/codex"]


# ---------------------------------------------------------------------------
# Review fixes and the once-per-session rules
# ---------------------------------------------------------------------------

import subprocess

CLAUDE_COPY = COPIES["claude-codex"]


def _run_program(args, stdin, env_extra, tmp_path, timeout=30):
    env = {k: v for k, v in os.environ.items()
           if k not in ("MIND_KEY", "MIND_KEY_FILE", "LUCENT_BEARER_TOKEN", "COMMS_BEARER_TOKEN",
                        "HIVE_TOOLS_TOKEN", "MIND_PROXY_KEY", "DSH_API_KEY", "MIND_ID", "SESSION")}
    env.update({"MIND_ROOT": str(tmp_path), "MIND_ID": "m1",
                "LUCENT_BEARER_TOKEN": KEY,
                "STANDING_STATE_DIR": str(tmp_path / "state")})
    env.update(env_extra)
    return subprocess.run([sys.executable, str(CLAUDE_COPY), *args], input=stdin,
                          capture_output=True, text=True, env=env, timeout=timeout)


def _context(proc):
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)["hookSpecificOutput"]["additionalContext"] if proc.stdout else ""


def test_a_store_answer_holding_something_that_is_not_a_record_is_named_not_a_crash(
        hook, monkeypatch):
    routes = {**WORKING, "/memory/list": (200, {"entries": ["not a record"]})}
    with _Store(routes) as store:
        context = _run(hook, monkeypatch, store)

    assert "your behaviour rules" in context and "unexpectedly" in context


def test_the_program_run_as_a_whole_names_any_unexpected_error_and_still_exits_cleanly(tmp_path):
    proc = _run_program([], json.dumps({"prompt": "hi"}),
                        {"LUCENT_URL": "http://127.0.0.1:9", "MIND_ROOT": "/nonexistent"}, tmp_path)
    assert "could not be reached" in _context(proc)

    proc = _run_program(["--standing", "x", "2"], json.dumps({"prompt": "hi"}), {}, tmp_path)
    assert "unexpected error" in _context(proc) and "ValueError" in _context(proc)


def test_an_event_in_a_shape_with_no_place_for_a_message_is_named_not_met_with_silence(tmp_path):
    proc = _run_program([], json.dumps({"something_else": 1}), {}, tmp_path)

    assert "no place a message could be" in _context(proc)

    proc = _run_program([], "not json at all", {}, tmp_path)
    assert "unexpected error" in _context(proc)


def test_a_store_that_drips_its_answer_is_given_up_on_at_the_total_limit(hook, monkeypatch):
    """The clock is injected and each read of the body advances it: the answer
    never ends, and the program must stop at the total limit with a notice."""
    import io
    now = {"t": 0.0}

    class Dripping(io.RawIOBase):
        def readable(self):
            return True

        reads = 0

        def read1(self, n=-1):
            type(self).reads += 1
            assert type(self).reads < 50, "the program kept reading past its total limit"
            now["t"] += 1.0
            return b"x"

        def read(self, n=-1):
            return self.read1(n)

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    monkeypatch.setattr(hook.urllib.request, "urlopen", lambda req, timeout=None: Dripping())
    monkeypatch.setenv("LUCENT_URL", "http://x")
    monkeypatch.setenv("LUCENT_URL_SELF", "http://x")
    budget = hook.Budget(4, clock=lambda: now["t"])

    context = hook.format_injection("hello there", budget=budget)

    assert "did not finish answering in time" in context
    assert now["t"] < 20


def _settings_limits():
    # Mind settings are not tracked: in a worktree they are in the main checkout.
    minds = ROOT / "minds"
    if not list(minds.glob("*/.claude/settings.json")):
        main = Path(subprocess.run(["git", "rev-parse", "--git-common-dir"], cwd=ROOT,
                                   capture_output=True, text=True).stdout.strip())
        minds = (ROOT / main).resolve().parent / "minds"
    out = {"claude": set(), "codex": set()}
    for f in minds.glob("*/.claude/settings.json"):
        for group in json.loads(f.read_text()).get("hooks", {}).get("UserPromptSubmit", []):
            for h in group.get("hooks", []):
                if "contextual_retrieval" in h.get("command", ""):
                    out["claude"].add(h.get("timeout"))
    import re
    for f in minds.glob("*/.codex/config.toml"):
        text = f.read_text()
        for m in re.finditer(r'contextual_retrieval[^\n]*\n(?:timeout = (\d+))?', text):
            out["codex"].add(int(m.group(1)) if m.group(1) else None)
    return out


def test_the_programs_ceiling_matches_the_limit_the_real_settings_give_it():
    from minds.harness import dsh_hooks
    dsh_limit = dict(
        (script, t) for group in dsh_hooks.EVENTS["UserPromptSubmit"] for script, t in group
    )["contextual_retrieval.py"]
    dsh = importlib.util.spec_from_file_location("_d", COPIES["dsh"])
    sys.path.insert(0, str(COPIES["dsh"].parent))
    dm = importlib.util.module_from_spec(dsh)
    dsh.loader.exec_module(dm)
    assert dm.HARNESS_LIMIT_SECONDS == dsh_limit
    assert dm.DEADLINE_SECONDS < dsh_limit

    limits = _settings_limits()
    if not (limits["claude"] or limits["codex"]):
        pytest.skip("no mind settings in this checkout to compare with")
    claude = importlib.util.spec_from_file_location("_c", CLAUDE_COPY)
    cm = importlib.util.module_from_spec(claude)
    claude.loader.exec_module(cm)
    for found in (limits["claude"] | limits["codex"]):
        if found is None:
            continue  # no limit set: the harness's own, longer, default applies
        if cm.HARNESS_LIMIT_SECONDS > found:
            # The operator must raise the hook timeout in each mind's settings to the
            # program's limit (the PR says so); until then a long message is stopped
            # by the harness before all of it is searched.
            pytest.xfail(f"the installed hook timeout is {found} s; the program needs "
                         f"{cm.HARNESS_LIMIT_SECONDS} s")
    assert cm.DEADLINE_SECONDS < cm.HARNESS_LIMIT_SECONDS


def _rules(n, size=100):
    return {"entries": [{"content": f"rule {i} " + "x" * size, "mind_id": "m1"}
                        for i in range(n)]}


def _standing(tmp_path, monkeypatch, store, session="abc123", slot=0, slots=2):
    env = {"LUCENT_URL": store.url, "LUCENT_URL_SELF": store.url}
    return _context(_run_program(["--standing", str(slot), str(slots)],
                                 json.dumps({"prompt": "hi", "session_id": session}),
                                 env, tmp_path))


def test_the_rules_are_sent_on_a_sessions_first_message_and_not_on_the_next(tmp_path, monkeypatch):
    with _Store({**WORKING, "/memory/list": (200, _rules(3))}) as store:
        first = _standing(tmp_path, monkeypatch, store)
        second = _standing(tmp_path, monkeypatch, store)
        other = _standing(tmp_path, monkeypatch, store, session="another")

    assert "rule 0" in first and "rule 2" in first
    assert second == ""
    assert "rule 0" in other


def test_rules_changed_during_a_session_go_out_again_on_the_next_message(tmp_path, monkeypatch):
    with _Store({**WORKING, "/memory/list": (200, _rules(2))}) as store:
        _standing(tmp_path, monkeypatch, store)
        store.routes["/memory/list"] = (200, {"entries": _rules(2)["entries"] + [
            {"content": "a brand new rule", "mind_id": "m1"}]})
        again = _standing(tmp_path, monkeypatch, store)

    assert "a brand new rule" in again


def test_with_no_usable_session_id_the_rules_are_sent_every_message(tmp_path, monkeypatch):
    with _Store({**WORKING, "/memory/list": (200, _rules(2))}) as store:
        a = _standing(tmp_path, monkeypatch, store, session="../bad id")
        b = _standing(tmp_path, monkeypatch, store, session="../bad id")

    assert "rule 0" in a and "rule 0" in b


def test_a_rule_set_too_big_for_one_piece_is_split_and_the_last_piece_carries_the_rest(
        tmp_path, monkeypatch):
    big = {"entries": [{"content": f"rule {i} " + "x" * 4000, "mind_id": "m1"} for i in range(5)]}
    with _Store({**WORKING, "/memory/list": (200, big)}) as store:
        first = _standing(tmp_path, monkeypatch, store, slot=0, slots=2)
        last = _standing(tmp_path, monkeypatch, store, slot=1, slots=2)

    assert "part 1 of 2" in first and "rule 4" not in first
    assert "rule 4" in last and len(first) < 10000


def test_a_marker_that_cannot_be_written_is_named_and_the_rules_are_still_sent(tmp_path, monkeypatch):
    blocker = tmp_path / "state"
    blocker.write_text("a file where the folder should be")
    with _Store({**WORKING, "/memory/list": (200, _rules(2))}) as store:
        context = _standing(tmp_path, monkeypatch, store)

    assert "could not be written" in context and "rule 0" in context


def test_a_marker_that_cannot_be_read_is_named_and_the_rules_are_resent(tmp_path, monkeypatch):
    state = tmp_path / "state"
    state.mkdir()
    (state / "abc123.0").mkdir()  # reading a folder as a file fails
    with _Store({**WORKING, "/memory/list": (200, _rules(2))}) as store:
        context = _standing(tmp_path, monkeypatch, store)

    assert "could not be read" in context and "rule 0" in context


def test_a_failed_rules_fetch_after_rules_were_delivered_says_they_could_not_be_rechecked(
        tmp_path, monkeypatch):
    with _Store({**WORKING, "/memory/list": (200, _rules(2))}) as store:
        _standing(tmp_path, monkeypatch, store)
        store.routes["/memory/list"] = (500, {"detail": "down"})
        context = _standing(tmp_path, monkeypatch, store)
        fresh = _standing(tmp_path, monkeypatch, store, session="newsession")

    assert "still stand but could not be re-checked" in context
    assert "could not be re-checked" not in fresh and "your behaviour rules" in fresh


def test_the_memory_entry_names_a_failed_search_without_touching_the_rules(tmp_path):
    with _Store({**WORKING, "/memory/retrieve": (500, {})}) as store:
        env = {"LUCENT_URL": store.url, "LUCENT_URL_SELF": store.url}
        context = _context(_run_program(["--memory"], json.dumps({"prompt": "hi"}), env, tmp_path))

    assert "memory search" in context and "your behaviour rules" not in context
    assert "/memory/list" not in store.seen


def test_install_replaces_an_existing_copy_and_keeps_what_it_replaced(tmp_path):
    from minds.harness import prompt_hooks

    mind = tmp_path / "bob"
    old = mind / ".claude" / "hooks" / "contextual_retrieval.py"
    old.parent.mkdir(parents=True)
    old.write_text("# the copy that was there\n")

    prompt_hooks.install(mind, "claude")

    assert old.read_bytes() == prompt_hooks.SCRIPT.read_bytes()
    kept = list(old.parent.glob("contextual_retrieval.py.before-install-*"))
    assert [p.read_text() for p in kept] == ["# the copy that was there\n"]
    assert re.fullmatch(r"contextual_retrieval\.py\.before-install-\d{8}T\d{6}Z", kept[0].name)


def test_the_install_command_changes_nothing_unless_asked_and_says_it_replaces(tmp_path):
    from minds.harness import prompt_hooks

    old = tmp_path / "bob" / ".claude" / "hooks" / "contextual_retrieval.py"
    old.parent.mkdir(parents=True)
    old.write_text("# older\n")

    def run(*extra):
        return subprocess.run([sys.executable, "-m", "minds.harness.prompt_hooks",
                               "--minds-dir", str(tmp_path), *extra],
                              capture_output=True, text=True, cwd=ROOT)

    dry = run()
    assert dry.returncode == 0, dry.stderr
    assert old.read_text() == "# older\n"
    assert "Dry run" in dry.stdout and "replaces" in dry.stdout and "bob claude: would replace" in dry.stdout

    done = run("--install")
    assert done.returncode == 0, done.stderr
    assert old.read_bytes() == prompt_hooks.SCRIPT.read_bytes()


def test_a_store_that_sends_a_byte_then_stalls_is_given_up_on_at_the_total_limit(tmp_path):
    """A real socket: one byte arrives, then nothing. The program must report
    within its total limit, not wait out the read's own, longer, timeout."""
    import socket
    import time as _t
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(5)
    stop = threading.Event()

    def serve():
        srv.settimeout(0.2)
        held = []
        while not stop.is_set():
            try:
                c, _ = srv.accept()
            except OSError:
                continue
            c.settimeout(1)
            try:
                c.recv(65536)
                c.sendall(b"HTTP/1.0 200 OK\r\nContent-Type: application/json\r\n\r\n[")
            except OSError:
                pass
            held.append(c)  # then say nothing
    threading.Thread(target=serve, daemon=True).start()
    url = f"http://127.0.0.1:{srv.getsockname()[1]}"
    started = _t.monotonic()
    try:
        proc = _run_program([], json.dumps({"prompt": "hello there"}),
                            {"LUCENT_URL": url, "LUCENT_URL_SELF": url}, tmp_path, timeout=15)
    except subprocess.TimeoutExpired:
        pytest.fail("the program was still waiting for the stalled store after 15 seconds")
    finally:
        stop.set()
        srv.close()
    took = _t.monotonic() - started

    assert took < 6, took
    assert "did not" in _context(proc) and "in time" in _context(proc)


def test_a_key_inside_an_unexpected_errors_text_never_reaches_the_notice(tmp_path, monkeypatch):
    import importlib.util as iu
    spec = iu.spec_from_file_location("_c2", CLAUDE_COPY)
    mod = iu.module_from_spec(spec)
    spec.loader.exec_module(mod)
    monkeypatch.setenv("LUCENT_BEARER_TOKEN", KEY)

    notice = mod._unexpected_notice(RuntimeError(f"it broke with {KEY} inside"))

    leaked = KEY in notice
    assert "it broke with" in notice and not leaked


def _three_pieces(tmp_path, store, session="s1"):
    env = {"LUCENT_URL": store.url, "LUCENT_URL_SELF": store.url}
    return [_context(_run_program(["--standing", str(i), "3"],
                                  json.dumps({"prompt": "hi", "session_id": session}),
                                  env, tmp_path)) for i in range(3)]


def test_a_failed_rules_fetch_gives_one_notice_per_message_not_one_per_piece(tmp_path):
    with _Store({**WORKING, "/memory/list": (500, {})}) as store:
        outs = _three_pieces(tmp_path, store)

    assert sum("your behaviour rules" in o for o in outs) == 1


def test_a_missing_key_gives_one_notice_per_message_not_one_per_piece(tmp_path):
    outs = [_context(_run_program(["--standing", str(i), "3"],
                                  json.dumps({"prompt": "hi", "session_id": "s1"}),
                                  {"LUCENT_BEARER_TOKEN": "", "MIND_ROOT": str(tmp_path)}, tmp_path))
            for i in range(3)]

    assert sum("no key to present" in o for o in outs) == 1


def test_every_piece_words_a_late_rules_failure_from_what_was_delivered(tmp_path):
    """Only the first piece held a rule, so only it has a marker; the wording
    must still say the rules stand, whichever piece reports."""
    with _Store({**WORKING, "/memory/list": (200, _rules(1))}) as store:
        _three_pieces(tmp_path, store)
        store.routes["/memory/list"] = (500, {})
        outs = _three_pieces(tmp_path, store)

    said = [o for o in outs if o]
    assert len(said) == 1 and "still stand but could not be re-checked" in said[0]


def test_markers_of_long_finished_sessions_are_removed_and_current_ones_kept(tmp_path):
    import importlib.util as iu
    spec = iu.spec_from_file_location("_c3", CLAUDE_COPY)
    mod = iu.module_from_spec(spec)
    spec.loader.exec_module(mod)
    state = tmp_path / "markers"
    state.mkdir()
    old, fresh, other = state / "oldsession.0", state / "newsession.0", state / "notes.txt"
    for f in (old, fresh, other):
        f.write_text("x")
    long_ago = 1_000_000.0
    os.utime(old, (long_ago, long_ago))
    os.environ["STANDING_STATE_DIR"] = str(state)
    try:
        problem = mod._clear_old_markers()
    finally:
        del os.environ["STANDING_STATE_DIR"]

    assert not old.exists() and fresh.exists() and other.exists() and problem == ""


def test_a_second_install_keeps_the_first_backup(tmp_path):
    from minds.harness import prompt_hooks

    mind = tmp_path / "bob"
    old = mind / ".claude" / "hooks" / "contextual_retrieval.py"
    old.parent.mkdir(parents=True)
    old.write_text("# the very first copy\n")
    prompt_hooks.install(mind, "claude")
    old.write_text("# a copy made after\n")
    prompt_hooks.install(mind, "claude")

    backups = sorted(p.read_text() for p in old.parent.glob("contextual_retrieval.py.before-install-*"))
    assert backups == ["# a copy made after\n", "# the very first copy\n"]


def test_a_byte_arriving_just_before_the_limit_does_not_buy_a_whole_new_wait(hook):
    """Real socket and real clock: the answer starts 0.8 seconds into a one
    second total, then stalls. Each read's own timeout is the full second, so
    only a read bounded by the time left stops the wait near the limit."""
    import socket
    import time as _t
    import urllib.request
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(5)
    stop = threading.Event()

    def serve():
        srv.settimeout(0.2)
        held = []
        while not stop.is_set():
            try:
                c, _ = srv.accept()
            except OSError:
                continue
            c.settimeout(1)
            try:
                c.recv(65536)
                c.sendall(b"HTTP/1.0 200 OK\r\nContent-Type: application/json\r\n\r\n")
                _t.sleep(0.8)
                c.sendall(b"[")
            except OSError:
                pass
            held.append(c)
    threading.Thread(target=serve, daemon=True).start()
    req = urllib.request.Request(f"http://127.0.0.1:{srv.getsockname()[1]}/x")
    budget = hook.Budget(1.0)
    started = _t.monotonic()
    try:
        with pytest.raises(hook.Failed):
            hook._fetch_json(req, 5, budget)
    finally:
        stop.set()
        srv.close()

    assert _t.monotonic() - started < 1.5


def _session_start(tmp_path, source, session="abc123", env=None, args=("--session-start",)):
    event = {"session_id": session, "hook_event_name": "SessionStart"}
    if source is not None:
        event["source"] = source
    return _run_program(list(args), json.dumps(event), env or {}, tmp_path)


def test_after_a_compaction_the_rules_go_out_again_on_the_next_message(tmp_path, monkeypatch):
    with _Store({**WORKING, "/memory/list": (200, _rules(2))}) as store:
        first = _standing(tmp_path, monkeypatch, store)
        skipped = _standing(tmp_path, monkeypatch, store)
        proc = _session_start(tmp_path, "compact")
        again = _standing(tmp_path, monkeypatch, store)
        other = _standing(tmp_path, monkeypatch, store, session="another")
        still = _standing(tmp_path, monkeypatch, store, session="another")

    assert "rule 0" in first and skipped == ""
    assert proc.returncode == 0 and proc.stdout == ""
    assert "rule 0" in again
    assert "rule 0" in other and still == ""


def test_a_session_start_that_is_not_a_compaction_leaves_the_rules_as_delivered(tmp_path, monkeypatch):
    with _Store({**WORKING, "/memory/list": (200, _rules(2))}) as store:
        _standing(tmp_path, monkeypatch, store)
        for source in ("startup", "resume"):
            assert _session_start(tmp_path, source).stdout == ""
        after = _standing(tmp_path, monkeypatch, store)

    assert after == ""


def test_a_session_start_whose_source_is_not_known_is_named_and_the_rules_go_out_again(
        tmp_path, monkeypatch):
    with _Store({**WORKING, "/memory/list": (200, _rules(2))}) as store:
        _standing(tmp_path, monkeypatch, store)
        said = _context(_session_start(tmp_path, None))
        again = _standing(tmp_path, monkeypatch, store)

    assert "cannot tell whether the rules were lost" in said
    assert "rule 0" in again


def test_a_compaction_in_a_session_with_no_usable_id_is_named(tmp_path):
    said = _context(_session_start(tmp_path, "compact", session="../bad"))

    assert "no usable id" in said


def test_markers_that_cannot_be_cleared_after_a_compaction_are_named(tmp_path):
    state = tmp_path / "state"
    state.mkdir()
    marker = state / "abc123.0"
    marker.mkdir()          # neither removable as a file nor writable as one
    (marker / "keep").write_text("x")

    said = _context(_session_start(tmp_path, "compact"))

    assert "could neither be removed nor emptied" in said and "possibly missing" in said


def test_the_install_command_says_what_settings_a_mind_needs_for_the_session_start(tmp_path):
    out = subprocess.run([sys.executable, "-m", "minds.harness.prompt_hooks",
                          "--minds-dir", str(tmp_path)], capture_output=True, text=True, cwd=ROOT)

    assert "--session-start" in out.stdout and "--standing 0 2" in out.stdout


def test_a_forked_session_gets_no_false_notice_and_its_own_rules_on_its_first_message(
        tmp_path, monkeypatch):
    with _Store({**WORKING, "/memory/list": (200, _rules(2))}) as store:
        _standing(tmp_path, monkeypatch, store, session="parent")
        proc = _session_start(tmp_path, "fork", session="child")
        first = _standing(tmp_path, monkeypatch, store, session="child")
        parent_again = _standing(tmp_path, monkeypatch, store, session="parent")

    assert proc.returncode == 0 and proc.stdout == ""
    assert "rule 0" in first and parent_again == ""


def test_the_install_command_and_the_drift_check_flag_a_mind_with_no_session_start_entry(tmp_path):
    from minds.harness import prompt_hooks

    pieces = ('{"hooks": {"UserPromptSubmit": [{"hooks": [{"command": '
              '"bash x/contextual_retrieval.sh --standing 0 2"}]}]%s}}')
    good = tmp_path / "ada" / ".claude"
    bad = tmp_path / "bob" / ".claude"
    once = tmp_path / "cy" / ".claude"
    for d in (good, bad, once):
        d.mkdir(parents=True)
    (good / "settings.json").write_text(
        pieces % ', "SessionStart": [{"hooks": [{"command": "bash x/contextual_retrieval.sh --session-start"}]}]')
    (bad / "settings.json").write_text(pieces % "")
    (once / "settings.json").write_text('{"hooks": {"UserPromptSubmit": []}}')

    assert prompt_hooks.missing_session_start(tmp_path) == ["bob/claude"]
    out = subprocess.run([sys.executable, "-m", "minds.harness.prompt_hooks",
                          "--minds-dir", str(tmp_path)], capture_output=True, text=True, cwd=ROOT)
    assert "WARNING" in out.stdout and "bob/claude" in out.stdout
    # (the timeout check also lists these bare test settings, which have no memory
    # entry; this test is about the session-start warning only)
    session_warning = [l for l in out.stdout.split("Settings each")[0].splitlines()
                       if "send their rules in pieces" in l]
    assert session_warning and "ada/claude" not in session_warning[0]


def test_a_marker_emptied_after_a_failed_clear_does_not_count_as_rules_delivered(
        tmp_path, monkeypatch):
    with _Store({**WORKING, "/memory/list": (200, _rules(1))}) as store:
        _standing(tmp_path, monkeypatch, store)
        marker = tmp_path / "state" / "abc123.0"
        marker.write_text("cleared")           # what a failed removal leaves
        store.routes["/memory/list"] = (500, {})
        said = _standing(tmp_path, monkeypatch, store)

    assert "your behaviour rules" in said and "still stand" not in said


def test_a_session_start_mentioned_only_in_an_unused_place_does_not_pass_the_check(tmp_path):
    from minds.harness import prompt_hooks

    pieces = {"UserPromptSubmit": [{"hooks": [{"command": "bash x/contextual_retrieval.sh --standing 0 2"}]}]}
    wrong_event = {**pieces, "Stop": [{"hooks": [{"command": "bash x/contextual_retrieval.sh --session-start"}]}]}
    right = {**pieces, "SessionStart": [{"hooks": [{"command": "bash x/contextual_retrieval.sh --session-start"}]}]}
    for name, hooks in (("ada", wrong_event), ("bob", right)):
        d = tmp_path / name / ".claude"
        d.mkdir(parents=True)
        (d / "settings.json").write_text(json.dumps({"note": "--session-start", "hooks": hooks}))

    codex_ok = tmp_path / "cy" / ".codex"
    codex_ok.mkdir(parents=True)
    (codex_ok / "config.toml").write_text(
        '[[hooks.UserPromptSubmit]]\n[[hooks.UserPromptSubmit.hooks]]\ntype = "command"\n'
        'command = "bash x/contextual_retrieval.sh --standing 0 2"\n'
        '# --session-start in a comment only\n')
    codex_good = tmp_path / "di" / ".codex"
    codex_good.mkdir(parents=True)
    (codex_good / "config.toml").write_text(
        '[[hooks.UserPromptSubmit]]\n[[hooks.UserPromptSubmit.hooks]]\ntype = "command"\n'
        'command = "bash x/contextual_retrieval.sh --standing 0 2"\n'
        '[[hooks.SessionStart]]\n[[hooks.SessionStart.hooks]]\ntype = "command"\n'
        'command = "bash x/contextual_retrieval.sh --session-start"\n')

    assert prompt_hooks.missing_session_start(tmp_path) == ["ada/claude", "cy/codex"]


def test_settings_that_cannot_be_read_are_named_by_the_check_not_skipped(tmp_path):
    from minds.harness import prompt_hooks

    d = tmp_path / "bob" / ".claude"
    d.mkdir(parents=True)
    (d / "settings.json").write_text("{ broken")

    found = prompt_hooks.missing_session_start(tmp_path)

    assert len(found) == 1 and found[0].startswith("bob/claude (its settings could not be read")

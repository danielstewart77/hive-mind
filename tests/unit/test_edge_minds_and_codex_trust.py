"""The tracked programs work on minds that are not in the hive's containers, and
the install tooling names codex hook entries codex has no trust record for
(story 957, code side). The programs are run as the real files."""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
HARNESS = ROOT / "minds" / "harness"


def _store(seen):
    class H(BaseHTTPRequestHandler):
        def _go(self):
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            seen.append((self.path.split("?")[0], self.headers.get("Authorization")))
            data = json.dumps({"entries": [{"content": "Never guess.", "mind_id": "m1"}],
                               "memories": [], "results": []}).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        do_GET = do_POST = _go

        def log_message(self, *a):
            pass
    server = HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def _edge_mind(tmp_path, env_text):
    """A mind outside any container: its own folder, its own .env, and the
    tracked programs installed under .claude/hooks."""
    mind = tmp_path / "somewhere" / "skippy"
    hooks = mind / ".claude" / "hooks"
    hooks.mkdir(parents=True)
    for name in ("contextual_retrieval.py", "save_notes.py"):
        shutil.copy(HARNESS / "prompt_hook_scripts" / name, hooks / name)
    (mind / ".env").write_text(env_text)
    return mind, hooks


def _run(hooks, args, tmp_path, extra=None):
    env = {"PATH": "/usr/bin:/bin", "STANDING_STATE_DIR": str(tmp_path / "state")}
    env.update(extra or {})
    proc = subprocess.run([sys.executable, str(hooks / "contextual_retrieval.py"), *args],
                          input=json.dumps({"prompt": "hello there", "session_id": "s1"}),
                          capture_output=True, text=True, env=env, timeout=30)
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)["hookSpecificOutput"]["additionalContext"]


def test_a_mind_outside_a_container_reads_its_store_address_and_key_from_its_own_folder(tmp_path):
    seen = []
    server = _store(seen)
    try:
        mind, hooks = _edge_mind(
            tmp_path, f"LUCENT_URL=http://127.0.0.1:{server.server_port}\nLUCENT_BEARER_TOKEN=edge-key\nMIND_ID=m1\n")
        context = _run(hooks, ["--standing", "0", "1"], tmp_path)
    finally:
        server.shutdown()
        server.server_close()

    assert "Never guess." in context
    assert ("/memory/list", "Bearer edge-key") in seen


def test_a_mind_with_no_store_address_is_told_so_not_sent_to_a_container_address(tmp_path):
    mind, hooks = _edge_mind(tmp_path, "LUCENT_BEARER_TOKEN=edge-key\n")

    for args in (["--standing", "0", "1"], ["--memory"], []):
        context = _run(hooks, args, tmp_path)
        assert "no address for the memory store" in context
        assert "LUCENT_URL" in context and "hive-lucent" not in context


def test_the_after_turn_program_on_a_mind_with_no_store_address_leaves_a_note(tmp_path):
    mind, hooks = _edge_mind(tmp_path, "MIND_NAME=skippy\nMIND_ID=m1\n")
    shutil.copy(HARNESS / "stop_hook_scripts" / "auto_remember.sh", hooks / "auto_remember.sh")
    transcript = tmp_path / "t.jsonl"
    transcript.write_text(json.dumps({"type": "user", "message": {"content": "hi"}}) + "\n")
    env = {"PATH": "/usr/bin:/bin", "HIVE_SESSION_ID": "conv1", "MIND_NAME": "skippy",
           "MIND_ID": "m1", "AUTO_REMEMBER_LOG_DIR": str(tmp_path / "log")}
    subprocess.run(["bash", str(hooks / "auto_remember.sh")], env=env, timeout=30,
                   input=json.dumps({"session_id": "s1", "transcript_path": str(transcript)}),
                   text=True, capture_output=True)
    import time
    end = time.time() + 10
    notes = []
    while time.time() < end and not notes:
        notes = list((tmp_path / "log" / "save-notes").glob("conv1.*.json")) \
            if (tmp_path / "log" / "save-notes").is_dir() else []
        time.sleep(0.1)

    assert notes and "no address set for the memory store" in json.loads(notes[0].read_text())["reason"]


def _codex_mind(tmp_path, with_state):
    mind = tmp_path / "minds" / "bilby"
    (mind / ".codex").mkdir(parents=True)
    state = ('[hooks.state]\n\n[hooks.state."/x/bilby/.codex/config.toml:user_prompt_submit:0:0"]\n'
             'trusted_hash = "sha256:aa"\n' if with_state else "")
    (mind / ".codex" / "config.toml").write_text(
        '[features]\nhooks = true\n\n[[hooks.UserPromptSubmit]]\n\n'
        '[[hooks.UserPromptSubmit.hooks]]\ntype = "command"\ncommand = "bash a.sh"\n\n'
        '[[hooks.UserPromptSubmit.hooks]]\ntype = "command"\ncommand = "bash b.sh"\n\n' + state)
    return tmp_path / "minds"


def test_a_codex_hook_entry_with_no_trust_record_is_named_and_one_with_a_record_is_not(tmp_path):
    from minds.harness import prompt_hooks

    minds = _codex_mind(tmp_path, with_state=True)

    assert prompt_hooks.codex_untrusted(minds) == ["bilby: UserPromptSubmit 0.1"]


def test_the_install_printout_warns_about_untrusted_codex_entries(tmp_path, capsys):
    from minds.harness import prompt_hooks

    minds = _codex_mind(tmp_path, with_state=False)
    prompt_hooks.main(["--minds-dir", str(minds)])

    out = capsys.readouterr().out
    assert "no trust record" in out and "bilby: UserPromptSubmit 0.0" in out
    assert "trusted_hash" in out


def test_a_codex_settings_file_that_cannot_be_read_is_named_not_skipped(tmp_path):
    from minds.harness import prompt_hooks

    minds = _codex_mind(tmp_path, with_state=True)
    (minds / "bilby" / ".codex" / "config.toml").write_text("[[[ not toml")

    assert "could not be read" in prompt_hooks.codex_untrusted(minds)[0]

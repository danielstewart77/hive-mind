"""No part of a message is left out of the memory search, however long it is
(story 958; Daniel, 29 November 2026: "there is zero cutoff"). Each tracked copy
of the per-message program is run as the real file against a local server that
refuses what the real store refuses (a query over 65,536 bytes) and records every
query it was asked."""
from __future__ import annotations

import json
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
COPIES = {
    "claude-codex": (ROOT / "minds/harness/prompt_hook_scripts/contextual_retrieval.py", ["--memory"]),
    "dsh": (ROOT / "minds/harness/dsh_hook_scripts/contextual_retrieval.py", []),
}
LIMIT = 65536
SIZE = 170_000          # the size of the message Daniel sent that was refused


def _store(seen, delay=0.0):
    """Answers each search with one memory named for the query's piece number, so
    the merged result shows which pieces were searched."""
    class H(BaseHTTPRequestHandler):
        def _go(self):
            raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            path = self.path.split("?")[0]
            status, body = 200, {"entries": [], "results": []}
            if path == "/memory/retrieve":
                q = json.loads(raw)["query"]
                seen.append(q)
                time.sleep(delay)
                if len(q.encode()) > LIMIT:
                    status, body = 413, {"detail": "query is too long"}
                else:
                    body = {"memories": [
                        {"content": f"memory for query {len(seen)}", "mind_id": "m1",
                         "score": 0.5 + len(seen) / 100, "debug": {"bucket": "cosine"}},
                        {"content": "the same memory every time", "mind_id": "m1",
                         "score": 0.6 + 0.01 * len(seen), "debug": {"bucket": "cosine"}},
                        {"content": "a memory that only the first search finds", "mind_id": "m1",
                         "score": 0.99 if len(seen) == 1 else 0.1, "debug": {"bucket": "cosine"}}]}
            data = json.dumps(body).encode()
            self.send_response(status)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        do_GET = do_POST = _go

        def log_message(self, *a):
            pass
    server = ThreadingHTTPServer(("127.0.0.1", 0), H)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def _run(name, tmp_path, prompt, delay=0.0):
    seen = []
    server = _store(seen, delay)
    path, args = COPIES[name]
    url = f"http://127.0.0.1:{server.server_port}"
    env = {"PATH": "/usr/bin:/bin", "MIND_ROOT": str(tmp_path), "MIND_ID": "m1",
           "LUCENT_URL": url, "LUCENT_URL_SELF": url, "LUCENT_BEARER_TOKEN": "test-key-not-real",
           "STANDING_STATE_DIR": str(tmp_path / "state"), "HIVE_SESSION_ID": "c1",
           "AUTO_REMEMBER_LOG_DIR": str(tmp_path / "log")}
    try:
        proc = subprocess.run([sys.executable, str(path), *args],
                              input=json.dumps({"prompt": prompt, "session_id": "s1"}),
                              capture_output=True, text=True, env=env, timeout=60)
    finally:
        server.shutdown()
        server.server_close()
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)["hookSpecificOutput"]["additionalContext"], seen


def _long_message(first="ZEBRA-FIRST-PHRASE", middle="ZEBRA-MIDDLE-PHRASE", last="ZEBRA-LAST-PHRASE"):
    """About 170,000 bytes of paragraphs, with a distinctive phrase in the very
    first part, the middle and the very last."""
    count = SIZE // 182     # each paragraph below is about 182 bytes
    body = "".join(f"Paragraph number {i} of pasted log lines, a stretch of ordinary words, and an é "
                   f"in it, {'x' * 90}\n\n" for i in range(count))
    half = len(body) // 2
    text = f"{first}\n\n" + body[:half] + f"\n\n{middle}\n\n" + body[half:] + f"\n\n{last}"
    assert SIZE - 2000 < len(text.encode()) < SIZE + 2000
    return text


@pytest.mark.parametrize("name", sorted(COPIES))
def test_a_message_far_over_the_limit_is_searched_in_pieces_and_every_part_reaches_the_search(
        name, tmp_path):
    context, seen = _run(name, tmp_path, _long_message())

    assert len(seen) > 1 and all(len(q.encode()) <= LIMIT for q in seen)
    for phrase in ("ZEBRA-FIRST-PHRASE", "ZEBRA-MIDDLE-PHRASE", "ZEBRA-LAST-PHRASE"):
        assert sum(phrase in q for q in seen) >= 1, phrase
    assert "memory-read-failure" not in context


@pytest.mark.parametrize("name", sorted(COPIES))
def test_the_pieces_cover_every_byte_of_the_message_with_an_overlap_at_each_join(name, tmp_path):
    message = _long_message()
    context, seen = _run(name, tmp_path, message)

    # Every paragraph of the message is in some query, and each piece after the first
    # begins inside the text the one before it ended with, so nothing falls in a join.
    paragraphs = {p for p in message.split("\n\n") if p}
    searched = "\n\n".join(seen)
    assert all(p in searched for p in paragraphs)
    ordered = sorted(seen, key=message.find)
    for before, after in zip(ordered, ordered[1:]):
        assert message.find(after) < message.find(before) + len(before)


@pytest.mark.parametrize("name", sorted(COPIES))
def test_the_answers_of_all_the_pieces_are_merged_by_relevance_with_no_memory_twice(name, tmp_path):
    context, seen = _run(name, tmp_path, _long_message())

    assert context.count("the same memory every time") == 1
    assert "a memory that only the first search finds" in context      # kept from the first piece
    assert f"memory for query {len(seen)}" in context      # the best-scoring piece's own memory
    shown = [l.split("] ", 1)[-1] for l in context.splitlines() if l.startswith("- ")]
    assert len(shown) == len(set(shown))


@pytest.mark.parametrize("name", sorted(COPIES))
def test_a_message_within_the_limit_is_searched_whole_in_one_query_with_no_notice(name, tmp_path):
    context, seen = _run(name, tmp_path, "what do I like to drink")

    assert seen == ["what do I like to drink"]
    assert "memory-read-failure" not in context and "NOT searched" not in context


@pytest.mark.parametrize("name", sorted(COPIES))
def test_when_the_time_runs_out_the_mind_is_told_exactly_which_parts_were_and_were_not_searched(
        name, tmp_path):
    # Each piece takes 2 seconds; the program has 4 (claude, codex) or 10 (dsh), so a
    # 170,000-byte message cannot be finished and must say so, naming the parts.
    context, seen = _run(name, tmp_path, _long_message(), delay=2.0)

    assert "memory-read-failure" in context
    assert "NOT searched: part" in context and "Searched: part" in context
    assert "ran out of its own time" in context
    assert "split into" in context
    import re
    parts = int(re.search(r"split into (\d+) parts", context).group(1))
    searched, missed = context.split("Searched: ")[1].split(". NOT searched: ")
    missed = missed.split(". Why:")[0]
    done = {int(n) for n in re.findall(r"part (\d+) of", searched)}
    left = {int(n) for n in re.findall(r"part (\d+) of", missed)}
    assert parts > 4 and done and left
    assert done | left == set(range(1, parts + 1)) and not done & left   # every part, once


@pytest.mark.parametrize("name", sorted(COPIES))
def test_a_last_part_of_only_a_few_hundred_bytes_is_still_searched(name, tmp_path):
    # A message whose final piece is a sliver: the end of a message is what a person
    # means, so a tiny last piece must not be dropped as not worth a search.
    body = "".join(f"Paragraph number {i} of pasted log lines and ordinary words {'x' * 100}\n\n"
                   for i in range(400))
    # The last of the three pieces comes to about 566 bytes.
    message = body[:63_700] + "SLIVER-AT-THE-VERY-END"
    assert 60_000 < len(message.encode())

    context, seen = _run(name, tmp_path, message)

    assert any("SLIVER-AT-THE-VERY-END" in q for q in seen)


@pytest.mark.parametrize("name", sorted(COPIES))
def test_a_memory_every_piece_returns_takes_one_place_and_leaves_room_for_the_others(name, tmp_path):
    context, seen = _run(name, tmp_path, _long_message())

    shown = [line for line in context.splitlines() if line.startswith("- ")]
    contents = [line.split("] ", 1)[-1] for line in shown]       # the dsh copy tags each with its bucket
    assert len(contents) == len(set(contents)) and len(contents) > 1

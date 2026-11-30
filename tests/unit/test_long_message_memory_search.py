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
TOKEN_LIMIT = 8191      # the search model reads this many tokens and ignores the rest


def _tokens(text):
    """About how many tokens the search model counts: dense digits and symbols run
    1.2 bytes a token, ordinary words about 4 (measured on the live store)."""
    raw = text.encode()
    dense = sum(not (c.isalpha() or c.isspace()) for c in text) > len(text) / 2
    return int(len(raw) / (1.2 if dense else 4.0))
SIZE = 170_000          # the size of the message Daniel sent that was refused


def _store(seen, delay=0.0, refused=None):
    refused = [] if refused is None else refused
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
                elif _tokens(q) >= TOKEN_LIMIT:
                    # What the real store does when the model read all it can.
                    refused.append(q)
                    status, body = 422, {"detail": "FULL_READ: the embedding model read "
                                         "its full 8191 tokens, so the rest was not read"}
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


def _run(name, tmp_path, prompt, delay=0.0, refused=None):
    seen = []
    server = _store(seen, delay, refused)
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


def _dense(size):
    """Digits and symbols: about 1.2 bytes a token, the worst realistic text."""
    unit = "0123456789{}[]();=+-*/<>%$#@!&|^~"
    return "".join(f"{i:05d}" + unit[i % 7:] + "\n" for i in range(size // 40 + 1))[:size]


@pytest.mark.parametrize("name", sorted(COPIES))
def test_a_dense_message_of_45000_bytes_is_not_cut_by_the_search_model(name, tmp_path):
    message = "DENSE-FIRST-PHRASE\n" + _dense(25_000) + "DENSE-MIDDLE-PHRASE\n" + _dense(25_000) \
        + "DENSE-LAST-PHRASE"
    assert 44_000 < len(message.encode()) < 46_000
    refused = []
    context, seen = _run(name, tmp_path, message, refused=refused)

    assert not refused and all(_tokens(q) < TOKEN_LIMIT for q in seen)   # none was more than it reads
    for phrase in ("DENSE-FIRST-PHRASE", "DENSE-MIDDLE-PHRASE", "DENSE-LAST-PHRASE"):
        assert any(phrase in q for q in seen), phrase
    assert "memory-read-failure" not in context


@pytest.mark.parametrize("name", sorted(COPIES))
def test_a_piece_the_store_says_it_read_in_full_is_split_smaller_and_asked_again(name, tmp_path):
    # A store that counts any text over 3,000 bytes as a full read: each 8,000-byte
    # piece is refused and must be halved until the store reads it whole.
    refused = []
    message = "ZZ-START " + _dense(7_000) + " ZZ-END"
    global _tokens
    real = _tokens
    _tokens = lambda text: TOKEN_LIMIT if len(text.encode()) > 3000 else real(text)  # noqa: E731
    try:
        context, seen = _run(name, tmp_path, message, refused=refused)
    finally:
        _tokens = real

    assert refused, "the store was never told a piece was too full"
    read = [q for q in seen if q not in refused]            # the ones the store answered
    assert read and all(len(q.encode()) <= 3000 for q in read)
    assert any("ZZ-START" in q for q in read) and any("ZZ-END" in q for q in read)
    assert "memory-read-failure" not in context


def _module(name):
    import importlib.util
    path, _ = COPIES[name]
    sys.path.insert(0, str(path.parent))
    spec = importlib.util.spec_from_file_location(f"_m_{name.replace('-', '_')}", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.mark.parametrize("name", sorted(COPIES))
def test_the_last_part_of_a_long_message_is_searched_first_then_the_first_then_the_rest(name):
    mod = _module(name)
    message = _long_message()
    pieces = mod._split_message(message)
    asked = []
    mod._search_all(message, lambda text: asked.append(text) or [], None, 3)

    assert asked[0] == pieces[-1][2] and asked[1] == pieces[0][2]
    assert asked[2:] == [p[2] for p in pieces[1:-1]]


@pytest.mark.parametrize("name", sorted(COPIES))
def test_when_the_time_is_nearly_gone_no_further_part_is_started_and_the_notice_says_so(name):
    mod = _module(name)
    message = _long_message()
    now = [0.0]
    budget = mod.Budget(10, clock=lambda: now[0])
    asked = []

    def search(text):
        asked.append(text)
        now[0] += 4.0           # each part takes four of the ten seconds
        return []

    rows, problem = mod._search_all(message, search, budget, 3)

    assert len(asked) == 3      # 4 + 4 + 4 > 10: the fourth is never started
    assert "NOT searched: part" in problem and "Searched: part" in problem
    assert "ran out of its own time" in problem and "10 seconds" in problem
    assert "cold start" not in problem


@pytest.mark.parametrize("name", sorted(COPIES))
def test_the_time_given_grows_with_the_length_of_the_message_enough_for_every_part(name):
    mod = _module(name)
    message = _long_message()
    parts = len(mod._split_message(message))

    assert parts >= 20
    assert mod._seconds_for(message) >= parts * 1.8 * 2     # twice the slowest measured piece
    assert mod._seconds_for("a short question") == mod.DEADLINE_SECONDS


@pytest.mark.parametrize("name", sorted(COPIES))
def test_every_piece_is_small_enough_to_be_read_whole_even_when_the_text_is_the_densest(name):
    mod = _module(name)
    pieces = mod._split_message(_dense(100_000))

    assert all(_tokens(p[2]) < TOKEN_LIMIT for p in pieces)

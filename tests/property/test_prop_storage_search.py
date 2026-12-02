import math
import os
import sqlite3
import stat
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

import pytest
from hypothesis import given, settings, strategies as st

from test_prop_boundaries import codex_message, index_from, indexed_paths
from test_prop_ccsi import WORD, build_index, cc_line, cli, jsonl, load_entrypoint, sandbox, transcript


PROPERTY = settings(database=None, deadline=None, max_examples=16)


@PROPERTY
@given(name=WORD, token=WORD, relative=st.booleans())
def test_two_codex_roots_that_resolve_to_the_same_directory_are_scan_idempotent(name, token, relative):
    with sandbox() as (ccsi, home):
        active = transcript(ccsi, f"{name}.jsonl", jsonl([codex_message(token)]), "codex")
        build_index(ccsi)
        archive = home / "codex" / "archived_sessions"
        archive.symlink_to("sessions" if relative else active.parent, target_is_directory=True)
        assert (archive / active.name).samefile(active)

        # A separate cold build must agree with the existing one. In particular
        # the same transcript is now reachable via two configured Codex roots.
        cold = home / "independent-index"
        with patch.object(ccsi, "DB_DIR", str(cold)), patch.object(ccsi, "DB_PATH", cold / "index.sqlite"):
            try:
                index_from(ccsi, CODEX_HOME=str(home / "codex"))
            except sqlite3.IntegrityError as error:
                pytest.fail(f"indexing aliases of one file raised {type(error).__name__}: {error}")
            assert len(indexed_paths(ccsi)) == 1
            assert cli(ccsi, "search", token)[1].count(active.name) == 1


@PROPERTY
@given(left=WORD, right=WORD, distance=st.integers(0, 9))
def test_fts_near_distance_is_not_treated_as_a_short_text_operand(left, right, distance):
    # SQLite treats the optional integer after the comma as a NEAR parameter,
    # not as a term to look up through the trigram index.
    # Share two characters so the phrases' trigram positions can be adjacent
    # even for distance zero.
    text = f"{left}xy{right}"
    query = f'NEAR("{left}xy" "xy{right}", {distance})'
    with sandbox() as (ccsi, _), closing(sqlite3.connect(":memory:")) as engine:
        engine.execute("CREATE VIRTUAL TABLE expected USING fts5(text, tokenize='trigram')")
        engine.execute("INSERT INTO expected VALUES (?)", (text,))
        assert engine.execute("SELECT text FROM expected WHERE expected MATCH ?", (query,)).fetchall() == [(text,)]
        path = transcript(ccsi, "near.jsonl", cc_line(text))
        build_index(ccsi)
        status, out, err = cli(ccsi, "search", query)
    assert status == 0, err
    assert path.name in out


@PROPERTY
@given(
    millis=st.integers(0, 5000),
    invalid=st.one_of(st.sampled_from(["nan", "inf", "-inf", "-0.1", "bad"]),
                      st.integers(-9999, -1).map(str)),
)
def test_lock_timeout_cli_override_wins_and_only_finite_nonnegative_values_are_accepted(millis, invalid):
    timeout = millis / 1000
    with sandbox() as (ccsi, _):
        with patch.dict(os.environ, {"CCSI_LOCK_TIMEOUT": invalid}):
            assert ccsi.parse_lock_timeout(timeout) == timeout
            with pytest.raises(SystemExit):
                ccsi.parse_lock_timeout(None)
        with patch.dict(os.environ, {"CCSI_LOCK_TIMEOUT": str(timeout)}):
            parsed = ccsi.parse_lock_timeout(None)
            assert math.isfinite(parsed) and parsed == timeout
            with pytest.raises(SystemExit):
                ccsi.parse_lock_timeout(invalid)
        with patch.dict(os.environ, {"CCSI_LOCK_TIMEOUT": ""}):
            assert ccsi.parse_lock_timeout(None) == 60


@PROPERTY
@given(token=WORD, siblings=st.integers(1, 4), context=st.integers(1, 5), large=st.booleans())
def test_context_counts_searchable_blocks_not_physical_lines(token, siblings, context, large):
    needle = f"anchor{token}"
    prior = [f"prior block {i}" for i in range(siblings)]
    later = [f"later block {i}" for i in range(siblings)]
    blocks = [{"type": "text", "text": text} for text in [*prior, needle, *later]]
    blocks.insert(siblings, {"type": "tool_result", "tool_use_id": "call", "content": "unindexed block"})
    with sandbox() as (ccsi, _):
        first = cc_line("preceding message", "2026-10-18T23:59:59Z")
        body = cc_line(blocks, role="assistant")
        if large:
            # Keep the line compact; pad an ignored field to activate the
            # large-file lookup without changing timestamps or index rows.
            body = b'{"padding":"' + b"x" * 33000 + b'",' + body[1:]
        last = cc_line("following message", "2026-10-19T00:00:01Z")
        path = transcript(ccsi, "multiblock.jsonl", first + body + last)
        build_index(ccsi)
        code, out, err = cli(ccsi, "search", "-C", str(context), needle)
    assert code == 0 and path.name in out, (out, err)
    parsed = [(line[2], line.split("] ", 1)[1]) for line in out.splitlines() if line.startswith(("  - ", "  + ", "  > "))]
    expected = [
        *(("-", text) for text in ["preceding message", *prior][-context:]),
        (">", needle),
        *(("+", text) for text in [*later, "following message"][:context]),
    ]
    assert parsed == expected


@PROPERTY
@given(query=WORD, removed=st.integers(1, 3), treatment=st.sampled_from(["missing", "shorter", "replaced"]))
def test_ranked_search_replaces_unavailable_hits_with_remaining_eligible_files(query, removed, treatment):
    with sandbox() as (ccsi, _):
        total = removed + 2
        paths = []
        for index in range(total):
            # There is exactly one indexed result per file. The test does not
            # need to depend on SQLite's tie-break among equal scores.
            data = cc_line(f"{query} additional ending {index}")
            paths.append(transcript(ccsi, f"candidate-{index}.jsonl", data))
        build_index(ccsi)
        code, out, err = cli(ccsi, "search", "-k", str(removed), query)
        assert code == 0, err
        initial = {line.split()[2] for line in out.splitlines() if line.startswith("--- ")}
        assert len(initial) == removed
        for path in paths:
            if path.name not in initial:
                continue
            if treatment == "missing":
                path.unlink()
            elif treatment == "shorter":
                path.write_bytes(cc_line(query))
            else:
                replacement = path.with_suffix(".tmp")
                replacement.write_bytes(cc_line(f"{query} still searchable after replacement"))
                replacement.replace(path)
        code, out, err = cli(ccsi, "search", "-k", "2", query)
        assert code == 0, err
        remaining = {line.split()[2] for line in out.splitlines() if line.startswith("--- ")}
    assert remaining == {path.name for path in paths} - initial


@PROPERTY
@given(token=WORD, latest=WORD, relative=st.booleans())
def test_upgrade_retains_the_old_index_when_a_symlinked_legacy_root_is_offline(token, latest, relative):
    legacy_term, new_term = f"legacy{token}", f"latest{latest}"
    with sandbox() as (ccsi, home):
        # v2 logically walked the link through CLAUDE_CONFIG_DIR; v3 resolves
        # the projects link before comparing paths to its source roots.
        source = transcript(ccsi, "old.jsonl", cc_line(legacy_term))
        direct_root = source.parent
        alias = home / "account"
        alias.mkdir()
        (alias / "projects").symlink_to(os.path.relpath(direct_root, alias) if relative else direct_root, target_is_directory=True)
        with patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(alias)}):
            legacy = load_entrypoint("testdata/ccsi-v2.py")
            current = load_entrypoint("ccsi")
        build_index(legacy)
        old_bytes = current.DB_PATH.read_bytes()
        assert "old.jsonl" in cli(current, "search", legacy_term)[1]
        with closing(sqlite3.connect(current.DB_PATH)) as db:
            assert db.execute("SELECT path FROM files").fetchall() == [(str(alias / "projects" / "old.jsonl"),)]
        offline = direct_root.rename(home / "offline")
        code, _, err = cli(current, "index")
        kept_old = current.DB_PATH.read_bytes() == old_bytes
        offline.rename(direct_root)
        transcript(ccsi, "new.jsonl", cc_line(new_term))
        build_index(current)
        assert "old.jsonl" in cli(current, "search", legacy_term)[1]
        assert "new.jsonl" in cli(current, "search", new_term)[1]
    assert code != 0 and kept_old, (code, err, kept_old)


@PROPERTY
@given(initial=WORD, appended=WORD, role=st.sampled_from(["user", "assistant"]))
def test_exclusive_index_lock_preserves_snapshot_until_release(initial, appended, role):
    first, second = f"first{initial}", f"second{appended}"
    with sandbox() as (ccsi, _):
        transcript(ccsi, "first.jsonl", cc_line(first))
        build_index(ccsi)
        original = ccsi.DB_PATH.read_bytes()
        lock = Path(ccsi.DB_DIR) / "index.lock"
        with ccsi.acquire_index_lock(lock, 0):
            transcript(ccsi, "second.jsonl", cc_line(second, role=role))
            code, _, err = cli(ccsi, "index", "--lock-timeout", "0")
            assert code != 0 and "timed out" in err
            assert ccsi.DB_PATH.read_bytes() == original
            assert "first.jsonl" in cli(ccsi, "search", first)[1]
            assert cli(ccsi, "search", second)[1] == "(no hits)\n"
        build_index(ccsi)
        assert "second.jsonl" in cli(ccsi, "search", second)[1]
        assert "first.jsonl" in cli(ccsi, "search", first)[1]

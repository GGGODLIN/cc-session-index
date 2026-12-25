import json
import os
import sqlite3
import time
from contextlib import closing
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import patch

from hypothesis import given, settings, strategies as st

from test_prop_ccsi import (
    SHORT_CJK, TS, WORD, build_index, cc_line, cli, jsonl, sandbox, transcript,
)


PROPERTY = settings(database=None, deadline=None, max_examples=20)


def index_from(ccsi, **env):
    with patch.dict(os.environ, env):
        roots = ccsi.build_roots()
    with patch.object(ccsi, "ROOTS", roots), patch.object(ccsi, "ROOT", roots[0][1]):
        build_index(ccsi)


def indexed_paths(ccsi):
    with closing(sqlite3.connect(ccsi.DB_PATH)) as db:
        return db.execute("SELECT path, vendor FROM paths ORDER BY path").fetchall()


@PROPERTY
@given(depth=st.integers(2, 4), token=WORD, relative=st.booleans())
def test_chained_projects_symlinks_share_one_index_entry(depth, token, relative):
    with sandbox() as (ccsi, home):
        actual = transcript(ccsi, "sample.jsonl", cc_line(token))
        build_index(ccsi)
        target = actual.parent
        for number in range(depth):
            config = home / f"alias-{number}"
            config.mkdir()
            link = config / "projects"
            link.symlink_to(os.path.relpath(target, config) if relative else target, target_is_directory=True)
            target = link
        assert (target / actual.name).samefile(actual)
        index_from(ccsi, CLAUDE_CONFIG_DIR=str(config))
        entries = indexed_paths(ccsi)
        status, out, err = cli(ccsi, "search", token)
        assert status == 0, err
        assert len(entries) == 1, entries
        [(stored, vendor)] = entries
        assert vendor == "cc" and Path(stored).samefile(actual)
        assert out.count("sample.jsonl") == 1


def codex_item(item_type, **payload):
    return {"type": "response_item", "timestamp": TS, "payload": {"type": item_type, **payload}}


def codex_message(text):
    return codex_item("message", role="user", content=[{"type": "input_text", "text": text}])


@PROPERTY
@given(token=WORD, directory=WORD)
def test_cc_only_pruning_does_not_delete_a_codex_file_in_excluded_mirror(token, directory):
    with sandbox() as (ccsi, home):
        cc_path = transcript(ccsi, "cc.jsonl", cc_line(token))
        codex_home = Path(ccsi.ROOT) / "codex"
        codex_path = codex_home / "sessions" / directory / "codex.jsonl"
        codex_path.parent.mkdir(parents=True)
        codex_path.write_bytes(jsonl([codex_message(token)]))
        with patch.dict(os.environ, {"CODEX_HOME": str(codex_home)}):
            roots = ccsi.build_roots()
        with patch.object(ccsi, "ROOTS", roots):
            build_index(ccsi)
            before = dict(indexed_paths(ccsi))
            assert before == {str(cc_path): "cc", str(codex_path): "codex"}
            moved = home / "outside-scope.jsonl"
            codex_path.rename(moved)
            cc_path.unlink()
            code, _, err = cli(ccsi, "index", "--vendor", "cc")
            assert code == 0, err
            after_cc_only = dict(indexed_paths(ccsi))
            code, _, err = cli(ccsi, "index", "--vendor", "codex")
            assert code == 0, err
            after_codex_only = dict(indexed_paths(ccsi))
    assert after_codex_only == {}
    assert after_cc_only == {str(codex_path): "codex"}


@PROPERTY
@given(token=WORD, content_length=st.integers(2000, 2100), glyph=st.sampled_from(["x", "中"]))
def test_codex_argument_key_order_does_not_hide_a_searchable_path(token, content_length, glyph):
    path_term = f"/synthetic/path{token}.txt"
    content = glyph * content_length
    path_first = json.dumps({"file_path": path_term, "content": content}, ensure_ascii=False)
    content_first = json.dumps({"content": content, "file_path": path_term}, ensure_ascii=False)
    assert json.loads(path_first) == json.loads(content_first)
    with sandbox() as (ccsi, _):
        for name, args in (("path-first", path_first), ("content-first", content_first)):
            record = codex_item("function_call", name="write_file", arguments=args, call_id=f"call_{name}")
            transcript(ccsi, f"{name}.jsonl", jsonl([record]), "codex")
        build_index(ccsi)
        code, out, err = cli(ccsi, "search", f"path{token}", "--vendor", "codex")
    assert code == 0, err
    assert "path-first.jsonl" in out
    assert "content-first.jsonl" in out


@PROPERTY
@given(phrase=WORD, short=SHORT_CJK)
def test_fts_plus_phrase_operator_does_not_drop_a_short_operand(phrase, short):
    with sandbox() as (ccsi, _):
        transcript(ccsi, "plain.jsonl", cc_line(f"{phrase} {short}"))
        build_index(ccsi)
        plain = cli(ccsi, "search", f"{phrase} {short}")
        spaced = cli(ccsi, "search", f"{phrase} + {short}")
        glued = cli(ccsi, "search", f"{phrase}+{short}")
    assert plain[0] == 0 and "plain.jsonl" in plain[1], plain
    # FTS5 recognizes + as phrase concatenation regardless of operator whitespace.
    assert [spaced[0], glued[0]] == [2, 2], (spaced, glued)


@PROPERTY
@given(token=WORD, next_token=WORD, surrogate=st.integers(0xD800, 0xDFFF))
def test_unpaired_surrogate_in_one_line_does_not_discard_its_neighbors(token, next_token, surrogate):
    # A transcript damaged at a UTF-16 boundary can still contain a parseable
    # JSON escape, but that character cannot appear in a UTF-8 event stream.
    first, last = f"before{token}", f"after{next_token}"
    records = cc_line(first) + cc_line(chr(surrogate), ensure_ascii=True) + cc_line(last)
    with sandbox() as (ccsi, _):
        path = transcript(ccsi, "encoding.jsonl", records)

        def visible_events():
            code, out, err = cli(ccsi, "events", "--kind", "text")
            assert code == 0, err
            rows = [json.loads(line) for line in out.splitlines()]
            return [row["text"] for row in rows if row["text"] in (first, last)]

        def visible_hits():
            build_index(ccsi)
            return [text for text in (first, last) if path.name in cli(ccsi, "search", text)[1]]

        outcomes = {}
        for name, read in (("events", visible_events), ("index", visible_hits)):
            try:
                outcomes[name] = read()
            except UnicodeEncodeError:
                outcomes[name] = "UnicodeEncodeError"
    assert outcomes == {"events": [first, last], "index": [first, last]}


@PROPERTY
@given(
    order=st.permutations((0, 1, 2, 3)),
    matching=st.lists(st.booleans(), min_size=4, max_size=4),
    limits=st.lists(st.integers(0, 4), min_size=1, max_size=4, unique=True),
    k=st.integers(0, 4),
    short=SHORT_CJK,
)
def test_short_scan_v3_applies_recency_budget_before_matching_and_result_count(order, matching, limits, k, short):
    with sandbox() as (ccsi, _):
        for index in order:
            data = cc_line(short if matching[index] else "separate message", ensure_ascii=index % 2 == 0)
            path = transcript(ccsi, f"sample-{index}.jsonl", data)
            mtime = 1792368000 + index
            os.utime(path, (mtime, mtime))
        build_index(ccsi)
        for limit in limits:
            recent = list(reversed(range(4)))[:limit or 4]
            expected = [f"sample-{index}.jsonl" for index in recent if matching[index]][:k]
            status, out, err = cli(ccsi, "search", "--short-scan", "--scan-limit", str(limit), "-k", str(k), short)
            assert status == 0, err
            assert [line.split()[2] for line in out.splitlines() if line.startswith("--- ")] == expected


@PROPERTY
@given(token=WORD, records=st.lists(st.one_of(st.none(), st.tuples(WORD, WORD)), min_size=1, max_size=8))
def test_pi_model_changes_apply_to_later_text_and_keep_tool_results_out_of_search(token, records):
    current = ""
    source = [{"type": "session", "id": "example", "version": 3, "timestamp": TS, "cwd": "/synthetic"}]
    expected = []
    for index, change in enumerate(records):
        if change is not None:
            provider, model = change
            source.append({"type": "model_change", "id": f"mod-{index}", "timestamp": TS, "provider": provider, "modelId": model})
            current = f"{provider}/{model}"
        text = f"message {index} {token}"
        source.append({"type": "message", "id": f"msg-{index}", "timestamp": TS, "message": {
            "role": "user", "content": [{"type": "text", "text": text}],
        }})
        expected.append((text, current))
    output_term = f"result{token}"
    source.append({"type": "message", "id": "result", "timestamp": TS, "message": {
        "role": "toolResult", "toolName": "read", "toolCallId": "call", "content": [{"type": "text", "text": output_term}],
    }})
    with sandbox() as (ccsi, _):
        path = transcript(ccsi, "metadata.jsonl", jsonl(source), "pi")
        code, out, err = cli(ccsi, "events", "--vendor", "pi")
        assert code == 0, err
        events = [json.loads(line) for line in out.splitlines()]
        rows = ccsi.extract_rows(str(path), "pi", records=source)
    assert [(event["text"], event["model"]) for event in events if event["kind"] == "text"] == expected
    assert [(event["tool"], event["text"]) for event in events if event["kind"] == "tool_result"] == [("read", output_term)]
    assert [row[0] for row in rows] == [text for text, _ in expected]


@PROPERTY
@given(
    alphabet=st.text(alphabet="aAbB中éÉ%_!", min_size=1, max_size=12),
    fragment=st.text(alphabet="aAbB中éÉ%_!", min_size=1, max_size=5),
    tail=st.text(alphabet="aAbB中éÉ%_!", max_size=8),
    embed=st.booleans(), nul=st.booleans(),
)
def test_short_match_agrees_with_sqlite_like_for_literal_tokens(alphabet, fragment, tail, embed, nul):
    text = alphabet + ("\0" if nul else "") + (fragment if embed else "") + tail
    with sandbox() as (ccsi, _), closing(sqlite3.connect(":memory:")) as db:
        # The oracle uses SQLite's native case handling, not the Python fold table.
        pattern = "%" + "".join("!" + ch if ch in "!%_" else ch for ch in fragment) + "%"
        [(matches,)] = db.execute("SELECT ? LIKE ? ESCAPE '!'", (text, pattern))
        assert ccsi.short_match(text, [fragment]) == bool(matches)


@PROPERTY
@given(
    since=st.dates(min_value=date(2024, 1, 5), max_value=date(2026, 12, 26)),
    pairs=st.lists(st.tuples(st.integers(-2, 2), st.integers(-2, 2)), min_size=1, max_size=7, unique=True),
    vendor=st.sampled_from(["cc", "codex", "pi"]),
)
def test_events_since_requires_both_file_and_record_dates_to_meet_cutoff(since, pairs, vendor):
    expected = set()
    with sandbox() as (ccsi, _):
        for index, (mtime_delta, event_delta) in enumerate(pairs):
            file_date = since + timedelta(days=mtime_delta)
            # An ISO date means local midnight; events are stored in UTC.
            event_date = since + timedelta(days=event_delta)
            midnight = time.mktime((event_date.year, event_date.month, event_date.day, 0, 0, 0, 0, 0, -1))
            ts = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(midnight))
            text = f"message {index}"
            if vendor == "cc":
                data = cc_line(text, ts)
            elif vendor == "codex":
                record = codex_message(text)
                record["timestamp"] = ts
                data = jsonl([record])
            else:
                data = jsonl([{"type": "message", "timestamp": ts, "message": {"role": "user", "content": text}}])
            path = transcript(ccsi, f"sample-{index}.jsonl", data, vendor)
            # The documented file-date prefilter uses local dates. Noon avoids
            # a DST transition near midnight without changing process timezone.
            mtime = time.mktime((file_date.year, file_date.month, file_date.day, 12, 0, 0, 0, 0, -1))
            os.utime(path, (mtime, mtime))
            if mtime_delta >= 0 and event_delta >= 0:
                expected.add(text)
        code, out, err = cli(ccsi, "events", "--vendor", vendor, "--kind", "text", "--since", str(since))
        assert code == 0, err
    events = [json.loads(line) for line in out.splitlines()]
    assert {event["text"] for event in events} == expected
    assert len(events) == len(expected)


@PROPERTY
@given(glyph=st.sampled_from(["中", "é", "𠀀"]), over=st.integers(-2, 4), verb=WORD)
def test_text_event_and_tool_summary_caps_count_unicode_characters(glyph, over, verb):
    text = glyph * (8000 + over)
    command = glyph * (2000 + over)
    blocks = [{"type": "tool_use", "id": "call", "name": verb, "input": {"command": command}}]
    with sandbox() as (ccsi, _):
        path = transcript(ccsi, "limits.jsonl", cc_line(text) + cc_line(blocks, role="assistant"))
        records = list(ccsi.load_lines(str(path)))
        events = list(ccsi.events_cc(str(path), records=records))
        rows = ccsi.extract_rows(str(path), "cc", records=records)
    assert [(event["kind"], event["text"]) for event in events] == [("text", text[:8000]), ("tool_call", command)]
    assert [row[0] for row in rows] == [text[:8000], f"[{verb}] {command}"[:2000]]


@PROPERTY
@given(names=st.lists(WORD, min_size=2, max_size=5, unique=True), deleted_count=st.integers(1, 4))
def test_incremental_prune_defers_missing_root_until_it_can_observe_deletions(names, deleted_count):
    split = min(deleted_count, len(names) - 1)
    with sandbox() as (ccsi, home):
        paths = [transcript(ccsi, f"{name}.jsonl", cc_line(f"sample{name}")) for name in names]
        build_index(ccsi)
        root = paths[0].parent
        offline_root = home / "offline"
        root.rename(offline_root)
        for path in paths[:split]:
            (offline_root / path.name).unlink()
        build_index(ccsi)
        assert set(indexed_paths(ccsi)) == {(str(path), "cc") for path in paths}
        offline_root.rename(root)
        build_index(ccsi)
        assert set(indexed_paths(ccsi)) == {(str(path), "cc") for path in paths[split:]}
        build_index(ccsi)
        assert set(indexed_paths(ccsi)) == {(str(path), "cc") for path in paths[split:]}

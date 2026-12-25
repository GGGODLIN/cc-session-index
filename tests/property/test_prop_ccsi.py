import io
import json
import os
import sys
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from importlib.machinery import SourceFileLoader
from importlib.util import module_from_spec, spec_from_loader
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import pytest
from hypothesis import given, settings, strategies as st


REPO = Path(__file__).resolve().parents[2]
PROPERTY = settings(database=None, deadline=None, max_examples=30)
WORD = st.text(alphabet="abcdef", min_size=3, max_size=7)
SHORT_CJK = st.text(alphabet="中文字詞語狀態", min_size=2, max_size=2)
TS = "2026-10-19T00:00:00Z"


def load_entrypoint(relative_path):
    loader = SourceFileLoader("ccsi", str(REPO / relative_path))
    module = module_from_spec(spec_from_loader(loader.name, loader))
    # Compile the extensionless script without writing Python bytecode.
    exec(compile(loader.get_source(loader.name), loader.path, "exec"), module.__dict__)
    return module


@contextmanager
def sandbox():
    with TemporaryDirectory() as directory:
        home = Path(directory)
        env = {
            "HOME": directory,
            "CCSI_DB_DIR": str(home / "db"),
            "XDG_CACHE_HOME": str(home / "cache"),
            "CLAUDE_CONFIG_DIR": str(home / "cc"),
            "CODEX_HOME": str(home / "codex"),
            "PI_CODING_AGENT_DIR": str(home / "pi"),
            "CCSI_LOCK_TIMEOUT": "0",
        }
        with patch.dict(os.environ, env):
            yield load_entrypoint("ccsi"), home


def cli(ccsi, *args):
    out, err = io.StringIO(), io.StringIO()
    with patch.object(sys, "argv", ["ccsi", *args]), redirect_stdout(out), redirect_stderr(err):
        try:
            ccsi.main()
        except SystemExit as error:
            if isinstance(error.code, str):
                return 1, out.getvalue(), err.getvalue() + error.code
            return error.code, out.getvalue(), err.getvalue()
    return 0, out.getvalue(), err.getvalue()


def cc_line(text, ts=TS, role="user", *, ensure_ascii=False):
    record = {"type": role, "timestamp": ts, "message": {"role": role, "content": text}}
    return (json.dumps(record, ensure_ascii=ensure_ascii, separators=(",", ":")) + "\n").encode()


def transcript(ccsi, name, data, vendor="cc"):
    root = next(Path(root) for choice, root in ccsi.ROOTS if choice == vendor)
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def build_index(ccsi):
    status, _, err = cli(ccsi, "index")
    assert status == 0, err


@PROPERTY
@given(short=SHORT_CJK, long=WORD, distance=st.one_of(st.none(), st.integers(0, 9)))
def test_fts_near_rejects_short_first_operand(short, long, distance):
    suffix = "" if distance is None else f", {distance}"
    with sandbox() as (ccsi, _):
        # Both placements are valid FTS5 NEAR syntax. Neither can use a short operand.
        separated = cli(ccsi, "search", f"NEAR( {short} {long}{suffix})")
        attached = cli(ccsi, "search", f"NEAR({short} {long}{suffix})")
    assert separated[0] == 2, separated
    assert attached[0] == 2, attached


@PROPERTY
@given(left=WORD, right=WORD, stem=WORD, spacing=st.sampled_from([" ", "  ", "\t"]))
def test_fts_punctuation_fallback_preserves_quoted_phrase(left, right, stem, spacing):
    path_term = f"{stem}.jsonl"
    phrase = f'"{left}{spacing}{right}"'
    with sandbox() as (ccsi, _):
        transcript(ccsi, "hit.jsonl", cc_line(f"{left}{spacing}{right} {path_term}"))
        transcript(ccsi, "decoy.jsonl", cc_line(f"{path_term} / {left} separator {right}"))
        build_index(ccsi)
        quoted = cli(ccsi, "search", f'{phrase} "{path_term}"')
        fallback = cli(ccsi, "search", f"{phrase} {path_term}")
    assert quoted[0] == 0 and "hit.jsonl" in quoted[1] and "decoy.jsonl" not in quoted[1], quoted
    assert fallback == quoted


@PROPERTY
@given(character=st.sampled_from(list("中文字詞語狀態")), invalid=st.sampled_from([b"\xff", b"\x80", b"\xfe"]))
def test_short_scan_matches_the_extractors_utf8_replacement(character, invalid):
    short = character + "�"
    with sandbox() as (ccsi, _):
        data = cc_line(f"{character}SENTINEL").replace(b"SENTINEL", invalid)
        path = transcript(ccsi, "encoding.jsonl", data)
        build_index(ccsi)
        rows = ccsi.extract_rows(str(path))
        assert len(rows) == 1 and ccsi.short_match(rows[0][0], [short])
        status, out, err = cli(ccsi, "search", "--short-scan", short)
    assert status == 0, err
    assert f">>>{short}<<<" in out


@PROPERTY
@given(short=SHORT_CJK, long=WORD, padding=WORD)
def test_plain_mixed_query_intersects_short_and_long_terms(short, long, padding):
    with sandbox() as (ccsi, _):
        transcript(ccsi, "both.jsonl", cc_line(f"{short} {long}"))
        transcript(ccsi, "long-only.jsonl", cc_line(f"{padding} {long}"))
        transcript(ccsi, "short-only.jsonl", cc_line(short))
        build_index(ccsi)
        status, out, err = cli(ccsi, "search", "-k", "1", f"{long} {short}")
    assert status == 0, err
    assert "both.jsonl" in out
    assert "long-only.jsonl" not in out and "short-only.jsonl" not in out


def jsonl(records):
    return b"".join((json.dumps(record, ensure_ascii=False) + "\n").encode() for record in records)


@PROPERTY
@given(short=SHORT_CJK, extra_files=st.integers(1, 4), limit=st.integers(1, 4))
def test_short_scan_file_budget_applies_to_v2_indexes(short, extra_files, limit):
    with sandbox() as (ccsi, _):
        # The most recent `limit` files have no match. Every older file matches.
        for number in range(extra_files + limit):
            text = short if number < extra_files else "unmatched"
            path = transcript(ccsi, f"session-{number}.jsonl", cc_line(text))
            mtime = 1792368000 + number
            os.utime(path, (mtime, mtime))
        legacy = load_entrypoint("testdata/ccsi-v2.py")
        build_index(legacy)
        options = ["search", "--short-scan", "--scan-limit"]
        unlimited = cli(ccsi, *options, "0", short)
        bounded = cli(ccsi, *options, str(limit), short)
        build_index(ccsi)
        rebuilt = cli(ccsi, *options, str(limit), short)
    assert unlimited[0] == 0 and unlimited[1].count("--- [cc]") == extra_files, unlimited
    assert rebuilt[:2] == (0, "(no hits)\n")
    assert rebuilt[2].endswith(f"{ccsi.search_note(False, 0)}\n")
    assert f"covered only the {limit} most recently changed of {extra_files + limit} files" in rebuilt[2]
    assert "covered only" not in unlimited[2]
    assert bounded == rebuilt


@PROPERTY
@given(before=WORD, after=WORD, excess=st.integers(1, 16), final_newline=st.booleans())
def test_readers_keep_events_around_a_record_with_an_overlong_integer(before, after, excess, final_newline):
    limit = getattr(sys, "get_int_max_str_digits", lambda: 0)()
    if not limit:
        pytest.skip("this interpreter has no enabled decimal conversion limit")
    initial, final = f"before{before}", f"after{after}"
    unreadable = b'{"message":null,"count":' + b"1" * (limit + excess) + b"}\n"
    last_line = cc_line(final)
    if not final_newline:
        last_line = last_line.rstrip(b"\n")
    with sandbox() as (ccsi, _):
        path = transcript(ccsi, "interrupted.jsonl", cc_line(initial) + unreadable + last_line)

        def event_texts(records=None):
            return [event["text"] for event in ccsi.events_cc(str(path), records=records)]

        def indexed_texts():
            build_index(ccsi)
            return [token for token in (initial, final) if path.name in cli(ccsi, "search", token)[1]]

        actual = {}
        for name, read in (
            ("streaming events", event_texts),
            ("full JSONL events", lambda: event_texts(ccsi.load_lines(str(path)))),
            ("index", indexed_texts),
        ):
            try:
                actual[name] = read()
            except ValueError as error:
                actual[name] = type(error).__name__
    assert actual == dict.fromkeys(actual, [initial, final])


@PROPERTY
@given(tool_suffix=WORD)
def test_argumentless_tool_calls_are_visible_as_events_but_not_indexed(tool_suffix):
    tool = f"emptytool{tool_suffix}"
    with sandbox() as (ccsi, _):
        cc = {"type": "tool_use", "id": "call", "name": tool, "input": {}}
        codex = {"type": "response_item", "timestamp": TS, "payload": {
            "type": "function_call", "name": tool, "call_id": "call", "arguments": "{}",
        }}
        pi = {"timestamp": TS, "type": "message", "message": {
            "role": "assistant", "content": [{"type": "toolCall", "id": "call", "name": tool, "arguments": {}}],
        }}
        transcript(ccsi, "empty-cc.jsonl", cc_line([cc], role="assistant"), "cc")
        transcript(ccsi, "empty-codex.jsonl", jsonl([codex]), "codex")
        transcript(ccsi, "empty-pi.jsonl", jsonl([pi]), "pi")
        build_index(ccsi)
        code, events, err = cli(ccsi, "events", "--kind", "tool_call", "--tool", tool)
        assert code == 0, err
        assert {json.loads(event)["vendor"] for event in events.splitlines()} == {"cc", "codex", "pi"}
        results = {vendor: cli(ccsi, "search", "--vendor", vendor, tool) for vendor in ccsi.VENDORS}
    assert results == dict.fromkeys(results, (0, "(no hits)\n", f"{ccsi.search_note(False, 0)}\n"))


@PROPERTY
@given(data=st.data(), first=WORD, second=WORD)
def test_index_resumes_a_partial_jsonl_record_at_any_byte_boundary(data, first, second):
    initial, final = f"before{first}", f"after{second} 中文"
    tail = cc_line(final, "2026-10-19T00:00:01Z")
    split = data.draw(st.integers(0, len(tail)), label="byte boundary")
    with sandbox() as (ccsi, _):
        path = transcript(ccsi, "partial.jsonl", cc_line(initial) + tail[:split])
        build_index(ccsi)
        with path.open("ab") as file:
            file.write(tail[split:])
        build_index(ccsi)
        incremental = cli(ccsi, "search", "-C", "1", f"after{second}")
        build_index(ccsi)
        repeated = cli(ccsi, "search", "-C", "1", f"after{second}")
        ccsi.DB_PATH.unlink()
        build_index(ccsi)
        rebuilt = cli(ccsi, "search", "-C", "1", f"after{second}")
    assert rebuilt[0] == 0 and rebuilt[1].count("--- [cc]") == 1 and initial in rebuilt[1], rebuilt
    assert incremental == repeated == rebuilt


@PROPERTY
@given(short=SHORT_CJK, pattern=st.text(alphabet="%_!", min_size=1, max_size=5), suffix=WORD)
def test_exclude_session_treats_like_metacharacters_as_path_text(short, pattern, suffix):
    with sandbox() as (ccsi, _):
        # Include a file-name marker so the generated temp directory cannot match the exclusion.
        excluded_fragment = f"session-{pattern}-{suffix}"
        kept = transcript(ccsi, f"session-{'x' * len(pattern)}-{suffix}.jsonl", cc_line(short))
        excluded = transcript(ccsi, f"{excluded_fragment}.jsonl", cc_line(short))
        build_index(ccsi)
        status, out, err = cli(ccsi, "search", "--short-scan", "--exclude-session", excluded_fragment, short)
    assert status == 0, err
    assert kept.name in out
    assert excluded.name not in out


@PROPERTY
@given(
    characters=st.lists(st.sampled_from(["中", "狀", "態", "𠀀", "𠮷"]), min_size=2, max_size=2),
    escaped=st.lists(st.booleans(), min_size=2, max_size=2),
    padding=st.integers(0, 37),
    chunk_size=st.integers(1, 32),
)
def test_short_scan_prefilter_keeps_decoded_unicode_matches_across_chunks(characters, escaped, padding, chunk_size):
    short = "".join(characters)
    encoded = "".join(json.dumps(ch, ensure_ascii=use_escape)[1:-1] for ch, use_escape in zip(characters, escaped))
    data = cc_line("x" * padding + "SENTINEL").replace(b"SENTINEL", encoded.encode())
    with sandbox() as (ccsi, _):
        path = transcript(ccsi, "unicode.jsonl", data)
        [(text, _, _, _)] = ccsi.extract_rows(str(path))
        assert short in text
        file_stat = path.stat()
        literal = short.encode()
        pattern = ccsi.non_ascii_token_pattern(short)
        assert ccsi.file_may_contain_tokens(
            str(path), file_stat.st_size, file_stat.st_ino, [literal],
            chunk_size=chunk_size, escaped_token=(literal, pattern),
        )


@PROPERTY
@given(data=st.data(), text=st.text(alphabet="abcdABC中", min_size=2, max_size=24))
def test_short_snippet_merges_adjacent_and_overlapping_highlights(data, text):
    offsets = data.draw(st.lists(st.integers(0, len(text) - 2), min_size=1, max_size=6))
    tokens = [text[offset:offset + 2].lower() for offset in offsets]
    first_matches = [text.lower().index(token) for token in tokens]
    highlighted = {index for start in first_matches for index in (start, start + 1)}
    expected = []
    for index, char in enumerate(text):
        if index in highlighted and index - 1 not in highlighted:
            expected.append(">>>")
        expected.append(char)
        if index in highlighted and index + 1 not in highlighted:
            expected.append("<<<")
    with sandbox() as (ccsi, _):
        assert ccsi.short_snippet_for(text, tokens) == "".join(expected)
        assert ccsi.short_snippet_for(text, list(reversed(tokens))) == "".join(expected)


@PROPERTY
@given(
    before=WORD, after=WORD, needle=WORD,
    padding=st.integers(65536, 69000), repeated_timestamp=st.booleans(),
)
def test_large_file_context_matches_full_extraction_across_chunks(before, after, needle, padding, repeated_timestamp):
    initial, final, match = f"before{before}", f"after{after}", f"match{needle}"
    # Put the padding in fields the extractor ignores, forcing multi-chunk reads
    # while keeping the surrounding conversation short enough to display in full.
    prev_ts = TS if repeated_timestamp else "2026-10-18T23:59:59Z"
    next_ts = TS if repeated_timestamp else "2026-10-19T00:00:01Z"
    def wide(text, ts):
        record = json.loads(cc_line(text, ts))
        record["padding"] = "x" * padding
        return record

    with sandbox() as (ccsi, _):
        records = [wide(initial, prev_ts), json.loads(cc_line(match)), wide(final, next_ts)]
        path = transcript(ccsi, "wide.jsonl", jsonl(records))
        build_index(ccsi)
        fast = cli(ccsi, "search", "-C", "1", match)
        with patch.object(ccsi, "seek_ts_spans_pread", return_value=None):
            full = cli(ccsi, "search", "-C", "1", match)
    assert full[0] == 0 and path.name in full[1], full
    assert f"  - [user {prev_ts}] {initial}\n" in full[1]
    assert f"  + [user {next_ts}] {final}\n" in full[1]
    assert fast == full


@PROPERTY
@given(
    a=WORD, b=WORD, reverse_keys=st.booleans(), escaped_message=st.booleans(),
    final_newline=st.booleans(), role=st.sampled_from(["user", "assistant"]),
)
def test_event_role_and_kind_filters_match_filtering_the_full_stream(a, b, reverse_keys, escaped_message, final_newline, role):
    records = [
        json.loads(cc_line(f"user{a}")),
        json.loads(cc_line([{"type": "tool_use", "name": "Read", "input": {"file_path": "/sample.txt"}}], role="assistant")),
        json.loads(cc_line([{"type": "text", "text": f"assistant{b}"}], role="assistant")),
    ]
    if reverse_keys:
        records = [dict(reversed(list(record.items()))) for record in records]
    lines = [jsonl([record]) for record in records]
    if escaped_message:
        lines = [line.replace(b'"message"', b'"\\u006dessage"') for line in lines]
    if not final_newline:
        lines[-1] = lines[-1].rstrip(b"\n")
    with sandbox() as (ccsi, _):
        damaged = b'{"message":\n'
        transcript(ccsi, "events.jsonl", lines[0] + damaged + b"".join(lines[1:]))
        full = cli(ccsi, "events")
        filtered = cli(ccsi, "events", "--kind", "text", "--role", role)
    assert full[0] == filtered[0] == 0
    events = [json.loads(line) for line in full[1].splitlines()]
    assert [event["kind"] for event in events] == ["text", "tool_call", "text"]
    assert [json.loads(line) for line in filtered[1].splitlines()] == [
        event for event in events if event["role"] == role and event["kind"] == "text"
    ]


@PROPERTY
@given(summary=WORD, result=WORD, excess=st.integers(1, 16))
def test_notification_result_prefix_remains_searchable_when_result_exceeds_text_cap(summary, result, excess):
    token = f"result{result}"
    closing = "</task-notification>"

    def notification(padding):
        body = f"{token} {'x' * padding}"
        return f"<task-notification><summary>{summary}</summary><result>{body}</result>{closing}"

    # Vary only the wrapper boundary. The search term is near the beginning of both results.
    at_boundary = 8000 - len(notification(0).removesuffix(closing))
    with sandbox() as (ccsi, _):
        transcript(ccsi, "boundary-result.jsonl", cc_line(notification(at_boundary)))
        transcript(ccsi, "long-result.jsonl", cc_line(notification(at_boundary + excess)))
        build_index(ccsi)
        status, out, err = cli(ccsi, "search", token)
    assert status == 0, err
    assert "boundary-result.jsonl" in out
    assert "long-result.jsonl" in out


@PROPERTY
@given(
    changes=st.lists(st.one_of(st.none(), st.tuples(WORD, WORD)), min_size=1, max_size=8),
    agent_role=WORD,
)
def test_codex_model_and_effort_flow_forward_to_messages(changes, agent_role):
    records = [{"type": "session_meta", "timestamp": TS, "payload": {
        "id": "synthetic-session", "source": {"subagent": {"thread_spawn": {"agent_role": agent_role}}},
    }}]
    current = ("", "")
    expected = []
    for index, change in enumerate(changes):
        if change is not None:
            current = change
            model, effort = change
            records.append({"type": "turn_context", "timestamp": TS, "payload": {"model": model, "effort": effort}})
        text = f"message {index}"
        records.append({"type": "response_item", "timestamp": TS, "payload": {
            "type": "message", "role": "user", "content": [{"type": "input_text", "text": text}],
        }})
        expected.append((text, *current, agent_role))
    with sandbox() as (ccsi, _):
        transcript(ccsi, "metadata.jsonl", jsonl(records), "codex")
        status, out, err = cli(ccsi, "events", "--vendor", "codex", "--kind", "text")
    assert status == 0, err
    events = [json.loads(line) for line in out.splitlines()]
    assert [(event["text"], event["model"], event["effort"], event["agent_role"]) for event in events] == expected

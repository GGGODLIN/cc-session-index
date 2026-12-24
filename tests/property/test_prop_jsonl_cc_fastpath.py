"""Property tests for JSONL decoding and Claude Code fast-path prefilter parity."""

import importlib.machinery
import importlib.util
import json
import os
import sys
import tempfile
from pathlib import Path
from unittest import mock

from hypothesis import given, settings, strategies as st

_REPO_ROOT = Path(__file__).resolve().parents[2]
_CCSI_PATH = _REPO_ROOT / "ccsi"
_CCSI_MOD = None
_CCSI_TMP = None


def _get_ccsi():
  global _CCSI_MOD, _CCSI_TMP
  if _CCSI_MOD is not None:
    return _CCSI_MOD
  _CCSI_TMP = tempfile.TemporaryDirectory(prefix="ccsi_prop_jc_")
  base = Path(_CCSI_TMP.name)
  old_env = {}
  overrides = {
    "HOME": str(base),
    "CCSI_DB_DIR": str(base / "db"),
    "XDG_CACHE_HOME": str(base / "cache"),
    "CLAUDE_CONFIG_DIR": str(base / "cc"),
    "CODEX_HOME": str(base / "codex"),
    "PI_CODING_AGENT_DIR": str(base / "pi"),
  }
  for k, v in overrides.items():
    old_env[k] = os.environ.get(k)
    os.environ[k] = v
  try:
    loader = importlib.machinery.SourceFileLoader("ccsi_prop_jsonl_cc", str(_CCSI_PATH))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    _CCSI_MOD = mod
  finally:
    for k, v in old_env.items():
      if v is None:
        os.environ.pop(k, None)
      else:
        os.environ[k] = v
  return _CCSI_MOD


_CORRUPT_LINES = st.sampled_from([
  b"\xff\xfe{not valid json",
  b'{"type":"user","message":{"role":"user","content":"truncated',
  b"123",
  b'"scalar"',
  b"[1, 2, 3]",
  b"null",
  b"true",
  b"",
  b"   ",
  (b"[" * 10500) + (b"]" * 10500),
])


@settings(max_examples=50, deadline=None, database=None)
@given(
  prefix_text=st.text(alphabet="abcdefghij0123456789記憶", min_size=1, max_size=20),
  suffix_text=st.text(alphabet="klmnopqrst0123456789衝突", min_size=1, max_size=20),
  corrupt_mid=st.lists(_CORRUPT_LINES, min_size=1, max_size=4),
  trailing_nl=st.booleans(),
  chunk_bytes=st.sampled_from([64, 256, 4096, 1024 * 1024]),
)
def test_corrupt_lines_do_not_drop_valid_prefix_and_suffix(
  prefix_text, suffix_text, corrupt_mid, trailing_nl, chunk_bytes
):
  """Contract: test_ccsi.py:1211-1240, ccsi:265-333, 446-563 — malformed,
  non-dict, invalid UTF-8, and deeply nested JSONL lines between valid events
  must be skipped without dropping either the valid prefix or suffix in
  read_jsonl_records, load_lines, and _iter_cc_lines."""
  ccsi = _get_ccsi()
  rec1 = {
    "type": "user",
    "timestamp": "2026-11-26T00:00:00Z",
    "message": {"role": "user", "content": prefix_text},
  }
  rec2 = {
    "type": "assistant",
    "timestamp": "2026-11-26T00:00:01Z",
    "message": {"role": "assistant", "content": suffix_text},
  }
  raw_lines = [
    json.dumps(rec1, ensure_ascii=False).encode("utf-8"),
    *corrupt_mid,
    json.dumps(rec2, ensure_ascii=False).encode("utf-8"),
  ]
  payload = b"\n".join(raw_lines) + (b"\n" if trailing_nl else b"")

  with tempfile.TemporaryDirectory() as td:
    path = Path(td) / "corrupt.jsonl"
    path.write_bytes(payload)

    _, _, recs_full = ccsi.read_jsonl_records(str(path))
    recs_load = list(ccsi.load_lines(str(path)))
    with mock.patch.object(ccsi, "CC_STREAM_CHUNK_BYTES", chunk_bytes):
      evs_fast = list(ccsi.events_cc(str(path)))
    evs_ref = list(ccsi.events_cc(str(path), records=recs_load))

    assert recs_full == [rec1, rec2]
    assert recs_load == [rec1, rec2]
    assert evs_fast == evs_ref
    assert [e["text"] for e in evs_fast] == [prefix_text, suffix_text]


def _cc_record_strategy():
  role = st.sampled_from(["user", "assistant"])
  content_shape = st.one_of(
    st.text(alphabet="abcde記憶 ", min_size=0, max_size=20),
    st.lists(
      st.one_of(
        st.fixed_dictionaries({
          "type": st.just("text"),
          "text": st.text(alphabet="abcde測試 ", min_size=0, max_size=15),
        }),
        st.fixed_dictionaries({
          "type": st.just("tool_use"),
          "id": st.just("t1"),
          "name": st.sampled_from(["Bash", "Edit", "Agent", "Skill"]),
          "input": st.fixed_dictionaries({"command": st.text(alphabet="abcde ", min_size=0, max_size=12)}),
        }),
        st.fixed_dictionaries({
          "type": st.just("tool_result"),
          "content": st.text(alphabet="abcde ", min_size=0, max_size=12),
        }),
      ),
      min_size=0,
      max_size=3,
    ),
    st.none(),
    st.integers(min_value=0, max_value=99),
    st.fixed_dictionaries({"k": st.just("v")}),
  )
  return st.fixed_dictionaries({
    "type": st.sampled_from(["user", "assistant", "progress", None]),
    "timestamp": st.sampled_from(["2026-11-20T00:00:00Z", "2026-11-26T00:00:00Z", ""]),
    "isMeta": st.booleans(),
    "isCompactSummary": st.booleans(),
    "task_origin": st.booleans(),
    "dup_message_str": st.booleans(),
    "role": role,
    "omit_role": st.booleans(),
    "content": content_shape,
    "shuffle_keys": st.booleans(),
    "escape_keys": st.booleans(),
    "compact": st.booleans(),
    "queued_from": st.sampled_from([None, None, None, "human", "peer"]),
  })


def _serialize_cc_spec(spec):
  msg = {}
  if not spec["omit_role"]:
    msg["role"] = spec["role"]
  msg["content"] = spec["content"]
  if spec["shuffle_keys"] and len(msg) == 2:
    msg = {"content": msg["content"], "role": msg["role"]}

  obj = {}
  if spec["dup_message_str"]:
    obj["note"] = '"message":{"role":"user","content":[]}'
  if spec["type"] is not None:
    obj["type"] = spec["type"]
  obj["timestamp"] = spec["timestamp"]
  if spec["isMeta"]:
    obj["isMeta"] = True
  if spec["isCompactSummary"]:
    obj["isCompactSummary"] = True
  if spec["task_origin"]:
    obj["origin"] = {"kind": "task-notification"}
  if spec["queued_from"]:
    # A prompt typed while the agent is busy: no "message" key at all.
    obj["type"] = "attachment"
    obj["attachment"] = {"type": "queued_command", "commandMode": "prompt", "prompt": spec["content"],
                         "origin": {"kind": spec["queued_from"]}}
  else:
    obj["message"] = msg

  if spec["shuffle_keys"]:
    keys = list(obj.keys())
    keys.reverse()
    obj = {k: obj[k] for k in keys}

  seps = (",", ":") if spec["compact"] else (", ", ": ")
  raw = json.dumps(obj, ensure_ascii=False, separators=seps)
  if spec["escape_keys"]:
    raw = raw.replace('"message"', '"\\u006dessage"', 1).replace('"user"', '"\\u0075ser"', 1)
    raw = raw.replace('"queued_command"', '"queued\\u005fcommand"', 1)
  return raw


@settings(max_examples=60, deadline=None, database=None)
@given(
  specs=st.lists(_cc_record_strategy(), min_size=1, max_size=8),
  kinds=st.sampled_from([None, {"text"}, {"tool_call"}, {"tool_result"}, {"text", "tool_call"}]),
  roles=st.sampled_from([None, {"user"}, {"assistant"}, {"system"}, {"user", "assistant"}]),
  tool_only=st.booleans(),
  since=st.sampled_from(["", "2026-11-25"]),
  trailing_nl=st.booleans(),
  chunk_bytes=st.sampled_from([64, 256, 1024 * 1024]),
)
def test_iter_cc_lines_parity_with_load_lines(
  specs, kinds, roles, tool_only, since, trailing_nl, chunk_bytes
):
  """Contract: test_ccsi.py:1773-1821, ccsi:436-605 — fast-path events_cc
  (using _iter_cc_lines) must match full-path events_cc(records=load_lines(...))
  across key orderings, Unicode escapes, content shapes, and filter combos."""
  ccsi = _get_ccsi()
  # tool_only is only set by cmd_events when kinds == {"tool_call"} or --tool is given
  effective_kinds = {"tool_call"} if tool_only else kinds
  lines = [_serialize_cc_spec(s) for s in specs]
  payload = "\n".join(lines) + ("\n" if trailing_nl else "")

  with tempfile.TemporaryDirectory() as td:
    path = Path(td) / "parity.jsonl"
    path.write_text(payload, encoding="utf-8")

    ref = list(ccsi.events_cc(
      str(path),
      records=ccsi.load_lines(str(path), tool_only=tool_only),
      since=since,
      tool_only=tool_only,
      kinds=effective_kinds,
      roles=roles,
    ))
    with mock.patch.object(ccsi, "CC_STREAM_CHUNK_BYTES", chunk_bytes):
      got = list(ccsi.events_cc(
        str(path),
        since=since,
        tool_only=tool_only,
        kinds=effective_kinds,
        roles=roles,
      ))
    assert got == ref


@settings(max_examples=30, deadline=None, database=None)
@given(
  extra_digits=st.integers(min_value=1, max_value=200),
  digit=st.sampled_from(["1", "5", "9"]),
  include_message_key=st.booleans(),
)
def test_oversized_integer_line_skipped_by_jsonl_readers(
  extra_digits, digit, include_message_key
):
  """Contract: test_ccsi.py:1211-1240, ccsi:265-270 — pathological JSONL lines
  exceeding sys.get_int_max_str_digits() raise a non-JSONDecodeError ValueError
  and must be skipped by parse_json_object, read_jsonl_records, and load_lines
  without blocking valid records before and after them."""
  ccsi = _get_ccsi()
  limit = sys.get_int_max_str_digits()
  huge_int = digit * (limit + extra_digits)

  if include_message_key:
    bad_line = f'{{"type":"user","timestamp":"2026-11-26T00:00:01Z","message":{{"role":"user","content":"bad"}},"n":{huge_int}}}'
  else:
    bad_line = f'{{"type":"progress","n":{huge_int}}}'

  rec1 = {
    "type": "user",
    "timestamp": "2026-11-26T00:00:00Z",
    "message": {"role": "user", "content": "validbefore"},
  }
  rec2 = {
    "type": "assistant",
    "timestamp": "2026-11-26T00:00:02Z",
    "message": {"role": "assistant", "content": "validafter"},
  }
  payload = json.dumps(rec1) + "\n" + bad_line + "\n" + json.dumps(rec2) + "\n"

  with tempfile.TemporaryDirectory() as td:
    path = Path(td) / "huge_int.jsonl"
    path.write_text(payload, encoding="utf-8")

    _, _, recs = ccsi.read_jsonl_records(str(path))
    assert recs == [rec1, rec2]
    assert list(ccsi.load_lines(str(path))) == [rec1, rec2]


@settings(max_examples=30, deadline=None, database=None)
@given(
  extra_digits=st.integers(min_value=1, max_value=200),
  digit=st.sampled_from(["1", "5", "9"]),
)
def test_oversized_integer_line_skipped_by_cc_fastpath(extra_digits, digit):
  """Contract: test_ccsi.py:1211-1240, 1773-1821, ccsi:553-560 — _iter_cc_lines
  calls json.loads directly and must skip pathological lines exceeding
  sys.get_int_max_str_digits() without crashing or dropping valid events."""
  ccsi = _get_ccsi()
  limit = sys.get_int_max_str_digits()
  huge_int = digit * (limit + extra_digits)
  bad_line = f'{{"type":"user","timestamp":"2026-11-26T00:00:01Z","message":{{"role":"user","content":"bad"}},"n":{huge_int}}}'

  rec1 = {
    "type": "user",
    "timestamp": "2026-11-26T00:00:00Z",
    "message": {"role": "user", "content": "validbefore"},
  }
  rec2 = {
    "type": "assistant",
    "timestamp": "2026-11-26T00:00:02Z",
    "message": {"role": "assistant", "content": "validafter"},
  }
  payload = json.dumps(rec1) + "\n" + bad_line + "\n" + json.dumps(rec2) + "\n"

  with tempfile.TemporaryDirectory() as td:
    path = Path(td) / "huge_int_cc.jsonl"
    path.write_text(payload, encoding="utf-8")

    evs = list(ccsi.events_cc(str(path)))
    assert [e["text"] for e in evs] == ["validbefore", "validafter"]


@settings(max_examples=30, deadline=None, database=None)
@given(
  surrogate_cp=st.integers(min_value=0xD800, max_value=0xDFFF),
  vendor=st.sampled_from(["cc", "codex", "pi"]),
)
def test_lone_surrogate_json_escape_does_not_crash_emit_events_files(surrogate_cp, vendor):
  """Contract: test_ccsi.py:1211-1240, ccsi:2369-2398 — JS/Node transcripts can
  contain valid JSON lone UTF-16 surrogate escapes (e.g. \\ud83d from UTF-16
  slicing of emoji). _emit_events_files must not crash with UnicodeEncodeError
  and must preserve valid events before and after."""
  ccsi = _get_ccsi()
  esc = f"\\u{surrogate_cp:04x}"

  if vendor == "cc":
    before = json.dumps({"type": "user", "timestamp": "2026-11-26T00:00:00Z", "message": {"role": "user", "content": "validbefore"}})
    mid = f'{{"type":"user","timestamp":"2026-11-26T00:00:01Z","message":{{"role":"user","content":"cut {esc} end"}}}}'
    after = json.dumps({"type": "assistant", "timestamp": "2026-11-26T00:00:02Z", "message": {"role": "assistant", "content": "validafter"}})
  elif vendor == "codex":
    before = json.dumps({"type": "response_item", "timestamp": "2026-11-26T00:00:00Z", "payload": {"type": "message", "role": "user", "content": "validbefore"}})
    mid = f'{{"type":"response_item","timestamp":"2026-11-26T00:00:01Z","payload":{{"type":"message","role":"user","content":"cut {esc} end"}}}}'
    after = json.dumps({"type": "response_item", "timestamp": "2026-11-26T00:00:02Z", "payload": {"type": "message", "role": "assistant", "content": "validafter"}})
  else:
    before = json.dumps({"type": "message", "timestamp": "2026-11-26T00:00:00Z", "message": {"role": "user", "content": "validbefore"}})
    mid = f'{{"type":"message","timestamp":"2026-11-26T00:00:01Z","message":{{"role":"user","content":"cut {esc} end"}}}}'
    after = json.dumps({"type": "message", "timestamp": "2026-11-26T00:00:02Z", "message": {"role": "assistant", "content": "validafter"}})

  with tempfile.TemporaryDirectory() as td:
    fpath = Path(td) / "surrogate.jsonl"
    fpath.write_text(f"{before}\n{mid}\n{after}\n", encoding="utf-8")
    out_chunks = []
    ccsi._emit_events_files(
      [(vendor, str(fpath), fpath.stat().st_size)],
      out_chunks.append,
      "", None, None, False, None,
    )
    emitted = [json.loads(line) for line in b"".join(out_chunks).decode("utf-8").splitlines() if line.strip()]
    texts = [e["text"] for e in emitted]
    assert "validbefore" in texts and "validafter" in texts

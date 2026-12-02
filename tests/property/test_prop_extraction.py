"""Property tests for event extraction, metadata propagation, and FTS row projection."""

import importlib.machinery
import importlib.util
import os
import tempfile
from pathlib import Path

from hypothesis import given, settings, strategies as st

_REPO_ROOT = Path(__file__).resolve().parents[2]
_CCSI_PATH = _REPO_ROOT / "ccsi"
_CCSI_MOD = None
_CCSI_TMP = None


def _get_ccsi():
  global _CCSI_MOD, _CCSI_TMP
  if _CCSI_MOD is not None:
    return _CCSI_MOD
  _CCSI_TMP = tempfile.TemporaryDirectory(prefix="ccsi_prop_ex_")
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
    loader = importlib.machinery.SourceFileLoader("ccsi_prop_extraction", str(_CCSI_PATH))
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


_IDENT = st.text(alphabet="abcdefghijklmnopqrstuvwxyz0123456789_-", min_size=1, max_size=12)
_TEXT_WORD = st.text(alphabet="abcdefghijklmnopqrstuvwxyz0123456789記憶測試 ", min_size=1, max_size=24).filter(lambda s: bool(s.strip()))


@settings(max_examples=60, deadline=None, database=None)
@given(
  steps=st.lists(
    st.one_of(
      st.tuples(st.just("turn_context"), _IDENT, st.sampled_from(["low", "medium", "high", "max", ""])),
      st.tuples(st.just("msg"), _TEXT_WORD),
    ),
    min_size=1,
    max_size=12,
  ),
  pi_steps=st.lists(
    st.one_of(
      st.tuples(st.just("model_change"), _IDENT, _IDENT),
      st.tuples(st.just("msg"), _TEXT_WORD),
    ),
    min_size=1,
    max_size=12,
  ),
)
def test_codex_and_pi_metadata_carries_forward_without_backfilling(steps, pi_steps):
  """Contract: README.md:65, test_ccsi.py:517-519, 706-725 — Codex turn_context
  (model, effort) and Pi model_change carry forward to subsequent events without
  retroactively modifying earlier events."""
  ccsi = _get_ccsi()

  # Codex sequence
  codex_recs = []
  expected_codex_models = []
  expected_codex_efforts = []
  cur_model, cur_effort = "", ""
  for i, step in enumerate(steps):
    ts = f"2026-11-26T00:00:{i:02d}Z"
    if step[0] == "turn_context":
      _, m, eff = step
      codex_recs.append({"type": "turn_context", "timestamp": ts, "payload": {"model": m, "effort": eff}})
      cur_model = m or cur_model
      cur_effort = eff or cur_effort
    else:
      _, txt = step
      codex_recs.append({
        "type": "response_item",
        "timestamp": ts,
        "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": txt}]},
      })
      expected_codex_models.append(cur_model)
      expected_codex_efforts.append(cur_effort)

  codex_evs = [
    ev for ev in ccsi.events_codex("/tmp/codex.jsonl", records=codex_recs)
    if ev["kind"] == "text"
  ]
  assert [ev["model"] for ev in codex_evs] == expected_codex_models
  assert [ev["effort"] for ev in codex_evs] == expected_codex_efforts

  # Pi sequence
  pi_recs = []
  expected_pi_models = []
  cur_pi_model = ""
  for i, step in enumerate(pi_steps):
    ts = f"2026-11-26T00:00:{i:02d}Z"
    if step[0] == "model_change":
      _, prov, mid = step
      pi_recs.append({"type": "model_change", "timestamp": ts, "provider": prov, "modelId": mid})
      cur_pi_model = f"{prov}/{mid}".strip("/")
    else:
      _, txt = step
      pi_recs.append({
        "type": "message",
        "timestamp": ts,
        "message": {"role": "user", "content": [{"type": "text", "text": txt}]},
      })
      expected_pi_models.append(cur_pi_model)

  pi_evs = [
    ev for ev in ccsi.events_pi("/tmp/pi.jsonl", records=pi_recs)
    if ev["kind"] == "text"
  ]
  assert [ev["model"] for ev in pi_evs] == expected_pi_models


@settings(max_examples=50, deadline=None, database=None)
@given(
  vendor=st.sampled_from(["cc", "codex", "pi"]),
  text_len=st.integers(min_value=1, max_value=9500),
  tool_len=st.integers(min_value=1, max_value=3000),
  result_marker=st.text(alphabet="abcdefghij", min_size=6, max_size=12),
)
def test_extract_rows_length_bounds_and_excludes_tool_results(vendor, text_len, tool_len, result_marker):
  """Contract: README.md:19, 65, 114 — conversation text rows cap at 8,000 chars,
  tool call summaries cap at 2,000 chars, events cap text at 8,000 chars, and
  tool_result outputs are excluded from indexed rows."""
  ccsi = _get_ccsi()
  long_msg = "m" * text_len
  long_cmd = "c" * tool_len
  secret_result = f"UNINDEXED_RESULT_{result_marker}"

  if vendor == "cc":
    records = [
      {"type": "user", "timestamp": "2026-11-26T00:00:00Z", "message": {"role": "user", "content": long_msg}},
      {"type": "assistant", "timestamp": "2026-11-26T00:00:01Z", "message": {
        "role": "assistant",
        "content": [
          {"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": long_cmd}},
          {"type": "tool_result", "content": secret_result},
        ],
      }},
    ]
  elif vendor == "codex":
    records = [
      {"type": "session_meta", "timestamp": "2026-11-26T00:00:00Z", "payload": {"id": "s1", "cwd": "/tmp"}},
      {"type": "turn_context", "timestamp": "2026-11-26T00:00:00Z", "payload": {"model": "m1"}},
      {"type": "response_item", "timestamp": "2026-11-26T00:00:01Z", "payload": {"type": "message", "role": "user", "content": long_msg}},
      {"type": "response_item", "timestamp": "2026-11-26T00:00:02Z", "payload": {"type": "function_call", "name": "Bash", "arguments": long_cmd}},
      {"type": "response_item", "timestamp": "2026-11-26T00:00:03Z", "payload": {"type": "function_call_output", "output": secret_result}},
    ]
  else:
    records = [
      {"type": "session", "timestamp": "2026-11-26T00:00:00Z", "id": "p1", "cwd": "/tmp"},
      {"type": "message", "timestamp": "2026-11-26T00:00:01Z", "message": {"role": "user", "content": [{"type": "text", "text": long_msg}]}},
      {"type": "message", "timestamp": "2026-11-26T00:00:02Z", "message": {"role": "assistant", "content": [{"type": "toolCall", "name": "Bash", "arguments": {"command": long_cmd}}]}},
      {"type": "message", "timestamp": "2026-11-26T00:00:03Z", "message": {"role": "toolResult", "toolName": "Bash", "content": [{"type": "text", "text": secret_result}]}},
    ]

  evs = list(ccsi.events_for(vendor, "/tmp/sess.jsonl", records=records))
  assert all(len(ev["text"]) <= 8000 for ev in evs)

  rows = ccsi.extract_rows("/tmp/sess.jsonl", vendor=vendor, records=records)
  assert len(rows) == 2
  assert len(rows[0][0]) == min(text_len, 8000)
  assert len(rows[1][0]) <= 2000
  assert rows[1][0].startswith("[Bash] ")
  assert all(secret_result not in r[0] for r in rows)


@settings(max_examples=60, deadline=None, database=None)
@given(
  cmd=st.text(alphabet="abcdefghijklmnopqrstuvwxyz-_", min_size=1, max_size=12),
  arg=st.text(alphabet="abcdefghijklmnopqrstuvwxyz0123456789/_- ", min_size=0, max_size=20),
  summary=st.text(alphabet="abcdefghijklmnopqrstuvwxyz記憶 ", min_size=1, max_size=20).filter(lambda s: bool(s.strip())),
  result=st.text(alphabet="abcdefghijklmnopqrstuvwxyz測試 ", min_size=1, max_size=20).filter(lambda s: bool(s.strip())),
  noise_tag=st.sampled_from(["system-reminder", "local-command-caveat", "local-command-stdout"]),
)
def test_normalize_fts_text_envelope_and_noise_contracts(cmd, arg, summary, result, noise_tag):
  """Contract: README.md:19, test_ccsi.py:675-705, ccsi:364-381 — command
  envelopes condense to '/cmd args', task notifications keep summary and result,
  skill dumps and pure noise return empty, and normalization is idempotent on
  normalized envelopes."""
  ccsi = _get_ccsi()

  cmd_env = f"<command-message>{cmd}</command-message>\n<command-name>/{cmd}</command-name>\n<command-args>{arg}</command-args>\nBase directory for this skill: /tmp\n# Huge body"
  norm_cmd = ccsi.normalize_fts_text(cmd_env)
  assert norm_cmd == f"/{cmd} {arg.strip()}".strip()
  assert ccsi.normalize_fts_text(norm_cmd) == norm_cmd

  task_env = f"<task-notification><summary>{summary}</summary><result>{result}</result></task-notification>"
  norm_task = ccsi.normalize_fts_text(task_env)
  assert norm_task == f"[task-notification] {summary.strip()} — {result.strip()}"
  assert ccsi.normalize_fts_text(norm_task) == norm_task

  assert ccsi.normalize_fts_text(f"Base directory for this skill: /tmp\n{summary}") == ""
  assert ccsi.normalize_fts_text(f"<{noise_tag}>{summary}</{noise_tag}>") == ""


@settings(max_examples=50, deadline=None, database=None)
@given(
  tool_name=_IDENT,
)
def test_pi_empty_tool_call_arguments_skipped_like_cc(tool_name):
  """Contract: README.md:19 ('skips tool calls without searchable text'),
  test_ccsi.py:691, 703 (TaskList with input={} must not be indexed),
  ccsi:347-349, 708-716 — Pi toolCall with empty dict arguments={} has no
  searchable text and should be skipped by extract_rows just like CC."""
  ccsi = _get_ccsi()

  cc_rec = [{
    "type": "assistant",
    "timestamp": "2026-11-26T00:00:00Z",
    "message": {
      "role": "assistant",
      "content": [{"type": "tool_use", "id": "u1", "name": tool_name, "input": {}}],
    },
  }]
  pi_rec = [{
    "type": "message",
    "timestamp": "2026-11-26T00:00:00Z",
    "message": {
      "role": "assistant",
      "content": [{"type": "toolCall", "id": "c1", "name": tool_name, "arguments": {}}],
    },
  }]

  cc_rows = ccsi.extract_rows("/tmp/cc.jsonl", vendor="cc", records=cc_rec)
  pi_rows = ccsi.extract_rows("/tmp/pi.jsonl", vendor="pi", records=pi_rec)
  assert cc_rows == []
  assert pi_rows == [], f"Expected Pi toolCall with empty arguments={{}} to be skipped, got {pi_rows!r}"


@settings(max_examples=50, deadline=None, database=None)
@given(
  tool_name=_IDENT,
  call_type=st.sampled_from(["function_call", "custom_tool_call"]),
  explicit_none=st.booleans(),
)
def test_codex_missing_tool_arguments_skipped_and_not_literal_null(tool_name, call_type, explicit_none):
  """Contract: README.md:19 ('skips tool calls without searchable text'),
  ccsi:339-340 (as_text(None) == ''), ccsi:642-662 — Codex tool calls with
  missing or None arguments/input must emit empty text and be skipped by
  extract_rows rather than indexing literal '[tool] null'."""
  ccsi = _get_ccsi()
  payload = {"type": call_type, "name": tool_name}
  if explicit_none:
    key = "arguments" if call_type == "function_call" else "input"
    payload[key] = None
  rec = [{"type": "response_item", "timestamp": "2026-11-26T00:00:00Z", "payload": payload}]

  evs = list(ccsi.events_codex("/tmp/codex.jsonl", records=rec))
  rows = ccsi.extract_rows("/tmp/codex.jsonl", vendor="codex", records=rec)
  assert len(evs) == 1
  assert evs[0]["text"] == "", f"Expected empty text for missing/None Codex tool args, got {evs[0]['text']!r}"
  assert rows == [], f"Expected Codex tool call without arguments to be skipped, got {rows!r}"


@settings(max_examples=15, deadline=None, database=None)
@given(
  depth=st.integers(min_value=10500, max_value=12000),
  call_type=st.sampled_from(["function_call", "custom_tool_call"]),
  tool_name=_IDENT,
)
def test_codex_deeply_nested_arguments_string_does_not_crash(depth, call_type, tool_name):
  """Contract: test_ccsi.py:1211-1232, ccsi:268, 646-649 — deeply nested JSON
  inside a valid Codex function_call/custom_tool_call arguments string must not
  crash events_codex or extract_rows with an unhandled RecursionError."""
  ccsi = _get_ccsi()
  nested = ("[" * depth) + ("]" * depth)
  key = "arguments" if call_type == "function_call" else "input"
  records = [
    {"type": "response_item", "timestamp": "2026-11-26T00:00:00Z", "payload": {"type": "message", "role": "user", "content": "before"}},
    {"type": "response_item", "timestamp": "2026-11-26T00:00:01Z", "payload": {"type": call_type, "name": tool_name, key: nested}},
    {"type": "response_item", "timestamp": "2026-11-26T00:00:02Z", "payload": {"type": "message", "role": "assistant", "content": "after"}},
  ]

  evs = list(ccsi.events_codex("/tmp/codex.jsonl", records=records))
  assert [e["text"] for e in evs if e["kind"] == "text"] == ["before", "after"]
  rows = ccsi.extract_rows("/tmp/codex.jsonl", vendor="codex", records=records)
  assert any("before" in r[0] for r in rows)
  assert any("after" in r[0] for r in rows)


@settings(max_examples=60, deadline=None, database=None)
@given(
  tool_name=st.sampled_from(["Skill", "Grep", "Glob", "SendMessage", "Workflow", "CustomTool"]),
  prio_key=st.sampled_from(["command", "prompt", "query", "file_path", "notebook_path", "url"]),
  val=st.text(alphabet="abcdefghij0123/_- ", min_size=1, max_size=20),
  extra_val=st.text(alphabet="klmnopqrst", min_size=1, max_size=10),
)
def test_summarize_tool_input_priority_and_known_tools(tool_name, prio_key, val, extra_val):
  """Contract: README.md:19, test_ccsi.py:675-705, ccsi:347-361 —
  summarize_tool_input returns '' for empty/non-dict inputs, prioritizes
  standard searchable keys, and extracts known tool fields."""
  ccsi = _get_ccsi()
  assert ccsi.summarize_tool_input(tool_name, {}) == ""
  assert ccsi.summarize_tool_input(tool_name, None) == ""
  assert ccsi.summarize_tool_input(tool_name, "not-a-dict") == ""

  # Priority key always wins when present and truthy
  assert ccsi.summarize_tool_input(tool_name, {prio_key: val, "other": extra_val}) == val

  # Structured non-string priority value is JSON-serialized via as_text
  nested = {"k": extra_val}
  assert ccsi.summarize_tool_input(tool_name, {prio_key: nested}) == ccsi.as_text(nested)

  # Known tool-specific field extraction
  if tool_name == "Skill":
    assert ccsi.summarize_tool_input("Skill", {"skill": val, "args": extra_val}) == f"{val} {extra_val}".strip()
  elif tool_name in ("Grep", "Glob"):
    assert ccsi.summarize_tool_input(tool_name, {"pattern": val, "path": extra_val}) == f"{val} {extra_val}".strip()
  elif tool_name == "SendMessage":
    assert ccsi.summarize_tool_input("SendMessage", {"to": extra_val, "summary": val, "message": extra_val}) == f"{extra_val} {val} {extra_val}".strip()
  elif tool_name == "Workflow":
    assert ccsi.summarize_tool_input("Workflow", {"name": val, "script": extra_val}) == f"{val} {extra_val}".strip()
  else:
    assert ccsi.summarize_tool_input(tool_name, {"custom": extra_val}) == ccsi.as_text({"custom": extra_val})

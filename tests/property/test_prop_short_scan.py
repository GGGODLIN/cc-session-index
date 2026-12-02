"""Property tests for ccsi short-scan prefiltering, matching, snippets, and bounded recency scan."""

import argparse
import importlib.machinery
import importlib.util
import io
import json
import os
import sqlite3
import tempfile
from contextlib import closing, redirect_stdout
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
  _CCSI_TMP = tempfile.TemporaryDirectory(prefix="ccsi_prop_ss_")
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
    loader = importlib.machinery.SourceFileLoader("ccsi_prop_short_scan", str(_CCSI_PATH))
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


_SHORT_CHARS = "abcABC012%_!記憶衝突測試éÉ"
_NON_ASCII_SAFE = "記憶衝突測試假綠狀態éüñ日本語🚀🎯"


@settings(max_examples=80, deadline=None, database=None)
@given(
  text=st.text(alphabet=_SHORT_CHARS + " \0", min_size=0, max_size=40),
  tokens=st.lists(st.text(alphabet=_SHORT_CHARS, min_size=1, max_size=3), min_size=0, max_size=3),
)
def test_short_match_matches_sqlite_like_semantics(text, tokens):
  """Contract: ccsi:1619-1625 — short_match folds ASCII only, stops at embedded
  NUL, and matches SQLite LIKE ... ESCAPE '!'."""
  ccsi = _get_ccsi()
  got = ccsi.short_match(text, tokens)
  with closing(sqlite3.connect(":memory:")) as db:
    if not tokens:
      expected = True
    else:
      clauses = " AND ".join("? LIKE ? ESCAPE '!'" for _ in tokens)
      params = []
      for tok in tokens:
        params.extend([text, ccsi.escape_like(tok)])
      expected = bool(db.execute(f"SELECT ({clauses})", params).fetchone()[0])
  assert got == expected


@settings(max_examples=80, deadline=None, database=None)
@given(
  token=st.text(alphabet=_NON_ASCII_SAFE, min_size=1, max_size=4),
  escape_flags=st.lists(st.booleans(), min_size=4, max_size=4),
  upper_hex=st.booleans(),
)
def test_non_ascii_token_pattern_matches_utf8_and_json_escapes(token, escape_flags, upper_hex):
  """Contract: ccsi:2131-2140 — non_ascii_token_pattern matches any per-character
  mix of raw UTF-8 bytes and JSON \\uXXXX escapes (including surrogate pairs and
  case-insensitive hex digits)."""
  ccsi = _get_ccsi()
  pat = ccsi.non_ascii_token_pattern(token)
  assert pat is not None

  encoded_parts = []
  for ch, do_escape in zip(token, escape_flags):
    if do_escape:
      esc = json.dumps(ch, ensure_ascii=True)[1:-1]
      if upper_hex:
        esc = esc.replace("\\u", "\\u").upper().replace("\\U", "\\u")
      encoded_parts.append(esc.encode("ascii"))
    else:
      encoded_parts.append(ch.encode("utf-8"))
  payload = b'{"content":"prefix' + b"".join(encoded_parts) + b'suffix"}'
  assert pat.search(payload) is not None


@settings(max_examples=80, deadline=None, database=None)
@given(
  prefix=st.text(alphabet="xyz記憶測試 ", min_size=0, max_size=40),
  mid=st.text(alphabet="xyz記憶測試 ", min_size=0, max_size=20),
  suffix=st.text(alphabet="xyz記憶測試 ", min_size=0, max_size=40),
  tok1=st.text(alphabet="abAB記測", min_size=1, max_size=3),
  tok2=st.text(alphabet="bcBC測衝", min_size=1, max_size=3),
  radius=st.integers(min_value=5, max_value=60),
)
def test_short_snippet_for_span_invariants_and_text_recovery(prefix, mid, suffix, tok1, tok2, radius):
  """Contract: ccsi:2091-2124 — short_snippet_for merges overlapping/adjacent
  highlight spans, keeps markers balanced, and removing markers + ellipses
  recovers the exact selected substring of the original text."""
  ccsi = _get_ccsi()
  text = f"{prefix}{tok1}{mid}{tok2}{suffix}"
  tokens = [tok1, tok2]
  assert ccsi.short_match(text, tokens)
  snip = ccsi.short_snippet_for(text, tokens, radius=radius)
  assert snip is not None

  # Balanced, non-nested >>> ... <<< markers
  assert snip.count(">>>") == snip.count("<<<")
  assert snip.count(">>>") >= 1
  idx = 0
  while True:
    open_pos = snip.find(">>>", idx)
    if open_pos == -1:
      assert snip.find("<<<", idx) == -1
      break
    close_pos = snip.find("<<<", open_pos + 3)
    assert close_pos != -1
    assert snip.find(">>>", open_pos + 3, close_pos) == -1
    # Adjacent highlight spans must have been merged (no empty gap "<<<>>>")
    assert not snip[close_pos + 3:].startswith(">>>")
    idx = close_pos + 3

  # Strip ellipsis and markers to verify exact original substring recovery
  core = snip
  if core.startswith("…"):
    core = core[1:]
  if core.endswith("…"):
    core = core[:-1]
  recovered = core.replace(">>>", "").replace("<<<", "")
  assert recovered in text


@settings(max_examples=50, deadline=None, database=None)
@given(
  token=st.one_of(
    st.text(alphabet="記憶衝突測試🚀", min_size=2, max_size=2),
    st.text(alphabet="abAB01/\\", min_size=2, max_size=2),
    st.sampled_from(["[j", "q]", "a—", "—b"]),
  ),
  pad_len=st.integers(min_value=0, max_value=140),
  chunk_size=st.integers(min_value=32, max_value=128),
  ensure_ascii=st.booleans(),
  escape_slash=st.booleans(),
)
def test_prefilter_never_rejects_utf8_escaped_or_chunk_boundary_hits(
  token, pad_len, chunk_size, ensure_ascii, escape_slash
):
  """Contract: test_ccsi.py:1044-1098, 1429-1450, 1625-1740, ccsi:2143-2218 —
  when full decode + short_match matches a transcript, file_may_contain_tokens
  must return True across native UTF-8, JSON escapes, supplementary code points,
  synthesized tool/notification markers, and varying chunk boundaries."""
  ccsi = _get_ccsi()
  with tempfile.TemporaryDirectory() as td:
    path = Path(td) / "sess.jsonl"
    if token in ("[j", "q]"):
      rec = {
        "type": "assistant",
        "timestamp": "2026-11-26T00:00:00Z",
        "message": {
          "role": "assistant",
          "content": [{"type": "tool_use", "id": "t1", "name": "jq", "input": {"command": "x" * pad_len + "run"}}],
        },
      }
      raw_line = json.dumps(rec, ensure_ascii=ensure_ascii) + "\n"
    elif "—" in token:
      rec = {
        "type": "user",
        "timestamp": "2026-11-26T00:00:00Z",
        "message": {
          "role": "user",
          "content": f"<task-notification><summary>{'x' * pad_len}a</summary><result>b</result></task-notification>",
        },
      }
      raw_line = json.dumps(rec, ensure_ascii=ensure_ascii) + "\n"
    else:
      content = ("p" * pad_len) + token + "tail"
      rec = {
        "type": "user",
        "timestamp": "2026-11-26T00:00:00Z",
        "message": {"role": "user", "content": content},
      }
      raw_line = json.dumps(rec, ensure_ascii=ensure_ascii) + "\n"
      if escape_slash:
        raw_line = raw_line.replace("/", "\\/")
    path.write_text(raw_line, encoding="utf-8")
    st_info = path.stat()

    rows = ccsi.read_hit_rows(ccsi.extract_rows, str(path), "cc", st_info.st_size, st_info.st_ino)
    oracle_hit = any(ccsi.short_match(text, [token]) for text, _, _, _ in rows)
    if oracle_hit:
      tok_bytes = [token.translate(ccsi.SQLITE_LIKE_FOLD).encode("utf-8")]
      pat = ccsi.non_ascii_token_pattern(token)
      escaped_tok = (tok_bytes[0], pat) if pat is not None else None
      assert ccsi.file_may_contain_tokens(
        str(path), st_info.st_size, st_info.st_ino, tok_bytes,
        chunk_size=chunk_size, escaped_token=escaped_tok,
      )


@settings(max_examples=40, deadline=None, database=None)
@given(
  bad_bytes=st.sampled_from([b"\xff", b"\xfe", b"\x80", b"\xc0\xaf"]),
  neighbor=st.text(alphabet="abcdefghij0123456789", min_size=1, max_size=1),
  query_on_left=st.booleans(),
  chunk_size=st.integers(min_value=32, max_value=256),
)
def test_prefilter_never_rejects_invalid_utf8_replacement_char_hits(
  bad_bytes, neighbor, query_on_left, chunk_size
):
  """Contract: ccsi:329, 2127-2140, 2160-2216 — UTF-8 decoding with
  errors='replace' synthesizes U+FFFD from invalid UTF-8 bytes. ccsi:2132-2133
  explicitly notes U+FFFD is synthesized like em dash U+2014, so the byte
  prefilter must not reject a file when full decode + short_match hits."""
  ccsi = _get_ccsi()
  token = f"{neighbor}�" if query_on_left else f"�{neighbor}"
  assert ccsi.parse_short_scan_tokens(token) == [token]

  with tempfile.TemporaryDirectory() as td:
    path = Path(td) / "badutf8.jsonl"
    raw = (
      b'{"type":"user","timestamp":"2026-11-26T00:00:00Z","message":{"role":"user","content":"'
      + neighbor.encode("ascii")
      + bad_bytes
      + neighbor.encode("ascii")
      + b'"}}\n'
    )
    path.write_bytes(raw)
    st_info = path.stat()

    rows = ccsi.read_hit_rows(ccsi.extract_rows, str(path), "cc", st_info.st_size, st_info.st_ino)
    assert any(ccsi.short_match(text, [token]) for text, _, _, _ in rows)

    tok_bytes = [token.translate(ccsi.SQLITE_LIKE_FOLD).encode("utf-8")]
    pat = ccsi.non_ascii_token_pattern(token)
    escaped_tok = (tok_bytes[0], pat) if pat is not None else None
    may_contain = ccsi.file_may_contain_tokens(
      str(path), st_info.st_size, st_info.st_ino, tok_bytes,
      chunk_size=chunk_size, escaped_token=escaped_tok,
    )
    assert may_contain, (
      f"file_may_contain_tokens rejected file matching {token!r} (decoded from raw {bad_bytes!r})"
    )


@settings(max_examples=40, deadline=None, database=None)
@given(
  mantissa=st.integers(min_value=1, max_value=9),
  exponent=st.integers(min_value=5, max_value=9),
  query=st.sampled_from([".0", "00"]),
)
def test_prefilter_never_rejects_scientific_number_tool_input_hits(mantissa, exponent, query):
  """Contract: test_ccsi.py:525-554, 1044-1098, ccsi:336-344, 2143-2218 —
  structured JSON values in tool_use.input are rendered via as_text/json.dumps
  (e.g. 1e5 -> 100000.0). If full decode + short_match hits a short-scan token
  in that extracted text, file_may_contain_tokens must not reject the file."""
  ccsi = _get_ccsi()
  assert ccsi.parse_short_scan_tokens(query) == [query]

  with tempfile.TemporaryDirectory() as td:
    path = Path(td) / "sci.jsonl"
    raw = (
      '{"type":"assistant","timestamp":"2026-11-26T00:00:00Z",'
      '"message":{"role":"assistant","content":['
      f'{{"type":"tool_use","id":"t1","name":"Calc","input":{{"val":{mantissa}e{exponent}}}}}'
      ']}}\n'
    )
    path.write_text(raw, encoding="utf-8")
    st_info = path.stat()

    rows = ccsi.read_hit_rows(ccsi.extract_rows, str(path), "cc", st_info.st_size, st_info.st_ino)
    assert any(ccsi.short_match(text, [query]) for text, _, _, _ in rows)

    tok_bytes = [query.translate(ccsi.SQLITE_LIKE_FOLD).encode("utf-8")]
    may_contain = ccsi.file_may_contain_tokens(
      str(path), st_info.st_size, st_info.st_ino, tok_bytes, escaped_token=None,
    )
    assert may_contain, (
      f"file_may_contain_tokens rejected file whose extracted text {rows[0][0]!r} matches {query!r}"
    )


@settings(max_examples=30, deadline=None, database=None)
@given(
  file_specs=st.lists(
    st.tuples(
      st.lists(st.booleans(), min_size=1, max_size=3),  # whether each row contains target
      st.booleans(),  # ensure_ascii
    ),
    min_size=1,
    max_size=6,
  ),
  scan_limit=st.integers(min_value=0, max_value=6),
  k=st.integers(min_value=0, max_value=8),
)
def test_short_scan_recency_order_scan_limit_and_k_bound(file_specs, scan_limit, k):
  """Contract: test_ccsi.py:1044-1098, ccsi:2244-2291 — search_short_scan_contentless
  scans the scan_limit most-recent files (by mtime DESC), emits hits from each
  file in reverse ordinal order, and stops at k hits."""
  ccsi = _get_ccsi()
  tokens = ["記憶", "衝突"]
  with tempfile.TemporaryDirectory() as td:
    root = Path(td) / "projects"
    proj = root / "p"
    proj.mkdir(parents=True)
    files_info = []
    base_mtime = 1700000000
    for idx, (row_flags, ensure_ascii) in enumerate(file_specs):
      fpath = proj / f"s{idx:02d}.jsonl"
      lines = []
      for r_idx, has_hit in enumerate(row_flags):
        content = f"msg-{idx}-{r_idx} 記憶 與 衝突" if has_hit else f"msg-{idx}-{r_idx} unrelated"
        lines.append(
          json.dumps(
            {
              "type": "user",
              "timestamp": f"2026-11-26T00:{idx:02d}:{r_idx:02d}Z",
              "message": {"role": "user", "content": content},
            },
            ensure_ascii=ensure_ascii,
          ) + "\n"
        )
      fpath.write_text("".join(lines), encoding="utf-8")
      mt = base_mtime + idx * 10
      os.utime(fpath, (mt, mt))
      files_info.append((mt, str(fpath)))

    with (
      mock.patch.object(ccsi, "ROOTS", (("cc", str(root)),)),
      mock.patch.object(ccsi, "ROOT", str(root)),
      closing(sqlite3.connect(":memory:")) as db,
    ):
      ccsi.initialize_index(db)
      ccsi.update_index(db, {"cc"})

      # Reference oracle without prefilter
      ordered = sorted(files_info, key=lambda x: x[0], reverse=True)
      if scan_limit > 0:
        ordered = ordered[:scan_limit]
      expected_headers = []
      if k > 0:
        for _, fpath in ordered:
          rows = ccsi.extract_rows(fpath, vendor="cc")
          for text, _, ts, role in reversed(rows):
            if ccsi.short_match(text, tokens):
              rel = os.path.relpath(fpath, str(root))
              expected_headers.append(f"--- [cc] {rel}  {ts}  [{role}]")
              if len(expected_headers) == k:
                break
          if len(expected_headers) == k:
            break

      args = argparse.Namespace(k=k, vendor=None, exclude_session=[], context=0, scan_limit=scan_limit)
      buf = io.StringIO()
      with redirect_stdout(buf):
        found = ccsi.search_short_scan_contentless(db, ccsi.extract_rows, args, tokens)

      got_headers = [line for line in buf.getvalue().splitlines() if line.startswith("--- [")]
      assert found == len(expected_headers)
      assert got_headers == expected_headers

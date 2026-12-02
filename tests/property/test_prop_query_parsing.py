"""Property tests for ccsi search query parsing and literal FTS5 fallback."""

import importlib.machinery
import importlib.util
import os
import sqlite3
import tempfile
from contextlib import closing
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
  _CCSI_TMP = tempfile.TemporaryDirectory(prefix="ccsi_prop_qp_")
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
    loader = importlib.machinery.SourceFileLoader("ccsi_prop_query_parsing", str(_CCSI_PATH))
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


# Plain non-FTS alphabet: lowercase ASCII letters, digits, and CJK characters.
_PLAIN_ALPHA = "abcdefghijklmnopqrstuvwxyz0123456789"
_CJK_CHARS = "測試假綠狀態記憶衝突檢索文字路徑"
_SAFE_CHARS = _PLAIN_ALPHA + _CJK_CHARS

_LONG_PLAIN_TOKEN = st.text(alphabet=_SAFE_CHARS, min_size=3, max_size=10)
_SHORT_PLAIN_TOKEN = st.text(alphabet=_SAFE_CHARS, min_size=1, max_size=2)
_SHORT_2CHAR_TOKEN = st.text(alphabet=_SAFE_CHARS, min_size=2, max_size=2)
_LOWER_WORD = st.text(alphabet="abcdefghijklmnopqrstuvwxyz", min_size=3, max_size=8)
_SHORT_ASCII_OR_CJK = st.text(alphabet="abcdefghij狀態測試假綠", min_size=1, max_size=2)


@settings(max_examples=80, deadline=None, database=None)
@given(
  longs=st.lists(_LONG_PLAIN_TOKEN, min_size=1, max_size=4),
  shorts=st.lists(_SHORT_PLAIN_TOKEN, min_size=0, max_size=3),
  perm_seed=st.data(),
)
def test_plain_mixed_query_preserves_all_long_and_short_tokens(longs, shorts, perm_seed):
  """Contract: README.md:112, ccsi:1485-1511 — plain space-separated queries
  with >=1 long token pass all long tokens to FTS5 and keep every short token."""
  ccsi = _get_ccsi()
  tokens = perm_seed.draw(st.permutations(longs + shorts))
  query = " ".join(tokens)
  fts_query, short_tokens = ccsi.parse_search_query(query)
  expected_longs = [t for t in tokens if len(t) >= 3]
  expected_shorts = [t for t in tokens if len(t) < 3]
  assert fts_query == " ".join(expected_longs)
  assert short_tokens == expected_shorts


@settings(max_examples=80, deadline=None, database=None)
@given(
  shorts=st.lists(_SHORT_PLAIN_TOKEN, min_size=1, max_size=4),
  joiner=st.sampled_from([" ", " AND ", " OR ", " NOT "]),
)
def test_short_only_queries_always_rejected(shorts, joiner):
  """Contract: README.md:112 — queries with no >=3-char term must be rejected."""
  ccsi = _get_ccsi()
  query = joiner.join(shorts)
  fts_query, short_tokens = ccsi.parse_search_query(query)
  assert fts_query is None
  assert short_tokens == []


@settings(max_examples=80, deadline=None, database=None)
@given(
  short_op=_SHORT_ASCII_OR_CJK,
  long_op=_LOWER_WORD,
  template=st.sampled_from([
    "NEAR({s} {l})",
    "NEAR({s})",
    "text:{s}",
    "{l} NOT({s})",
    "{l} AND({s})",
    "{l} AND {s}",
    "{l} OR {s}",
    '"{s}" {l}',
  ]),
)
def test_fts_syntax_with_short_operand_always_rejected(short_op, long_op, template):
  """Contract: README.md:112, ccsi:2309 — queries that use FTS syntax with a
  <3-char operand must be rejected (parse_search_query returns (None, [])),
  because trigram FTS5 silently drops or ignores <3-char operands."""
  ccsi = _get_ccsi()
  query = template.format(s=short_op, l=long_op)
  fts_query, short_tokens = ccsi.parse_search_query(query)
  assert fts_query is None, f"Expected FTS syntax with short operand {short_op!r} in {query!r} to be rejected, got {(fts_query, short_tokens)!r}"
  assert short_tokens == []


@settings(max_examples=60, deadline=None, database=None)
@given(
  w1=st.text(alphabet="abcdefghij測試假綠", min_size=2, max_size=5),
  w2=st.text(alphabet="klmnopqrst狀態記憶", min_size=2, max_size=5),
  stem=st.text(alphabet="abcdefghij", min_size=3, max_size=6),
  ext=st.text(alphabet="klmnopqrst", min_size=2, max_size=4),
  punct=st.sampled_from([".", "-", "/"]),
)
def test_quoted_phrase_with_punctuated_token_matches_literally(w1, w2, stem, ext, punct):
  """Contract: README.md:57, test_ccsi.py:568-583, 1489-1498 — combining a valid
  quoted FTS5 phrase with a punctuated bare token must still match the same rows
  as explicitly quoting the punctuated token."""
  ccsi = _get_ccsi()
  phrase = f"{w1} {w2}"
  punct_tok = f"{stem}{punct}{ext}"
  doc = f"prefix {phrase} middle {punct_tok} suffix"
  query = f'"{phrase}" {punct_tok}'
  explicit_oracle_query = f'"{phrase}" "{punct_tok}"'

  fts_query, short_tokens = ccsi.parse_search_query(query)
  assert fts_query is not None
  assert short_tokens == []

  with closing(sqlite3.connect(":memory:")) as db:
    db.execute("CREATE VIRTUAL TABLE messages USING fts5(text, tokenize='trigram')")
    db.execute("INSERT INTO messages (rowid, text) VALUES (1, ?)", (doc,))

    oracle_rows = db.execute(
      "SELECT rowid FROM messages WHERE messages MATCH ?",
      (explicit_oracle_query,),
    ).fetchall()
    assert oracle_rows == [(1,)]

    cur, effective_q = ccsi.query_matches(
      db, "SELECT rowid FROM messages WHERE messages MATCH ?", fts_query, []
    )
    got_rows = cur.fetchall()
    assert got_rows == oracle_rows, (
      f"query_matches failed for {query!r} (rewritten to {effective_q!r}); "
      f"expected {oracle_rows!r}, got {got_rows!r}"
    )


@settings(max_examples=80, deadline=None, database=None)
@given(
  tokens=st.lists(_SHORT_2CHAR_TOKEN, min_size=1, max_size=4),
  one_chars=st.lists(st.text(alphabet=_SAFE_CHARS, min_size=1, max_size=1), min_size=0, max_size=2),
  fts_op=st.sampled_from(["AND", "OR", "NOT", '"', "*", "(", ")", "^", ":"]),
  data=st.data(),
)
def test_parse_short_scan_tokens_contract(tokens, one_chars, fts_op, data):
  """Contract: test_ccsi.py:1100-1113, ccsi:2082-2088 — parse_short_scan_tokens
  accepts plain queries with at least one >=2-char token, rejects all-1-char
  queries, and rejects FTS syntax."""
  ccsi = _get_ccsi()
  mixed = data.draw(st.permutations(tokens + one_chars))
  assert ccsi.parse_short_scan_tokens(" ".join(mixed)) == mixed

  if one_chars:
    assert ccsi.parse_short_scan_tokens(" ".join(one_chars)) is None

  if fts_op in ("AND", "OR", "NOT"):
    bad_q = f"{tokens[0]} {fts_op} {tokens[-1]}"
  else:
    bad_q = f"{tokens[0]}{fts_op}{tokens[-1]}"
  assert ccsi.parse_short_scan_tokens(bad_q) is None

"""Property tests for LIKE escaping, path_filters, and vendor root isolation."""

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
  _CCSI_TMP = tempfile.TemporaryDirectory(prefix="ccsi_prop_pf_")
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
    loader = importlib.machinery.SourceFileLoader("ccsi_prop_path_filters", str(_CCSI_PATH))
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


_LIKE_CHARS = "abc012%_!/-_記憶"


@settings(max_examples=80, deadline=None, database=None)
@given(
  haystack=st.text(alphabet=_LIKE_CHARS, min_size=0, max_size=30),
  needle=st.text(alphabet=_LIKE_CHARS, min_size=1, max_size=12),
)
def test_escape_like_and_prefix_literal_oracle(haystack, needle):
  """Contract: test_ccsi.py:1401-1427, ccsi:1477-1482 — escape_like and
  escape_like_prefix treat '%', '_', and '!' as literal characters rather than
  SQLite LIKE wildcards."""
  ccsi = _get_ccsi()
  with closing(sqlite3.connect(":memory:")) as db:
    sub_got = bool(db.execute("SELECT ? LIKE ? ESCAPE '!'", (haystack, ccsi.escape_like(needle))).fetchone()[0])
    pfx_got = bool(db.execute("SELECT ? LIKE ? ESCAPE '!'", (haystack, ccsi.escape_like_prefix(needle))).fetchone()[0])
  assert sub_got == (needle in haystack)
  assert pfx_got == haystack.startswith(needle)


@settings(max_examples=50, deadline=None, database=None)
@given(
  wildcard=st.sampled_from(["_", "%", "!", "_%", "!_"]),
  prefix_seg=st.text(alphabet="abcdefghij", min_size=1, max_size=5),
  suffix_seg=st.text(alphabet="abcdefghij", min_size=1, max_size=5),
  exclude_wc=st.sampled_from(["_", "%", "!"]),
)
def test_path_filters_wildcard_roots_and_exclude_session(wildcard, prefix_seg, suffix_seg, exclude_wc):
  """Contract: README.md:58-59, 113, test_ccsi.py:1401-1427, ccsi:1514-1524 —
  LIKE metacharacters in vendor roots and --exclude-session substrings must be
  matched literally, never expanding to sibling directories or sessions."""
  ccsi = _get_ccsi()
  real_root = f"/tmp/roots/{prefix_seg}{wildcard}{suffix_seg}/projects"
  decoy_root = f"/tmp/roots/{prefix_seg}{'X' * len(wildcard)}{suffix_seg}/projects"
  target_path = f"{real_root}/p/keep_{exclude_wc}_sess.jsonl"
  excluded_path = f"{real_root}/p/drop_{exclude_wc}_sess.jsonl"
  decoy_keep_path = f"{real_root}/p/drop_Z_sess.jsonl"
  other_vendor_path = f"{decoy_root}/p/keep_{exclude_wc}_sess.jsonl"

  args = argparse.Namespace(vendor=["cc"], exclude_session=[f"drop_{exclude_wc}_"])
  with mock.patch.object(ccsi, "ROOTS", (("cc", real_root),)):
    sql, params = ccsi.path_filters(args, "path")

  with closing(sqlite3.connect(":memory:")) as db:
    db.execute("CREATE TABLE t (path TEXT)")
    for p in (target_path, excluded_path, decoy_keep_path, other_vendor_path):
      db.execute("INSERT INTO t VALUES (?)", (p,))
    matched = {row[0] for row in db.execute("SELECT path FROM t WHERE 1=1" + sql, params)}

  assert matched == {target_path, decoy_keep_path}


@settings(max_examples=25, deadline=None, database=None)
@given(
  selected_vendors=st.lists(st.sampled_from(["cc", "codex", "pi"]), min_size=1, max_size=3, unique=True),
  exclude_idx=st.one_of(st.none(), st.integers(min_value=0, max_value=2)),
)
def test_query_contentless_hits_vendor_fast_path_matches_full_join(selected_vendors, exclude_idx):
  """Contract: ccsi:1980-2016 — query_contentless_hits's bounded path_id fast
  path (0 < len(pmap) <= 500) must return the exact same ranked rows as the
  unbounded JOIN query across any vendor and --exclude-session combination."""
  ccsi = _get_ccsi()
  with tempfile.TemporaryDirectory() as td:
    base = Path(td)
    roots = (
      ("cc", str(base / "v_cc" / "projects")),
      ("codex", str(base / "v_codex" / "sessions")),
      ("codex", str(base / "v_codex" / "archived_sessions")),
      ("pi", str(base / "v_pi" / "sessions")),
    )
    samples = [
      ("cc", Path(roots[0][1]) / "p" / "sess0.jsonl", {"type": "user", "timestamp": "2026-11-26T00:00:00Z", "message": {"role": "user", "content": "fastpathneedle cc zero"}}),
      ("codex", Path(roots[1][1]) / "p" / "sess1.jsonl", {"type": "response_item", "timestamp": "2026-11-26T00:00:01Z", "payload": {"type": "message", "role": "user", "content": "fastpathneedle codex one"}}),
      ("codex", Path(roots[2][1]) / "p" / "sess2.jsonl", {"type": "response_item", "timestamp": "2026-11-26T00:00:02Z", "payload": {"type": "message", "role": "user", "content": "fastpathneedle archived two"}}),
      ("pi", Path(roots[3][1]) / "p" / "sess2.jsonl", {"type": "message", "timestamp": "2026-11-26T00:00:03Z", "message": {"role": "user", "content": "fastpathneedle pi two"}}),
    ]
    for _, fp, rec in samples:
      fp.parent.mkdir(parents=True, exist_ok=True)
      fp.write_text(json.dumps(rec) + "\n", encoding="utf-8")

    with (
      mock.patch.object(ccsi, "ROOTS", roots),
      mock.patch.object(ccsi, "ROOT", roots[0][1]),
      closing(sqlite3.connect(":memory:")) as db,
    ):
      ccsi.initialize_index(db)
      ccsi.update_index(db, {"cc", "codex", "pi"})

      excludes = [f"sess{exclude_idx}"] if exclude_idx is not None else []
      args = argparse.Namespace(vendor=selected_vendors, exclude_session=excludes)

      fast_iter, _ = ccsi.query_contentless_hits(db, args, "fastpathneedle")
      fast_rows = list(fast_iter)

      # Reference full JOIN query without the path_id fast path
      filters, params = ccsi.path_filters(args, "paths.path")
      sql = (
        "SELECT paths.path_id, paths.path, paths.vendor, ordinal, ts, role, files.mtime, files.size, files.ino "
        "FROM messages JOIN message_refs ON mid = messages.rowid "
        "JOIN paths USING (path_id) JOIN files USING (path_id) "
        "WHERE messages MATCH ?" + filters + " ORDER BY rank"
      )
      ref_rows = db.execute(sql, ["fastpathneedle", *params]).fetchall()
      assert fast_rows == ref_rows

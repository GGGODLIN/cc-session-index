"""Property tests for incremental JSONL indexing, append boundary checks, and pruning."""

import importlib.machinery
import importlib.util
import json
import os
import sqlite3
import tempfile
from contextlib import closing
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
  _CCSI_TMP = tempfile.TemporaryDirectory(prefix="ccsi_prop_inc_")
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
    loader = importlib.machinery.SourceFileLoader("ccsi_prop_incremental", str(_CCSI_PATH))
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


def _make_record_bytes(vendor, idx, token, kind):
  ts = f"2026-11-26T00:00:{idx:02d}Z"
  if kind == "noise":
    return (json.dumps({"type": "progress", "step": idx}) + "\n").encode("utf-8")
  if kind == "corrupt":
    return b"{broken json line\n"
  if vendor == "cc":
    rec = {"type": "user", "timestamp": ts, "message": {"role": "user", "content": f"cc_{token}_{idx}"}}
  elif vendor == "codex":
    rec = {"type": "response_item", "timestamp": ts, "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": f"cx_{token}_{idx}"}]}}
  else:
    rec = {"type": "message", "timestamp": ts, "message": {"role": "user", "content": [{"type": "text", "text": f"pi_{token}_{idx}"}]}}
  return (json.dumps(rec, ensure_ascii=False) + "\n").encode("utf-8")


def _db_snapshot(db):
  refs = db.execute(
    "SELECT p.path, p.vendor, r.ordinal, r.ts, r.role "
    "FROM message_refs r JOIN paths p USING (path_id) "
    "ORDER BY p.path, r.ordinal"
  ).fetchall()
  files = db.execute(
    "SELECT p.path, f.rows, f.offset, f.size "
    "FROM files f JOIN paths p USING (path_id) "
    "ORDER BY p.path"
  ).fetchall()
  return refs, files


@settings(max_examples=40, deadline=None, database=None)
@given(
  vendor=st.sampled_from(["cc", "codex", "pi"]),
  line_specs=st.lists(
    st.tuples(
      st.sampled_from(["msg", "msg", "noise", "corrupt"]),
      st.text(alphabet="abcdefghij記憶", min_size=4, max_size=8),
    ),
    min_size=1,
    max_size=6,
  ),
  split_frac=st.floats(min_value=0.0, max_value=1.0),
  trailing_nl=st.booleans(),
)
def test_split_point_incremental_append_matches_full_rebuild(vendor, line_specs, split_frac, trailing_nl):
  """Contract: README.md:17, test_ccsi.py:614-639 — splitting any JSONL file at
  an arbitrary byte offset, indexing the prefix, then appending the tail and
  re-indexing must produce the exact same rows, ordinals, and FTS5 hits as a
  single-pass full rebuild."""
  ccsi = _get_ccsi()
  chunks = []
  msg_tokens = []
  for idx, (kind, tok) in enumerate(line_specs):
    chunks.append(_make_record_bytes(vendor, idx, tok, kind))
    if kind == "msg":
      msg_tokens.append(f"{tok}_{idx}")
  full_raw = b"".join(chunks)
  if not trailing_nl and full_raw.endswith(b"\n"):
    full_raw = full_raw[:-1]
  split_pos = int(len(full_raw) * split_frac)

  with tempfile.TemporaryDirectory() as td:
    root = Path(td) / vendor / "root"
    fpath = root / "probe" / "session.jsonl"
    fpath.parent.mkdir(parents=True)

    fpath.write_bytes(full_raw[:split_pos])
    t0 = 1700000100
    os.utime(fpath, (t0, t0))

    roots = ((vendor, str(root)),)

    with (
      mock.patch.object(ccsi, "ROOTS", roots),
      mock.patch.object(ccsi, "ROOT", str(root)),
      closing(sqlite3.connect(":memory:")) as inc_db,
      closing(sqlite3.connect(":memory:")) as full_db,
    ):
      ccsi.initialize_index(inc_db)
      ccsi.update_index(inc_db, {vendor})

      # Append the remaining bytes in-place (preserving inode) and bump mtime
      with open(fpath, "ab") as fh:
        fh.write(full_raw[split_pos:])
      os.utime(fpath, (t0 + 10, t0 + 10))
      ccsi.update_index(inc_db, {vendor})

      # Fresh full rebuild oracle on the completed file
      ccsi.initialize_index(full_db)
      ccsi.update_index(full_db, {vendor})

      assert _db_snapshot(inc_db) == _db_snapshot(full_db)
      for tok in msg_tokens:
        inc_cnt = inc_db.execute("SELECT count(*) FROM messages WHERE messages MATCH ?", (f'"{tok}"',)).fetchone()[0]
        full_cnt = full_db.execute("SELECT count(*) FROM messages WHERE messages MATCH ?", (f'"{tok}"',)).fetchone()[0]
        assert inc_cnt == full_cnt


@settings(max_examples=25, deadline=None, database=None)
@given(
  ops=st.lists(
    st.tuples(
      st.sampled_from(["create_or_append", "rewrite_new_ts", "delete"]),
      st.integers(min_value=0, max_value=2),  # file slot
      st.text(alphabet="abcdefghij", min_size=5, max_size=8),
    ),
    min_size=2,
    max_size=8,
  ),
)
def test_multi_step_index_append_delete_and_restore_state_machine(ops):
  """Contract: README.md:17, 115, test_ccsi.py:276-325, 435-465 — across a
  multi-step sequence of creates, appends, in-place rewrites (with new ts),
  and deletions, incremental update_index matches a fresh full rebuild."""
  ccsi = _get_ccsi()
  with tempfile.TemporaryDirectory() as td:
    root = Path(td) / "cc" / "projects"
    proj = root / "p"
    proj.mkdir(parents=True)
    all_tokens = set()
    cur_mtime = 1700000000

    with (
      mock.patch.object(ccsi, "ROOTS", (("cc", str(root)),)),
      mock.patch.object(ccsi, "ROOT", str(root)),
      closing(sqlite3.connect(":memory:")) as inc_db,
    ):
      ccsi.initialize_index(inc_db)
      for step_idx, (op, slot, tok) in enumerate(ops):
        cur_mtime += 5
        fpath = proj / f"slot{slot}.jsonl"
        unique_tok = f"tok{step_idx}{tok}"
        all_tokens.add(unique_tok)
        line = (
          json.dumps({
            "type": "user",
            "timestamp": f"2026-11-26T00:{step_idx // 60:02d}:{step_idx % 60:02d}Z",
            "message": {"role": "user", "content": f"body {unique_tok}"},
          }) + "\n"
        ).encode("utf-8")

        if op == "create_or_append":
          with open(fpath, "ab") as fh:
            fh.write(line)
          os.utime(fpath, (cur_mtime, cur_mtime))
        elif op == "rewrite_new_ts":
          fpath.write_bytes(line)
          os.utime(fpath, (cur_mtime, cur_mtime))
        elif op == "delete":
          fpath.unlink(missing_ok=True)

        ccsi.update_index(inc_db, {"cc"})

      with closing(sqlite3.connect(":memory:")) as full_db:
        ccsi.initialize_index(full_db)
        ccsi.update_index(full_db, {"cc"})

        assert _db_snapshot(inc_db) == _db_snapshot(full_db)
        for tok in all_tokens:
          inc_cnt = inc_db.execute("SELECT count(*) FROM messages WHERE messages MATCH ?", (tok,)).fetchone()[0]
          full_cnt = full_db.execute("SELECT count(*) FROM messages WHERE messages MATCH ?", (tok,)).fetchone()[0]
          assert inc_cnt == full_cnt


@settings(max_examples=30, deadline=None, database=None)
@given(
  surrogate_cp=st.integers(min_value=0xD800, max_value=0xDFFF),
  vendor=st.sampled_from(["cc", "codex", "pi"]),
)
def test_lone_surrogate_json_escape_does_not_crash_update_index(surrogate_cp, vendor):
  """Contract: test_ccsi.py:1211-1240, ccsi:1165-1167 — JS/Node transcripts can
  contain valid JSON lone UTF-16 surrogate escapes (e.g. \\ud83d from UTF-16
  slicing of emoji). update_index must not crash with UnicodeEncodeError when
  inserting into SQLite FTS5, and must preserve valid rows before and after."""
  ccsi = _get_ccsi()
  esc = f"\\u{surrogate_cp:04x}"

  if vendor == "cc":
    before = json.dumps({"type": "user", "timestamp": "2026-11-26T00:00:00Z", "message": {"role": "user", "content": "surr_before_needle"}})
    mid = f'{{"type":"user","timestamp":"2026-11-26T00:00:01Z","message":{{"role":"user","content":"cut {esc} end"}}}}'
    after = json.dumps({"type": "assistant", "timestamp": "2026-11-26T00:00:02Z", "message": {"role": "assistant", "content": "surr_after_needle"}})
  elif vendor == "codex":
    before = json.dumps({"type": "response_item", "timestamp": "2026-11-26T00:00:00Z", "payload": {"type": "message", "role": "user", "content": "surr_before_needle"}})
    mid = f'{{"type":"response_item","timestamp":"2026-11-26T00:00:01Z","payload":{{"type":"message","role":"user","content":"cut {esc} end"}}}}'
    after = json.dumps({"type": "response_item", "timestamp": "2026-11-26T00:00:02Z", "payload": {"type": "message", "role": "assistant", "content": "surr_after_needle"}})
  else:
    before = json.dumps({"type": "message", "timestamp": "2026-11-26T00:00:00Z", "message": {"role": "user", "content": "surr_before_needle"}})
    mid = f'{{"type":"message","timestamp":"2026-11-26T00:00:01Z","message":{{"role":"user","content":"cut {esc} end"}}}}'
    after = json.dumps({"type": "message", "timestamp": "2026-11-26T00:00:02Z", "message": {"role": "assistant", "content": "surr_after_needle"}})

  with tempfile.TemporaryDirectory() as td:
    root = Path(td) / vendor / "root"
    fpath = root / "p" / "surrogate.jsonl"
    fpath.parent.mkdir(parents=True)
    fpath.write_text(f"{before}\n{mid}\n{after}\n", encoding="utf-8")

    with (
      mock.patch.object(ccsi, "ROOTS", ((vendor, str(root)),)),
      mock.patch.object(ccsi, "ROOT", str(root)),
      closing(sqlite3.connect(":memory:")) as db,
    ):
      ccsi.initialize_index(db)
      ccsi.update_index(db, {vendor})
      assert db.execute("SELECT count(*) FROM messages WHERE messages MATCH 'surr_before_needle'").fetchone()[0] == 1
      assert db.execute("SELECT count(*) FROM messages WHERE messages MATCH 'surr_after_needle'").fetchone()[0] == 1


@settings(max_examples=25, deadline=None, database=None)
@given(
  cc_delete_mask=st.lists(st.booleans(), min_size=1, max_size=4),
  pi_delete_root=st.booleans(),
  scan_vendors=st.sampled_from([{"cc"}, {"pi"}, {"cc", "pi"}]),
)
def test_missing_root_retains_entries_while_deleted_files_prune_by_vendor(
  cc_delete_mask, pi_delete_root, scan_vendors
):
  """Contract: README.md:115, test_ccsi.py:276-325, ccsi:765-788 — incremental
  update_index prunes files confirmed deleted within the scanned vendor scope,
  retains unscanned vendors, and retains entries when an entire source root is
  missing."""
  ccsi = _get_ccsi()
  with tempfile.TemporaryDirectory() as td:
    cc_root = Path(td) / "cc" / "projects"
    pi_root = Path(td) / "pi" / "sessions"
    (cc_root / "p").mkdir(parents=True)
    (pi_root / "p").mkdir(parents=True)

    cc_files = []
    for i in range(len(cc_delete_mask)):
      fp = cc_root / "p" / f"c{i}.jsonl"
      fp.write_text(json.dumps({"type": "user", "timestamp": f"2026-11-26T00:00:{i:02d}Z", "message": {"role": "user", "content": f"ccfile{i}needle"}}) + "\n")
      cc_files.append(fp)

    pi_file = pi_root / "p" / "p0.jsonl"
    pi_file.write_text(json.dumps({"type": "message", "timestamp": "2026-11-26T00:01:00Z", "message": {"role": "user", "content": "pifile0needle"}}) + "\n")

    roots = (("cc", str(cc_root)), ("pi", str(pi_root)))
    with (
      mock.patch.object(ccsi, "ROOTS", roots),
      mock.patch.object(ccsi, "ROOT", str(cc_root)),
      closing(sqlite3.connect(":memory:")) as db,
    ):
      ccsi.initialize_index(db)
      ccsi.update_index(db, {"cc", "pi"})

      # Delete selected cc files
      for fp, do_del in zip(cc_files, cc_delete_mask):
        if do_del:
          fp.unlink()

      # Optionally move away the entire pi root
      moved_pi = pi_root.with_name("sessions-away")
      if pi_delete_root:
        pi_root.rename(moved_pi)
      else:
        pi_file.unlink()

      ccsi.update_index(db, scan_vendors)

      remaining_paths = {row[0] for row in db.execute("SELECT path FROM paths")}
      expected_paths = set()
      for fp, do_del in zip(cc_files, cc_delete_mask):
        if not do_del or "cc" not in scan_vendors:
          expected_paths.add(str(fp))
      # Pi file is retained if pi root is missing OR pi is not in scan_vendors
      if pi_delete_root or "pi" not in scan_vendors:
        expected_paths.add(str(pi_file))

      assert remaining_paths == expected_paths
      # FTS5 counts match surviving paths
      assert db.execute("SELECT count(*) FROM files").fetchone()[0] == len(expected_paths)
      assert db.execute("SELECT count(*) FROM message_refs").fetchone()[0] == len(expected_paths)

"""Shared core: job loading, guarded statements, the package writer, backup and verify.

It only reads the database. It writes files, never rows. The package, in <out>/<job folder>/:

  <ticket> - fix.sql         header, 0 PRE-CHECK (+ expect), numbered sections, V VERIFY (+ expect), U UNDO (commented)
  <ticket> - manifest.json   per row: key, before values, after values (read by the verify mode)
  <ticket> - report.md       counts, skipped rows and why, how to run
  <ticket> before fix.xlsx + "- restore.sql"   (backup mode)

A tool only writes build_plan(conn, job, max_rows) -> Plan.
"""
import datetime
import decimal
import json
import os
import re
import sys

from . import backup, db
from .sqltext import blank, is_select_only, literal, scan

OUT_ROOT = "sqlfix-out"
DEFAULT_MAX_ROWS = 5000
CHUNK = 500
IDENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
RAW_OK = re.compile(r"^(NOW|CURDATE|CURRENT_DATE|CURRENT_TIMESTAMP|UTC_TIMESTAMP)\(\)$", re.I)


# ---------------------------------------------------------------- job

def load_job(path, required=()):
	"""Reads a job JSON. Always needs ticket, folder (subfolder of the output folder) and description.
	Keys starting with '_' (for example '_comment') are notes and are ignored."""
	with open(path, encoding="utf-8") as fh:
		job = json.load(fh)
	missing = [k for k in ("ticket", "folder", "description") + tuple(required) if job.get(k) in (None, "", [], {})]
	if missing:
		sys.exit(f"Job {path}: missing {', '.join(missing)}")
	folder = str(job["folder"])
	# "/x" is not absolute for os.path.isabs on Windows since Python 3.13, but it still leaves the folder.
	if os.path.isabs(folder) or folder[0] in "/\\" or ":" in folder or ".." in re.split(r"[\\/]", folder):
		sys.exit(f"Job {path}: folder must be a plain subfolder name, got {folder!r}")
	if re.search(r'[<>:"/\\|?*\x00-\x1f]', str(job["ticket"])):
		sys.exit(f"Job {path}: ticket is used in file names, got {job['ticket']!r}")
	job["_path"] = path
	return job


def public_job(job):
	return {k: v for k, v in job.items() if not k.startswith("_")}


# ---------------------------------------------------------------- SQL pieces (pure, tested offline)

def ident(name):
	"""`name` after checking it is a plain identifier."""
	if not isinstance(name, str) or not IDENT.match(name):
		sys.exit(f"Not a plain column/table name: {name!r}")
	return f"`{name}`"


def is_raw(v):
	return isinstance(v, dict) and "raw" in v


def lit(v):
	"""SQL literal. None -> NULL. {"raw": "NOW()"} -> NOW() (only NOW/CURDATE/CURRENT_TIMESTAMP/UTC_TIMESTAMP)."""
	if v is None:
		return "NULL"
	if isinstance(v, dict):
		raw = str(v.get("raw", "")).strip()
		if RAW_OK.match(raw):
			return raw.upper()
		sys.exit(f"Raw value not allowed: {v!r} (only NOW(), CURDATE(), CURRENT_TIMESTAMP(), UTC_TIMESTAMP())")
	if isinstance(v, (list, tuple, set)):
		sys.exit(f"A list is not a value: {v!r}")
	return literal(v)


def guard(col, v):
	"""NULL-safe 'column is at this value' test: `col` IS NULL, or `col`=value."""
	return f"{ident(col)} IS NULL" if v is None else f"{ident(col)}={lit(v)}"


def conds(pairs):
	"""{col: value} -> 'a=1 AND b IS NULL'."""
	return " AND ".join(guard(c, v) for c, v in pairs.items())


def condition(text):
	"""A raw condition from a job, after checking it can't end the statement or comment out the guards after it."""
	try:
		parts = scan(text)
	except ValueError as e:
		sys.exit(f"Condition {text!r}: {e}")
	depth = 0
	for ch in blank(text):
		depth += {"(": 1, ")": -1}.get(ch, 0)
		if depth < 0:
			break
	if depth or ";" in blank(text) or any(kind == "comment" for kind, _ in parts):
		sys.exit(f"Condition not allowed (no ';', no comments, balanced parentheses): {text!r}")
	return text.strip()


def sql_comment(text):
	return re.sub(r"\s+", " ", str(text)).strip()


def with_note(sql, note):
	note = sql_comment(note) if note else ""
	return f"{sql}  -- {note}" if note else sql


def update_stmt(table, pk, pk_value, changes, extra_guards=None, extra_where=None):
	"""UPDATE one row by PK, only while the changed columns still hold their old values.
	changes: {col: (old, new)}. extra_guards: {col: value} that must also still hold. extra_where: raw condition text."""
	sets = ", ".join(f"{ident(c)}={lit(new)}" for c, (old, new) in changes.items())
	# A raw value (NOW()) can't be guarded: the time it left in the row isn't known, and NOW() never matches it.
	where = [guard(pk, pk_value)] + [guard(c, old) for c, (old, new) in changes.items() if not is_raw(old)]
	where += [guard(c, v) for c, v in (extra_guards or {}).items()]
	if extra_where:
		where.append(f"({condition(extra_where)})")
	return f"UPDATE {ident(table)} SET {sets} WHERE {' AND '.join(where)} LIMIT 1;"


def undo_update_stmt(table, pk, pk_value, changes, extra_guards=None):
	"""Same row, new values back to old ones, guarded by the new values."""
	return update_stmt(table, pk, pk_value, {c: (new, old) for c, (old, new) in changes.items()}, extra_guards)


def delete_stmt(table, pk, pk_value, guards=None):
	"""DELETE one row by PK, only while it still holds the saved values."""
	where = [guard(pk, pk_value)] + [guard(c, v) for c, v in (guards or {}).items()]
	return f"DELETE FROM {ident(table)} WHERE {' AND '.join(where)} LIMIT 1;"


def delete_by_key_stmt(table, key):
	"""DELETE one row by its full key {col: value} (undo of an insert)."""
	return f"DELETE FROM {ident(table)} WHERE {conds(key)} LIMIT 1;"


def insert_if_missing_stmt(table, values, key_cols):
	"""INSERT ... SELECT ... FROM DUAL WHERE NOT EXISTS(key match). values: {col: value}; key_cols: columns of the key."""
	cols = ", ".join(ident(c) for c in values)
	vals = ", ".join(lit(v) for v in values.values())
	key = conds({c: values[c] for c in key_cols})
	return (f"INSERT INTO {ident(table)} ({cols})\n"
	        f"SELECT {vals} FROM DUAL WHERE NOT EXISTS (SELECT 1 FROM {ident(table)} WHERE {key});")


def copy_insert_stmt(table, columns, overrides, source_where, key):
	"""INSERT ... SELECT from an existing row, with some columns overridden; only when the key is not there yet.
	columns: columns to write, in order. overrides: {col: value}. source_where / key: {col: value}.
	The existence test sits in a derived table (as in the past tblSubUsers packages)."""
	cols = ", ".join(ident(c) for c in columns)
	sel = ", ".join(lit(overrides[c]) if c in overrides else ident(c) for c in columns)
	key_cols = ", ".join(ident(c) for c in key)
	return (f"INSERT INTO {ident(table)} ({cols})\n"
	        f"SELECT {sel}\n"
	        f"FROM {ident(table)} WHERE {conds(source_where)}\n"
	        f"  AND NOT EXISTS (SELECT 1 FROM (SELECT {key_cols} FROM {ident(table)} WHERE {conds(key)}) x);")


def sort_ids(ids):
	return sorted(set(ids), key=lambda v: (str(type(v)), v))


def ids_sql(ids):
	ids = sort_ids(ids)
	return ", ".join(lit(i) for i in ids) if ids else "NULL"


def chunks(seq, n=CHUNK):
	seq = list(seq)
	for i in range(0, len(seq), n):
		yield seq[i:i + n]


def kx(v):
	"""Dictionary key for a primary-key value (the job says 5, the DB returns 5 or Decimal('5'))."""
	if isinstance(v, (int, decimal.Decimal)) and not isinstance(v, bool) and v == int(v):
		return str(int(v))
	return str(v)


def same(a, b):
	"""Do two values mean the same? NULL=NULL, numbers by value, everything else by text. Raw values never match."""
	if is_raw(a) or is_raw(b):
		return False
	if a is None or b is None:
		return a is None and b is None
	if isinstance(a, bool):
		a = int(a)
	if isinstance(b, bool):
		b = int(b)
	try:
		return decimal.Decimal(str(a)) == decimal.Decimal(str(b))
	except (decimal.InvalidOperation, ValueError):
		return str(a) == str(b)


# ---------------------------------------------------------------- reading (SELECT only)

def read_rows(conn, sql, max_rows=DEFAULT_MAX_ROWS):
	"""Runs one SELECT in a READ ONLY transaction. Returns (columns, [dict per row]). Refuses anything else."""
	if not is_select_only(sql):
		sys.exit(f"Refused, not a single SELECT: {sql}")
	columns, rows = db.fetch(conn, sql, max_rows)
	return columns, [dict(zip(columns, r)) for r in rows]


def read_by_ids(conn, table, pk, ids, columns, where=None, max_rows=DEFAULT_MAX_ROWS):
	"""{kx(pk): row dict} for the ids (chunks of 500). where: raw extra condition, to keep only rows that meet it."""
	cols = ", ".join(ident(c) for c in dict.fromkeys([pk] + list(columns)))
	out = {}
	for part in chunks(sort_ids(ids)):
		sql = f"SELECT {cols} FROM {ident(table)} WHERE {ident(pk)} IN ({ids_sql(part)})"
		if where:
			sql += f" AND ({condition(where)})"
		for row in read_rows(conn, sql, max_rows)[1]:
			out[kx(row[pk])] = row
	return out


def read_one_row(conn, table, where_pairs):
	"""Rows of `table` matching {col: value}, SELECT *, at most 2 (so a caller can tell 0, 1 or many)."""
	sql = f"SELECT * FROM {ident(table)} WHERE {conds(where_pairs)} LIMIT 2"
	return read_rows(conn, sql)[1]


# ---------------------------------------------------------------- the plan

class Entry:
	"""One row change. kind: update | insert | delete. key: {col: value} identifying the row."""

	def __init__(self, kind, table, key, do_sql, undo_sql, before=None, after=None, note=""):
		self.kind, self.table, self.key = kind, table, key
		self.do_sql, self.undo_sql = do_sql, undo_sql
		self.before, self.after, self.note = before or {}, after or {}, note


class Plan:
	def __init__(self, job, tool):
		self.job, self.tool = job, tool
		self.sections = []          # [(title, [Entry])]
		self.skipped = []           # [(what, reason)]
		self.warnings = []
		self.precheck_sql = self.precheck_expect = None
		self.verify_sql = self.verify_expect = None
		self.backup_queries = []    # [SELECT * ...] of the rows the statements touch
		self.summary = []           # extra lines for the report

	def add_section(self, title, entries):
		self.sections.append((title, list(entries)))

	@property
	def entries(self):
		return [e for _, es in self.sections for e in es]


def render_sql(plan, stamp):
	job = plan.job
	n = len(plan.entries)
	L = [f"-- {job['ticket']}: {sql_comment(job['description'])}",
	     f"-- Made by sqlfix {plan.tool} at {stamp} from live rows. {n} statements, {len(plan.skipped)} rows skipped (see the report).",
	     "-- Take the backup first. Don't count on ROLLBACK: MyISAM tables have none, and most clients commit each statement.",
	     f"-- Backup: sqlfix {plan.tool} <job> backup  ->  '{job['ticket']} before fix.xlsx' + '- restore.sql' in this folder.",
	     "-- Run section 0 and compare with its expect line; if anything differs, STOP and re-run plan.",
	     "-- Every statement is keyed on the primary key (or the full key) and guarded by the current values: a second run changes 0 rows.",
	     ""]
	if plan.precheck_sql:
		L += ["-- ===== 0. PRE-CHECK (read-only)", f"-- expect: {plan.precheck_expect}", plan.precheck_sql.rstrip(";") + ";", ""]
	for title, entries in plan.sections:
		L.append(f"-- ===== {title}: {len(entries)} statements, each must say 1 row affected")
		if not entries:
			L.append("-- (nothing to do)")
		for e in entries:
			L.append(with_note(e.do_sql, e.note))
		L.append("")
	if plan.verify_sql:
		L += ["-- ===== V. VERIFY (read-only), after the last section", f"-- expect: {plan.verify_expect}",
		      f"-- Full check: sqlfix {plan.tool} <job> verify", plan.verify_sql.rstrip(";") + ";", ""]
	L.append("-- ===== U. UNDO (only if the change has to be reversed). Same guards, reversed.")
	for title, entries in reversed(plan.sections):
		L.append(f"-- U {title}")
		for e in entries:
			if e.undo_sql:
				L.append("\n".join("-- " + ln for ln in e.undo_sql.split("\n")))
		L.append("")
	return "\n".join(L)


def manifest_of(plan, stamp):
	return {"stamp": stamp, "tool": plan.tool, "job": public_job(plan.job),
	        "entries": [{"kind": e.kind, "table": e.table, "key": e.key, "before": e.before, "after": e.after}
	                    for e in plan.entries]}


def render_report(plan, stamp, paths):
	job = plan.job
	L = [f"# {job['ticket']} - fix report ({stamp})", "", sql_comment(job["description"]), "",
	     f"- Tool: `sqlfix {plan.tool}`, job file `{os.path.basename(job.get('_path', ''))}`",
	     f"- Statements: {len(plan.entries)} ({', '.join(f'{t} {len(es)}' for t, es in plan.sections)})",
	     f"- Rows skipped: {len(plan.skipped)}"]
	L += [f"- {s}" for s in plan.summary]
	if plan.warnings:
		L += ["", "## Warnings"] + [f"- {w}" for w in plan.warnings]
	if plan.skipped:
		L += ["", "## Skipped rows"] + [f"- {what}: {why}" for what, why in plan.skipped[:300]]
		if len(plan.skipped) > 300:
			L.append(f"- ... {len(plan.skipped) - 300} more")
	L += ["", "## How to run", "",
	      f"1. Backup: `sqlfix {plan.tool} <job> backup`",
	      "2. Run section 0 of the fix.sql and compare with its `expect` line.",
	      "3. Run the numbered sections, then V; compare with its `expect` line.",
	      f"4. Check every row: `sqlfix {plan.tool} <job> verify` (OK / mismatch per row).",
	      "", "Files: " + ", ".join(f"`{os.path.basename(p)}`" for p in paths)]
	return "\n".join(L) + "\n"


def out_dir(job):
	d = os.path.join(OUT_ROOT, job["folder"])
	os.makedirs(d, exist_ok=True)
	return d


def keep_previous(folder, paths):
	"""Moves an earlier package aside. Planning again after the SQL ran finds nothing to do,
	and overwriting would destroy the only undo of what was run."""
	have = [p for p in paths if os.path.exists(p)]
	if not have:
		return
	n = 1
	while os.path.exists(os.path.join(folder, f"previous {n}")):
		n += 1
	old = os.path.join(folder, f"previous {n}")
	os.makedirs(old)
	for p in have:
		os.replace(p, os.path.join(old, os.path.basename(p)))


def write_package(plan, stamp):
	"""Writes fix.sql, manifest.json and report.md. Returns {"sql", "manifest", "report"} paths."""
	d, t = out_dir(plan.job), plan.job["ticket"]
	paths = {"sql": os.path.join(d, f"{t} - fix.sql"), "manifest": os.path.join(d, f"{t} - manifest.json"),
	         "report": os.path.join(d, f"{t} - report.md")}
	keep_previous(d, paths.values())
	with open(paths["sql"], "w", encoding="utf-8", newline="\n") as fh:
		fh.write(render_sql(plan, stamp))
	with open(paths["manifest"], "w", encoding="utf-8", newline="\n") as fh:
		json.dump(manifest_of(plan, stamp), fh, indent=1, default=str)
	with open(paths["report"], "w", encoding="utf-8", newline="\n") as fh:
		fh.write(render_report(plan, stamp, paths.values()))
	return paths


# ---------------------------------------------------------------- backup

def write_backup(conn, plan, stamp):
	"""SELECT * of the rows the statements touch -> '<ticket> before fix.xlsx' + '- restore.sql'. None if nothing to save."""
	if not plan.backup_queries:
		return None
	blocks = []
	for q in plan.backup_queries:
		q = q.strip().rstrip(";") + ";"
		if not is_select_only(q):
			sys.exit(f"Refused, not a single SELECT: {q}")
		columns, rows = db.fetch(conn, q, DEFAULT_MAX_ROWS)
		blocks.append({"query": q, "sql": f"{q}  -- saved {stamp}", "columns": columns, "rows": rows})
	path = backup.unique_path(out_dir(plan.job), f"{plan.job['ticket']} before fix")
	warnings = backup.write_workbook(path, blocks)
	sql_path = path[:-len(".xlsx")] + " - restore.sql"
	inserts = backup.write_restore_sql(sql_path, blocks, stamp, os.path.basename(path))
	return {"xlsx": path, "restore": sql_path, "rows": sum(len(b["rows"]) for b in blocks), "inserts": inserts, "warnings": warnings}


# ---------------------------------------------------------------- verify

def verify_manifest(conn, manifest):
	"""Re-reads every row of the manifest. Returns [(ok, text)]. update: after values; insert: present (+ values); delete: gone."""
	results = []
	for e in manifest["entries"]:
		table, key, after = e["table"], e["key"], e["after"]
		label = f"{table} {', '.join(f'{k}={v}' for k, v in key.items())}"
		cols = list(dict.fromkeys(list(key) + [c for c, v in after.items() if not is_raw(v)]))
		sql = f"SELECT {', '.join(ident(c) for c in cols)} FROM {ident(table)} WHERE {conds(key)} LIMIT 3"
		rows = read_rows(conn, sql)[1]
		if e["kind"] == "delete":
			results.append((not rows, f"{label}: " + ("gone" if not rows else "STILL THERE")))
			continue
		if not rows:
			results.append((False, f"{label}: MISSING"))
			continue
		if len(rows) > 1:
			results.append((False, f"{label}: DUPLICATE ({len(rows)} rows with this key)"))
			continue
		bad = [f"{c} is {rows[0][c]!r}, expected {v!r}" for c, v in after.items()
		       if not is_raw(v) and not same(rows[0][c], v)]
		results.append((not bad, f"{label}: " + ("OK" if not bad else "MISMATCH " + "; ".join(bad))))
	return results


# ---------------------------------------------------------------- command line

def run(mode, job, conn, build_plan, tool, max_rows=DEFAULT_MAX_ROWS, out=print):
	"""plan | backup | verify. Returns the exit code (0 = fine)."""
	stamp = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
	if mode == "verify":
		path = os.path.join(out_dir(job), f"{job['ticket']} - manifest.json")
		if not os.path.exists(path):
			sys.exit(f"No manifest at {path}: run plan first.")
		with open(path, encoding="utf-8") as fh:
			manifest = json.load(fh)
		results = verify_manifest(conn, manifest)
		bad = [r for r in results if not r[0]]
		for ok, text in results:
			out(("OK       " if ok else "PROBLEM  ") + text)
		out(f"{len(results) - len(bad)} of {len(results)} rows as expected" + ("" if not bad else f", {len(bad)} PROBLEMS"))
		return 1 if bad else 0
	plan = build_plan(conn, job, max_rows)
	if mode == "backup":
		res = write_backup(conn, plan, stamp)
		if not res:
			out("No backup needed: the statements touch no existing row.")
			return 0
		out(f"Saved {res['xlsx']}\nSaved {res['restore']} ({res['inserts']} INSERTs, {res['rows']} rows)")
		for w in res["warnings"]:
			out(f"  warning: {w}")
		return 0
	paths = write_package(plan, stamp)
	out(f"{plan.tool} plan for {job['ticket']}: {len(plan.entries)} statements, {len(plan.skipped)} rows skipped")
	for w in plan.warnings:
		out(f"  WARNING: {w}")
	for k in ("sql", "manifest", "report"):
		out(f"Saved {paths[k]}")
	return 0

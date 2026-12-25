"""delete-rows: delete rows by primary key, one guarded DELETE per row, children first. The backup is the undo."""
import glob
import os
import sys

from . import core as fp

TOOL = "delete-rows"
DEP_LIMIT = 6   # a refusal shows at most this many ids


# ---------------------------------------------------------------- pure logic (tested offline)

def validate_target(t, where="Job"):
	"""Checks one target's shape. Exits with a message when something is wrong."""
	for k in ("table", "pk", "guard_cols"):
		if not t.get(k):
			sys.exit(f"{where}: target missing {k} (guard_cols: columns whose current values go into each DELETE's WHERE)")
	if bool(t.get("ids")) == bool(t.get("select")):
		sys.exit(f"{where}: target {t.get('table')}: give exactly one of ids (a list) or select (a SELECT returning the PKs in its first column)")
	fp.ident(t["table"])
	fp.ident(t["pk"])
	if not isinstance(t["guard_cols"], list):
		sys.exit(f"{where}: guard_cols must be a list of column names")
	for c in t["guard_cols"]:
		fp.ident(c)
		if c == t["pk"]:
			sys.exit(f"{where}: {c} is the primary key, it is already in the WHERE; guard other columns")
	for c in t.get("label_cols") or []:
		fp.ident(c)
	if t.get("where") is not None and not isinstance(t["where"], str):
		sys.exit(f"{where}: where must be one condition text")
	if t.get("expect_rows") is not None and not isinstance(t["expect_rows"], int):
		sys.exit(f"{where}: expect_rows must be a number")


def validate_job(job):
	targets = job.get("targets")
	if not isinstance(targets, list) or not targets:
		sys.exit("Job: give targets, a list of {table, pk, ids|select, guard_cols}, children first")
	for i, t in enumerate(targets, 1):
		validate_target(t, f"Job target {i}")
	for i, r in enumerate(job.get("refuse_if") or [], 1):
		if not isinstance(r, dict) or not r.get("select") or not r.get("because"):
			sys.exit(f"Job refuse_if {i}: needs select (a SELECT) and because (a text)")


def delete_sql(table, pk, pkv, guards, where=None):
	"""fp.delete_stmt plus an optional raw extra condition before LIMIT 1."""
	sql = fp.delete_stmt(table, pk, pkv, guards)
	if where:
		sql = sql[:-len(" LIMIT 1;")] + f" AND ({fp.condition(where)}) LIMIT 1;"
	return sql


def count_union(targets):
	"""One SELECT: rows still present per table. targets: [(table, pk, ids)]."""
	return "\nUNION ALL ".join(
		f"SELECT {fp.lit(t)} AS t, COUNT(*) AS n FROM {fp.ident(t)} WHERE {fp.ident(pk)} IN ({fp.ids_sql(ids)})"
		for t, pk, ids in targets)


def undo_pointer(job):
	return (f"UNDO = no hand-written undo. Run '{job['ticket']} before fix - restore.sql' "
	        f"(made by: sqlfix {TOOL} <job> backup, before this file is run). Without that backup these deletes are final.")


def check_dependencies(conn, job, max_rows):
	"""Stops the plan when something still points at the rows: each refuse_if SELECT must return nothing."""
	for r in job.get("refuse_if") or []:
		rows = fp.read_rows(conn, r["select"], max_rows)[1]
		if rows:
			shown = ", ".join(str(list(x.values())[0]) for x in rows[:DEP_LIMIT]) + (" ..." if len(rows) > DEP_LIMIT else "")
			sys.exit(f"Refused: {r['because']} ({len(rows)} rows: {shown})")


# ---------------------------------------------------------------- the plan

def resolve_ids(conn, t, max_rows):
	if t.get("ids"):
		return fp.sort_ids(t["ids"])
	return fp.sort_ids(list(r.values())[0] for r in fp.read_rows(conn, t["select"], max_rows)[1])


def build_plan(conn, job, max_rows=fp.DEFAULT_MAX_ROWS):
	validate_job(job)
	plan = fp.Plan(job, TOOL)
	check_dependencies(conn, job, max_rows)
	targets = job["targets"]

	planned = []   # (table, pk, ids deleted)
	for n, t in enumerate(targets, 1):
		table, pk, gcols = t["table"], t["pk"], t["guard_cols"]
		where = (t.get("where") or "").strip() or None
		label_cols = t.get("label_cols") or []
		ids = resolve_ids(conn, t, max_rows)
		cols = list(dict.fromkeys(gcols + label_cols))
		rows = fp.read_by_ids(conn, table, pk, ids, cols, max_rows=max_rows)
		met = fp.read_by_ids(conn, table, pk, [r[pk] for r in rows.values()], [], where, max_rows) if where and rows else rows
		entries = []
		for pkv in ids:
			k = fp.kx(pkv)
			if k not in rows:
				plan.skipped.append((f"{table} {pk}={pkv}", "not found in the table (already gone?)"))
				continue
			if k not in met:
				plan.skipped.append((f"{table} {pk}={pkv}", f"where condition not met ({where})"))
				continue
			row = rows[k]
			guards = {c: row[c] for c in gcols}
			note = " ".join(f"{c}={row.get(c)}" for c in label_cols + [c for c in gcols if c not in label_cols])
			entries.append(fp.Entry("delete", table, {pk: pkv}, delete_sql(table, pk, pkv, guards, where), None,
			                        {c: row[c] for c in gcols}, {}, note))
		if entries:
			entries[0].undo_sql = undo_pointer(job)
		plan.add_section(f"{n}. {table}", entries)
		expect = t.get("expect_rows")
		if expect is not None and expect != len(entries):
			plan.warnings.append(f"{table}: expect_rows is {expect} but {len(entries)} rows would be deleted. Check the target before running.")
		if entries:
			planned.append((table, pk, [e.key[pk] for e in entries]))
			plan.backup_queries += [f"SELECT * FROM {fp.ident(table)} WHERE {fp.ident(pk)} IN ({fp.ids_sql(part)})"
			                        for part in fp.chunks(fp.sort_ids(planned[-1][2]))]
	if not planned:
		sys.exit("Nothing to delete: no target row exists (already gone, or the target is empty).")

	plan.summary.append("Deletes: " + ", ".join(f"{t} {len(i)}" for t, _, i in planned))
	plan.summary.append(f"BACKUP FIRST: sqlfix {TOOL} <job> backup (writes '{job['ticket']} before fix.xlsx' + '- restore.sql'). That restore.sql is the undo.")
	note = f"-- BACKUP FIRST: '{job['ticket']} before fix - restore.sql' must exist before the DELETEs below. It is the only undo.\n"
	plan.precheck_sql = note + count_union(planned)
	plan.precheck_expect = ", ".join(f"{t}={len(i)}" for t, _, i in planned)
	plan.verify_sql = count_union(planned)
	plan.verify_expect = ", ".join(f"{t}=0" for t, _, i in planned)
	return plan


def after_plan(job):
	"""Said after every plan: is there a backup yet?"""
	have = glob.glob(os.path.join(fp.out_dir(job), glob.escape(f"{job['ticket']} before fix") + "*restore.sql"))
	if have:
		newest = max(have, key=os.path.getmtime)
		return f"Backup found: {os.path.basename(newest)}. Take it again if the rows changed since."
	return "NOT FINISHED: no backup yet. Run the backup mode and keep its restore.sql BEFORE anyone runs the fix.sql. These deletes have no other undo."

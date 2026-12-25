"""insert-if-missing: add rows only when their key is not there yet, optionally copied from an existing row."""
import sys

from . import core as fp

TOOL = "insert-if-missing"
MAX_JOB_ROWS = 2000


def validate_job(job):
	for k in ("table", "key", "rows"):
		if not job.get(k):
			sys.exit(f"Job: missing {k}")
	fp.ident(job["table"])
	if not isinstance(job["key"], list):
		sys.exit("Job: key must be a list of column names")
	for c in job["key"]:
		fp.ident(c)
	if not isinstance(job["rows"], list) or not all(isinstance(r, dict) for r in job["rows"]):
		sys.exit("Job: rows must be a list of {column: value}")
	if len(job["rows"]) > MAX_JOB_ROWS:
		sys.exit(f"Job: more than {MAX_JOB_ROWS} rows")
	cf = job.get("copy_from")
	if cf is not None:
		if not isinstance(cf.get("where"), dict) or not cf["where"]:
			sys.exit("Job: copy_from.where must be {column: value} that picks ONE source row")
		for c in list(cf["where"]) + list(cf.get("exclude") or []):
			fp.ident(c)
	for r in job["rows"]:
		for c, v in r.items():
			fp.ident(c)
			fp.lit(v)
		if cf is None:
			miss = [c for c in job["key"] if c not in r]
			if miss:
				sys.exit(f"Job: row {r} has no value for key column(s) {', '.join(miss)}")
	for r in job["rows"]:
		for c in job["key"]:
			if fp.is_raw(r.get(c)):
				sys.exit(f"Job: key column {c} cannot be a raw value")


def key_of(values, key_cols):
	return {c: values[c] for c in key_cols}


def key_cond(keys):
	return " OR ".join(f"({fp.conds(k)})" for k in keys)


def count_sql(table, keys):
	return f"SELECT COUNT(*) AS keys_found FROM {fp.ident(table)} WHERE {key_cond(keys)}"


def build_plan(conn, job, max_rows=fp.DEFAULT_MAX_ROWS):
	validate_job(job)
	table, key_cols, cf = job["table"], job["key"], job.get("copy_from")
	plan = fp.Plan(job, TOOL)
	source, columns = None, None
	if cf:
		found = fp.read_one_row(conn, table, cf["where"])
		if len(found) != 1:
			sys.exit(f"copy_from.where matched {len(found)} rows, it must match exactly 1: {fp.conds(cf['where'])}")
		source = found[0]
		columns = [c for c in source if c not in (cf.get("exclude") or [])]
		for c in key_cols:
			if c not in columns:
				sys.exit(f"Key column {c} is not among the copied columns")

	entries, all_keys, seen = [], [], set()
	for row in job["rows"]:
		final = {c: source[c] for c in columns} if cf else {}
		final.update(row)
		if cf:
			unknown = [c for c in row if c not in columns]
			if unknown:
				sys.exit(f"Row {row}: column(s) {', '.join(unknown)} not in the copied columns (excluded or missing)")
		key = key_of(final, key_cols)
		sig = repr(sorted((k, str(v)) for k, v in key.items()))
		if sig in seen:
			sys.exit(f"The job lists the same key twice: {key}")
		seen.add(sig)
		all_keys.append(key)
		exists = fp.read_rows(conn, f"SELECT {', '.join(fp.ident(c) for c in key_cols)} FROM {fp.ident(table)} WHERE {fp.conds(key)} LIMIT 2", max_rows)[1]
		label = f"{table} " + ", ".join(f"{k}={v}" for k, v in key.items())
		if exists:
			plan.skipped.append((label, "key already exists" + (f" ({len(exists)} rows, duplicate key!)" if len(exists) > 1 else "")))
			continue
		do = fp.copy_insert_stmt(table, columns, row, cf["where"], key) if cf else fp.insert_if_missing_stmt(table, final, key_cols)
		after = {c: v for c, v in final.items() if not fp.is_raw(v)}
		entries.append(fp.Entry("insert", table, key, do, fp.delete_by_key_stmt(table, key), {}, after))
	plan.add_section(f"1. INSERT into {table}", entries)

	exp = job.get("expect_rows")
	if exp is not None and exp != len(entries):
		plan.warnings.append(f"expect_rows is {exp} but {len(entries)} rows would be inserted.")
	plan.summary.append(f"Keys in the job: {len(all_keys)}; to insert {len(entries)}; already there {len(plan.skipped)}")
	if cf:
		plan.summary.append(f"Copied from {table} {fp.conds(cf['where'])}; not copied: {', '.join(cf.get('exclude') or []) or 'nothing'}")
	plan.precheck_sql = count_sql(table, all_keys)
	plan.precheck_expect = f"{len(plan.skipped)}   (keys that already exist; {len(entries)} will be inserted)"
	plan.verify_sql = count_sql(table, all_keys)
	plan.verify_expect = f"{len(all_keys)}"
	return plan   # no backup_queries: only adds rows, existing rows are untouched

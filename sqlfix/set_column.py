"""set-column: set one or more columns on a list of rows, one guarded UPDATE per row."""
import sys

from . import core as fp

TOOL = "set-column"


# ---------------------------------------------------------------- pure logic (tested offline)

def validate_job(job):
	"""Checks the job file's shape. Exits with a message when something is wrong."""
	for k in ("table", "pk", "set"):
		if not job.get(k):
			sys.exit(f"Job: missing {k}")
	if bool(job.get("ids")) == bool(job.get("select")):
		sys.exit("Job: give exactly one of ids (a list) or select (a SELECT returning the PKs in its first column)")
	fp.ident(job["table"])
	fp.ident(job["pk"])
	if not isinstance(job["set"], dict):
		sys.exit("Job: set must be {column: value}")
	for col, spec in job["set"].items():
		check_spec(col, spec, job["pk"])
	for pk, over in (job.get("overrides") or {}).items():
		for col, spec in over.items():
			check_spec(col, spec, job["pk"])
	for col in job.get("label_cols") or []:
		fp.ident(col)


def check_spec(col, spec, pk):
	fp.ident(col)
	if col == pk:
		sys.exit(f"Job: {col} is the primary key, it cannot be set")
	if isinstance(spec, dict) and "from_col" in spec:
		fp.ident(spec["from_col"])
	elif isinstance(spec, dict) and "raw" not in spec:
		sys.exit(f"Job: value of {col} must be a literal, null, {{\"from_col\": ...}} or {{\"raw\": \"NOW()\"}}")
	elif isinstance(spec, (list, tuple)):
		sys.exit(f"Job: value of {col} cannot be a list")
	if isinstance(spec, dict) and "raw" in spec:
		fp.lit(spec)


def where_text(where):
	"""The job's where (string, list of strings or {col: value}) as one raw condition, or None."""
	if not where:
		return None
	if isinstance(where, str):
		return where.strip()
	if isinstance(where, dict):
		return fp.conds(where)
	return " AND ".join(f"({w})" for w in where)


def specs_for(job, pk_value):
	"""The set spec for one row: the job's set, with that id's overrides on top."""
	spec = dict(job["set"])
	spec.update((job.get("overrides") or {}).get(str(pk_value), {}))
	return spec


def row_change(spec, row):
	"""Returns ({col: (old, new)}, {source col: value} guards for from_col) for one row. Skips columns already at target."""
	changes, guards = {}, {}
	for col, s in spec.items():
		if isinstance(s, dict) and "from_col" in s:
			src = s["from_col"]
			new = row[src]
			guards[src] = row[src]
		else:
			new = s
		if fp.same(row[col], new):
			continue
		changes[col] = (row[col], new)
	return changes, {c: v for c, v in guards.items() if c not in changes}


def target_cond(job):
	"""SQL true when a row is at the target on every set column (raw NOW() columns and per-id overrides are left out)."""
	parts = []
	overridden = {c for over in (job.get("overrides") or {}).values() for c in over}
	for col, s in job["set"].items():
		if col in overridden:
			continue
		if isinstance(s, dict) and "from_col" in s:
			parts.append(f"{fp.ident(col)} <=> {fp.ident(s['from_col'])}")
		elif isinstance(s, dict):
			continue
		elif s is None:
			parts.append(f"{fp.ident(col)} IS NULL")
		else:
			parts.append(f"{fp.ident(col)} <=> {fp.lit(s)}")
	return " AND ".join(parts) or "0"


def label_of(row, label_cols):
	return " ".join(f"{c}={row.get(c)}" for c in label_cols)


# ---------------------------------------------------------------- the plan

def build_plan(conn, job, max_rows=fp.DEFAULT_MAX_ROWS):
	validate_job(job)
	table, pk = job["table"], job["pk"]
	if job.get("ids"):
		ids = list(job["ids"])
	else:
		ids = [r[pk] if pk in r else list(r.values())[0] for r in fp.read_rows(conn, job["select"], max_rows)[1]]
	if not ids:
		sys.exit("Job: the target list is empty")
	ids = fp.sort_ids(ids)
	set_cols = list(job["set"])
	for over in (job.get("overrides") or {}).values():
		set_cols += list(over)
	src_cols = [s["from_col"] for s in list(job["set"].values()) if isinstance(s, dict) and "from_col" in s]
	for over in (job.get("overrides") or {}).values():
		src_cols += [s["from_col"] for s in over.values() if isinstance(s, dict) and "from_col" in s]
	label_cols = job.get("label_cols") or []
	cols = list(dict.fromkeys(set_cols + src_cols + label_cols))
	rows = fp.read_by_ids(conn, table, pk, ids, cols, max_rows=max_rows)
	where = where_text(job.get("where"))
	met = fp.read_by_ids(conn, table, pk, [r[pk] for r in rows.values()], [], where, max_rows) if where else rows

	plan = fp.Plan(job, TOOL)
	entries, at_target, targets = [], [], []
	for pkv in ids:
		k = fp.kx(pkv)
		if k not in rows:
			plan.skipped.append((f"{table} {pk}={pkv}", "not found in the table"))
			continue
		if k not in met:
			plan.skipped.append((f"{table} {pk}={pkv}", f"where condition not met ({where})"))
			continue
		row = rows[k]
		targets.append(pkv)
		changes, guards = row_change(specs_for(job, pkv), row)
		if not changes:
			at_target.append(pkv)
			plan.skipped.append((f"{table} {pk}={pkv}", "already at target"))
			continue
		entries.append(fp.Entry(
			"update", table, {pk: pkv},
			fp.update_stmt(table, pk, pkv, changes, guards, where),
			fp.undo_update_stmt(table, pk, pkv, changes, guards),
			{c: o for c, (o, n) in changes.items()}, {c: n for c, (o, n) in changes.items()},
			label_of(row, label_cols)))
	plan.add_section(f"1. {table}", entries)

	expect = job.get("expect_rows")
	if expect is not None and expect != len(entries):
		plan.warnings.append(f"expect_rows is {expect} but {len(entries)} rows would change. Check the target list before running.")
	plan.summary.append(f"Rows read: {len(rows)} of {len(ids)} ids; to change {len(entries)}; already at target {len(at_target)}")
	if entries:
		change_ids = [e.key[pk] for e in entries]
		cond = target_cond(job)
		plan.precheck_sql = (f"SELECT COUNT(*) AS rows_found, COALESCE(SUM({cond}), 0) AS already_at_target\n"
		                     f"FROM {fp.ident(table)} WHERE {fp.ident(pk)} IN ({fp.ids_sql(change_ids)})")
		plan.precheck_expect = f"{len(entries)} | 0"
		plan.backup_queries = [f"SELECT * FROM {fp.ident(table)} WHERE {fp.ident(pk)} IN ({fp.ids_sql(part)})"
		                       for part in fp.chunks(fp.sort_ids(change_ids))]
	if targets:
		plan.verify_sql = (f"SELECT COUNT(*) AS rows_found, COALESCE(SUM({target_cond(job)}), 0) AS at_target\n"
		                   f"FROM {fp.ident(table)} WHERE {fp.ident(pk)} IN ({fp.ids_sql(targets)})")
		plan.verify_expect = f"{len(targets)} | {len(targets)}"
	return plan

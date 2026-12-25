"""sqlfix <tool> <job.json> plan|backup|verify"""
import argparse
import sys

from . import core, db, delete_rows, insert_if_missing, set_column

TOOLS = {t.TOOL: t for t in (set_column, insert_if_missing, delete_rows)}


def main(argv=None):
	ap = argparse.ArgumentParser(prog="sqlfix", description="Write data-fix SQL that is safe to run by hand. It never writes to the database.")
	ap.add_argument("tool", choices=list(TOOLS))
	ap.add_argument("job", help="job JSON file (see examples/)")
	ap.add_argument("mode", choices=["plan", "backup", "verify"],
	                help="plan = write the package; backup = save the rows first; verify = re-read every row after the run")
	ap.add_argument("--config", default=db.DEFAULT_CONFIG, help="settings file (default: ~/.sqlfix.ini)")
	ap.add_argument("--out", default=core.OUT_ROOT, help="folder for the packages (default: ./sqlfix-out)")
	ap.add_argument("--max-rows", type=int, default=core.DEFAULT_MAX_ROWS)
	a = ap.parse_args(argv)
	core.OUT_ROOT = a.out
	tool = TOOLS[a.tool]
	job = core.load_job(a.job)
	conn = db.connect(db.load_config(a.config))
	try:
		code = core.run(a.mode, job, conn, tool.build_plan, a.tool, a.max_rows)
	finally:
		conn.close()
	if code == 0 and a.mode == "plan" and hasattr(tool, "after_plan"):
		print(tool.after_plan(job))
	return code


if __name__ == "__main__":
	sys.exit(main())

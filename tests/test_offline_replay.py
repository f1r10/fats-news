import importlib.util
from pathlib import Path
from datetime import datetime,timezone,timedelta
import json

def test_exact_timestamp_is_required():
    path=Path(__file__).resolve().parents[1]/"tools"/"acceptance_live.py"
    spec=importlib.util.spec_from_file_location("acceptance_live",path)
    module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)
    now=datetime(2026,12,6,tzinfo=timezone.utc)
    row=module.compare({"a":now},{"a":now-timedelta(seconds=1)})
    assert row["matched"]==0 and row["missing"]==1 and row["date_conflicts"]==1

def test_saved_fixture_days_and_independent_truth():
    path=Path(__file__).parent/"fixtures"/"replay"/"synthetic-v1.json"
    corpus=json.loads(path.read_text())
    assert len(corpus["cases"])==8
    for case in corpus["cases"]:
        assert len(case["days"])==3
        assert len({d["now"] for d in case["days"]})==3
        for day in case["days"]:
            assert day["truth"] and day["responses"]


def test_live_run_history_preserves_prior_rows(tmp_path):
    from types import SimpleNamespace
    import sys
    path=Path(__file__).resolve().parents[1]/"tools"/"validate_publishers.py"
    spec=importlib.util.spec_from_file_location("validate_publishers_history",path)
    mod=importlib.util.module_from_spec(spec);spec.loader.exec_module(mod)
    catalog=tmp_path/"catalog.json";catalog.write_text("{}")
    args=SimpleNamespace(catalog=catalog,hours=24,workers=1,max_requests=10,max_bytes=4096,max_source_documents=3,max_seconds=5,learn=False,no_browser=True)
    db=mod.connect(tmp_path/"journal.sqlite3")
    root="https://fixture.example/"
    try:
        one=mod.start_run(db,args,[root]);mod.record(db,mod.failure_row(root,24,"resource_limit",1),one)
        two=mod.start_run(db,args,[root]);mod.record(db,mod.failure_row(root,24,"timeout",2),two)
        assert one!=two
        assert db.execute("SELECT count(*) FROM benchmark_runs").fetchone()[0]==2
        assert db.execute("SELECT count(*) FROM validation_history").fetchone()[0]==2
        assert db.execute("SELECT status FROM validations").fetchone()[0]=="timeout"
    finally:
        db.close()

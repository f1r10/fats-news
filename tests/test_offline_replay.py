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

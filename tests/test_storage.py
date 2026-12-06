from stocksync import storage
from stocksync.storage import MIGRATIONS, Problem, RunReport, Store


def test_migrate_is_idempotent(tmp_path):
    path = str(tmp_path / "x.db")
    assert Store(path).migrate() == len(MIGRATIONS)
    assert Store(path).migrate() == len(MIGRATIONS)


def test_save_and_read(tmp_path):
    s = Store(str(tmp_path / "x.db"))
    run_id = s.save_run(RunReport(started_at="2026-12-06T10:00:00+00:00", finished_at="2026-12-06T10:00:05+00:00",
                                  status="partial", updated=2, problems=[Problem("bad_row", "111", "-1", "отрицательный", 5)]))
    (last,) = s.last_runs()
    assert last["id"] == run_id and last["status"] == "partial" and last["updated"] == 2
    assert s.problems(run_id) == [{"kind": "bad_row", "line": 5, "barcode": "111", "value": "-1", "reason": "отрицательный"}]
    assert s.count_runs_since("2026-12-06T10:00:00+00:00") == 1
    assert s.count_runs_since("2026-12-06T11:00:00+00:00") == 0


def test_old_runs_pruned_with_problems(tmp_path, monkeypatch):
    monkeypatch.setattr(storage, "KEEP_RUNS", 2)
    s = Store(str(tmp_path / "x.db"))
    ids = [s.save_run(RunReport(started_at="t", finished_at="t", problems=[Problem("bad_row")])) for _ in range(4)]
    assert [r["id"] for r in s.last_runs()] == ids[:1:-1]
    assert s.problems(ids[0]) == []

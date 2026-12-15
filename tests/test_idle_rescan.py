"""An idle periodic rescan should be cheap: no per-file commits, no rewrites of
rows that did not change, and no dashboard refresh when nothing happened."""
from __future__ import annotations

import json
from pathlib import Path

from heretune.analyzer import ANALYSIS_VERSION
from heretune.config import Config
from heretune.db import DB
from heretune.library import Library
from heretune.server import _SCAN_CHANGE_KEYS


def _cfg(tmp_path: Path) -> Config:
    library = tmp_path / "library"
    library.mkdir(exist_ok=True)
    cfg = Config(config_path=tmp_path / "config.toml")
    cfg.library.roots = [str(library)]
    cfg.paths.data_dir = str(tmp_path / "data")
    cfg.analysis.execution_mode = "cpu"
    cfg.library.scan_interval_seconds = 3600
    return cfg


def _write(cfg: Config, name: str, payload: bytes) -> Path:
    path = Path(cfg.library.roots[0]) / name
    path.write_bytes(payload)
    return path


class _CountingDB(DB):
    def __init__(self, path):
        super().__init__(path)
        self.exec_calls: list[str] = []

    def exec(self, sql, parameters=()):
        self.exec_calls.append(" ".join(str(sql).split()))
        return super().exec(sql, parameters)


def test_idle_rescan_batches_last_seen_and_skips_per_file_writes(tmp_path: Path):
    cfg = _cfg(tmp_path)
    for index in range(5):
        _write(cfg, f"video-{index}.mp4", bytes([index]) * 300000)
    db = _CountingDB(cfg.db_path)
    library = Library(db, cfg)
    assert library.scan()["added"] == 5
    before = {row["id"]: row["last_seen"] for row in db.videos()}

    db.exec_calls.clear()
    result = library.scan()

    assert result["unchanged"] == 5
    assert all(not result.get(key) for key in _SCAN_CHANGE_KEYS)
    # Only the duplicate-group refresh statement remains (it writes nothing
    # when no group changed); no per-video UPDATE.
    assert not [sql for sql in db.exec_calls if "SET path=" in sql or "status='missing'" in sql]
    assert len(db.exec_calls) == 1
    after = {row["id"]: row["last_seen"] for row in db.videos()}
    assert after.keys() == before.keys()
    assert all(after[video_id] > before[video_id] for video_id in before)


def test_scan_rows_reads_only_needed_analysis_keys(tmp_path: Path):
    cfg = _cfg(tmp_path)
    _write(cfg, "old.mp4", b"o" * 300000)
    _write(cfg, "current.mp4", b"c" * 300000)
    _write(cfg, "broken.mp4", b"b" * 300000)
    db = DB(cfg.db_path)
    library = Library(db, cfg)
    library.scan()
    ids = {row["rel_path"]: row["id"] for row in db.videos()}
    bulky = {"frames": list(range(5000))}
    db.exec(
        "UPDATE videos SET status='ready', analysis_json=? WHERE id=?",
        (json.dumps({"analysis_version": "ancient", **bulky}), ids["old.mp4"]),
    )
    db.exec(
        "UPDATE videos SET status='ready', analysis_json=? WHERE id=?",
        (json.dumps({"analysis_version": ANALYSIS_VERSION, "gpu_probe_version": 2, **bulky}), ids["current.mp4"]),
    )
    db.exec("UPDATE videos SET status='ready', analysis_json='{not json' WHERE id=?", (ids["broken.mp4"],))

    rows = {row["rel_path"]: row for row in db.scan_rows()}
    assert rows["old.mp4"]["analysis"] == {"analysis_version": "ancient"}
    assert rows["current.mp4"]["analysis"] == {"analysis_version": ANALYSIS_VERSION, "gpu_probe_version": 2}
    assert rows["broken.mp4"]["analysis"] == {}
    assert "analysis_json" not in rows["old.mp4"]

    result = library.scan()
    # Outdated analysis is still requeued; current analysis is left alone. A
    # corrupt analysis_json behaves as before (empty version => requeue).
    assert result["stale_requeued"] == 2
    status = {row["rel_path"]: row["status"] for row in db.videos()}
    assert status == {"old.mp4": "queued", "current.mp4": "ready", "broken.mp4": "queued"}


def test_missing_rows_are_marked_once(tmp_path: Path):
    cfg = _cfg(tmp_path)
    gone = _write(cfg, "gone.mp4", b"g" * 300000)
    _write(cfg, "stays.mp4", b"s" * 300000)
    db = _CountingDB(cfg.db_path)
    library = Library(db, cfg)
    library.scan()
    gone.unlink()

    first = library.scan()
    assert first["missing"] == 1 and first["newly_missing"] == 1
    db.exec_calls.clear()
    second = library.scan()
    assert second["missing"] == 1 and second["newly_missing"] == 0
    assert not [sql for sql in db.exec_calls if "status='missing'" in sql]


def test_rename_and_metadata_changes_still_take_the_full_update(tmp_path: Path):
    cfg = _cfg(tmp_path)
    source = _write(cfg, "Mixed_Case.mp4", b"m" * 300000)
    db = DB(cfg.db_path)
    library = Library(db, cfg)
    library.scan()
    video_id = db.videos()[0]["id"]
    # A stale title (e.g. from an older friendly_title) is refreshed even though
    # size/mtime are unchanged.
    db.exec("UPDATE videos SET title='outdated' WHERE id=?", (video_id,))
    library.scan()
    assert db.get(video_id)["title"] == "Mixed Case"
    assert source.exists()


def test_duplicate_groups_clear_when_a_copy_goes_missing(tmp_path: Path):
    cfg = _cfg(tmp_path)
    payload = b"same-media" * 90000
    _write(cfg, "a.mp4", payload)
    copy = _write(cfg, "b.mp4", payload)
    db = DB(cfg.db_path)
    library = Library(db, cfg)
    assert library.scan()["duplicate_groups"] == 1
    assert all(row["duplicate_group"] for row in db.videos())
    copy.unlink()
    assert library.scan()["duplicate_groups"] == 0
    assert all(row["duplicate_group"] is None for row in db.videos())


def test_idle_work_strip_is_really_hidden():
    root = Path(__file__).resolve().parents[1]
    css = (root / "heretune/static/styles.css").read_text(encoding="utf-8")
    html = (root / "heretune/static/index.html").read_text(encoding="utf-8")
    # .work-strip sets display:grid, which would otherwise override [hidden]
    # and leave the "Analyzing…" card on screen while HereTune is idle.
    assert '<section class="work-strip" id="workStrip" hidden>' in html
    assert ".work-strip[hidden] { display: none; }" in css


def test_status_aggregates_extract_keys_skip_bad_json_and_refresh_on_new_ready(tmp_path: Path):
    from fastapi.testclient import TestClient

    from heretune import server
    from heretune.server import create_app, now

    cfg = _cfg(tmp_path)
    app = create_app(cfg)
    client = TestClient(app)
    db = app.state.db

    def insert(video_id: str, analysis: str | None, metadata: str | None):
        db.exec(
            """INSERT INTO videos(id,path,rel_path,title,size,mtime_ns,status,analysis_json,metadata_json,
               date_added,last_seen,last_analyzed) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
            (video_id, str(tmp_path / f"{video_id}.mp4"), f"{video_id}.mp4", video_id, 1, 1, "ready",
             analysis, metadata, now(), now(), now()),
        )

    good = {"wb_confidence": 0.8, "skin_confidence": 0.0, "sampled_frames": 10, "requested_samples": 10,
            "analysis_seconds": 20.0, "candidate_samples": 10, "frames": list(range(2000))}
    insert("a", json.dumps(good), json.dumps({"video_codec": "av1", "width": 100, "height": 50}))
    insert("b", json.dumps({**good, "wb_confidence": 0.4, "analysis_seconds": 40.0}), None)
    insert("broken", "{nope", None)
    server._ready_aggregates_cache.clear()

    status = client.get("/api/status").json()
    # Corrupt analysis_json is skipped, NULL metadata reads as empty (as before).
    assert abs(status["stats"]["average_confidence"] - 0.6) < 1e-9
    assert status["queue_eta"]["history_count"] == 2
    assert abs(status["queue_eta"]["seconds_per_sample"] - 3.0) < 1e-9

    # A newly Ready video changes the cache key, so the next poll sees it.
    insert("c", json.dumps({**good, "wb_confidence": 1.0}), None)
    status = client.get("/api/status").json()
    assert abs(status["stats"]["average_confidence"] - (0.8 + 0.4 + 1.0) / 3) < 1e-9


def test_json_fallbacks_when_sqlite_lacks_json_functions(tmp_path: Path, monkeypatch):
    import sqlite3

    from heretune.server import _iter_json_fields

    cfg = _cfg(tmp_path)
    _write(cfg, "v.mp4", b"v" * 300000)
    db = DB(cfg.db_path)
    Library(db, cfg).scan()
    db.exec("UPDATE videos SET status='ready', analysis_json=?",
            (json.dumps({"analysis_version": "x", "wb_confidence": 0.5, "big": [1, 2, 3]}),))

    real_all, real_iter = db.all, db.iter_all

    def no_json(real):
        def call(sql, parameters=()):
            if "json_" in sql:
                raise sqlite3.OperationalError("no such function: json_extract")
            return real(sql, parameters)
        return call

    monkeypatch.setattr(db, "all", no_json(real_all))
    monkeypatch.setattr(db, "iter_all", no_json(real_iter))
    assert db.scan_rows()[0]["analysis"]["analysis_version"] == "x"
    rows = list(_iter_json_fields(
        db, "SELECT {fields} FROM videos WHERE {valid}", {"analysis_json": ("wb_confidence", "missing")}
    ))
    assert rows == [{"analysis_json": {"wb_confidence": 0.5}}]

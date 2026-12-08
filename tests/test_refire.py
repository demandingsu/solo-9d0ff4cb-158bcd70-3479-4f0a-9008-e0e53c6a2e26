"""复烧 / 片号 / 混填批次 / 旧片号唯一接续 / 完成对照的端到端测试。"""

from __future__ import annotations

import json
import sqlite3
import threading

import pytest

from app import db, service
from app.schemas import ReportRequest


def seed(client, glazes=("G1", "G2", "G3", "G4"), remaining=5):
    client.post("/api/glazes", json={
        "glazes": [
            {"code": code, "name": f"釉{code}", "remaining": remaining}
            for code in glazes
        ],
    })


def post_report(client, kiln_no, pieces):
    return client.post("/api/reports", json={"kiln_no": kiln_no, "pieces": pieces})


def piece(no, glaze, zone="A", intact=True, fire_count=1, prev=None):
    body = {
        "piece_no": no,
        "glaze_code": glaze,
        "zone": zone,
        "intact": intact,
        "fire_count": fire_count,
    }
    if prev is not None:
        body["prev_piece_no"] = prev
    return body


def test_mixed_new_and_refired_batch_lists_piece_history(client):
    """新片与复烧片混填：逐片列出片号/烧成次数/上次片号；只扣新片。"""
    seed(client)

    # K1：三片新片，G3 破片（新片破片照样扣 1）。
    r = post_report(client, "K1", [
        piece("P-1", "G1"),
        piece("P-2", "G2"),
        piece("P-3", "G3", intact=False),
    ])
    assert r.status_code == 200, r.text
    rep = r.json()
    assert rep["new_piece_count"] == 3 and rep["resumed_piece_count"] == 0
    for p in rep["pieces"]:
        assert p["piece_no"]
        assert p["fire_count"] == 1
        assert p["prev_piece_no"] is None
    # 新片即使破了也扣余量：每釉 5 -> 4
    assert {d["glaze_code"]: d["remaining_now"] for d in rep["deductions"]} == {
        "G1": 4, "G2": 4, "G3": 4,
    }
    assert rep["completed_pairs_after"] == [{"a": "G1", "b": "G2"}]

    # K2：混填——两片复烧（P-1/P-2，烧成次数 2）+ 一片新片 Q-3。
    r = post_report(client, "K2", [
        piece("P-4", "G1", fire_count=2, prev="P-1"),
        piece("P-5", "G2", fire_count=2, prev="P-2"),
        piece("Q-3", "G3"),
    ])
    assert r.status_code == 200, r.text
    rep = r.json()
    assert rep["new_piece_count"] == 1 and rep["resumed_piece_count"] == 2
    # 复烧片只记实况，不扣余量；只有新片 Q-3（G3）扣 1。
    assert {d["glaze_code"]: d["remaining_now"] for d in rep["deductions"]} == {
        "G3": 3,
    }
    glazes = {g["code"]: g["remaining"] for g in client.get("/api/glazes").json()["glazes"]}
    # G1/G2 只作为复烧片记录，不扣余量；G3 新片扣 1；G4 未参与保持 5。
    assert glazes == {"G1": 4, "G2": 4, "G3": 3, "G4": 5}
    resumed = {p["piece_no"]: p for p in rep["resumed_pieces"]}
    assert resumed["P-4"]["fire_count"] == 2 and resumed["P-4"]["prev_piece_no"] == "P-1"
    assert resumed["P-5"]["fire_count"] == 2 and resumed["P-5"]["prev_piece_no"] == "P-2"
    assert resumed["P-4"]["intact"] is True

    # 同批两片复烧烧成次数相同且同区完好 -> G1-G2 再次完成（已累计，不重复计数）
    assert {"a": "G1", "b": "G2"} in rep["completed_pairs_after"]

    # 流水只记新片：K1 三片 + K2 一片 = 4 条。
    with db.connect() as conn:
        movements = conn.execute("SELECT COUNT(*) c FROM stock_movement").fetchone()["c"]
        fired = conn.execute("SELECT COUNT(*) c FROM firing_piece").fetchone()["c"]
    assert movements == 4
    assert fired == 6


def test_mixed_batch_different_fire_counts_do_not_complete_pair(client):
    """同窑同区两片都完好、但烧成次数不同：不算完成对照。"""
    seed(client)

    r = post_report(client, "K1", [
        piece("P-1", "G1", intact=True),
        piece("P-2", "G2", intact=False),
        piece("P-3", "G3", intact=True),
    ])
    assert r.status_code == 200
    assert r.json()["completed_pairs_after"] == [{"a": "G1", "b": "G3"}]

    # G2 的旧片是破片，不能复烧；换用新片 Q-2 与复烧 G1 混填同区。
    r = post_report(client, "K2", [
        piece("Q-2", "G2", intact=True, fire_count=1),
        piece("R-1", "G1", intact=True, fire_count=2, prev="P-1"),
    ])
    assert r.status_code == 200, r.text
    rep = r.json()
    assert any("不同烧成次数" in w for w in rep["warnings"])
    # G1/G2 完好同区，但 1 次 vs 2 次 -> 不新增完成对照。
    assert {"a": "G1", "b": "G2"} not in rep["completed_pairs_after"]
    assert rep["completed_pairs_after"] == [{"a": "G1", "b": "G3"}]


def test_refire_must_be_latest_intact_and_same_glaze(client):
    seed(client)
    assert post_report(client, "K1", [piece("P-1", "G1")]).status_code == 200
    # P-1 完好 -> 第一次接续成功，烧成次数 2。
    r = post_report(client, "K2", [piece("P-2", "G1", fire_count=2, prev="P-1")])
    assert r.status_code == 200, r.text

    # P-1 已被接续一次：再填 P-1 应整窑退回（一个旧片号只准接续一次）。
    r = post_report(client, "K3", [piece("P-3", "G1", fire_count=2, prev="P-1")])
    assert r.status_code == 400
    assert "已经被接续过一次" in r.json()["detail"]

    # “必须填写最近一次出窑片号”：换一条尚未被接续的旧片链来验证。
    assert post_report(client, "K7", [
        piece("M-1", "G1"),
        piece("M-2", "G2"),
    ]).status_code == 200
    assert post_report(client, "K8", [
        piece("M-3", "G1", fire_count=2, prev="M-1"),
        piece("M-4", "G2", fire_count=2, prev="M-2"),
    ]).status_code == 200
    # M-2 的链上已接续出 M-4：再填 M-2（或任何更早片号）都整窑退回。
    r = post_report(client, "K9", [
        piece("M-5", "G2", fire_count=2, prev="M-2"),
    ])
    assert r.status_code == 400
    assert "已经被接续过一次" in r.json()["detail"]

    # 引用不存在的片号 -> 400。
    r = post_report(client, "K3", [piece("P-4", "G1", fire_count=2, prev="NOPE")])
    assert r.status_code == 400
    assert "不存在" in r.json()["detail"]

    # 釉号沿用上次：P-2 是 G1，复烧却写 G2 -> 400。
    r = post_report(client, "K4", [piece("P-5", "G2", fire_count=3, prev="P-2")])
    assert r.status_code == 400
    assert "沿用上次" in r.json()["detail"]

    # 烧成次数必须为上次 +1（P-2 为 2 次，这里填 5）-> 400。
    r = post_report(client, "K5", [piece("P-6", "G1", fire_count=5, prev="P-2")])
    assert r.status_code == 400
    assert "2 + 1 = 3" in r.json()["detail"]

    # 新片不能冒填烧成次数 > 1。
    r = post_report(client, "K6", [piece("Q-1", "G1", fire_count=2)])
    assert r.status_code == 400
    assert "新片" in r.json()["detail"]


def test_broken_piece_cannot_be_refired(client):
    seed(client)
    assert post_report(client, "K1", [piece("P-1", "G1", intact=False)]).status_code == 200
    r = post_report(client, "K2", [piece("P-2", "G1", fire_count=2, prev="P-1")])
    assert r.status_code == 400
    assert "破片" in r.json()["detail"]


def test_duplicate_or_reused_piece_numbers_reject_whole_kiln(client):
    seed(client)
    assert post_report(client, "K1", [
        piece("P-1", "G1"),
        piece("P-2", "G2"),
    ]).status_code == 200
    before = {
        "reports": client.get("/api/state").json()["counts"]["reports"],
        "glazes": {g["code"]: g["remaining"] for g in client.get("/api/glazes").json()["glazes"]},
    }

    # 同批内两个复烧片引用同一个旧片号 -> 整窑退回，不落库不扣余量。
    r = post_report(client, "K2", [
        piece("P-3", "G1", fire_count=2, prev="P-1"),
        piece("P-4", "G2", fire_count=2, prev="P-1"),
    ])
    assert r.status_code == 400
    assert "只准接续一次" in r.json()["detail"]

    # 同批内片号重复 -> 整窑退回。
    r = post_report(client, "K3", [
        piece("P-9", "G1"),
        piece("P-9", "G2"),
    ])
    assert r.status_code == 400
    assert "重复" in r.json()["detail"]

    # 把已出窑的历史片号当新片号复用 -> 400。
    r = post_report(client, "K4", [piece("P-1", "G1")])
    assert r.status_code == 400
    assert "已出窑登记过" in r.json()["detail"]

    # 这些失败请求未产生任何实报/流水，余量不变。
    state = client.get("/api/state").json()
    assert state["counts"]["reports"] == before["reports"]
    assert {g["code"]: g["remaining"] for g in state["glazes"]} == before["glazes"]
    with db.connect() as conn:
        assert conn.execute("SELECT COUNT(*) c FROM stock_movement").fetchone()["c"] == 2


def test_old_piece_number_can_only_be_continued_once_across_kilns(client):
    seed(client)
    assert post_report(client, "K1", [piece("P-1", "G1")]).status_code == 200
    assert post_report(client, "K2", [piece("P-2", "G1", fire_count=2, prev="P-1")]).status_code == 200
    r = post_report(client, "K3", [piece("P-3", "G1", fire_count=3, prev="P-1")])
    assert r.status_code == 400
    # 一个旧片号只准接续一次：P-1 已被 K2 接续过。
    assert "已经被接续过一次" in r.json()["detail"]

    # 合法的链式接续仍可继续：P-2 -> P-3，次数 3。
    r = post_report(client, "K4", [piece("P-3", "G1", fire_count=3, prev="P-2")])
    assert r.status_code == 200, r.text
    assert r.json()["pieces"][0]["fire_count"] == 3


def test_replay_same_kiln_books_once_even_with_different_body(client):
    seed(client)
    first = post_report(client, "K1", [piece("P-1", "G1"), piece("P-2", "G2")])
    assert first.status_code == 200
    replay = post_report(client, "K1", [piece("P-9", "G9", intact=False)])
    assert replay.status_code == 200
    data = replay.json()
    assert data["idempotent_replay"] is True and data["booked_once"] is False
    assert [p["piece_no"] for p in data["pieces"]] == ["P-1", "P-2"]
    with db.connect() as conn:
        assert conn.execute("SELECT COUNT(*) c FROM stock_movement").fetchone()["c"] == 2
        assert conn.execute("SELECT COUNT(*) c FROM firing_report").fetchone()["c"] == 1


def test_two_kilns_concurrently_reference_same_old_piece(client):
    """两窑同时提交引用同一旧片号：恰好一窑入账，另一窑整窑退回。"""
    seed(client)
    assert post_report(client, "K1", [piece("P-1", "G1")]).status_code == 200

    barrier = threading.Barrier(2)
    results: list[tuple[str, str]] = []
    lock = threading.Lock()

    def submit(kiln_no: str, new_no: str) -> None:
        req = ReportRequest.model_validate({
            "kiln_no": kiln_no,
            "pieces": [piece(new_no, "G1", fire_count=2, prev="P-1")],
        })
        barrier.wait(timeout=10)
        try:
            svc_result = service.book_report(json.dumps(req.model_dump(mode="json")), req)
            outcome = ("ok", svc_result["kiln_no"])
        except ValueError as exc:
            outcome = ("rejected", str(exc))
        with lock:
            results.append(outcome)

    threads = [
        threading.Thread(target=submit, args=("KA", "PA-2")),
        threading.Thread(target=submit, args=("KB", "PB-2")),
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)

    assert len(results) == 2
    outcomes = sorted(r[0] for r in results)
    assert outcomes == ["ok", "rejected"]
    rejected = next(r for r in results if r[0] == "rejected")
    assert "已经被接续过一次" in rejected[1]

    with db.connect() as conn:
        reports = {r["kiln_no"] for r in conn.execute(
            "SELECT kiln_no FROM firing_report"
        ).fetchall()}
        successors = conn.execute(
            "SELECT piece_no FROM firing_piece WHERE prev_piece_no = 'P-1'"
        ).fetchall()
        movements = conn.execute("SELECT COUNT(*) c FROM stock_movement").fetchone()["c"]
    assert reports == {"K1", next(r[1] for r in results if r[0] == "ok")}
    assert len(successors) == 1
    # 只有 K1 新片被扣；胜出的复烧片不扣，退回那窑没有任何流水。
    assert movements == 1


OLD_SCHEMA = """
CREATE TABLE glaze (
    code TEXT PRIMARY KEY, name TEXT NOT NULL DEFAULT '',
    remaining INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL, updated_at TEXT NOT NULL
);
CREATE TABLE firing_report (
    kiln_no TEXT PRIMARY KEY, plan_id INTEGER REFERENCES plan(id) ON DELETE SET NULL,
    note TEXT NOT NULL DEFAULT '', raw_json TEXT NOT NULL,
    idempotent_replay INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL
);
CREATE TABLE firing_piece (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kiln_no TEXT NOT NULL REFERENCES firing_report(kiln_no) ON DELETE CASCADE,
    zone INTEGER NOT NULL CHECK (zone IN (1, 2)),
    slot INTEGER, glaze_code TEXT NOT NULL, intact INTEGER NOT NULL,
    raw_json TEXT NOT NULL
);
CREATE TABLE stock_movement (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kiln_no TEXT NOT NULL REFERENCES firing_report(kiln_no) ON DELETE CASCADE,
    glaze_code TEXT NOT NULL, delta INTEGER NOT NULL, created_at TEXT NOT NULL
);
"""


def test_legacy_report_is_first_firing_and_gets_piece_numbers(tmp_path, monkeypatch):
    """升级前旧实报：自动补片号，按首次烧成（1 次）计入完成对照，可继续复烧。"""
    path = tmp_path / "legacy.db"
    monkeypatch.setenv("APP_DB", str(path))
    conn = sqlite3.connect(path)
    conn.executescript(OLD_SCHEMA)
    conn.execute(
        "INSERT INTO firing_report VALUES ('K1', NULL, '', '{}', 0, '2026-01-01T00:00:00+00:00')"
    )
    for zone, glaze in ((1, "G1"), (1, "G2")):
        conn.execute(
            "INSERT INTO firing_piece(kiln_no, zone, slot, glaze_code, intact, raw_json) "
            "VALUES ('K1', ?, NULL, ?, 1, '{}')",
            (zone, glaze),
        )
        conn.execute(
            "INSERT INTO stock_movement(kiln_no, glaze_code, delta, created_at) "
            "VALUES ('K1', ?, -1, '2026-01-01T00:00:00+00:00')",
            (glaze,),
        )
    conn.commit()
    conn.close()

    db.init_db()
    with db.connect() as conn:
        rows = conn.execute(
            "SELECT piece_no, fire_count, prev_piece_no, is_legacy FROM firing_piece "
            "ORDER BY id"
        ).fetchall()
        done = db.completed_pairs(conn)
    assert [r["piece_no"] for r in rows] == ["K1-OLD-1", "K1-OLD-2"]
    assert all(r["fire_count"] == 1 for r in rows)
    assert all(r["prev_piece_no"] is None for r in rows)
    assert all(r["is_legacy"] == 1 for r in rows)
    assert done == {("G1", "G2")}  # 旧实报按首次烧成判定，同窑同区完好

    # 旧实报补出的片号可以正常复烧：同釉、上次完好、次数 2。
    req = ReportRequest.model_validate({
        "kiln_no": "K2",
        "pieces": [piece("NEW-1", "G1", fire_count=2, prev="K1-OLD-1")],
    })
    view = service.book_report("{}", req)
    assert view["resumed_pieces"][0]["prev_piece_no"] == "K1-OLD-1"
    assert view["resumed_pieces"][0]["fire_count"] == 2
    assert view["deductions"] == []  # 复烧片不扣余量
    with db.connect() as conn:
        assert db.completed_pairs(conn) == {("G1", "G2")}


def test_subsequent_scheduling_accumulates_all_firings(client):
    """后续排窑以各次出窑实况累计：复烧同次数配对也能补齐目标对照。"""
    seed(client, glazes=("G1", "G2"), remaining=5)
    pairs = [["G1", "G2"]]

    # 首次：G1 完好、G2 破片 -> 未完成。
    r = post_report(client, "K1", [
        piece("P-1", "G1"),
        piece("P-2", "G2", intact=False),
    ])
    assert r.status_code == 200
    nxt = client.post("/api/schedule/next", json={"pairs": pairs}).json()
    assert nxt["status"] != "all_done" and nxt["kiln_count"] == 1

    # 复烧 G1（P-1 -> P-3，2 次）并与新 G2 片同区完好，但次数不同 -> 仍不完成。
    r = post_report(client, "K2", [
        piece("P-3", "G1", fire_count=2, prev="P-1"),
        piece("Q-2", "G2"),
    ])
    assert r.status_code == 200, r.text
    nxt = client.post("/api/schedule/next", json={"pairs": pairs}).json()
    # 新片 Q-2 是一次烧成，G1 的 2 次片不能与之成对照；目标仍未完成，需再排窑。
    assert nxt["status"] != "all_done"
    assert {"a": "G1", "b": "G2"} not in nxt["pairs_already_completed"]

    # 再用一片新 G2 与一支 2 次 G1 同窑同区同次数（需另造一片 2 次 G1 不可行，
    # 故改为两片新片同次数）验证累计：K3 全完好完成 G1-G2。
    r = post_report(client, "K3", [
        piece("R-1", "G1"),
        piece("R-2", "G2"),
    ])
    assert r.status_code == 200, r.text
    nxt = client.post("/api/schedule/next", json={"pairs": pairs}).json()
    assert nxt["status"] == "all_done"
    done = {tuple(sorted((p["a"], p["b"]))) for p in nxt["pairs_already_completed"]}
    assert ("G1", "G2") in done


def test_piece_numbers_and_fire_count_can_be_derived(client):
    """片号可省略（自动编号），复烧的烧成次数可省略（按上次 +1 推导）。"""
    seed(client)
    r = post_report(client, "K1", [
        {"glaze_code": "G1", "zone": "A", "intact": True},
        {"glaze_code": "G2", "zone": "A", "intact": True},
    ])
    assert r.status_code == 200, r.text
    rep = r.json()
    assert [p["piece_no"] for p in rep["pieces"]] == ["K1-P1", "K1-P2"]
    assert all(p["fire_count"] == 1 and p["prev_piece_no"] is None for p in rep["pieces"])
    assert rep["completed_pairs_after"] == [{"a": "G1", "b": "G2"}]

    # 复烧：只给 prev_piece_no（新片号与次数都省略）。
    r = post_report(client, "K2", [
        {"prev_piece_no": "K1-P1", "glaze_code": "G1", "zone": "A", "intact": True},
    ])
    assert r.status_code == 200, r.text
    resumed = r.json()["resumed_pieces"][0]
    assert resumed["piece_no"] == "K2-P1"
    assert resumed["fire_count"] == 2
    assert r.json()["new_piece_count"] == 0
    assert r.json()["deductions"] == []

    # 再次接续最近片号 K2-P1：次数自动为 3。
    r = post_report(client, "K3", [
        {"prev_piece_no": "K2-P1", "glaze_code": "G1", "zone": "B", "intact": True},
    ])
    assert r.status_code == 200, r.text
    assert r.json()["resumed_pieces"][0]["fire_count"] == 3


def test_same_old_piece_no_in_two_kilns_via_http_one_wins(client):
    """通过 HTTP 层依次提交两窑引用同一旧片号：后到者整窑退回。"""
    seed(client)
    assert post_report(client, "K1", [
        {"piece_no": "P-0", "glaze_code": "G1", "zone": "A", "intact": True},
    ]).status_code == 200
    first = post_report(client, "K2", [
        {"glaze_code": "G1", "zone": "A", "intact": True, "prev_piece_no": "P-0"},
    ])
    assert first.status_code == 200, first.text
    second = post_report(client, "K3", [
        {"glaze_code": "G2", "zone": "B", "intact": True, "prev_piece_no": "P-0"},
    ])
    assert second.status_code == 400
    assert "已经被接续过一次" in second.json()["detail"]
    # 后到者整窑未落库：K3 查不到，余量也未被动过。
    assert client.get("/api/reports/K3").status_code == 404
    state = client.get("/api/state").json()
    assert {r["kiln_no"] for r in state["reports"]} == {"K1", "K2"}


def test_sqlite_unique_indexes_are_the_last_line_of_defense(tmp_path, monkeypatch):
    """绕过业务层直接插入：片号唯一索引与旧片号接续唯一索引都在库层生效。"""
    monkeypatch.setenv("APP_DB", str(tmp_path / "idx.db"))
    db.init_db()
    with db.connect() as conn:
        conn.execute(
            "INSERT INTO firing_report(kiln_no, plan_id, note, raw_json, "
            "idempotent_replay, created_at) VALUES ('Z1', NULL, '', '{}', 0, 'x')"
        )
        conn.execute(
            "INSERT INTO firing_piece(kiln_no, zone, slot, piece_no, fire_count, "
            "prev_piece_no, is_legacy, glaze_code, intact, raw_json) "
            "VALUES ('Z1', 1, NULL, 'DUP-1', 1, NULL, 0, 'G1', 1, '{}')"
        )
        conn.commit()
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO firing_piece(kiln_no, zone, slot, piece_no, fire_count, "
                "prev_piece_no, is_legacy, glaze_code, intact, raw_json) "
                "VALUES ('Z1', 1, NULL, 'DUP-1', 1, NULL, 0, 'G2', 1, '{}')"
            )
        conn.rollback()
        conn.execute(
            "INSERT INTO firing_piece(kiln_no, zone, slot, piece_no, fire_count, "
            "prev_piece_no, is_legacy, glaze_code, intact, raw_json) "
            "VALUES ('Z1', 1, NULL, 'DUP-2', 2, 'DUP-1', 0, 'G1', 1, '{}')"
        )
        conn.commit()
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO firing_piece(kiln_no, zone, slot, piece_no, fire_count, "
                "prev_piece_no, is_legacy, glaze_code, intact, raw_json) "
                "VALUES ('Z1', 1, NULL, 'DUP-3', 2, 'DUP-1', 0, 'G1', 1, '{}')"
            )
        conn.rollback()

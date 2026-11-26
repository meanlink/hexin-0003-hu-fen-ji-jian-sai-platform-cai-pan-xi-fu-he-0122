"""In-memory fake DB exercising the reference-withdrawal calibration flow.

Runs with the stdlib only: python3 -I tests/test_calibration_flow.py
The harness mimics the subset of psycopg Session / SQL semantics the fencing
modules rely on, including SELECT ... FOR UPDATE row locking.
"""
import json
import sys
import types
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "backend"))

# The environment may not have fastapi installed; stub the single symbol used
# by fencing.calibration so the domain logic can run under the stdlib only.
try:
    from fastapi import HTTPException
except Exception:  # pragma: no cover
    class HTTPException(Exception):
        def __init__(self, status_code, detail):
            self.status_code = status_code
            self.detail = detail
            super().__init__(detail)

    fastapi_stub = types.ModuleType("fastapi")
    fastapi_stub.HTTPException = HTTPException
    sys.modules["fastapi"] = fastapi_stub

    # infra.db imports the drivers at module load; stub them for the logic test.
    for driver in ("psycopg", "pymysql"):
        sys.modules[driver] = types.ModuleType(driver)
    psycopg_rows = types.ModuleType("psycopg.rows")
    psycopg_rows.dict_row = lambda: None
    sys.modules["psycopg.rows"] = psycopg_rows
    sys.modules["psycopg"].rows = psycopg_rows

from fencing import calibration  # noqa: E402


class FakeDB:
    """Minimal SQL-ish store keyed on the exact statements used by calibration.py."""

    def __init__(self):
        self.calls = []          # dict rows with bout_code/touch/seat_code/measured_ms/reference_ms
        self.bouts = set()
        self.calibrations = {}   # signature -> row
        self.withdrawals = []    # dict rows
        self._withdrawal_id = 0
        self.gate_depth = 0
        self.now = "2026-11-26 12:00:00"
        # 测试开关：模拟「拟合开算后、提交前才发生撤回」的竞态，
        # REFERENCE 仍返回含撤回剑的样本，但开放撤回集合已包含该剑。
        self.tainted_fit_mode = False

    # -- helpers -------------------------------------------------------------
    def _next_withdrawal_id(self):
        self._withdrawal_id += 1
        return self._withdrawal_id

    def one(self, sql, params=()):
        rows = self._run(sql, params)
        return rows[0] if rows else None

    def all(self, sql, params=()):
        return self._run(sql, params)

    def execute(self, sql, params=()):
        compact = " ".join(sql.split())
        params = tuple(params)
        if compact.startswith("INSERT INTO reference_withdrawals"):
            bout_code, touch, reason, actor = params
            self.withdrawals.append({
                "id": self._next_withdrawal_id(), "bout_code": bout_code, "touch": touch,
                "reason": reason, "corrected_reference_ms": None, "withdrawn_by": actor,
                "withdrawn_at": self.now, "restored_by": None, "restored_at": None,
            })
            return 1
        if compact.startswith("UPDATE reference_withdrawals"):
            corrected, actor, wid = params
            for row in self.withdrawals:
                if row["id"] == wid:
                    row["corrected_reference_ms"] = corrected
                    row["restored_by"] = actor
                    row["restored_at"] = self.now
            return 1
        if compact.startswith("INSERT INTO calibrations"):
            signature, sample_count, rmse, result = params[:4]
            is_disabled_sql = "'disabled'" in compact
            if "ON CONFLICT (signature) DO UPDATE" in compact and signature in self.calibrations:
                row = self.calibrations[signature]
                if is_disabled_sql:
                    row["status"] = "disabled"
                    row["disabled_reason"] = params[-1]
                    row["disabled_at"] = row["disabled_at"] or self.now
                else:
                    row["status"] = "active"
                    row["disabled_reason"] = None
                    row["disabled_at"] = None
                return 1
            if "ON CONFLICT" in compact and signature in self.calibrations:
                return 0
            status = "disabled" if is_disabled_sql else "active"
            reason = params[4] if is_disabled_sql else None
            self.calibrations[signature] = {
                "signature": signature, "sample_count": sample_count, "rmse": rmse,
                "result": result, "status": status, "disabled_reason": reason,
                "disabled_at": self.now if status == "disabled" else None, "saved_at": self.now,
            }
            return 1
        if compact.startswith("UPDATE calibrations"):
            reason, signature = params
            row = self.calibrations.get(signature)
            if row and row["status"] == "active":
                row["status"] = "disabled"
                row["disabled_reason"] = reason
                row["disabled_at"] = self.now
                return 1
            return 0
        raise AssertionError(f"unexpected execute: {compact[:80]}")

    # -- statement router ----------------------------------------------------
    def _run(self, sql, params):
        compact = " ".join(sql.split())
        if compact == calibration.GATE:
            # Same-transaction re-locking is allowed; the Tx context resets depth on exit.
            self.gate_depth += 1
            return [{"gate_key": "reference"}]
        if compact.startswith("SELECT c.bout_code AS bout_code"):
            return self._reference_rows()
        if compact == calibration.WITHDRAWALS:
            return list(reversed(self.withdrawals))
        if compact.startswith("SELECT * FROM reference_withdrawals WHERE"):
            bout_code, touch = params
            return [dict(r) for r in self.withdrawals
                    if r["bout_code"] == bout_code and r["touch"] == touch]
        if compact.startswith(calibration.WITHDRAWALS + " WHERE"):
            if "id=" in compact:
                wid = params[0]
                return [dict(r) for r in self.withdrawals if r["id"] == wid]
            bout_code, touch = params
            return [dict(r) for r in self.withdrawals
                    if r["bout_code"] == bout_code and r["touch"] == touch]
        if compact.startswith("SELECT bout_code, touch FROM reference_withdrawals"):
            return [{"bout_code": r["bout_code"], "touch": r["touch"]}
                    for r in self.withdrawals if r["corrected_reference_ms"] is None]
        if compact.startswith("SELECT id FROM reference_withdrawals"):
            bout_code, touch = params
            return [{"id": r["id"]} for r in self.withdrawals
                    if r["bout_code"] == bout_code and r["touch"] == touch]
        if compact.startswith("SELECT signature, result FROM calibrations WHERE status='active'"):
            return [{"signature": r["signature"], "result": r["result"]}
                    for r in self.calibrations.values() if r["status"] == "active"]
        if compact.startswith("SELECT result, status, disabled_reason, saved_at FROM calibrations"):
            rows = list(self.calibrations.values())
            if "status='active'" in compact:
                rows = [r for r in rows if r["status"] == "active"]
            rows.sort(key=lambda r: (r["saved_at"], r["signature"]), reverse=True)
            return [dict(r) for r in rows[:1]]
        if compact.startswith("SELECT 1 FROM calls"):
            bout_code, touch = params
            return [{"?column?": 1}] if any(
                c["bout_code"] == bout_code and c["touch"] == touch
                and c["reference_ms"] is not None for c in self.calls) else []
        if compact.startswith("SELECT * FROM bouts"):
            return [{"code": params[0]}] if params and params[0] in self.bouts else []
        raise AssertionError(f"unexpected query: {compact[:80]}")

    def _reference_rows(self):
        open_pairs = {(r["bout_code"], r["touch"])
                      for r in self.withdrawals if r["corrected_reference_ms"] is None}
        corrected = {(r["bout_code"], r["touch"]): r["corrected_reference_ms"]
                     for r in self.withdrawals if r["corrected_reference_ms"] is not None}
        rows = []
        for call in self.calls:
            if call["reference_ms"] is None:
                continue
            pair = (call["bout_code"], call["touch"])
            if pair in open_pairs and not self.tainted_fit_mode:
                continue
            row = dict(call)
            if pair in corrected:
                row["reference_ms"] = corrected[pair]
            rows.append(row)
        rows.sort(key=lambda c: (c["bout_code"], c["touch"], c["seat_code"]))
        return rows[:1200]

    def release_gate(self):
        self.gate_depth = 0


class Tx:
    def __init__(self, db):
        self.db = db

    def __enter__(self):
        return self.db

    def __exit__(self, *exc):
        self.db.release_gate()
        return False


def patch_tx(monkeypatch_db):
    # tx() must itself be a context manager yielding the shared FakeDB.
    monkeypatch_db._tx = Tx(monkeypatch_db)
    calibration.tx = lambda: monkeypatch_db._tx


def seed_dataset(db):
    """2 bouts x 4 touches x 3 seats, all with paired references (36 samples)."""
    db.bouts.update({"B1", "B2"})
    for bi, bout in enumerate(("B1", "B2")):
        for touch in range(1, 5):
            for si, seat in enumerate(("R01", "R02", "R03")):
                ref = 12 * touch - 32
                measured = ref + (17, -4, 5)[si] + bi * 5 + touch % (si + 2)
                db.calls.append({
                    "bout_code": bout, "touch": touch, "seat_code": seat,
                    "measured_ms": measured, "reference_ms": ref,
                })


def check(label, condition):
    if not condition:
        raise AssertionError(f"FAILED: {label}")
    print(f"  ok - {label}")


def main():
    db = FakeDB()
    patch_tx(db)
    seed_dataset(db)

    print("1) 初始拟合成功并发布生效校准")
    result = calibration.compute({})
    check("校准样本数为 24", result["sample_count"] == 24)
    check("结果携带入样清单", len(result["samples"]) == 24)
    desk = calibration.desk(db)
    check("初始校准处于 active", desk["active"] is not None and desk["latest"]["status"] == "active")
    first_sig = desk["latest"]["signature"]

    print("2) 撤回一剑基准：含该剑样本的现行校准立即停用，标明原因")
    withdrawn = calibration.withdraw_reference(db, "B1", 2, "回放组确认该剑计时基准标错", "admin@demo.test")
    check("撤回记录留痕且未补录", withdrawn["corrected_reference_ms"] is None)
    check("封存原判仍保留旧基准", all(c["reference_ms"] is not None for c in db.calls if c["bout_code"] == "B1" and c["touch"] == 2))
    desk = calibration.desk(db)
    check("无生效校准", desk["active"] is None)
    check("最近校准已停用", desk["latest"]["status"] == "disabled")
    check("停用原因为撤回基准", desk["latest"]["disabled_reason"] == calibration.WITHDRAWN_REASON)
    check("该剑样本已移出有效样本", all(
        not (r["bout_code"] == "B1" and r["touch"] == 2) for r in db._reference_rows()))

    print("3) 撤回期间重算：被撤回剑的样本不入样，未污染的结果仍可上线")
    recomputed = calibration.compute({})
    check("重算仍可出结果（撤回 1 剑移除 3 席样本，24-3=21）", recomputed["sample_count"] == 21)
    check("重算结果不含被撤回剑的样本", all(
        not (s["bout_code"] == "B1" and s["touch"] == 2) for s in recomputed["samples"]))
    # 该结果本身不依赖撤回样本，按规则可以 active；但旧校准仍停用
    desk = calibration.desk(db)
    check("重算结果未使用撤回基准，可生效", desk["active"] is not None)
    check("旧停用校准保持停用", db.calibrations[first_sig]["status"] == "disabled")

    print("4) 重复撤回被拒绝")
    try:
        calibration.withdraw_reference(db, "B1", 2, "再次撤回", "admin@demo.test")
        raise AssertionError("应拒绝重复撤回")
    except HTTPException as exc:
        check(f"重复撤回返回 409（实际 {exc.status_code}）", exc.status_code == 409)

    print("5) 不存在基准的剑不能撤回")
    try:
        calibration.withdraw_reference(db, "B1", 9, "无基准", "admin@demo.test")
        raise AssertionError("应拒绝无基准撤回")
    except HTTPException as exc:
        check(f"无基准撤回返回 404（实际 {exc.status_code}）", exc.status_code == 404)

    print("6) 补录正确基准后，样本以新基准重新入样，需重新拟合才发布")
    restored = calibration.restore_reference(db, "B1", 2, -5, "admin@demo.test")
    check("补录值落台账", restored["corrected_reference_ms"] == -5)
    rows = db._reference_rows()
    target = [r for r in rows if r["bout_code"] == "B1" and r["touch"] == 2]
    check("该剑 3 席样本全部恢复", len(target) == 3)
    check("恢复样本使用补录基准", all(r["reference_ms"] == -5 for r in target))
    check("旧校准不会因补录自动复活", db.calibrations[first_sig]["status"] == "disabled")
    new_result = calibration.compute({})
    check("重算样本回到 24 条", new_result["sample_count"] == 24)
    desk = calibration.desk(db)
    check("新校准生效发布", desk["active"] is not None and desk["active"]["status"] == "active")
    check("新指纹不同于停用旧指纹", desk["active"]["signature"] != first_sig)

    print("7) 旧校准查不清入样清单时，撤回一律停用（unverifiable）")
    legacy_sig = "legacy-without-provenance"
    db.calibrations[legacy_sig] = {
        "signature": legacy_sig, "sample_count": 24, "rmse": 1.0,
        "result": json.dumps({"signature": legacy_sig, "sample_count": 24}),
        "status": "active", "disabled_reason": None, "disabled_at": None, "saved_at": db.now,
    }
    calibration.withdraw_reference(db, "B2", 3, "另一场的基准也存疑", "admin@demo.test")
    check("无清单旧校准被停用", db.calibrations[legacy_sig]["status"] == "disabled")
    check("停用原因为查不清", db.calibrations[legacy_sig]["disabled_reason"] == calibration.UNVERIFIABLE_REASON)

    print("8) 竞态：拟合开算后基准才撤回，含撤回样本的结果即使提交也停用、不能上线")
    db3 = FakeDB()
    patch_tx(db3)
    seed_dataset(db3)
    calibration.compute({})  # 先有一份生效校准
    # 撤回 B1 第 3 剑
    calibration.withdraw_reference(db3, "B1", 3, "回放组在任务开算后才撤回", "admin@demo.test")
    desk = calibration.desk(db3)
    check("撤回后旧校准立即停用", desk["active"] is None)
    # 模拟排队/开算期间撤回：拟合读到的样本仍含该剑（快照早于撤回）
    db3.tainted_fit_mode = True
    tainted = calibration.compute({})
    db3.tainted_fit_mode = False
    check("污染拟合仍产出 24 条样本", tainted["sample_count"] == 24)
    check("污染样本确实包含撤回剑", any(
        s["bout_code"] == "B1" and s["touch"] == 3 for s in tainted["samples"]))
    stored = db3.calibrations[tainted["signature"]]
    check("污染结果落库即停用", stored["status"] == "disabled")
    check("停用原因标明撤回基准", stored["disabled_reason"] == calibration.WITHDRAWN_REASON)
    check("校准台没有任何生效校准", calibration.desk(db3)["active"] is None)

    print("9) validate_ready 成对判读门槛")
    # 撤回两剑后 B1 仅剩 2 剑成对，仍满足；先测不足场景：清空成对话术
    calibration.restore_reference(db, "B2", 3, 10, "admin@demo.test")
    db2 = FakeDB()
    patch_tx(db2)
    db2.bouts.add("X1")
    for si, seat in enumerate(("R01", "R02")):
        db2.calls.append({"bout_code": "X1", "touch": 1, "seat_code": seat,
                          "measured_ms": 10 + si, "reference_ms": 5})
    try:
        calibration.validate_ready(db2)
        raise AssertionError("应拒绝不足样本")
    except HTTPException as exc:
        check(f"样本不足返回 409（实际 {exc.status_code}）", exc.status_code == 409)

    print("\n全部通过 ✔")


if __name__ == "__main__":
    main()

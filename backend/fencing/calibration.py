from fastapi import HTTPException
import json

from infra.db import tx
from .ridge import fit

# 停用原因（落库，保持简短稳定）：
WITHDRAWN_REASON = "withdrawn_ref"       # 校准入样使用了已撤回且未补录正确基准的样本
UNVERIFIABLE_REASON = "unverifiable_ref"  # 旧校准没有入样清单，撤回后无法自证未用撤回基准

GATE = "SELECT gate_key FROM calibration_gates WHERE gate_key='reference' FOR UPDATE"

# 现行有效样本：基准未被撤回，或撤回后已补录正确基准（补录值覆盖原判留档里的旧基准）。
# 最多 1,200 条，与演示口径一致。
REFERENCE = """
SELECT c.bout_code AS bout_code, c.touch AS touch, c.seat_code AS seat_code,
       c.measured_ms AS measured_ms,
       COALESCE(w.corrected_reference_ms, c.reference_ms) AS reference_ms
FROM calls c
LEFT JOIN reference_withdrawals w
  ON w.bout_code = c.bout_code AND w.touch = c.touch
WHERE c.reference_ms IS NOT NULL
  AND (w.id IS NULL OR w.corrected_reference_ms IS NOT NULL)
ORDER BY c.bout_code, c.touch, c.seat_code
LIMIT 1200"""

WITHDRAWALS = "SELECT * FROM reference_withdrawals ORDER BY withdrawn_at DESC, id DESC"


def _gate(db):
    """校准拟合与基准撤回共用的行锁闸门，把两类事务串行化。"""
    db.one(GATE)


def _open_withdrawals(db):
    return db.all(
        "SELECT bout_code, touch FROM reference_withdrawals WHERE corrected_reference_ms IS NULL"
    )


def _provenance(payload):
    """从校准结果 JSON 里取入样清单；旧校准没有清单时返回 None。"""
    if isinstance(payload, str):
        payload = json.loads(payload)
    samples = payload.get("samples")
    if not isinstance(samples, list) or not samples:
        return None
    return samples


def _deactivate(db, signature, reason):
    db.execute(
        """UPDATE calibrations
        SET status='disabled', disabled_reason=%s,
            disabled_at=COALESCE(disabled_at, CURRENT_TIMESTAMP)
        WHERE signature=%s AND status='active'""",
        (reason, signature),
    )


def _deactivate_affected(db):
    """撤回后立刻停用受影响的现行校准，查得清的按入样清单判，查不清的一律停用。

    须在插入撤回记录之后、同一事务内调用，开放撤回集合天然包含本次撤回。
    """
    open_pairs = {(row["bout_code"], row["touch"]) for row in _open_withdrawals(db)}
    rows = db.all("SELECT signature, result FROM calibrations WHERE status='active'")
    for row in rows:
        samples = _provenance(row["result"])
        if samples is None:
            _deactivate(db, row["signature"], UNVERIFIABLE_REASON)
        elif any((item["bout_code"], item["touch"]) in open_pairs for item in samples):
            _deactivate(db, row["signature"], WITHDRAWN_REASON)


def compute(_payload):
    with tx() as db:
        _gate(db)
        result = fit(db.all(REFERENCE))
        tainted = {
            (item["bout_code"], item["touch"])
            for item in result["samples"]
        } & {(row["bout_code"], row["touch"]) for row in _open_withdrawals(db)}
        if tainted:
            # 撤回与拟合同时提交、或任务排队/开算期间发生撤回：结果停用，不能上线。
            db.execute(
                """INSERT INTO calibrations(signature,sample_count,rmse,result,status,disabled_reason)
                VALUES (%s,%s,%s,%s,'disabled',%s)
                ON CONFLICT (signature) DO UPDATE
                SET status='disabled', disabled_reason=%s,
                    disabled_at=COALESCE(calibrations.disabled_at, CURRENT_TIMESTAMP)""",
                (result["signature"], result["sample_count"], result["rmse"],
                 json.dumps(result), WITHDRAWN_REASON, WITHDRAWN_REASON),
            )
        else:
            db.execute(
                """INSERT INTO calibrations(signature,sample_count,rmse,result,status)
                VALUES (%s,%s,%s,%s,'active')
                ON CONFLICT (signature) DO UPDATE SET status='active',
                    disabled_reason=NULL, disabled_at=NULL""",
                (result["signature"], result["sample_count"], result["rmse"], json.dumps(result)),
            )
        return result


def _hydrate(row):
    payload = json.loads(row["result"])
    payload["status"] = row["status"]
    payload["disabled_reason"] = row["disabled_reason"]
    payload["saved_at"] = row["saved_at"]
    return payload


def latest_active(db):
    row = db.one(
        "SELECT result, status, disabled_reason, saved_at FROM calibrations "
        "WHERE status='active' ORDER BY saved_at DESC, signature DESC LIMIT 1"
    )
    return _hydrate(row) if row else None


def latest_any(db):
    row = db.one(
        "SELECT result, status, disabled_reason, saved_at FROM calibrations "
        "ORDER BY saved_at DESC, signature DESC LIMIT 1"
    )
    return _hydrate(row) if row else None


def desk(db):
    """校准页视图：现行有效校准、最近一条（可能停用）及撤回台账。"""
    newest = latest_any(db)
    return {
        "active": latest_active(db),
        "latest": newest,
        "withdrawals": db.all(WITHDRAWALS),
    }


def validate_ready(db):
    try:
        # Fit in the worker. The synchronous check only ensures that paired reference data exists.
        rows = db.all(REFERENCE)
        groups = {}
        for sample in rows:
            groups.setdefault((sample["bout_code"], sample["touch"]), []).append(sample["seat_code"])
        paired = {key: values for key, values in groups.items() if len(values) >= 2}
        if (len({key[0] for key in paired}) < 2 or len({seat for values in paired.values() for seat in values}) < 2
                or sum(map(len, paired.values())) < 6):
            raise ValueError("至少需要 2 场对阵、2 个裁判席和 6 条双方均有基准值的判读。")
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc


def withdraw_reference(db, bout_code, touch, reason, actor):
    from .bouts import find_bout

    find_bout(db, bout_code)  # 404 若对阵不存在
    if not db.one(
        "SELECT 1 FROM calls WHERE bout_code=%s AND touch=%s AND reference_ms IS NOT NULL LIMIT 1",
        (bout_code, touch),
    ):
        raise HTTPException(404, "该剑没有带计时基准的原判，无可撤回的基准。")
    _gate(db)
    existing = db.one(
        "SELECT id FROM reference_withdrawals WHERE bout_code=%s AND touch=%s",
        (bout_code, touch),
    )
    if existing:
        raise HTTPException(409, "该剑的计时基准已撤回，补录正确基准后即恢复入样。")
    db.execute(
        """INSERT INTO reference_withdrawals(bout_code,touch,reason,withdrawn_by)
        VALUES (%s,%s,%s,%s)""",
        (bout_code, touch, reason, actor),
    )
    _deactivate_affected(db)
    return db.one(WITHDRAWALS + " WHERE bout_code=%s AND touch=%s", (bout_code, touch))


def restore_reference(db, bout_code, touch, corrected_reference_ms, actor):
    _gate(db)
    withdrawal = db.one(
        "SELECT * FROM reference_withdrawals WHERE bout_code=%s AND touch=%s",
        (bout_code, touch),
    )
    if withdrawal is None:
        raise HTTPException(404, "该剑没有待补录的基准撤回记录。")
    if withdrawal["corrected_reference_ms"] is not None:
        raise HTTPException(409, "该剑已补录正确基准，无需重复补录。")
    db.execute(
        """UPDATE reference_withdrawals
        SET corrected_reference_ms=%s, restored_by=%s, restored_at=CURRENT_TIMESTAMP
        WHERE id=%s""",
        (corrected_reference_ms, actor, withdrawal["id"]),
    )
    # 恢复入样不会自动复活任何旧校准；是否发布新校准由重新拟合决定。
    return db.one(WITHDRAWALS + " WHERE id=%s", (withdrawal["id"],))

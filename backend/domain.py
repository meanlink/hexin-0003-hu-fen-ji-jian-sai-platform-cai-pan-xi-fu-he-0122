from fastapi import APIRouter, Depends, Path

from infra.auth import access
from infra.db import tx
from infra.queue import enqueue

from fencing import bouts, calibration, calls, reviews
from fencing.demo import seed
from fencing.schemas import (
    AssignmentInput,
    BoutInput,
    CallInput,
    ResolutionInput,
    RestorationInput,
    WithdrawalInput,
)

router = APIRouter()
JOBS = {"piste-calibrate": calibration.compute}
read = Depends(access())
write = Depends(access("operator", "admin"))
manager = Depends(access("admin"))


@router.get("/bouts", dependencies=[read])
def schedule():
    with tx() as db:
        return db.all(bouts.SCHEDULE)


@router.post("/bouts", status_code=201, dependencies=[write])
def create_bout(values: BoutInput):
    with tx() as db:
        return bouts.add_bout(db, values)


@router.get("/seats", dependencies=[read])
def seats():
    with tx() as db:
        return db.all(calls.SEATS)


@router.get("/bouts/{code}/calls", dependencies=[read])
def bout_calls(code: str):
    with tx() as db:
        return calls.for_bout(db, code)


@router.post("/bouts/{code}/calls", status_code=201, dependencies=[write])
def add_call(code: str, values: CallInput):
    with tx() as db:
        return calls.add_call(db, code, values)


@router.get("/reviews", dependencies=[read])
def review_desk():
    with tx() as db:
        return reviews.all_cases(db)


@router.post("/bouts/{code}/reviews/{touch}", status_code=201, dependencies=[write])
def request_review(code: str, touch: int = Path(ge=1, le=30)):
    with tx() as db:
        return reviews.queue_case(db, code, touch)


@router.put("/bouts/{code}/reviews/{touch}/seat", dependencies=[manager])
def assign_case(code: str, values: AssignmentInput, touch: int = Path(ge=1, le=30)):
    with tx() as db:
        return reviews.assign_case(db, code, touch, values.seat)


@router.put("/bouts/{code}/reviews/{touch}/ruling", dependencies=[write])
def resolve_case(code: str, values: ResolutionInput, touch: int = Path(ge=1, le=30)):
    with tx() as db:
        return reviews.resolve_case(db, code, touch, values)


@router.post("/bouts/{code}/seal", dependencies=[manager])
def lock_ledger(code: str):
    with tx() as db:
        return reviews.lock_ledger(db, code)


@router.get("/calibration", dependencies=[read])
def get_calibration():
    with tx() as db:
        return calibration.desk(db)


@router.post("/calibration", status_code=202, dependencies=[write])
def compute_calibration():
    with tx() as db:
        calibration.validate_ready(db)
    return {"job_id": enqueue("piste-calibrate", {})}


@router.post("/bouts/{code}/references/{touch}/withdrawal", status_code=201, dependencies=[manager])
def withdraw_reference(code: str, values: WithdrawalInput, touch: int = Path(ge=1, le=30),
                       user=Depends(access("admin"))):
    with tx() as db:
        return calibration.withdraw_reference(db, code, touch, values.reason, user["email"])


@router.put("/bouts/{code}/references/{touch}/correction", dependencies=[manager])
def restore_reference(code: str, values: RestorationInput, touch: int = Path(ge=1, le=30),
                      user=Depends(access("admin"))):
    with tx() as db:
        return calibration.restore_reference(db, code, touch, values.corrected_reference_ms, user["email"])

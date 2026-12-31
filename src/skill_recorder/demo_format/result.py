from pathlib import Path
from typing import Literal, TypedDict

from .human_operator import HumanOperatorError, validate_human_operator


class DemoError(ValueError):
    def __init__(self, code: str, message: str):
        self.code = code
        super().__init__(f"{code}: {message}")


class DemoResult(TypedDict):
    demo_id: str
    demo_folder: str
    duration_ms: int
    status: Literal["complete", "stopped"]


def demo_result(directory: Path, duration_s: float, stopped: bool = False) -> DemoResult:
    return {
        "demo_id": directory.name,
        "demo_folder": str(directory),
        "duration_ms": round(duration_s * 1000),
        "status": "stopped" if stopped else "complete",
    }


def require_identity(product_model_id: str | None, model: str | None, operator_id: str) -> None:
    if not (product_model_id or "").strip() and not (model or "").strip():
        raise DemoError("empty_field", "product_model_id or model")
    try:
        validate_human_operator(operator_id, option="operator_id")
    except HumanOperatorError as exc:
        raise DemoError("empty_field", str(exc)) from exc

from __future__ import annotations


class HumanOperatorError(ValueError):
    pass


def validate_human_operator(operator_id: str, *, option: str = "--operator") -> None:
    if not isinstance(operator_id, str) or not operator_id.strip():
        raise HumanOperatorError(f"{option} must name a non-blank human operator")
    if operator_id.strip().startswith(("auto:", "fixture:")):
        raise HumanOperatorError("human operator must not use auto: or fixture: prefix")

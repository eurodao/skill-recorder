from typing import Literal, get_args

LearningMode = Literal["seedo"]


def required_roles_for(learning_mode: str) -> set[str]:
    modes = get_args(LearningMode)
    if learning_mode not in modes:
        raise ValueError(f"Unknown learning_mode {learning_mode!r}. Allowed values: {sorted(modes)}")
    return {"color", "audio"}

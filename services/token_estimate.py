import math
from static.variables.chat_assistant import PER_CHAR_RATIO


def estimate_completion_token(content: str) -> int:
    return math.ceil(len(content) / PER_CHAR_RATIO)


def completion_token_accuracy(estimated: float, actual: float) -> float:
    return max(0.0, 1 - abs(estimated - actual) / actual) if actual else 0.0

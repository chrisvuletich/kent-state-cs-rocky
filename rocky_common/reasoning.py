"""Rocky's request policy; enable overrides only for a verified inference tag."""

QWEN4_MODEL = "qwen4:35b-a3b-q4_K_M"
QWEN4_THINK = {
    "none": False,
    "low": "low",
    "medium": "high",
    "high": "high",
    "xhigh": "xhigh",
}
LEGACY_DEFAULTS = ("low", "medium", "high", "max")


def supported_efforts(model: str) -> list[str]:
    return list(QWEN4_THINK) if model == QWEN4_MODEL else []


def default_efforts(model: str):
    # Other models retain their existing server-configured default, not Qwen's mapping.
    return supported_efforts(model) or LEGACY_DEFAULTS


class ReasoningError(ValueError):
    def __init__(self, param, message, code="invalid_value"):
        super().__init__(message)
        self.param = param
        self.code = code


def requested_effort(payload, model):
    """Return a public effort, or None only when the entire field is omitted."""
    if "reasoning" not in payload:
        return None
    allowed = supported_efforts(model)
    if not allowed:
        raise ReasoningError(
            "reasoning", "This model does not support per-request reasoning.", "unsupported_parameter"
        )
    reasoning = payload["reasoning"]
    if not isinstance(reasoning, dict):
        raise ReasoningError("reasoning", "reasoning must be an object.", "invalid_type")
    for field in reasoning:
        if field != "effort":
            raise ReasoningError(
                f"reasoning.{field}", f"reasoning.{field} is not supported.", "unsupported_parameter"
            )
    if "effort" not in reasoning:
        raise ReasoningError(
            "reasoning.effort", "reasoning.effort is required.", "missing_required_parameter"
        )
    effort = reasoning["effort"]
    if not isinstance(effort, str):
        raise ReasoningError("reasoning.effort", "reasoning.effort must be a string.", "invalid_type")
    if effort not in allowed:
        raise ReasoningError("reasoning.effort", "reasoning.effort must be one of: " + ", ".join(allowed) + ".")
    return effort


def ollama_think(model, effort):
    return QWEN4_THINK[effort] if model == QWEN4_MODEL else effort

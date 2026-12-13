"""Shared timing and admission rules for telemetry readers and writers."""
import math
import os


def unresolved_after_seconds():
    """Leave room for queueing, generation, transport and final persistence."""
    def seconds(name, default, *, allow_zero=False):
        try:
            value = float(os.getenv(name, default))
        except ValueError:
            raise RuntimeError(f"{name} must be a number.") from None
        if not math.isfinite(value) or value < 0 or (not allow_zero and value == 0):
            requirement = "nonnegative" if allow_zero else "positive"
            raise RuntimeError(f"{name} must be finite and {requirement}.")
        return value

    budget = max(
        seconds("ROCKY_GRANITE_TIMEOUT_SECONDS", 315),
        seconds("ROCKY_GRANITE_QUEUE_WAIT_SECONDS", 120, allow_zero=True)
        + seconds("ROCKY_OLLAMA_TIMEOUT_SECONDS", 150) + 15,
    )
    if not math.isfinite(budget):
        raise RuntimeError("The combined telemetry request budget must be finite.")
    name = "ROCKY_TELEMETRY_UNRESOLVED_AFTER_SECONDS"
    try:
        value = int(os.getenv(name, math.ceil(budget) + 60))
    except ValueError:
        raise RuntimeError(f"{name} must be an integer.") from None
    if value <= budget:
        raise RuntimeError(f"{name} must exceed the full request budget ({budget:g} seconds).")
    return value


def queue_declined(row):
    """Older records timestamped bridge dispatch before queue admission."""
    queue = row.get("queue")
    status = queue.get("status") if isinstance(queue, dict) else None
    return status in ("queue_full", "queue_memory_full", "queue_owner_full", "timed_out", "cancelled") or (
        row.get("error_type") in ("busy", "model_busy")
    )

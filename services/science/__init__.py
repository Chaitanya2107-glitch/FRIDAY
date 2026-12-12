"""Offline science API. Importing it does not load a solver or a model."""

from dataclasses import replace

from services.computation.engine import EngineResult, Verification, calculate


def compute(text: str) -> EngineResult:
    """Parse, solve and check a request in the bounded local calculation process."""
    result = calculate(text, science=True)
    if result.success:
        return result
    from services.failure_log import record

    if not record(text, "science", result.details.get("attempted") or "calculation worker", result.value):
        result = replace(result, details={**result.details, "failure_log_error": True},
                         assumptions=("The failure could not be saved to the local log.",))
    if result.verification is None:
        result = replace(result, verification=Verification("unverified", "No answer was available to check."))
    if not result.speech:
        result = replace(result, speech=f"{result.value} {result.verification.message}")
    return result


__all__ = ["compute", "EngineResult", "Verification"]

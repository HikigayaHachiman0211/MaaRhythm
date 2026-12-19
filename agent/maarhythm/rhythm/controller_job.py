"""Acknowledgment checks shared by the Maa input backends."""

from typing import Any


def wait_for_controller_job(job: Any, operation: str) -> None:
    wait = getattr(job, "wait", None)
    if callable(wait):
        wait()
        if getattr(job, "succeeded", True) is False:
            raise RuntimeError(f"Maa controller failed to {operation}")

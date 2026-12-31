"""Isolated in-sandbox runner for `python_assert` evaluator code (Spec Part H1).

Never executed inside the API or worker process; launched inside an ephemeral
sandbox container with restricted builtins and no network access.
"""

from __future__ import annotations

import json
import os
import textwrap
from pathlib import Path
from typing import Any

SAFE_BUILTINS: dict[str, Any] = {
    "abs": abs,
    "all": all,
    "any": any,
    "bool": bool,
    "dict": dict,
    "enumerate": enumerate,
    "float": float,
    "int": int,
    "isinstance": isinstance,
    "len": len,
    "list": list,
    "max": max,
    "min": min,
    "range": range,
    "round": round,
    "set": set,
    "sorted": sorted,
    "str": str,
    "sum": sum,
    "tuple": tuple,
    "zip": zip,
}


def run_assert() -> dict[str, Any]:
    """Execute the `HARNESS_EVAL_CODE` predicate against `HARNESS_EVAL_OUTPUT`."""
    code = os.environ.get("HARNESS_EVAL_CODE", "")
    raw_output = os.environ.get("HARNESS_EVAL_OUTPUT", "null")
    output_file = Path(os.environ.get("HARNESS_OUTPUT_FILE", "/run_events/output.json"))

    result_payload: dict[str, Any]
    try:
        output_value = json.loads(raw_output)
        indented_body = textwrap.indent(code.strip(), "    ")
        fn_source = f"def _check(output):\n{indented_body}\n"
        namespace: dict[str, Any] = {"__builtins__": SAFE_BUILTINS}
        exec(compile(fn_source, "<python_assert>", "exec"), namespace, namespace)  # noqa: S102
        check_fn = namespace["_check"]
        passed = bool(check_fn(output_value))
        result_payload = {"passed": passed, "error": None}
    except Exception as exc:
        result_payload = {"passed": False, "error": f"{type(exc).__name__}: {exc}"}

    output_file.parent.mkdir(parents=True, exist_ok=True)
    output_file.write_text(json.dumps(result_payload), encoding="utf-8")
    return result_payload


if __name__ == "__main__":
    run_assert()

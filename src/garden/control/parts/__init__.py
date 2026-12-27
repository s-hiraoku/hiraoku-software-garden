"""The registry of parts: features of `garden.control` that settings choose (ADR-0002).

A part is one module here, chosen by its table in the Control Plane's garden.toml. The base calls
parts only through this module and at the moments listed here, so a part that is not chosen is
not even imported. A part module defines those of these functions that it needs:

- `after_run(run)`: the run is recorded. What it returns goes to `result[<part>]`; it cannot
  change the outcome of the run, and an error in it is reported and never raised.
- `warnings(report)` / `render_markdown(report)`: what a person should see of that report, on the
  command line and on the CI run page.
- `workflow_blocks(catalog_path)`: text for the slots that `worker.yml` leaves to parts.
- `run_command(args, ...)`: the part's own `garden` command.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
import importlib
from pathlib import Path
import tomllib
from types import ModuleType
from typing import Any

# Name of the part = its table in garden.toml = its key in a result.
PARTS: dict[str, str] = {
    "hooks": "garden.control.parts.hooks",
}
PART_ERRORS_KEY = "part_errors"


@dataclass(frozen=True)
class FinishedRun:
    catalog_path: Path
    result: Mapping[str, Any]
    hub_id: str | None
    run_key: str  # the same for a run that is finished twice
    store: Any = None
    loop_records: Mapping[str, Mapping[str, Any]] | None = None


def load_part(name: str) -> ModuleType:
    return importlib.import_module(PARTS[name])


def _call(name: str, function: str, argument: Any, absent: Any) -> Any:
    """Call a function of a part, or return `absent` when the part does not define it."""
    call = getattr(load_part(name), function, None)
    return absent if call is None else call(argument)


def chosen_parts(catalog_path: Path) -> list[str]:
    """The parts that have a table in the catalog."""
    try:
        with catalog_path.open("rb") as fh:
            settings = tomllib.load(fh)
    except FileNotFoundError:
        return []
    except (OSError, ValueError):
        return list(PARTS)  # each part then says that it cannot read its settings
    return [name for name in PARTS if name in settings]


def after_run(run: FinishedRun) -> dict[str, Any]:
    """Let the chosen parts act on a recorded run. Returns what to add to its result."""
    reports: dict[str, Any] = {}
    errors: list[dict[str, str]] = []
    for name in chosen_parts(run.catalog_path):
        try:
            report = _call(name, "after_run", run, None)
        except Exception as error:
            # The text of an unforeseen error may hold a setting, so only the type is shown.
            errors.append({"part": name, "error": type(error).__name__})
            continue
        if report:
            reports[name] = report
    return reports | ({PART_ERRORS_KEY: errors} if errors else {})


def warnings(result: Mapping[str, Any]) -> list[str]:
    lines = [f"part {e['part']} failed: {e['error']}" for e in result.get(PART_ERRORS_KEY) or []]
    for name in PARTS:
        if result.get(name):
            lines += _call(name, "warnings", result[name], [])
    return lines


def render_markdown(result: Mapping[str, Any]) -> str:
    text = "".join(
        f"> **注意**: 部品 `{e['part']}` が失敗しました: {e['error']}\n\n"
        for e in result.get(PART_ERRORS_KEY) or []
    )
    for name in PARTS:
        if result.get(name):
            text += _call(name, "render_markdown", result[name], "")
    return text


def workflow_blocks(catalog_path: Path) -> dict[str, str]:
    blocks: dict[str, str] = {}
    for name in chosen_parts(catalog_path):
        for slot, text in _call(name, "workflow_blocks", catalog_path, {}).items():
            blocks[slot] = blocks.get(slot, "") + text
    return blocks

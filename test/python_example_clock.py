"""Run a Python example with its own clock without patching the shared time module."""

import builtins
import runpy
from pathlib import Path
from types import SimpleNamespace
from typing import Any


def run_with_clock(path: Path, *, name: str, clock: SimpleNamespace) -> dict[str, Any]:
    def import_for_example(module: str, *args: Any, **kwargs: Any) -> Any:
        if module == "time":
            return clock
        return builtins.__import__(module, *args, **kwargs)

    return runpy.run_path(
        str(path),
        init_globals={"__builtins__": {**vars(builtins), "__import__": import_for_example}},
        run_name=name,
    )

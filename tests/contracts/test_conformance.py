"""Each package that exists exports its factories with the parameters of contracts/wiring.py."""

import importlib
import inspect
from pathlib import Path

import pytest

from contracts.wiring import FACTORIES

SRC = Path(__file__).resolve().parents[2] / "src" / "dealfinder"
EXISTING = [name for name in FACTORIES if (SRC / name / "__init__.py").is_file()]


@pytest.mark.parametrize("package", EXISTING)
def test_factories(package: str) -> None:
    module = importlib.import_module(f"dealfinder.{package}")
    for name, contract in FACTORIES[package].items():
        factory = getattr(module, name, None)
        assert callable(factory), f"dealfinder.{package} must export {name}"
        want = list(inspect.signature(contract.__call__).parameters)[1:]
        assert list(inspect.signature(factory).parameters) == want

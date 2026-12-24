"""Shared pytest setup.

- ``fuzz_full``: the whole wording fuzz (every generated rule). Deselected by
  default (a fixed-seed sample runs instead); run it with
  ``pytest -m fuzz_full``.
- The wording fuzzer's count line ("rules N · P1 0 · P2 0 · Needs review N")
  is printed in the terminal summary.
"""
import pytest

FUZZ_COUNTS = []


def pytest_configure(config):
    config.addinivalue_line(
        "markers", "fuzz_full: the whole wording fuzz; run with pytest -m fuzz_full")


def pytest_collection_modifyitems(config, items):
    if "fuzz_full" in (config.getoption("markexpr") or ""):
        return
    skip = pytest.mark.skip(reason="the whole wording fuzz runs with pytest -m fuzz_full")
    for item in items:
        if "fuzz_full" in item.keywords:
            item.add_marker(skip)


def pytest_terminal_summary(terminalreporter):
    for line in FUZZ_COUNTS:
        terminalreporter.write_line(line)

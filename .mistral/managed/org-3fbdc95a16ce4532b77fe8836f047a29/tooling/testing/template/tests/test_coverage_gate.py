"""Behavioral tests for ``tools/coverage-gate.sh``, the ratchet both coverage suites go through.

A floor is a floor: the gate fails when the suite's own coverage is below it (``covered * 100 < floor *
total``) and passes otherwise. It used to compare a percentage rounded to two decimals, so 453/809 lines
(55.995%) printed "56.00%" and passed the 56% floor; pytest-cov's ``--cov-fail-under`` rounds the same
way, so 17/21 (80.95%) passed 81. These drive the real script on synthetic reports, at the edge of each
shipped floor: the largest covered count below it and the next one up.
"""

import os
import shutil
import subprocess
from collections.abc import Callable
from decimal import Decimal
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
GATE = REPO / "tools" / "coverage-gate.sh"
TESTING_SH = REPO / "tools" / "testing.sh"
BASH = shutil.which("bash") or "/bin/bash"

# Every total up to this bound is checked at the floor's edge; the verdict is monotonic in the covered
# count, so the two counts around the edge decide it. (The verification this replaced ran to 1000.)
SWEEP = range(1, 101)


def _hundredths(text: str) -> int:
    value = Decimal(text) * 100
    assert value == value.to_integral_value(), f"floor {text} has more than two decimals"
    return int(value)


def _gate_argv(tmp_path: Path, subcommand: str) -> tuple[list[str], list[str]]:
    """What `testing.sh <subcommand>` runs, in a synthetic tree: (the suite's command, the gate's argv).

    Stand-ins for tools/uv.sh and bun print the command they were asked to run, and a stand-in
    tools/coverage-gate.sh records the arguments testing.sh hands it.
    """
    tree = tmp_path / subcommand
    (tree / "tools").mkdir(parents=True)
    (tree / "apps" / "web").mkdir(parents=True)
    (tree / "bin").mkdir()
    (tree / "tools" / "uv.sh").write_text('echo "$@"\n')
    (tree / "bin" / "bun").write_text('#!/bin/sh\necho "$@"\n')
    (tree / "bin" / "bun").chmod(0o755)
    (tree / "tools" / "coverage-gate.sh").write_text('echo "$@" > gate-argv\n')
    env = {**os.environ, "PATH": f"{tree / 'bin'}{os.pathsep}{os.environ['PATH']}"}
    result = subprocess.run([BASH, str(TESTING_SH), subcommand], cwd=tree, capture_output=True, text=True, env=env)
    assert result.returncode == 0, result.stdout + result.stderr
    return result.stdout.split(), (tree / "gate-argv").read_text().split()


def _lcov(tmp: Path, covered: int, total: int) -> Path:
    lines = ["SF:src/app.ts", *(f"DA:{i},{1 if i <= covered else 0}" for i in range(1, total + 1)), "end_of_record"]
    report = tmp / "lcov.info"
    report.write_text("\n".join(lines) + "\n")
    return report


def _cobertura(tmp: Path, covered: int, total: int, branches: tuple[int, int] = (0, 0)) -> Path:
    """The head of a coverage.xml as coverage.py writes it: the root element carries the totals."""
    report = tmp / "coverage.xml"
    report.write_text(
        '<?xml version="1.0" ?>\n'
        f'<coverage version="7.11.0" timestamp="1" lines-valid="{total}" lines-covered="{covered}" '
        f'line-rate="0" branches-covered="{branches[0]}" branches-valid="{branches[1]}" branch-rate="0" '
        'complexity="0">\n\t<packages/>\n</coverage>\n'
    )
    return report


# Writes a report of `covered` out of `total` and returns its path.
Report = Callable[[Path, int, int], Path]


def _gate(report: Path, floor: str) -> subprocess.CompletedProcess:
    return subprocess.run([BASH, str(GATE), str(report), floor], capture_output=True, text=True)


def _passes(report: Path, floor: str) -> bool:
    result = _gate(report, floor)
    assert result.returncode in (0, 1), result.stdout + result.stderr
    return result.returncode == 0


@pytest.mark.parametrize(
    ("build", "floor", "covered", "total"),
    [
        # Every lcov total up to 1000 the two-decimal comparison let through at 56%.
        *((_lcov, "56", c, t) for c, t in [(453, 809), (467, 834), (481, 859), (495, 884)]),
        *((_lcov, "56", c, t) for c, t in [(509, 909), (523, 934), (537, 959), (551, 984)]),
        # 80.95% passed --cov-fail-under=81 (rounded to 81), and 80.995% passes even at precision = 2.
        (_cobertura, "81", 17, 21),
        (_cobertura, "81", 179, 221),
    ],
)
def test_coverage_that_rounds_up_to_the_floor_fails(
    tmp_path, build: Report, floor: str, covered: int, total: int
) -> None:
    result = _gate(build(tmp_path, covered, total), floor)
    assert result.returncode == 1, result.stdout + result.stderr
    assert "coverage-gate: FAILED" in result.stderr


def _assert_exact_at_every_edge(tmp_path: Path, build: Report, floor: str) -> None:
    """For every total in SWEEP: the largest covered count below the floor fails, the next one passes."""
    hundredths = _hundredths(floor)
    for total in SWEEP:
        below = (hundredths * total - 1) // 10000
        if below >= 0:
            assert not _passes(build(tmp_path, below, total), floor), (floor, below, total)
        if below + 1 <= total:
            assert _passes(build(tmp_path, below + 1, total), floor), (floor, below + 1, total)


@pytest.mark.parametrize(("subcommand", "build"), [("test-cov", _cobertura), ("test-web-cov", _lcov)])
def test_each_shipped_floor_is_exact(tmp_path, subcommand: str, build: Report) -> None:
    _, (_, floor) = _gate_argv(tmp_path, subcommand)
    _assert_exact_at_every_edge(tmp_path, build, floor)


def test_the_python_gate_counts_lines_and_branches_together(tmp_path) -> None:
    # .coveragerc sets branch = true, so coverage.py's total is (lines + branches) covered over valid.
    assert not _passes(_cobertura(tmp_path, 100, 100, branches=(0, 100)), "81")  # 50%
    assert _passes(_cobertura(tmp_path, 62, 100, branches=(100, 100)), "81")  # 81%
    assert not _passes(_cobertura(tmp_path, 61, 100, branches=(100, 100)), "81")  # 80.5%


@pytest.mark.parametrize(
    "floor", ["100.01", "101", "92233720368547759", "18446744073709551616", "1e3", "-1", "56.123", "", "abc"]
)
def test_a_floor_that_is_not_a_percent_is_refused(tmp_path, floor: str) -> None:
    # Exit 2, never a verdict: bash arithmetic wraps, and a floor that wrapped to 0 would pass 0%.
    result = _gate(_lcov(tmp_path, 0, 10), floor)
    assert result.returncode == 2, result.stdout + result.stderr

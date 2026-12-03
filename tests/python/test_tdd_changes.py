"""A TDD cycle's changes split into units: one per changed function, method or constant."""

from gearfifth.core.tdd_changes import FileChange

BEFORE = b"""RATE = 10


def total(prices):
    return sum(prices)


def label(name):
    return name.title()
"""


def labels(change):
    return [unit.label for unit in change.units]


def test_changes_group_by_enclosing_function_and_revert_one_at_a_time(tmp_path):
    after = BEFORE.replace(b"RATE = 10", b"RATE = 12").replace(
        b"return sum(prices)", b"return sum(prices) * RATE"
    )
    change = FileChange(tmp_path / "shop.py", BEFORE, after)
    assert labels(change) == ["shop.py: line 1", "shop.py: total"]
    rate, total = change.units
    assert change.reverted(total) == BEFORE.replace(b"RATE = 10", b"RATE = 12")
    assert change.reverted(rate) == after.replace(b"RATE = 12", b"RATE = 10")


def test_two_hunks_in_one_function_are_one_unit(tmp_path):
    before = b"def total(prices):\n    count = 0\n    x = 1\n    y = 2\n    return count\n"
    after = b"def total(prices):\n    count = 1\n    x = 1\n    y = 2\n    return count + 1\n"
    change = FileChange(tmp_path / "shop.py", before, after)
    assert labels(change) == ["shop.py: total"]
    assert change.reverted(change.units[0]) == before


def test_new_file_has_one_unit_per_definition(tmp_path):
    after = b"def add(a, b):\n    return a + b\n\n\ndef unused():\n    return 0\n"
    change = FileChange(tmp_path / "calc.py", None, after)
    assert labels(change) == ["calc.py: add", "calc.py: unused"]
    add, unused = change.units
    assert change.reverted(unused) == b"def add(a, b):\n    return a + b\n"
    assert change.reverted(add) == b"\n\ndef unused():\n    return 0\n"


def test_reverting_everything_in_a_new_file_removes_it(tmp_path):
    change = FileChange(tmp_path / "calc.py", None, b"def add(a, b):\n    return a + b\n")
    assert change.reverted(change.units[0]) is None


def test_blank_line_only_changes_are_not_units(tmp_path):
    after = BEFORE.replace(b"\n\ndef label", b"\n\n\ndef label")
    assert FileChange(tmp_path / "shop.py", BEFORE, after).units == []


def test_typescript_methods_and_functions_are_units(tmp_path):
    before = b"""export class Cart {
  total(prices: number[]): number {
    return prices.length;
  }
}

export function label(name: string): string {
  return name;
}
"""
    after = before.replace(b"return prices.length;", b"return prices.reduce((a, b) => a + b, 0);")
    after = after.replace(b"return name;", b"return name.trim();")
    change = FileChange(tmp_path / "cart.ts", before, after)
    assert labels(change) == ["cart.ts: total", "cart.ts: label"]


def test_unknown_languages_fall_back_to_changed_line_blocks(tmp_path):
    before = b"SELECT 1;\nSELECT 2;\nSELECT 3;\n"
    after = b"SELECT 10;\nSELECT 2;\nSELECT 30;\n"
    change = FileChange(tmp_path / "query.sql", before, after)
    assert labels(change) == ["query.sql: line 1", "query.sql: line 3"]


def test_deleted_lines_and_deleted_files_are_units(tmp_path):
    after = BEFORE.replace(b"\n\ndef label(name):\n    return name.title()\n", b"")
    change = FileChange(tmp_path / "shop.py", BEFORE, after)
    assert labels(change) == ["shop.py: label"]
    assert change.reverted(change.units[0]) == BEFORE
    deleted = FileChange(tmp_path / "old.py", BEFORE, None)
    assert labels(deleted) == ["old.py: deleted"]
    assert deleted.reverted(deleted.units[0]) == BEFORE


def test_binary_or_undecodable_files_are_one_unit(tmp_path):
    change = FileChange(tmp_path / "logo.png", b"\x89PNG\x00\xff", b"\x89PNG\x01\xff")
    assert labels(change) == ["logo.png: whole file"]
    assert change.reverted(change.units[0]) == b"\x89PNG\x00\xff"


def test_unchanged_files_have_no_units(tmp_path):
    assert FileChange(tmp_path / "shop.py", BEFORE, BEFORE).units == []

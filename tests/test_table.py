"""Id columns stay whole when the terminal is too narrow for the table."""

from io import StringIO

from unidroid_cli._common import Console, Table

CHALLENGE_ID = "pi05-franka-tabletop-phase1"


def _render(table: Table, width: int) -> str:
    buf = StringIO()
    Console(width=width, height=40, file=buf, force_terminal=True, legacy_windows=False).print(table)
    return buf.getvalue()


def test_id_column_is_not_ellipsized_on_a_narrow_terminal():
    table = Table("id", "name", "status", "brain", "robot", "period", "uploads close", "fee")
    table.add_row(CHALLENGE_ID, "Franka Tabletop Pi0.5 Training Challenge – Phase 1",
                  "active", "pi0.5 (VLA)", "arm", "contest", "2026-11-25 08:13 UTC", "0.1000 TAO")
    assert CHALLENGE_ID in _render(table, 80)


def test_id_longer_than_the_terminal_is_still_present():
    long_id = "pi05-" + "n" * 90
    table = Table("id", "name")
    table.add_row(long_id, "Franka Tabletop Challenge")
    assert long_id in _render(table, 60)

"""Per-axis results: success rate per level of skill, horizon, clutter, scene, ... with a 95% interval.

Informational. The score and the ranking never use these numbers."""

from __future__ import annotations

from typing import Any, Optional

from ._common import Table

AXES = ("skill", "horizon", "clutter", "scene", "instruction", "layout")


def pct(x: Optional[float]) -> str:
    return "-" if x is None else f"{x * 100:.0f}%"


def interval(stats: dict[str, Any]) -> str:
    return f"{pct(stats.get('ci_low'))}-{pct(stats.get('ci_high'))}"


def level_names(levels: dict[str, Any]) -> list[str]:
    """Level names in a stable order, with the pooled "other" last."""
    return sorted(levels, key=lambda name: (name == "other", name))


def axis_tables(block: Optional[dict[str, Any]]) -> list[Table]:
    """One table per axis of an `axes` block (a validator's or the pooled one of a phase). Empty when none."""
    tables = []
    for axis in AXES:
        levels = (block or {}).get("by_axis", {}).get(axis)
        if not levels:
            continue
        table = Table("level", "success", "95% interval", "succeeded", title=axis)
        for name in level_names(levels):
            s = levels[name]
            table.add_row(name, pct(s["success_rate"]), interval(s), f"{s['successes']}/{s['episodes']}")
        tables.append(table)
    return tables


def board_table(rows: list[dict[str, Any]], axis: str, levels: list[str], title: str, ordered_by: Optional[str]) -> Table:
    """The leaderboard with one column per level of `axis`: success rate and its interval."""
    columns = ["rank", *(["by " + ordered_by] if ordered_by else []), "hotkey", "repo", "score",
               *(f"{axis}:{name}" for name in levels), "validators"]
    table = Table(*columns, title=title)
    for r in rows:
        stats = r.get("axis") or {}
        cells = [f"{pct(stats[name]['success_rate'])} ({interval(stats[name])})" if name in stats else "-"
                 for name in levels]
        table.add_row(str(r["rank"]), *([str(r.get("axis_rank", "-"))] if ordered_by else []),
                      r["hotkey"][:12] + "...", f"{r['hf_repo']}@{r['commit_sha'][:8]}", f"{r['score']:.4f}",
                      *cells, str(r["validators"]))
    return table

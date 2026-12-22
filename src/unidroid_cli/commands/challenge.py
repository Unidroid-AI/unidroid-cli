"""udcli challenge: browse challenges and leaderboards."""

from __future__ import annotations

from typing import Optional

import typer

from .._common import Table, api, console, emit_json, group, local_time, money
from ..axes import AXES, board_table, level_names

app = group("Browse challenges and leaderboards.")


@app.command("list")
def challenge_list(all_: bool = typer.Option(False, "--all", help="Include upcoming and finished."),
                   as_json: bool = typer.Option(False, "--json")) -> None:
    """Challenges that are live now (or all of them with --all)."""
    rows = api(require_key=False).get("/v1/challenges", params=None if all_ else {"status": "active"})
    if as_json:
        return emit_json(rows)
    table = Table("id", "name", "status", "brain", "robot", "period", "uploads close", "fee")
    for c in rows:
        table.add_row(c["id"], c["name"], c.get("status", ""), brain_label(c.get("brain")),
                      robots_label(c.get("robots")), c["current_period"], local_time(c["eval_start"]), money(c.get("fee"), c.get("fee_rao")))
    console.print(table)


def brain_label(brain: Optional[dict]) -> str:
    if not brain:
        return "-"
    kind = brain.get("model_type_name") or str(brain.get("model_type") or "").upper()
    return f"{brain['name']} ({kind})"


def robots_label(robots: Optional[list]) -> str:
    return ", ".join(" ".join(x for x in (r.get("robot"), r.get("robot_type")) if x) for r in robots or []) or "-"


def eval_summary(text: Optional[str]) -> str:
    if not text:
        return "none"
    lines = [line for line in text.splitlines() if line.strip()]
    return f"YAML ({len(lines)} lines)"


@app.command("show")
def challenge_show(challenge_id: str, as_json: bool = typer.Option(False, "--json")) -> None:
    """Schedule, brain, fee, eval configs and benchmarks of one challenge."""
    c = api(require_key=False).get(f"/v1/challenges/{challenge_id}")
    if as_json:
        return emit_json(c)
    console.print(f"[bold]{c['name']}[/bold] ({c['id']}) - period: {c['current_period']}")
    brain = c.get("brain")
    console.print(f"  brain         {brain_label(brain)}" + (f" - {brain['id']}" if brain else ""))
    if brain:
        dim = f", {brain['action_dim']}-D" if brain.get("action_dim") else ""
        console.print(f"  checkpoint    {brain.get('checkpoint_format') or '-'}; base {brain.get('base_checkpoint') or '-'}; "
                      f"actions {brain.get('action_space') or '-'}{dim}")
        console.print("  submit with   a submission folder: udcli submission submit --path ... --hf-repo ...")
    console.print(f"  robot         {robots_label(c.get('robots'))}")
    console.print(f"  simulation    {c.get('simulation') or '-'}")
    for f in ("contest_start", "eval_start", "review_start", "reward_start", "reward_end"):
        console.print(f"  {f:<14} {local_time(c[f])}")
    fee = c.get("fee_schedule") or {}
    fee_line = f"  fee           {money(c.get('fee'), c.get('fee_rao'))} for your next upload"
    if fee:
        fee_line += (f" (base {money(fee.get('base'), fee.get('base_rao'))}, "
                     f"max {money(fee.get('max'), fee.get('max_rao'))}, "
                     f"back to base {fee['decay_hours']:g}h after your last upload to this challenge)")
    console.print(f"{fee_line}; podium split {c['podium_split']}")
    if c.get("test_mode"):
        console.print("  test mode     on; only whitelisted accounts can submit")
    console.print(f"  task repo     {c.get('task_repo') or '-'}", markup=False)
    console.print(f"  eval repo     {c.get('eval_repo') or '-'}", markup=False)
    pins = c.get("pins") or {}
    console.print(f"  task commit   {pins.get('task_commit') or 'not pinned'}")
    console.print(f"  eval commit   {pins.get('eval_commit') or 'not pinned'}")
    console.print(f"  sandbox       {pins.get('sandbox_image') or 'not pinned'}", markup=False)
    console.print(f"  public eval   {eval_summary(c.get('public_eval'))}")
    console.print(f"  private eval  {eval_summary(c.get('private_eval'))}")
    console.print(f"  private sha   {c.get('private_eval_sha256', '-')}")
    benches = c.get("benchmarks") or {}
    for phase in ("public", "private"):
        b = benches.get(phase)
        if b:
            vis_note = f" (now {b['visibility']})" if b.get("visibility") and b.get("visibility") != phase else ""
            console.print(f"  benchmark     {phase}: {b['id']}{vis_note} - {b['access']['rule']}",
                          markup=False)


@app.command("leaderboard")
def challenge_leaderboard(challenge_id: str, phase: Optional[str] = typer.Option(None, help="public|private"),
                          axis: Optional[str] = typer.Option(
                              None, help=f"Add success per level of an axis ({'|'.join(AXES)}). Informational."),
                          level: Optional[str] = typer.Option(
                              None, help="With --axis: order the rows by success on this level."),
                          as_json: bool = typer.Option(False, "--json")) -> None:
    """Ranked scores for the public or private phase. The rank is always by score; --axis adds a breakdown."""
    if axis is not None and axis not in AXES:
        raise typer.BadParameter(f"must be one of: {', '.join(AXES)}", param_hint="--axis")
    if level is not None and axis is None:
        raise typer.BadParameter("--level needs --axis", param_hint="--level")
    params = {k: v for k, v in (("phase", phase), ("axis", axis), ("level", level)) if v}
    data = api(require_key=False).get(f"/v1/challenges/{challenge_id}/leaderboard", params=params or None)
    if as_json:
        return emit_json(data)
    if axis is not None:
        levels = level_names({name: 1 for name in (data.get("axes_available") or {}).get(axis, [])})
        if not levels:
            console.print(f"No {axis} results to show yet (none reported, or the private phase is still in Contest).")
        elif level is not None and level not in levels:
            raise typer.BadParameter(f"{axis} has the levels: {', '.join(levels)}", param_hint="--level")
        else:
            console.print(board_table(data["rows"], axis, levels, f"{data['phase']} leaderboard by {axis}", level))
            console.print("Rank and score are unchanged; the levels are a breakdown with 95% intervals.")
            return
    table = Table("rank", "hotkey", "repo", "score", "validators", "submitted", title=f"{data['phase']} leaderboard")
    for r in data["rows"]:
        table.add_row(str(r["rank"]), r["hotkey"][:12] + "...", f"{r['hf_repo']}@{r['commit_sha'][:8]}",
                      f"{r['score']:.4f}", str(r["validators"]), local_time(r["submitted_at"]))
    console.print(table)

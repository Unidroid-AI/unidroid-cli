"""udcli challenge: browse challenges and leaderboards."""

from __future__ import annotations

from typing import Optional

import typer
from rich.table import Table

from .._common import api, console, emit_json, group, local_time, tao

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
                      robots_label(c.get("robots")), c["current_period"], local_time(c["eval_start"]), tao(c["fee_rao"]))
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
    fee_line = f"  fee           {tao(c['fee_rao'])} for your next upload"
    if fee:
        fee_line += (f" (base {tao(fee['base_rao'])}, max {tao(fee['max_rao'])}, "
                     f"back to base {fee['decay_hours']:g}h after your last upload to this challenge)")
    console.print(f"{fee_line}; podium split {c['podium_split']}")
    if c.get("test_mode"):
        console.print("  test mode     on; only whitelisted accounts can submit")
    console.print(f"  task repo     {c.get('task_repo') or '-'}", markup=False)
    console.print(f"  eval repo     {c.get('eval_repo') or '-'}", markup=False)
    pins = c.get("pins") or {}
    console.print(f"  task commit   {pins.get('task_commit') or 'not pinned'}")
    console.print(f"  eval commit   {pins.get('eval_commit') or 'not pinned'}")
    console.print(f"  brain-comm    {pins.get('brain_comm_repo') or '-'}@{pins.get('brain_comm_commit') or 'not pinned'}",
                  markup=False)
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
                          as_json: bool = typer.Option(False, "--json")) -> None:
    """Ranked scores for the public or private phase."""
    data = api(require_key=False).get(f"/v1/challenges/{challenge_id}/leaderboard",
                                      params={"phase": phase} if phase else None)
    if as_json:
        return emit_json(data)
    table = Table("rank", "hotkey", "repo", "score", "validators", "submitted", title=f"{data['phase']} leaderboard")
    for r in data["rows"]:
        table.add_row(str(r["rank"]), r["hotkey"][:12] + "...", f"{r['hf_repo']}@{r['commit_sha'][:8]}",
                      f"{r['score']:.4f}", str(r["validators"]), local_time(r["submitted_at"]))
    console.print(table)

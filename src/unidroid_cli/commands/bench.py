"""udcli bench: BenchHub benchmarks and the local bundle cache."""

from __future__ import annotations

from pathlib import Path
from typing import Optional

import typer
from rich.progress import BarColumn, DownloadColumn, Progress, TextColumn, TimeRemainingColumn, TransferSpeedColumn

from .. import bench, config
from .._common import Table, api, console, emit_json, group, local_time
from ..http import ApiError

app = group("BenchHub: download, upload, link EnvHub environments and cache benchmark bundles.")
cache_app = group("Local BenchHub cache.")
app.add_typer(cache_app, name="cache")


def _access_line(v: dict) -> str:
    a = v["access"]
    colour = "green" if a["can_download"] else "red"
    return f"[{colour}]{'can download now' if a['can_download'] else 'cannot download: ' + a['reason']}[/{colour}]"


@app.command("list")
def bench_list(category: Optional[str] = None,
               robot_type: Optional[str] = typer.Option(None, help="robot type"),
               visibility: Optional[str] = typer.Option(None, help="public|private"),
               search: Optional[str] = None, as_json: bool = typer.Option(False, "--json")) -> None:
    """List BenchHub benchmarks."""
    params = {k: v for k, v in {"category": category, "robot_type": robot_type,
                                "visibility": visibility, "search": search}.items() if v}
    rows = api(require_key=False).get("/v1/benchmarks", params=params)
    if as_json:
        return emit_json(rows)
    table = Table("id", "category", "robot", "source", "visibility", "state", "you")
    for b in rows:
        robot = " ".join(x for x in (b.get("robot"), b.get("robot_type")) if x) or "-"
        table.add_row(b["id"], b["category"], robot,
                      bench.source_label(b), b["visibility"], b["state"],
                      "yes" if b["access"]["can_download"] else "no")
    console.print(table)


@app.command("info")
def bench_info(bench_id: str) -> None:
    """Visibility, active window and whether you can download it now."""
    client = api(require_key=False)
    v = client.get(f"/v1/benchmarks/{bench_id}")
    console.print(f"[bold]{v['id']}[/bold]  {v['visibility']}  state={v['state']}")
    if v["visibility"] == "private":
        console.print(f"  active window: {local_time(v['active_from'])} -> {local_time(v['active_until'])}")
    console.print(f"  rule: {v['access']['rule']}")
    console.print(f"  {_access_line(v)}")
    console.print(f"  source: {bench.source_label(v)}", markup=False)
    console.print(f"  sha256 {v['sha256']}  size {v['size_bytes'] / 1e6:.1f} MB")


@app.command("download")
def bench_download(refs: list[str] = typer.Argument(..., help="benchmark id"),
                   force: bool = typer.Option(False, "--force"),
                   cache_dir: Optional[Path] = typer.Option(None, "--cache-dir")) -> None:
    """Download (and cache) bundles. Private bundles only during their active window."""
    client = api()
    root = config.bench_cache_dir(str(cache_dir) if cache_dir else None)
    for ref in refs:
        with Progress(TextColumn("{task.description}"), BarColumn(), DownloadColumn(), TransferSpeedColumn(),
                      TimeRemainingColumn(), console=console, transient=True) as bar:
            task = bar.add_task(ref, total=None)

            def report(done: int, total: int, task=task, bar=bar) -> None:
                bar.update(task, completed=done, total=total)

            path = bench.download(client, ref, root, force=force, progress=report)
        console.print(f"[green]{ref}[/green] -> {path}")


@app.command("upload")
def bench_upload(folder: Path, visibility: str = typer.Option(..., help="public|private"),
                 thumbnail: Optional[Path] = typer.Option(None, "--thumbnail")) -> None:
    """Upload a bundle folder containing manifest.yaml (team/admin only). An admin reviews it."""
    if visibility not in ("public", "private"):
        raise ApiError(400, "--visibility must be public or private")
    v = bench.upload(api(), folder, visibility, thumbnail,
                     progress=lambda done, total: console.print(f"  uploaded part {done}/{total}"))
    console.print(f"[green]Uploaded[/green] {v['id']}: {v['state']}"
                  + (f" ({v['review_note']})" if v.get("review_note") else ""))


@app.command("check")
def bench_check(folder: Path) -> None:
    """Check a bundle folder before uploading it. No login and nothing is sent.

    Runs the checks the server makes when an upload is verified: a valid manifest.yaml and, for
    `format: isaac-eval` (laid out like a Nepher EnvHub environment), a benchmark.yaml beside it."""
    manifest = bench.check(folder)
    console.print(f"[green]ok[/green] {manifest['id']} ({manifest['format']})")


@app.command("link")
def bench_link(envhub_env_id: str = typer.Argument(..., help="Nepher EnvHub environment id"),
               visibility: str = typer.Option(..., help="public|private")) -> None:
    """Register a Nepher EnvHub environment as a benchmark (admin only).

    The bundle stays on EnvHub. Its manifest.yaml becomes the BenchHub record, and BenchHub pins
    the current sha256. You need no Nepher API key.
    """
    if visibility not in ("public", "private"):
        raise ApiError(400, "--visibility must be public or private")
    v = bench.link(api(), envhub_env_id, visibility)
    console.print(f"[green]Linked[/green] {v['id']} -> EnvHub {envhub_env_id}: "
                  f"{v['state']}, sha256 {v['sha256'][:12]}")


@app.command("status")
def bench_status(bench_id: Optional[str] = typer.Argument(None)) -> None:
    """Review status of your uploads."""
    rows = [r for r in api().get("/v1/account/benchmark-uploads") if not bench_id or r["id"] == bench_id]
    table = Table("benchmark", "source", "requested", "state", "window", "note")
    for r in rows:
        window = f"{local_time(r['active_from'])} -> {local_time(r['active_until'])}" if r["active_from"] else ""
        table.add_row(r["id"], bench.source_label(r), r["visibility"], r["state"], window, r["review_note"])
    console.print(table)


@cache_app.command("list")
def cache_list(cache_dir: Optional[Path] = typer.Option(None, "--cache-dir")) -> None:
    """Cached bundles with their size and path."""
    table = Table("benchmark", "size", "path")
    for e in bench.cache_entries(config.bench_cache_dir(str(cache_dir) if cache_dir else None)):
        table.add_row(e["benchmark_id"], f"{e['disk_bytes'] / 1e6:.1f} MB", e["path"])
    console.print(table)


@cache_app.command("info")
def cache_info(cache_dir: Optional[Path] = typer.Option(None, "--cache-dir")) -> None:
    """Cache location, bundle count and total size."""
    root = config.bench_cache_dir(str(cache_dir) if cache_dir else None)
    entries = bench.cache_entries(root)
    console.print(f"{root}: {len(entries)} bundles, {sum(e['disk_bytes'] for e in entries) / 1e9:.2f} GB")


@cache_app.command("clear")
def cache_clear(bench_id: Optional[str] = typer.Argument(None),
                cache_dir: Optional[Path] = typer.Option(None, "--cache-dir")) -> None:
    """Remove one cached benchmark, or all of them."""
    removed = bench.cache_clear(config.bench_cache_dir(str(cache_dir) if cache_dir else None), bench_id)
    console.print(f"Removed {removed} cached benchmark(s).")

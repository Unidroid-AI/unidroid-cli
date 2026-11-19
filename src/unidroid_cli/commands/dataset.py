"""udcli dataset: browse, buy and download datasets; upload and review them (admins)."""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Optional

import typer
from rich.progress import BarColumn, DownloadColumn, Progress, TaskProgressColumn, TextColumn, TimeRemainingColumn
from rich.progress import TransferSpeedColumn
from rich.markup import escape
from rich.table import Table

from .. import dataset
from .._common import api, console, emit_json, group, local_time, tao
from ..dataset import DatasetError, human_size, tao_to_rao

app = group("Datasets for sale. Anyone can browse; buying and downloading need a login; admins upload.")

STATE_HELP = {
    "uploading": "upload not finished",
    "verifying": "the server is checking the archive",
    "pending_approval": "waiting for a super admin",
    "approved": "on sale",
    "rejected": "rejected",
    "invalid": "failed verification",
    "archived": "off sale",
}


def price_label(rao: int) -> str:
    return "free" if rao == 0 else tao(rao)


def _access_line(d: dict) -> str:
    a = d["access"]
    if a["can_download"]:
        return f"[green]you can download it ({a['reason']})[/green]"
    if a["can_purchase"]:
        return f"[yellow]purchase required: udcli dataset buy {d['id']}[/yellow]"
    if a["reason"] == "login required":
        return "[yellow]log in to buy and download: udcli auth login[/yellow]"
    return f"[red]{a['reason']}[/red]"


@contextmanager
def _bytes_bar(label: str) -> Iterator[Callable[[int, int], None]]:
    with Progress(TextColumn("{task.description}"), BarColumn(), TaskProgressColumn(), DownloadColumn(),
                  TransferSpeedColumn(), TimeRemainingColumn(), console=console, transient=True) as bar:
        task = bar.add_task(label, total=None)

        def update(done: int, total: int) -> None:
            bar.update(task, completed=done, total=total)

        yield update


@contextmanager
def _count_bar(label: str) -> Iterator[Callable[[int, int], None]]:
    with Progress(TextColumn("{task.description}"), BarColumn(), TaskProgressColumn(),
                  TextColumn("{task.completed}/{task.total}"), console=console, transient=True) as bar:
        task = bar.add_task(label, total=None)

        def update(done: int, total: int) -> None:
            bar.update(task, completed=done, total=total)

        yield update


# ---------------------------------------------------------------- browse

@app.command("list")
def dataset_list(q: Optional[str] = typer.Option(None, "--search", "-s", help="text in the id, name or description"),
                 robot_type: Optional[str] = typer.Option(None, help="robot type"),
                 modality: Optional[str] = None,
                 free: Optional[bool] = typer.Option(None, "--free/--paid", help="only free or only paid"),
                 sort: str = typer.Option("new", help="new|popular|price_asc|price_desc|name"),
                 limit: int = typer.Option(24, min=1, max=100), offset: int = typer.Option(0, min=0),
                 as_json: bool = typer.Option(False, "--json")) -> None:
    """List datasets on sale. No login needed."""
    params = {k: v for k, v in {"q": q, "robot_type": robot_type, "modality": modality, "free": free,
                                "sort": sort, "limit": limit, "offset": offset}.items() if v is not None}
    page = api(require_key=False).get("/v1/datasets", params=params)
    if as_json:
        return emit_json(page)
    table = Table("id", "name", "robot", "modality", "size", "price", "sold", "you")
    for d in page["items"]:
        you = "owned" if d["purchased"] else "free" if d["price_rao"] == 0 else "-"
        table.add_row(d["id"], escape(d["name"]), escape(d["robot_type"] or d["robot"] or "-"), escape(d["modality"] or "-"),
                      human_size(d["size_bytes"]), price_label(d["price_rao"]), str(d["purchase_count"]), you)
    console.print(table)
    shown = offset + len(page["items"])
    console.print(f"{shown} of {page['total']}" + (f" (use --offset {shown} for more)" if shown < page["total"] else ""))


@app.command("info")
def dataset_info(dataset_id: str, as_json: bool = typer.Option(False, "--json")) -> None:
    """Price, size, license, preview link, and whether you can download it. No login needed."""
    d = api(require_key=False).get(f"/v1/datasets/{dataset_id}")
    if as_json:
        return emit_json(d)
    console.print(f"[bold]{escape(d['id'])}[/bold]  {escape(d['name'])}  ({d['status']})")
    if d["description"]:
        console.print(d["description"], markup=False)
    console.print(f"  price: {price_label(d['price_rao'])}   sold: {d['purchase_count']}", markup=False)
    console.print(f"  size: {human_size(d['size_bytes'])} (.{d['format']})   license: {d['license'] or '-'}",
                  markup=False)
    robot = " ".join(x for x in (d["robot"], d["robot_type"]) if x)
    if robot or d["modality"]:
        console.print(f"  robot: {robot or '-'}   modality: {d['modality'] or '-'}", markup=False)
    for key, value in (d.get("info") or {}).items():
        console.print(f"  {key}: {value}", markup=False)
    if d.get("preview_url"):
        console.print(f"  free preview: {d['preview_url']}", markup=False)
    console.print(f"  sha256 {d['sha256']}", markup=False)
    if d.get("review_note"):
        console.print(f"  note: {d['review_note']}", markup=False)
    console.print(f"  {_access_line(d)}")


@app.command("mine")
def dataset_mine(as_json: bool = typer.Option(False, "--json")) -> None:
    """Datasets you bought."""
    rows = api().get("/v1/account/datasets")
    if as_json:
        return emit_json(rows)
    table = Table("id", "name", "size", "paid", "bought")
    for d in rows:
        table.add_row(d["id"], escape(d["name"]), human_size(d["size_bytes"]), price_label(d["paid_rao"]),
                      local_time(d["purchased_at"]))
    console.print(table)


# ---------------------------------------------------------------- buy and download

@app.command("buy")
def dataset_buy(dataset_id: str, yes: bool = typer.Option(False, "--yes", "-y", help="do not ask to confirm")) -> None:
    """Buy a dataset with your account balance (login required)."""
    client = api()
    d = client.get(f"/v1/datasets/{dataset_id}")
    access = d["access"]
    if access["purchased"]:
        return console.print(f"You already own [bold]{dataset_id}[/bold]: udcli dataset download {dataset_id}")
    if not access["can_purchase"]:
        raise DatasetError(f"cannot buy {dataset_id}: {access['reason']}")
    price = d["price_rao"]
    balance = client.get("/v1/account/balance")["balance_rao"]
    console.print(f"{escape(d['name'])} ({dataset_id}): [bold]{price_label(price)}[/bold]   your balance: {tao(balance)}")
    if price > balance:
        raise DatasetError(f"not enough balance: {tao(price - balance)} short. See `udcli account balance`")
    if not yes:
        typer.confirm("Buy this dataset?", abort=True)
    done = client.post(f"/v1/datasets/{dataset_id}/purchase", json={"expected_price_rao": price})
    console.print(f"[green]Bought[/green] {dataset_id}. Balance: {tao(done['balance_rao'])}")
    console.print(f"Download it: udcli dataset download {dataset_id}")


@app.command("download")
def dataset_download(dataset_id: str,
                     out: Path = typer.Option(Path("."), "--out", "-o", help="folder to save into"),
                     extract: bool = typer.Option(False, "--extract", help="also unpack into <out>/<id>/"),
                     force: bool = typer.Option(False, "--force", help="download again even if intact")) -> None:
    """Download a dataset you own (login required). Resumable and sha256-verified."""
    client = api()
    with _bytes_bar(f"downloading {dataset_id}") as progress:
        path = dataset.download(client, dataset_id, out, force=force, progress=progress)
    console.print(f"[green]{dataset_id}[/green] -> {path} (sha256 verified)")
    if extract:
        folder = dataset.extract(path, out / dataset_id)
        console.print(f"unpacked to {folder}")


# ---------------------------------------------------------------- upload (admin)

def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:64]


def _info_items(items: list[str]) -> dict:
    out: dict = {}
    for item in items:
        key, sep, raw = item.partition("=")
        if not sep or not key.strip():
            raise DatasetError(f"--info expects key=value, got {item!r}")
        try:
            out[key.strip()] = json.loads(raw)
        except ValueError:
            out[key.strip()] = raw
    return out


@app.command("upload")
def dataset_upload(
    source: Path = typer.Argument(..., help="a folder, or a .zip / .tar / .tar.gz archive"),
    license: str = typer.Option(..., "--license", help="terms of use, e.g. CC-BY-4.0"),
    price: str = typer.Option(..., "--price", help="price in TAO (0 for free)"),
    dataset_id: Optional[str] = typer.Option(None, "--id", help="default: the folder or file name"),
    name: Optional[str] = typer.Option(None, "--name", help="display name; default: the id"),
    description: str = typer.Option("", "--description"),
    robot: str = typer.Option("", "--robot"), robot_type: str = typer.Option("", "--robot-type"),
    modality: str = typer.Option("", "--modality"),
    preview_url: Optional[str] = typer.Option(None, "--preview-url", help="Hugging Face dataset page with a sample"),
    info: list[str] = typer.Option([], "--info", help="key=value facts such as episodes=120 (repeatable)"),
    jobs: int = typer.Option(4, "--jobs", min=1, max=16, help="parallel part uploads (memory: jobs x 128 MB)"),
    confirm_rights: bool = typer.Option(False, "--confirm-rights", help="skip the rights question"),
) -> None:
    """Upload a dataset (admin or super admin). Run the same command again to resume an interrupted upload.

    A super admin's dataset goes on sale once it verifies. An admin's waits for a super admin to approve it.
    A folder is zipped first, which needs free disk space; pass an existing archive to avoid that.
    """
    client = api()
    dataset_id = dataset_id or _slug(source.resolve().name.split(".")[0])
    meta = {"id": dataset_id, "name": name or dataset_id, "description": description, "license": license,
            "robot": robot, "robot_type": robot_type, "modality": modality, "preview_url": preview_url,
            "info": _info_items(info), "price_rao": tao_to_rao(price)}
    if client.get("/v1/auth/me")["role"] not in ("admin", "super_admin"):  # before hashing gigabytes
        raise DatasetError("only admins and super admins can upload datasets")
    if not confirm_rights:
        typer.confirm("Do you confirm you have the right to sell this data and that it holds no personal "
                      "information its subjects have not agreed to share?", abort=True)
    meta["rights_confirmed"] = True
    with dataset.archive_for(source) as archive:
        console.print(f"Uploading {dataset_id}: {human_size(archive.stat().st_size)}, price {price_label(meta['price_rao'])}")
        with _count_bar("hashing and uploading parts") as progress:
            result = dataset.upload(
                client, archive, meta, jobs=jobs, progress=progress,
                on_resume=lambda have, total: console.print(f"Resuming: {have}/{total} parts already stored"))
    _print_outcome(result)


def _print_outcome(d: dict) -> None:
    status = d["status"]
    colour = "green" if status in ("approved", "pending_approval", "verifying") else "red"
    console.print(f"[{colour}]{d['id']}: {status}[/{colour}] ({STATE_HELP.get(status, status)})"
                  + (f": {escape(d['review_note'])}" if d.get("review_note") and status != "approved" else ""))
    if status == "verifying":
        console.print("Check on it with `udcli dataset uploads`.")


@app.command("uploads")
def dataset_uploads(as_json: bool = typer.Option(False, "--json")) -> None:
    """Your uploads and where each one stands (admin)."""
    rows = api().get("/v1/account/dataset-uploads")
    if as_json:
        return emit_json(rows)
    table = Table("id", "status", "price", "size", "sold", "note")
    for d in rows:
        table.add_row(d["id"], f"{d['status']} ({STATE_HELP.get(d['status'], '')})", price_label(d["price_rao"]),
                      human_size(d["size_bytes"]), str(d["purchase_count"]), escape(d.get("review_note", "")))
    console.print(table)


@app.command("discard")
def dataset_discard(dataset_id: str) -> None:
    """Throw away your unfinished, invalid or rejected upload (admin)."""
    api().delete(f"/v1/datasets/uploads/{dataset_id}")
    console.print(f"Discarded {dataset_id}.")


@app.command("set-price")
def dataset_set_price(dataset_id: str, price: str = typer.Argument(..., help="price in TAO (0 for free)")) -> None:
    """Change a dataset's price (admin). People who already bought it keep their copy."""
    d = api().put(f"/v1/datasets/{dataset_id}/price", json={"price_rao": tao_to_rao(price)})
    console.print(f"{d['id']}: {price_label(d['price_rao'])}")


@app.command("edit")
def dataset_edit(dataset_id: str, name: Optional[str] = None, description: Optional[str] = None,
                 license: Optional[str] = typer.Option(None, "--license"), robot: Optional[str] = None,
                 robot_type: Optional[str] = None, modality: Optional[str] = None,
                 preview_url: Optional[str] = typer.Option(None, "--preview-url", help="'' removes the link"),
                 info: list[str] = typer.Option([], "--info", help="key=value; replaces the facts")) -> None:
    """Edit catalog text (a super admin any dataset; an admin their own until it is approved)."""
    fields = {"name": name, "description": description, "license": license, "robot": robot,
              "robot_type": robot_type, "modality": modality, "preview_url": preview_url}
    body = {k: v for k, v in fields.items() if v is not None}
    if info:
        body["info"] = _info_items(info)
    if not body:
        raise DatasetError("nothing to change: pass at least one option")
    d = api().request("PATCH", f"/v1/datasets/{dataset_id}", json=body)
    console.print(f"Updated {d['id']}: {', '.join(sorted(body))}")


# ---------------------------------------------------------------- review (super admin)

@app.command("pending")
def dataset_pending(as_json: bool = typer.Option(False, "--json")) -> None:
    """Datasets waiting for approval (admin can look; a super admin decides)."""
    page = api().get("/v1/admin/datasets", params={"status": "pending_approval", "limit": 200})
    if as_json:
        return emit_json(page)
    table = Table("id", "name", "uploaded by", "size", "price", "license")
    for d in page["items"]:
        table.add_row(d["id"], escape(d["name"]), d.get("uploaded_by") or "-", human_size(d["size_bytes"]),
                      price_label(d["price_rao"]), escape(d["license"]))
    console.print(table)


@app.command("approve")
def dataset_approve(dataset_id: str, note: str = typer.Option("", "--note")) -> None:
    """Put a verified upload on sale (super admin only)."""
    d = api().post(f"/v1/admin/datasets/{dataset_id}/approve", json={"note": note})
    console.print(f"[green]{d['id']}: {d['status']}[/green] at {price_label(d['price_rao'])}")


@app.command("reject")
def dataset_reject(dataset_id: str, reason: str = typer.Option(..., "--reason")) -> None:
    """Reject a pending upload with a reason the uploader will see (super admin only)."""
    d = api().post(f"/v1/admin/datasets/{dataset_id}/reject", json={"reason": reason})
    console.print(f"{d['id']}: {d['status']}")


@app.command("archive")
def dataset_archive(dataset_id: str) -> None:
    """Take a dataset off sale. Buyers keep their access (super admin only)."""
    d = api().post(f"/v1/admin/datasets/{dataset_id}/archive")
    console.print(f"{d['id']}: {d['status']}")


@app.command("restore")
def dataset_restore(dataset_id: str) -> None:
    """Put an archived dataset back on sale (super admin only)."""
    d = api().post(f"/v1/admin/datasets/{dataset_id}/restore")
    console.print(f"{d['id']}: {d['status']}")


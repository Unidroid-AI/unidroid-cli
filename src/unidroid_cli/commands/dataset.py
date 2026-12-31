"""udcli dataset: browse, buy and download datasets; upload, attach media/samples, and review them (teams and admins)."""

from __future__ import annotations

import json
import re
import sys
import tempfile
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Optional

import typer
from rich.markup import escape
from rich.progress import (
    BarColumn,
    DownloadColumn,
    Progress,
    TaskProgressColumn,
    TextColumn,
    TimeRemainingColumn,
    TransferSpeedColumn,
)

from .. import dataset, dataset_sample, hfrepo
from .._common import YES, Table, amount, api, confirm, console, emit_json, err, group, local_time, money
from ..dataset import DatasetError, human_size, price_to_micro_usd
from ..http import ApiError

app = group("Datasets for sale. Anyone can browse; buying and downloading need a login; teams and admins upload.")

STATE_HELP = {
    "uploading": "upload not finished",
    "verifying": "the server is checking the archive",
    "pending_approval": "waiting for a super admin",
    "approved": "on sale",
    "rejected": "rejected",
    "invalid": "failed verification",
    "archived": "off sale",
}


# The words the API accepts (services/dataset_catalog.py in the backend), shown in --help.
ROBOT_TYPE_HELP = "arm|bimanual|mobile_manipulator|humanoid|quadruped|other"
CAMERA_HELP = "wrist|front|side|overhead|head"
ENVIRONMENT_HELP = "tabletop|kitchen|home|office|workshop|warehouse|lab|outdoor"
ACTION_HELP = "joint_pos|joint_pos_delta|joint_vel|ee_pose|ee_delta|other"
FORMAT_HELP = "lerobot|rlds|hdf5|webdataset|other"
# Paid data is sold under these terms (https://unidroid.ai/licenses/commercial). The open licenses let any buyer
# publish the whole dataset for free.
COMMERCIAL_LICENSE = "Unidroid-Commercial-1.0"
COMMERCIAL_ASSET_LICENSE = "Unidroid-Commercial-Assets-1.0"  # the same for packs of 3D assets and scenes
LICENSE_PAGES = {COMMERCIAL_LICENSE: "https://unidroid.ai/licenses/commercial",
                 COMMERCIAL_ASSET_LICENSE: "https://unidroid.ai/licenses/commercial-assets"}
TYPE_HELP = "dataset|asset_pack|scene_pack"
OPEN_LICENSES = ("cc0-1.0", "cc-by-4.0", "cc-by-sa-4.0", "cc-by-nc-4.0", "cc-by-nc-sa-4.0", "mit", "apache-2.0", "odc-by")
TASK_HELP = ("pick_place|stacking|sorting|packing|reorienting|insertion|assembly|open_close|pouring|cleaning|folding|"
             "pushing|tool_use|handover|locomotion|navigation")


def price_label(view: dict | None) -> str:
    return "free" if amount(view) == 0 else money(view)


def _price(d: dict) -> str:
    """A listing that is not for sale yet is not free, although it has no price."""
    if d.get("for_sale", True):
        return price_label(d.get("price"))
    return "not for sale yet" + (f" ({price_label(d['price'])})" if amount(d.get("price")) else "")


def _noun(d: dict) -> str:
    return d.get("product_type", "dataset").replace("_", " ")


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
def _bytes_bar(label: str) -> Iterator[tuple[Callable[[int, int], None], Callable[[str], None]]]:
    """A byte progress bar. Yields ``(update, phase)``; ``phase`` relabels it ("checking ...", "downloading")."""
    with Progress(TextColumn("{task.description}"), BarColumn(), TaskProgressColumn(), DownloadColumn(),
                  TransferSpeedColumn(), TimeRemainingColumn(), console=console, transient=True,
                  refresh_per_second=10) as bar:
        task = bar.add_task(label, total=None)

        def update(done: int, total: int) -> None:
            bar.update(task, completed=done, total=total)

        def phase(text: str) -> None:
            bar.update(task, description=f"{text} {label}", completed=0, total=None)

        yield update, phase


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
                 robot_type: Optional[str] = typer.Option(None, help=ROBOT_TYPE_HELP),
                 robot: Optional[str] = typer.Option(None, help="e.g. franka-panda"),
                 gripper: Optional[str] = typer.Option(None, help="e.g. robotiq-2f85"),
                 task: list[str] = typer.Option([], "--task", help="e.g. pick_place; repeat to require several"),
                 camera: list[str] = typer.Option([], "--camera", help=f"{CAMERA_HELP}; repeat to require several"),
                 environment: list[str] = typer.Option([], "--environment", help=f"{ENVIRONMENT_HELP}; repeatable"),
                 action_space: Optional[str] = typer.Option(None, "--action-space", help=ACTION_HELP),
                 data_format: Optional[str] = typer.Option(None, "--data-format", help=FORMAT_HELP),
                 license: Optional[str] = typer.Option(None, "--license"),
                 min_hours: Optional[float] = typer.Option(None, "--min-hours", help="at least this many hours of data"),
                 modality: Optional[str] = None,
                 origin: Optional[str] = typer.Option(None, help="real|synthetic|hybrid"),
                 free: Optional[bool] = typer.Option(None, "--free/--paid", help="only free or only paid"),
                 product_type: str = typer.Option("dataset", "--type", help=TYPE_HELP),
                 sort: str = typer.Option("new", help="new|popular|price_asc|price_desc|name"),
                 limit: int = typer.Option(24, min=1, max=100), offset: int = typer.Option(0, min=0),
                 as_json: bool = typer.Option(False, "--json")) -> None:
    """List datasets on sale, or packs of 3D assets with ``--type asset_pack``. No login needed."""
    params = {k: v for k, v in {"q": q, "robot_type": robot_type, "robot": robot, "gripper": gripper,
                                "task": task or None, "camera": camera or None, "modality": modality,
                                "environment": environment or None, "action_space": action_space,
                                "data_format": data_format, "license": license, "min_hours": min_hours,
                                "origin": origin, "free": free, "sort": sort, "limit": limit,
                                "product_type": None if product_type == "dataset" else product_type,
                                "offset": offset}.items()
              if v is not None}
    page = api(require_key=False).get("/v1/datasets", params=params)
    if as_json:
        return emit_json(page)
    table = Table("id", "name", "robot", "modality", "size", "price", "sold", "you")
    for d in page["items"]:
        you = "owned" if d["purchased"] else "free" if d["access"]["free"] else "-"
        table.add_row(d["id"], escape(d["name"]), escape(d["robot"] or d["robot_type"] or "-"),
                      escape(d["modality"] or "-"), human_size(d["size_bytes"]), _price(d),
                      str(d["purchase_count"]), you)
    console.print(table)
    shown = offset + len(page["items"])
    console.print(f"{shown} of {page['total']}" + (f" (use --offset {shown} for more)" if shown < page["total"] else ""))


@app.command("info")
def dataset_info(dataset_id: str, as_json: bool = typer.Option(False, "--json")) -> None:
    """Price, size, license, preview media/link, and whether you can download it. No login needed."""
    d = api(require_key=False).get(f"/v1/datasets/{dataset_id}")
    if as_json:
        return emit_json(d)
    console.print(f"[bold]{escape(d['id'])}[/bold]  {escape(d['name'])}  ({d['status']})")
    if d["description"]:
        console.print(d["description"], markup=False)
    console.print(f"  price: {_price(d)}   sold: {d['purchase_count']}", markup=False)
    if d.get("product_type", "dataset") != "dataset":
        console.print(f"  type: {_noun(d)}   version: {d['version']}", markup=False)
    console.print(f"  size: {human_size(d['size_bytes'])} (.{d['format']})   license: {d['license'] or '-'}",
                  markup=False)
    robot = " ".join(x for x in (d["robot"], d["robot_type"]) if x)
    if robot or d["modality"]:
        console.print(f"  robot: {robot or '-'}   modality: {d['modality'] or '-'}   origin: {d.get('origin', '-')}",
                      markup=False)
    for label, values in (("gripper", [d.get("gripper")]), ("tasks", d.get("tasks")), ("camera views", d.get("camera_views")),
                          ("environments", d.get("environments")), ("action space", [d.get("action_space")]),
                          ("data format", [d.get("data_format")])):
        if values and any(values):
            console.print(f"  {label}: {', '.join(values)}", markup=False)
    for key, value in (d.get("info") or {}).items():
        console.print(f"  {key}: {value}", markup=False)
    if d.get("preview_url"):
        console.print(f"  free preview: {d['preview_url']}", markup=False)
    if d.get("cover_url"):
        console.print(f"  thumbnail: {d['cover_url']}", markup=False)
    if d.get("video_url"):
        console.print(f"  preview clip: {d['video_url']}", markup=False)
    console.print(f"  sha256 {d['sha256']}", markup=False)
    if d.get("purchased_license"):
        console.print(f"  you bought it under: {d['purchased_license']}", markup=False)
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
        table.add_row(d["id"], escape(d["name"]), human_size(d["size_bytes"]), price_label(d.get("paid")),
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
        raise DatasetError(f"cannot buy {dataset_id}: {access.get('purchase_block') or access['reason']}")
    price = amount(d.get("price"))
    bal = client.get("/v1/account/balance")
    balance = amount(bal.get("balance"))
    console.print(f"{escape(d['name'])} ({dataset_id}): [bold]{_price(d)}[/bold]   "
                  f"your balance: {money(bal.get('balance'))}")
    console.print(f"License: {d['license'] or '-'}"
                  + (f" ({LICENSE_PAGES[d['license']]})" if d["license"] in LICENSE_PAGES else ""),
                  markup=False)
    if price > balance:
        folder = "datasets" if _noun(d) == "dataset" else "assets"
        by_card = (f". Or pay by card: https://unidroid.ai/{folder}/{dataset_id}"
                   if (d.get("card") or {}).get("accepted") else "")
        raise DatasetError(f"not enough balance. Add funds: `udcli account deposit`{by_card}")
    if not yes:
        typer.confirm(f"Buy this {_noun(d)}?", abort=True)
    done = client.post(f"/v1/datasets/{dataset_id}/purchase", json={"expected_price": price,
                                                                          "expected_license": d["license"]})
    console.print(f"[green]Bought[/green] {dataset_id}. Balance: {money(done.get('balance'))}")
    console.print(f"Download it: udcli dataset download {dataset_id}")


@app.command("download")
def dataset_download(dataset_id: str,
                     out: Path = typer.Option(Path("."), "--out", "-o", help="folder to save into"),
                     extract: bool = typer.Option(False, "--extract", help="also unpack into <out>/<id>/"),
                     version: Optional[str] = typer.Option(None, "--version", help="an earlier version, e.g. 1.0; "
                                                                                   "default: the newest"),
                     force: bool = typer.Option(False, "--force", help="download again even if intact")) -> None:
    """Download a dataset you own (login required). Resumable and sha256-verified."""
    client = api()
    with _bytes_bar(dataset_id) as (progress, phase):
        path = dataset.download(client, dataset_id, out, force=force, progress=progress, on_phase=phase, version=version)
    console.print(f"[green]{dataset_id}[/green] -> {path} (sha256 verified)")
    if extract:
        folder = dataset.extract(path, out / dataset_id)
        console.print(f"unpacked to {folder}")


# ---------------------------------------------------------------- upload and media (team, admin)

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


def _resolve_hf_write_token(explicit: str | None) -> str:
    token = hfrepo.local_token(explicit)
    if not token and sys.stdin.isatty():
        token = typer.prompt("Hugging Face write token", hide_input=True).strip()
    if not token:
        raise DatasetError("pass --hf-token, set HF_TOKEN, or run `hf auth login`")
    hfrepo.verify_write_token(token)
    return token


@app.command("upload")
def dataset_upload(
    source: Path = typer.Argument(..., help="a dataset folder, or a .zip / .tar / .tar.gz archive"),
    license: Optional[str] = typer.Option(
        None, "--license", help=f"terms of use; default: {COMMERCIAL_LICENSE} for a paid dataset, CC-BY-4.0 for a free "
                                f"one, {COMMERCIAL_ASSET_LICENSE} for a pack"),
    product_type: str = typer.Option("dataset", "--type", help=TYPE_HELP),
    for_sale: Optional[bool] = typer.Option(
        None, "--for-sale/--not-for-sale", help="sell it once it is approved; default: yes for a dataset, no for a pack "
                                                "(start later with `udcli dataset sell`)"),
    sample_license: Optional[str] = typer.Option(
        None, "--sample-license", help="terms of the public sample (--hf-repo); default: CC-BY-4.0 when the dataset "
                                       f"is under {COMMERCIAL_LICENSE}, else the dataset's license"),
    price: str = typer.Option(..., "--price", help="price in US dollars, e.g. 12.50; 0 is free, or not decided for a pack"),
    dataset_id: Optional[str] = typer.Option(None, "--id", help="default: the folder or file name"),
    name: Optional[str] = typer.Option(None, "--name", help="display name; default: the id"),
    description: str = typer.Option("", "--description"),
    robot: str = typer.Option("", "--robot", help="e.g. franka-panda; default: robot_type in meta/info.json"),
    robot_type: str = typer.Option("", "--robot-type", help=f"{ROBOT_TYPE_HELP}; filled in for a robot we know"),
    gripper: str = typer.Option("", "--gripper", help="e.g. robotiq-2f85"),
    task: list[str] = typer.Option(
        [], "--task", help=f"{TASK_HELP} (repeatable; default: read from the instructions in meta/tasks.jsonl)"),
    camera: list[str] = typer.Option(
        [], "--camera", help=f"{CAMERA_HELP} (repeatable; default: read from the camera names)"),
    environment: list[str] = typer.Option([], "--environment", help=f"{ENVIRONMENT_HELP} (repeatable)"),
    action_space: str = typer.Option(
        "", "--action-space", help=f"{ACTION_HELP}; default: joint_pos when the action names say so"),
    data_format: str = typer.Option("", "--data-format", help=f"{FORMAT_HELP}; default: lerobot for a LeRobot folder"),
    modality: str = typer.Option("", "--modality"),
    origin: str = typer.Option("synthetic", "--origin", help="how the data was produced: synthetic|real|hybrid"),
    preview_url: Optional[str] = typer.Option(
        None, "--preview-url", help="existing Hugging Face dataset page (set automatically when --hf-repo is used)"),
    hf_repo: Optional[str] = typer.Option(
        None, "--hf-repo", help="Hugging Face dataset repo (<org>/<name>) to push a free sample preview"),
    hf_token: Optional[str] = typer.Option(
        None, "--hf-token", "--hf_token", envvar="HF_TOKEN",
        help="Hugging Face write token (defaults to HF_TOKEN or `hf auth login`; never sent to Unidroid)"),
    sample_episodes: int = typer.Option(
        1, "--sample-episodes", "-n", min=1,
        help="number of episodes (N) to upload to --hf-repo as a sample preview, picked at random"),
    sample_seed: Optional[int] = typer.Option(
        None, "--sample-seed", min=0,
        help="seed for the random episode pick, to repeat the same sample (default: a new random pick each run)"),
    sample_frames: Optional[int] = typer.Option(
        None, "--sample-frames", min=1,
        help="optional max frames per sampled episode (uploads a portion of each sampled episode)"),
    thumbnail: Optional[Path] = typer.Option(
        None, "--thumbnail", help="cover image (PNG, JPEG or WebP, up to 20 MB)"),
    video: Optional[Path] = typer.Option(
        None, "--video", help="short preview clip (MP4 or WebM, up to 100 MB)"),
    auto_media: bool = typer.Option(
        False, "--auto-media", help="extract missing thumbnail and/or preview clip automatically from the folder"),
    clip_seconds: float = typer.Option(
        15.0, "--clip-seconds", min=1.0, max=30.0, help="clip length in seconds for --auto-media"),
    work_dir: Optional[Path] = typer.Option(
        None, "--work-dir", help="folder where the staged .zip is built (default: parent of source folder)"),
    info: list[str] = typer.Option([], "--info", help="key=value facts such as episodes=120 (repeatable)"),
    jobs: int = typer.Option(4, "--jobs", min=1, max=16, help="parallel part uploads (memory: jobs x 128 MB)"),
    confirm_rights: bool = typer.Option(False, "--confirm-rights", help="skip the rights question"),
    yes: bool = typer.Option(False, "--yes", "-y", help="also skip the question before the sample goes public"),
) -> None:
    """Upload a dataset or asset pack, optionally pushing an N-episode Hugging Face sample and attaching a thumbnail & clip.

    Run the same command again to resume an interrupted upload. A super admin's dataset goes on sale once it
    verifies; a team's or an admin's waits for a super admin to approve it.
    """
    if not source.exists():
        raise DatasetError(f"{source} not found")
    if (hf_repo or auto_media) and not source.is_dir():
        raise DatasetError("--hf-repo and --auto-media require a dataset folder rather than a pre-built archive")
    price_base = price_to_micro_usd(price)
    if product_type not in TYPE_HELP.split("|"):
        raise DatasetError(f"--type must be one of {TYPE_HELP.replace('|', ', ')}")
    is_pack = product_type != "dataset"
    no_price = "not set" if is_pack else "free"
    license = license or (COMMERCIAL_ASSET_LICENSE if is_pack else COMMERCIAL_LICENSE if price_base else "CC-BY-4.0")
    if price_base and license.lower() in OPEN_LICENSES:
        console.print(f"[yellow]Under {license} any buyer may publish this paid dataset for free. "
                      f"{COMMERCIAL_LICENSE} does not allow that.[/yellow]")
    explicit_info = _info_items(info)

    normalized_hf: str | None = None
    resolved_hf_token: str | None = None
    if hf_repo:
        normalized_hf = hfrepo.normalize_dataset_repo(hf_repo)
        expected_url = hfrepo.dataset_url(normalized_hf)
        if preview_url and preview_url.strip() and preview_url.strip().rstrip("/") != expected_url:
            raise DatasetError("pass either --hf-repo (to upload a sample) or --preview-url, not both")
        preview_url = expected_url

    if thumbnail is not None:
        dataset.detect_media_type("cover", thumbnail)
    if video is not None:
        dataset.detect_media_type("video", video)

    client = api()
    dataset_id = dataset_id or _slug(source.resolve().name.split(".")[0])
    display_name = name or dataset_id
    if client.get("/v1/auth/me")["role"] not in ("team", "admin", "super_admin"):  # before hashing gigabytes
        raise DatasetError("only teams and admins can upload datasets")
    if normalized_hf:
        resolved_hf_token = _resolve_hf_write_token(hf_token)

    if not confirm_rights:
        typer.confirm("Do you confirm you have the right to sell this data and that it holds no personal "
                      "information its subjects have not agreed to share?", abort=True)

    # Exclude explicit thumbnail/video files if the uploader placed them inside the dataset folder.
    excluded_media = {p.resolve() for p in (thumbnail, video) if p is not None}
    insp = dataset_sample.inspect_folder(source, exclude=excluded_media) if source.is_dir() else None
    merged_info = {**(insp.auto_info if insp else {}), **explicit_info}
    # LeRobot's `robot_type` is the robot's name (franka_2f85). The API works out the type and gripper from it.
    if not robot and insp and isinstance(insp.info_json.get("robot_type"), str):
        robot = insp.info_json["robot_type"][:64]
    tasks = task or (insp.tasks if insp else [])
    views = camera or (insp.camera_views if insp else [])
    action_space = action_space or (insp.action_space if insp else "")
    data_format = data_format or (insp.data_format if insp else "")

    with tempfile.TemporaryDirectory(prefix="udcli-preview-") as preview_tmp:
        tmp_root = Path(preview_tmp)
        cover_path, video_path = thumbnail, video

        if auto_media and insp is not None and (cover_path is None or video_path is None):
            gen_cover, gen_video = dataset_sample.auto_extract_media(
                source, tmp_root / "media", inspection=insp, clip_seconds=clip_seconds,
                need_cover=cover_path is None, need_video=video_path is None, exclude=excluded_media,
            )
            cover_path = cover_path or gen_cover
            video_path = video_path or gen_video
            if cover_path is not None:
                dataset.detect_media_type("cover", cover_path)
            if video_path is not None:
                dataset.detect_media_type("video", video_path)

        if normalized_hf and resolved_hf_token and insp is not None:
            raw_folder_bytes = sum(p.stat().st_size for p in insp.files)
            sample = dataset_sample.build_sample(
                source, tmp_root / "sample",
                sample_episodes=sample_episodes,
                sample_frames=sample_frames,
                seed=sample_seed,
                hf_repo=normalized_hf,
                origin=origin,
                cover=cover_path,
                inspection=insp,
                dataset_id=dataset_id,
                name=display_name,
                description=description,
                license_name=sample_license or ("CC-BY-4.0" if license == COMMERCIAL_LICENSE else license),
                full_license=license,
                robot=robot,
                robot_type=robot_type,
                modality=modality,
                info=merged_info,
                full_size_bytes=raw_folder_bytes,
                exclude=excluded_media,
            )
            merged_info.setdefault("sample_episodes", sample.sampled_episodes)
            if sample_frames is not None:
                merged_info.setdefault("sample_frames", sample_frames)
            if price_base > 0 and sample.sampled_episodes >= sample.total_episodes and sample_frames is None:
                raise DatasetError(
                    f"--sample-episodes {sample.sampled_episodes} covers every episode of this paid dataset; the "
                    "free public sample would hold all of it. Lower --sample-episodes or pass --sample-frames.")
            console.print(
                f"Sample for Hugging Face {normalized_hf} (public): {sample.sampled_episodes} of "
                f"{sample.total_episodes} episodes, {len(sample.files)} files, {human_size(sample.total_bytes)}")
            shown_eps = ", ".join(str(i) for i in sample.episode_indices[:20])
            more_eps = f", ... +{len(sample.episode_indices) - 20}" if len(sample.episode_indices) > 20 else ""
            console.print(f"Randomly picked episodes: {shown_eps}{more_eps} (repeat with --sample-seed {sample.seed})",
                          markup=False, highlight=False)
            for rel in sorted(sample.files)[:15]:
                console.print(f"  {rel}", markup=False, highlight=False)
            if len(sample.files) > 15:
                console.print(f"  ... and {len(sample.files) - 15} more")
            if not yes and not confirm_rights:
                typer.confirm("Publish this sample on Hugging Face?", abort=True)
            console.print(f"Uploading the sample to Hugging Face {normalized_hf}...")
            sha, hf_url = hfrepo.push_dataset_sample(
                normalized_hf, sample.files, resolved_hf_token, private=False,
                message=f"Upload {sample.sampled_episodes}-episode preview sample for {dataset_id} with udcli",
            )
            preview_url = hf_url
            console.print(f"[green]Sample preview[/green] -> {hf_url} (commit {sha[:8]})", highlight=False)

        meta = {
            "id": dataset_id,
            "name": display_name,
            "description": description,
            "license": license,
            "robot": robot,
            "robot_type": robot_type,
            "gripper": gripper,
            "tasks": tasks,
            "camera_views": views,
            "environments": environment,
            "action_space": action_space,
            "data_format": data_format,
            "modality": modality,
            "origin": origin,
            "preview_url": preview_url,
            "info": merged_info,
            "price": price_base,
            "rights_confirmed": True,
        }
        # Sent only when they matter, so this version still works with an older server.
        if is_pack:
            meta["product_type"] = product_type
        if for_sale is not None:
            meta["for_sale"] = for_sale

        with _count_bar("packaging dataset folder") as pack_bar:
            with dataset.prepared_archive(
                source, dataset_id, work_dir=work_dir, exclude=excluded_media, progress=pack_bar,
            ) as prep:
                if prep.reused_staged:
                    console.print(f"Reusing staged archive {prep.path.name}")
                console.print(
                    f"Uploading {dataset_id}: {human_size(prep.path.stat().st_size)}, "
                    f"price {no_price if not price_base else f'${price_base / 1_000_000:,.2f}'}"
                )
                with _count_bar("uploading archive parts") as upload_bar:
                    result = dataset.upload(
                        client, prep.path, meta, sha256=prep.sha256, jobs=jobs, progress=upload_bar,
                        on_resume=lambda have, total: console.print(f"Resuming: {have}/{total} parts already stored"),
                    )

        for kind, media_file, flag in (("cover", cover_path, "--thumbnail"), ("video", video_path, "--video")):
            if media_file is None:
                continue
            label = "thumbnail" if kind == "cover" else "preview clip"
            try:
                result = dataset.upload_media(client, dataset_id, kind, media_file)
                console.print(f"[green]Attached {label}[/green] ({human_size(media_file.stat().st_size)})")
            except (ApiError, DatasetError) as exc:
                _print_outcome(result)
                err.print(
                    f"[red]Warning:[/red] the archive is uploaded, but {label} failed ({exc}). "
                    f"Retry just the media with: udcli dataset media {dataset_id} {flag} {media_file}"
                )
                raise SystemExit(1) from None

    _print_outcome(result)


@app.command("media")
def dataset_media(
    dataset_id: str,
    thumbnail: Optional[Path] = typer.Option(None, "--thumbnail", help="upload or replace cover (PNG, JPEG or WebP)"),
    video: Optional[Path] = typer.Option(None, "--video", help="upload or replace preview clip (MP4 or WebM)"),
    remove_thumbnail: bool = typer.Option(False, "--remove-thumbnail", help="delete the cover image"),
    remove_video: bool = typer.Option(False, "--remove-video", help="delete the preview clip"),
) -> None:
    """Upload, replace or remove a dataset's thumbnail image and short preview video clip (admin; a team its own until approved)."""
    if thumbnail and remove_thumbnail:
        raise DatasetError("pass either --thumbnail or --remove-thumbnail, not both")
    if video and remove_video:
        raise DatasetError("pass either --video or --remove-video, not both")
    if not any((thumbnail, video, remove_thumbnail, remove_video)):
        raise DatasetError("nothing to change: pass --thumbnail, --video, --remove-thumbnail or --remove-video")
    if thumbnail is not None:
        dataset.detect_media_type("cover", thumbnail)
    if video is not None:
        dataset.detect_media_type("video", video)

    client = api()
    d: dict | None = None
    if remove_thumbnail:
        d = dataset.delete_media(client, dataset_id, "cover")
        console.print(f"Removed thumbnail from {dataset_id}.")
    if thumbnail is not None:
        d = dataset.upload_media(client, dataset_id, "cover", thumbnail)
        console.print(f"[green]Uploaded thumbnail[/green] for {dataset_id}: {d.get('cover_url')}", highlight=False)
    if remove_video:
        d = dataset.delete_media(client, dataset_id, "video")
        console.print(f"Removed preview clip from {dataset_id}.")
    if video is not None:
        d = dataset.upload_media(client, dataset_id, "video", video)
        console.print(f"[green]Uploaded preview clip[/green] for {dataset_id}: {d.get('video_url')}", highlight=False)


def _print_outcome(d: dict) -> None:
    status = d["status"]
    colour = "green" if status in ("approved", "pending_approval", "verifying") else "red"
    console.print(f"[{colour}]{d['id']}: {status}[/{colour}] ({STATE_HELP.get(status, status)})"
                  + (f": {escape(d['review_note'])}" if d.get("review_note") and status != "approved" else ""))
    if status == "approved" and not d.get("for_sale", True):
        console.print(f"It is listed, but nobody can buy it yet. Set a price, then: udcli dataset sell {d['id']}")
    if status == "verifying":
        console.print("Check on it with `udcli dataset uploads`.")


@app.command("uploads")
def dataset_uploads(as_json: bool = typer.Option(False, "--json")) -> None:
    """Your uploads and where each one stands (team, admin)."""
    rows = api().get("/v1/account/dataset-uploads")
    if as_json:
        return emit_json(rows)
    table = Table("id", "status", "price", "size", "sold", "note")
    for d in rows:
        table.add_row(d["id"], f"{d['status']} ({STATE_HELP.get(d['status'], '')})", _price(d),
                      human_size(d["size_bytes"]), str(d["purchase_count"]), escape(d.get("review_note", "")))
    console.print(table)


@app.command("discard")
def dataset_discard(dataset_id: str, yes: bool = YES) -> None:
    """Throw away your unfinished, invalid or rejected upload (team, admin)."""
    confirm(f"Discard the upload {dataset_id}?", yes)
    api().delete(f"/v1/datasets/uploads/{dataset_id}")
    console.print(f"Discarded {dataset_id}.")


@app.command("set-price")
def dataset_set_price(dataset_id: str, price: str = typer.Argument(..., help="price in US dollars, e.g. 12.50; 0 is free")) -> None:
    """Change a dataset's price (admin; a team its own until approved). People who already bought it keep their copy."""
    client = api()
    d = client.put(f"/v1/datasets/{dataset_id}/price", json={"price": price_to_micro_usd(price)})
    console.print(f"{d['id']}: {_price(d)}")


@app.command("sell")
def dataset_sell(dataset_id: str, yes: bool = YES) -> None:
    """Start selling a listing at its current price (super admin only)."""
    client = api()
    d = client.get(f"/v1/datasets/{dataset_id}")
    confirm(f"Sell {dataset_id} at {price_label(d.get('price'))} under {d['license']}, from now on?", yes)
    d = client.request("PUT", f"/v1/admin/datasets/{dataset_id}/sale", json={"for_sale": True})
    console.print(f"[green]{d['id']} is for sale[/green] at {_price(d)}")


@app.command("stop-selling")
def dataset_stop_selling(dataset_id: str, yes: bool = YES) -> None:
    """Stop selling. The page stays up as "not for sale yet" and buyers keep their access (super admin only)."""
    confirm(f"Stop selling {dataset_id}?", yes)
    api().request("PUT", f"/v1/admin/datasets/{dataset_id}/sale", json={"for_sale": False})
    console.print(f"{dataset_id} is no longer for sale. Buyers keep their access.")


@app.command("versions")
def dataset_versions(dataset_id: str, as_json: bool = typer.Option(False, "--json")) -> None:
    """The versions of a dataset or pack, newest first. Get one with `udcli dataset download ID --version`."""
    client = api(require_key=False)
    rows = client.get(f"/v1/datasets/{dataset_id}/versions")
    if not rows:  # never updated: the listing itself is the only version
        d = client.get(f"/v1/datasets/{dataset_id}")
        rows = [{"version": d["version"], "current": True, "size_bytes": d["size_bytes"], "sha256": d["sha256"],
                 "format": d["format"], "published_at": d["created_at"], "note": ""}]
    if as_json:
        return emit_json(rows)
    table = Table("version", "size", "published", "what changed")
    for v in rows:
        table.add_row(v["version"] + (" (current)" if v["current"] else ""), human_size(v["size_bytes"]),
                      local_time(v["published_at"]), escape(v["note"] or "-"))
    console.print(table)


@app.command("add-version")
def dataset_add_version(dataset_id: str, archive: Path = typer.Argument(..., help="the new .zip, .tar or .tar.gz"),
                        version: str = typer.Option(..., "--version", help="e.g. 1.1"),
                        note: str = typer.Option("", "--note", help="what changed; buyers read it"),
                        jobs: int = typer.Option(4, "--jobs", min=1, max=16, help="parallel part uploads")) -> None:
    """Upload a corrected or extended archive of a listing (admin). Buyers get it once it is published.

    Run the same command again to resume an interrupted upload."""
    if not archive.is_file():
        raise DatasetError(f"{archive} is not a file")
    client = api()
    with _count_bar("uploading archive parts") as bar:
        v = dataset.upload(client, archive, {"version": version, "note": note}, jobs=jobs, progress=bar,
                           version_of=dataset_id,
                           on_resume=lambda have, total: console.print(f"Resuming: {have}/{total} parts already stored"))
    if v["status"] == "invalid":
        raise DatasetError(f"version {version} failed verification: {v['problem']}")
    console.print(f"[green]{dataset_id} {version}: {v['status']}[/green]")
    if v["status"] == "verifying":
        console.print("The server is checking the archive. That can take a few minutes.")
    console.print(f"Give it to buyers with: udcli dataset publish-version {dataset_id} {version}")


@app.command("publish-version")
def dataset_publish_version(dataset_id: str, version: str,
                            quiet: bool = typer.Option(False, "--quiet", help="do not email the buyers"),
                            yes: bool = YES) -> None:
    """Make an uploaded version the one that buyers download, at no charge (super admin only)."""
    confirm(f"Publish version {version} of {dataset_id}" + ("?" if quiet else " and email its buyers?"), yes)
    done = api().post(f"/v1/admin/datasets/{dataset_id}/versions/{version}/publish", json={"tell_buyers": not quiet})
    console.print(f"[green]{dataset_id} is now version {done['dataset']['version']}[/green]. "
                  f"Buyers told by email: {done['buyers_told']}")


@app.command("edit")
def dataset_edit(dataset_id: str, name: Optional[str] = None, description: Optional[str] = None,
                 license: Optional[str] = typer.Option(None, "--license"), robot: Optional[str] = None,
                 robot_type: Optional[str] = typer.Option(None, help=ROBOT_TYPE_HELP), gripper: Optional[str] = None,
                 task: list[str] = typer.Option([], "--task", help=f"{TASK_HELP}; replaces the tasks"),
                 camera: list[str] = typer.Option([], "--camera", help=f"{CAMERA_HELP}; replaces the camera views"),
                 environment: list[str] = typer.Option([], "--environment", help=f"{ENVIRONMENT_HELP}; replaces them"),
                 action_space: Optional[str] = typer.Option(None, "--action-space", help=ACTION_HELP),
                 data_format: Optional[str] = typer.Option(None, "--data-format", help=FORMAT_HELP),
                 modality: Optional[str] = None,
                 origin: Optional[str] = typer.Option(None, help="real|synthetic|hybrid"),
                 preview_url: Optional[str] = typer.Option(None, "--preview-url", help="'' removes the link"),
                 info: list[str] = typer.Option([], "--info", help="key=value; replaces the facts")) -> None:
    """Edit catalog text (an admin any dataset; a team its own until it is approved)."""
    fields = {"name": name, "description": description, "license": license, "robot": robot,
              "robot_type": robot_type, "gripper": gripper, "tasks": task or None, "camera_views": camera or None,
              "environments": environment or None, "action_space": action_space, "data_format": data_format,
              "modality": modality, "origin": origin, "preview_url": preview_url}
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
                      _price(d), escape(d["license"]))
    console.print(table)


@app.command("approve")
def dataset_approve(dataset_id: str, note: str = typer.Option("", "--note")) -> None:
    """Put a verified upload on sale (super admin only)."""
    d = api().post(f"/v1/admin/datasets/{dataset_id}/approve", json={"note": note})
    console.print(f"[green]{d['id']}: {d['status']}[/green] at {_price(d)}")


@app.command("reject")
def dataset_reject(dataset_id: str, reason: str = typer.Option(..., "--reason")) -> None:
    """Reject a pending upload with a reason the uploader will see (super admin only)."""
    d = api().post(f"/v1/admin/datasets/{dataset_id}/reject", json={"reason": reason})
    console.print(f"{d['id']}: {d['status']}")


@app.command("archive")
def dataset_archive(dataset_id: str, yes: bool = YES) -> None:
    """Take a dataset off sale. Buyers keep their access (super admin only)."""
    confirm(f"Take {dataset_id} off sale?", yes)
    d = api().post(f"/v1/admin/datasets/{dataset_id}/archive")
    console.print(f"{d['id']}: {d['status']}")


@app.command("restore")
def dataset_restore(dataset_id: str) -> None:
    """Put an archived dataset back on sale (super admin only)."""
    d = api().post(f"/v1/admin/datasets/{dataset_id}/restore")
    console.print(f"{d['id']}: {d['status']}")

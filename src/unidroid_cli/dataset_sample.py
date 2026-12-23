"""Dataset folder inspection, N-episode sample extraction for Hugging Face, and preview media extraction."""

from __future__ import annotations

import json
import random
import re
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .dataset import VIDEO_MAX_BYTES, DatasetError, human_size, iter_dataset_files

# Matches episode_000000.parquet, videos/cam/episode_000000.mp4, ep_0.hdf5, demo-001/rgb.png, traj_12.npz, etc.
_EPISODE_RE = re.compile(r"(?:^|/)(?:episode|ep|demo|traj|trajectory)[_-]?(\d+)(?=\.|/|$)", re.IGNORECASE)
_SHARD_RE = re.compile(r"[-_](\d{4,6})(?:-of-\d+)?\.(?:parquet|tfrecord|tar|jsonl|bin|hdf5|h5|npz)$", re.IGNORECASE)
_EPISODE_CONTAINERS = {"episodes", "demos", "trajectories", "data"}
_META_EXTS = {".json", ".yaml", ".yml", ".txt", ".md", ".csv"}
_META_MAX_BYTES = 10 * 1024 * 1024
_VIDEO_EXTS = {".mp4", ".webm"}
_IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp"}

# Standard SPDX-ish identifiers Hugging Face accepts in dataset card YAML frontmatter; others map to "other".
_HF_KNOWN_LICENSES = {
    "apache-2.0", "bsd-2-clause", "bsd-3-clause", "cc-by-4.0", "cc-by-nc-4.0",
    "cc-by-nc-sa-4.0", "cc-by-sa-4.0", "cc0-1.0", "gpl-3.0", "isc", "mit", "odc-by", "unlicense",
}


@dataclass
class FolderInspection:
    files: list[Path]
    episodes: dict[int, list[Path]]
    metadata_files: list[Path]
    info_json: dict[str, Any] = field(default_factory=dict)
    auto_info: dict[str, Any] = field(default_factory=dict)
    fps: float = 30.0
    cameras: list[str] = field(default_factory=list)
    camera_views: list[str] = field(default_factory=list)  # wrist, front, ...: what buyers filter on
    tasks: list[str] = field(default_factory=list)  # pick_place, stacking, ...
    action_space: str = ""  # only when the metadata says so
    data_format: str = ""

    @property
    def total_episodes(self) -> int:
        declared = self.info_json.get("total_episodes")
        if isinstance(declared, int) and declared > 0 and not self.episodes:
            return declared
        return len(self.episodes)


@dataclass
class SampleSummary:
    files: dict[str, Path]  # posix path in HF repo -> local file path
    sampled_episodes: int
    total_episodes: int
    total_bytes: int
    sampled_frames: int | None = None
    episode_indices: list[int] = field(default_factory=list)  # original indices of the sampled episodes, ascending
    seed: int | None = None


# Camera names to the views the catalog filters on. The first match wins: "left_wrist" is a wrist camera.
_CAMERA_VIEWS = (
    ("wrist", r"wrist|hand|gripper"),
    ("head", r"(?<![a-z])(head|ego)(?![a-z])"),
    ("overhead", r"(?<![a-z])top(?![a-z])|overhead|high|above|birdseye"),
    ("front", r"front|agentview"),
    ("side", r"side|exterior|left|right"),
)
# Instruction wording to the tasks the catalog filters on. Anything it cannot tell is for --task.
_TASKS = (
    ("pick_place", r"\b(pick|place|put|grab|move)\b"),
    ("stacking", r"\b(un)?stack"),
    ("sorting", r"\bsort"),
    ("packing", r"\b(un)?pack|\btake\b.*\b(out|off)\b"),
    ("reorienting", r"\breorient|\bupright\b|\brotate\b"),
    ("insertion", r"\binsert|\bplug\b"),
    ("assembly", r"\bassembl"),
    ("open_close", r"^(open|close)\b|\b(and|then) (open|close)\b"),
    ("pouring", r"\bpour"),
    ("cleaning", r"\bwipe|\bsweep|^clean\b"),
    ("folding", r"\b(un)?fold"),
    ("pushing", r"\bpush"),
    ("handover", r"\bhand ?over\b"),
)
_TASK_MIN_SHARE = 0.02  # a task found in fewer instructions than this does not describe the dataset


def camera_views(cameras: list[str]) -> list[str]:
    found = set()
    for camera in cameras:
        name = camera.lower().rsplit(".", 1)[-1]
        view = next((v for v, pattern in _CAMERA_VIEWS if re.search(pattern, name)), None)
        if view:
            found.add(view)
    return [v for v, _ in _CAMERA_VIEWS if v in found]


def task_words(instructions: list[str]) -> list[str]:
    """The catalog tasks that at least 2% of the dataset's distinct instructions describe."""
    texts = [t.lower().strip() for t in instructions]
    return [task for task, pattern in _TASKS
            if texts and sum(bool(re.search(pattern, t)) for t in texts) >= max(1, len(texts) * _TASK_MIN_SHARE)]


def action_space(names: Any) -> str:
    """``joint_pos`` when every action is a named joint target or position (a gripper aside), else unknown: names
    such as x, y, z do not say whether they are targets or steps."""
    arm = [str(n).lower() for n in names if not re.search(r"grip", str(n), re.IGNORECASE)] if isinstance(names, list) else []
    return "joint_pos" if arm and all(re.search(r"joint.*(target|pos|position)$", n) and "delta" not in n
                                      for n in arm) else ""


def pick_episodes(episode_keys: list[int], count: int, seed: int | None = None) -> tuple[list[int], int]:
    """``count`` episodes chosen at random, in ascending order. Returns them with the seed that reproduces the
    choice (random unless ``seed`` is given), so a preview is not just the first episodes recorded."""
    if seed is None:
        seed = random.SystemRandom().randrange(2**32)
    chosen = random.Random(seed).sample(sorted(episode_keys), min(count, len(episode_keys)))
    return sorted(chosen), seed


def _read_json(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return {}


def _is_meta_file(rel_posix: str, path: Path) -> bool:
    parts = rel_posix.split("/")
    if parts[0] == "meta":
        return path.stat().st_size <= _META_MAX_BYTES
    if len(parts) == 1:
        upper = parts[0].upper()
        if upper.startswith(("README", "LICENSE", "NOTICE", "CITATION")) or path.suffix.lower() in _META_EXTS:
            return path.stat().st_size <= _META_MAX_BYTES
    return False


def inspect_folder(folder: Path, exclude: set[Path] | None = None) -> FolderInspection:
    """Scan a dataset directory for episodes, metadata, camera names and catalog facts."""
    if not folder.is_dir():
        raise DatasetError(f"{folder} is not a directory")
    files = iter_dataset_files(folder, exclude=exclude)
    if not files:
        raise DatasetError(f"{folder} contains no dataset files")

    info_path = folder / "meta" / "info.json"
    info_json = _read_json(info_path) if info_path.is_file() else {}

    episodes: dict[int, list[Path]] = {}
    meta_files: list[Path] = []
    other_files: list[Path] = []

    # Pass 1: explicit episode/demo/trajectory numbering anywhere in relative path.
    for path in files:
        rel = path.relative_to(folder).as_posix()
        if _is_meta_file(rel, path):
            meta_files.append(path)
            continue
        match = _EPISODE_RE.search(rel)
        if match:
            episodes.setdefault(int(match.group(1)), []).append(path)
        else:
            other_files.append(path)

    # Pass 2: shard numbering (e.g. shard-00000-of-00100.parquet) if no explicit episode names existed.
    if not episodes and other_files:
        still_other: list[Path] = []
        for path in other_files:
            rel = path.relative_to(folder).as_posix()
            match = _SHARD_RE.search(rel)
            if match:
                episodes.setdefault(int(match.group(1)), []).append(path)
            else:
                still_other.append(path)
        other_files = still_other

    # Pass 3: subdirectories inside episodes/demos/data, or each data file as one unit.
    if not episodes and other_files:
        by_group: dict[str, list[Path]] = {}
        for path in other_files:
            parts = path.relative_to(folder).parts
            if len(parts) >= 3 and parts[0].lower() in _EPISODE_CONTAINERS:
                key = f"{parts[0]}/{parts[1]}"
            elif len(parts) >= 2 and parts[0].lower() not in ("meta", "videos", "images"):
                key = parts[0]
            else:
                key = path.relative_to(folder).as_posix()
            by_group.setdefault(key, []).append(path)
        for idx, (_, group_paths) in enumerate(sorted(by_group.items())):
            episodes[idx] = group_paths
    elif episodes and other_files:
        # Small shared assets (calibration, urdf, stats) stay with metadata if reasonably small.
        for path in other_files:
            if path.stat().st_size <= _META_MAX_BYTES:
                meta_files.append(path)

    fps_raw = info_json.get("fps")
    fps = float(fps_raw) if isinstance(fps_raw, (int, float)) and fps_raw > 0 else 30.0

    cameras: list[str] = []
    features = info_json.get("features")
    if isinstance(features, dict):
        for feat_name, spec in features.items():
            if isinstance(spec, dict) and spec.get("dtype") in ("video", "image"):
                cameras.append(feat_name)
    if not cameras:
        cam_set: set[str] = set()
        for path in files:
            parts = path.relative_to(folder).parts
            if len(parts) >= 3 and parts[0] == "videos" and path.suffix.lower() in _VIDEO_EXTS:
                # videos/chunk-000/<camera>/episode_000000.mp4 or videos/<camera>/episode_000000.mp4
                cam_set.add(parts[2] if parts[1].startswith("chunk-") and len(parts) >= 4 else parts[1])
        cameras = sorted(cam_set)

    auto_info: dict[str, Any] = {}
    total_eps = info_json.get("total_episodes") if isinstance(info_json.get("total_episodes"), int) else len(episodes)
    if total_eps > 0:
        auto_info["episodes"] = total_eps
    if isinstance(info_json.get("total_frames"), int) and info_json["total_frames"] > 0:
        auto_info["frames"] = info_json["total_frames"]
    if isinstance(fps_raw, (int, float)) and fps_raw > 0:
        auto_info["fps"] = int(fps_raw) if float(fps_raw).is_integer() else round(float(fps_raw), 2)
    if cameras:
        auto_info["cameras"] = len(cameras)
    action = features.get("action") if isinstance(features, dict) else None
    action = action if isinstance(action, dict) else {}
    shape = action.get("shape")
    if isinstance(shape, list) and len(shape) == 1 and isinstance(shape[0], int):
        auto_info["action_dim"] = shape[0]

    return FolderInspection(
        files=files,
        episodes=dict(sorted(episodes.items())),
        metadata_files=meta_files,
        info_json=info_json,
        auto_info=auto_info,
        fps=fps,
        cameras=cameras,
        camera_views=camera_views(cameras),
        action_space=action_space(action.get("names")),
        data_format="lerobot" if info_json.get("codebase_version") else "",
        tasks=task_words([str(row["task"]) for row in _read_jsonl(folder / "meta" / "tasks.jsonl") if row.get("task")]),
    )


def _slice_parquet(src: Path, dst: Path, max_rows: int) -> int:
    try:
        import pyarrow.parquet as pq  # type: ignore[import-not-found]
    except ImportError:
        raise DatasetError(
            f"--sample-frames requires pyarrow to slice {src.name}; "
            "install pyarrow (`pip install pyarrow`) or omit --sample-frames to upload full episodes"
        ) from None
    table = pq.read_table(src)
    sliced = table.slice(0, max_rows)
    dst.parent.mkdir(parents=True, exist_ok=True)
    pq.write_table(sliced, dst)
    return int(sliced.num_rows)


def _slice_jsonl(src: Path, dst: Path, max_rows: int) -> int:
    dst.parent.mkdir(parents=True, exist_ok=True)
    kept = 0
    with src.open("r", encoding="utf-8") as inp, dst.open("w", encoding="utf-8", newline="\n") as out:
        for line in inp:
            if not line.strip():
                continue
            out.write(line if line.endswith("\n") else line + "\n")
            kept += 1
            if kept >= max_rows:
                break
    return kept


def _trim_video(src: Path, dst: Path, seconds: float) -> None:
    if shutil.which("ffmpeg") is None:
        raise DatasetError(
            f"--sample-frames requires ffmpeg on PATH to trim {src.name}; "
            "install ffmpeg or omit --sample-frames to upload full episodes"
        )
    dst.parent.mkdir(parents=True, exist_ok=True)
    duration = f"{max(0.1, seconds):.3f}"
    cmd = [
        "ffmpeg", "-y", "-nostdin", "-hide_banner", "-loglevel", "error",
        "-i", str(src), "-t", duration,
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "23", "-pix_fmt", "yuv420p",
        "-an", "-movflags", "+faststart", str(dst),
    ]
    try:
        subprocess.run(cmd, check=True, capture_output=True, timeout=180)
    except (OSError, subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
        raise DatasetError(f"failed to trim preview video {src.name}: {exc}") from exc


def _filter_episode_jsonl(src: Path, dst: Path, selected: set[int], sample_frames: int | None) -> int | None:
    """Filter LeRobot meta/episodes.jsonl or episodes_stats.jsonl to selected episode_index values."""
    dst.parent.mkdir(parents=True, exist_ok=True)
    total_frames = 0
    saw_length = False
    with src.open("r", encoding="utf-8") as inp, dst.open("w", encoding="utf-8", newline="\n") as out:
        for raw in inp:
            line = raw.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                out.write(raw if raw.endswith("\n") else raw + "\n")
                continue
            idx = obj.get("episode_index")
            if isinstance(idx, int) and idx not in selected:
                continue
            if sample_frames is not None and isinstance(obj.get("length"), int):
                obj["length"] = min(obj["length"], sample_frames)
            if isinstance(obj.get("length"), int):
                total_frames += int(obj["length"])
                saw_length = True
            out.write(json.dumps(obj, ensure_ascii=False) + "\n")
    return total_frames if saw_length else None


def _hf_license_slug(license_str: str) -> str:
    slug = license_str.strip().lower()
    return slug if slug in _HF_KNOWN_LICENSES else "other"


def _count(value: Any) -> str:
    return f"{value:,}" if isinstance(value, int) and not isinstance(value, bool) else str(value)


# Facts shown under a clear label; any other fact is listed under its own name.
_FACT_LABELS = {
    "frames": "Frames (full dataset)",
    "fps": "Frame rate (fps)",
    "cameras": "Camera views",
}
_ORIGIN_LABELS = {
    "real": "Real-world (teleoperation)",
    "synthetic": "Synthetic (simulation)",
    "hybrid": "Hybrid (real and simulated)",
}
_ORIGIN_WORDS = {"real": "real-world", "synthetic": "synthetic", "hybrid": "hybrid"}
# Columns every LeRobot dataset has; listed in one line instead of as table rows.
_STANDARD_COLUMNS = ("timestamp", "frame_index", "episode_index", "index", "task_index")
_MAX_FEATURE_ROWS = 30
_MAX_EXAMPLE_TASKS = 8


def _read_jsonl(path: Path, limit: int | None = None) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    try:
        with path.open("r", encoding="utf-8") as fh:
            for raw in fh:
                try:
                    obj = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                if isinstance(obj, dict):
                    rows.append(obj)
                    if limit is not None and len(rows) >= limit:
                        break
    except (OSError, UnicodeDecodeError):
        pass
    return rows


def example_tasks(folder: Path, episodes: set[int], info_json: dict[str, Any],
                  limit: int = _MAX_EXAMPLE_TASKS) -> tuple[list[str], int | None]:
    """Instructions of the sampled episodes (LeRobot ``meta/episodes.jsonl``), and how many tasks the dataset has."""
    seen: list[str] = []

    def add(text: Any) -> None:
        text = " ".join(str(text).split())
        if text and text not in seen and len(seen) < limit:
            seen.append(text if len(text) <= 160 else text[:157].rstrip() + "...")

    for row in sorted(_read_jsonl(folder / "meta" / "episodes.jsonl"), key=lambda r: r.get("episode_index", 0)):
        if row.get("episode_index") in episodes:
            for task in row.get("tasks") or ([row["task"]] if "task" in row else []):
                add(task)
    declared = info_json.get("total_tasks")
    total = declared if isinstance(declared, int) and declared > 0 else None
    if not seen or total is None:
        task_rows = _read_jsonl(folder / "meta" / "tasks.jsonl")
        if not seen:
            for row in task_rows:
                add(row.get("task", ""))
        if total is None and task_rows:
            total = len(task_rows)
    return seen, total


def _feature_rows(features: Any) -> tuple[list[tuple[str, str, str]], bool]:
    """(name, type, shape) rows for the table, and whether the standard index columns were left out."""
    rows: list[tuple[str, str, str]] = []
    skipped = False
    if not isinstance(features, dict):
        return rows, skipped
    for key, spec in features.items():
        if key in _STANDARD_COLUMNS:
            skipped = True
            continue
        if not isinstance(spec, dict):
            continue
        shape = spec.get("shape")
        shown = " × ".join(str(n) for n in shape) if isinstance(shape, (list, tuple)) and shape else "-"
        rows.append((str(key), str(spec.get("dtype", "-")), shown))
    return rows[:_MAX_FEATURE_ROWS], skipped


def _loader_import(version: str) -> str:
    # LeRobot moved the module in its v3 dataset format.
    return ("lerobot.datasets.lerobot_dataset" if version.lstrip("v").startswith(("3", "4"))
            else "lerobot.common.datasets.lerobot_dataset")


def render_sample_readme(
    *,
    dataset_id: str,
    name: str,
    description: str,
    license_name: str,
    robot: str,
    robot_type: str,
    modality: str,
    sampled_episodes: int,
    total_episodes: int,
    sample_frames: int | None,
    full_size_bytes: int | None,
    info: dict[str, Any],
    hf_repo: str = "",
    episode_indices: list[int] | None = None,
    sampled_total_frames: int | None = None,
    lerobot: bool = False,
    codebase_version: str = "",
    origin: str = "",
    features: dict[str, Any] | None = None,
    tasks: list[str] | None = None,
    total_tasks: int | None = None,
    cover_path: str = "",
    full_license: str = "",
) -> str:
    """Build the Hugging Face Dataset Card (YAML frontmatter + Markdown) for the sample repository.

    ``license_name`` is the sample's license and ``full_license`` the full dataset's (default: the same one)."""
    full_license = full_license or license_name
    hf_license = _hf_license_slug(license_name)
    tags = ["unidroid", "robotics"]
    if lerobot:
        tags.append("LeRobot")
    for extra in (robot, robot_type, modality, _ORIGIN_WORDS.get(origin, "")):
        cleaned = re.sub(r"[^a-z0-9-]+", "-", extra.lower()).strip("-")
        if cleaned and cleaned not in tags:
            tags.append(cleaned)
    frontmatter = [
        "---",
        f"license: {hf_license}",
        *([] if hf_license != "other" else [f"license_name: {json.dumps(license_name)}"]),
        f"pretty_name: {json.dumps(name + ' (Preview Sample)')}",
        "task_categories:",
        "  - robotics",
        "tags:",
        *[f"  - {t}" for t in tags],
        "---",
        "",
    ]

    listing = f"https://unidroid.ai/datasets/{dataset_id}"
    plural = "s" if sampled_episodes != 1 else ""
    partial = total_episodes > sampled_episodes
    of_total = f", out of **{_count(total_episodes)}** in the full dataset" if partial else ""
    size_note = f" ({human_size(full_size_bytes)})" if full_size_bytes else ""
    robot_desc = " · ".join(x for x in (robot, robot_type) if x)

    lines = [
        *frontmatter,
        f"# {name}",
        "",
        f"> **Free preview sample.** This repository holds **{_count(sampled_episodes)}** episode{plural}"
        f"{of_total}, selected uniformly at random. The complete dataset{size_note} is available on "
        f"[Unidroid]({listing}).",
        "",
    ]
    if cover_path:
        lines += [f"![{name}]({cover_path})", ""]

    overview = description.strip()
    if not overview and (origin in _ORIGIN_WORDS or modality or robot_desc):
        kind = _ORIGIN_WORDS.get(origin, "")
        sentence = f"**{name}** is a {kind + ' ' if kind else ''}robot-learning dataset"
        if modality:
            sentence += f" ({modality})"
        if robot:
            sentence += f" for the {robot} robot" + (f" ({robot_type})" if robot_type else "")
        elif robot_type:
            sentence += f" for the {robot_type} robot"
        extras = []
        if isinstance(info.get("episodes"), int):
            extras.append(f"{_count(info['episodes'])} episodes")
        if info.get("fps"):
            extras.append(f"{info['fps']} fps")
        if info.get("cameras"):
            extras.append(f"{info['cameras']} camera view{'' if info['cameras'] == 1 else 's'}")
        overview = sentence + (f", with {', '.join(extras)}" if extras else "") + "."
    if overview:
        lines += ["## Overview", "", overview, ""]

    facts: list[tuple[str, str]] = [("Dataset ID", f"`{dataset_id}`")]
    if origin in _ORIGIN_LABELS:
        facts.append(("Data origin", _ORIGIN_LABELS[origin]))
    if robot_desc:
        facts.append(("Robot", robot_desc))
    if modality:
        facts.append(("Modality", modality))
    facts.append(("Episodes in this sample", _count(sampled_episodes)
                  + (f" of {_count(total_episodes)}" if partial else "")))
    if sampled_total_frames is not None:
        facts.append(("Frames in this sample", _count(sampled_total_frames)))
    for key, value in info.items():
        if key in ("sample_episodes", "sample_frames", "episodes"):  # the sample row already shows the episodes
            continue
        shown = json.dumps(value) if isinstance(value, (dict, list)) else _count(value)
        facts.append((_FACT_LABELS.get(key, key.replace("_", " ").capitalize()), shown))
    if total_tasks:
        facts.append(("Distinct tasks", _count(total_tasks)))
    facts.append(("License", license_name if license_name == full_license else f"{license_name} (this sample)"))
    lines += [
        "## Dataset Summary",
        "",
        "| Property | Value |",
        "| --- | --- |",
        *[f"| {k} | {v} |" for k, v in facts],
        "",
    ]

    rows, skipped_standard = _feature_rows(features)
    if rows:
        lines += [
            "## Features",
            "",
            "| Feature | Type | Shape |",
            "| --- | --- | --- |",
            *[f"| `{k}` | {t} | {s} |" for k, t, s in rows],
            "",
        ]
        if skipped_standard:
            lines += ["Every frame also carries the standard `timestamp`, `frame_index`, `episode_index`, `index` and "
                      "`task_index` columns.", ""]

    if tasks:
        shown_tasks = f"{len(tasks)} of {_count(total_tasks)}" if total_tasks and total_tasks > len(tasks) else ""
        lines += [
            "## Example Instructions",
            "",
            f"Task descriptions from this sample{f' ({shown_tasks})' if shown_tasks else ''}:",
            "",
            *[f"- {t}" for t in tasks],
            "",
        ]

    lines += [
        "## About This Sample",
        "",
        "- The episodes were drawn uniformly at random from the full dataset, not taken from the start of the "
        "recording.",
        "- Episodes keep their original numbering and file names"
        + ("; the metadata files list only the episodes included here." if lerobot else "."),
        *([f"- Each episode is cut to its first {_count(sample_frames)} frames."] if sample_frames else []),
        *([f"- Included episode indices: {', '.join(map(str, episode_indices))}."]
          if episode_indices and len(episode_indices) <= 25 else []),
        "- Use it to evaluate the format, schema and data quality before purchasing the full dataset.",
        "",
    ]

    if hf_repo:
        lines += ["## Using the Sample", ""]
        if lerobot:
            lines += [
                "The data follows the [LeRobot dataset format](https://github.com/huggingface/lerobot):",
                "",
                "```python",
                f"from {_loader_import(codebase_version)} import LeRobotDataset",
                "",
                f'dataset = LeRobotDataset("{hf_repo}")',
                "print(dataset.num_episodes, dataset.num_frames)",
                "sample = dataset[0]  # a dict of tensors: observations, action, ...",
                "```",
                "",
                "To download the raw files instead:",
                "",
            ]
        else:
            lines += ["Download the files with `huggingface_hub`:", ""]
        lines += [
            "```python",
            "from huggingface_hub import snapshot_download",
            "",
            f'path = snapshot_download("{hf_repo}", repo_type="dataset")',
            "```",
            "",
        ]

    lines += [
        "## Full Dataset",
        "",
        f"The complete dataset is on [Unidroid]({listing}). To get it with the command line tool "
        "(`pip install unidroid-cli`):",
        "",
        "```bash",
        f"udcli dataset buy {dataset_id}",
        f"udcli dataset download {dataset_id} --extract",
        "```",
        "",
        "## License",
        "",
        f"This sample is provided under **{license_name}**. "
        + ("The same license applies to the full dataset." if license_name == full_license else
           f"The full dataset is sold separately under **{full_license}**; see [its page]({listing}) for the terms."),
        "",
    ]
    return "\n".join(lines)


def build_sample(
    folder: Path,
    out_dir: Path,
    *,
    sample_episodes: int = 1,
    sample_frames: int | None = None,
    seed: int | None = None,
    hf_repo: str = "",
    origin: str = "",
    cover: Path | None = None,
    inspection: FolderInspection | None = None,
    dataset_id: str,
    name: str,
    description: str = "",
    license_name: str = "CC-BY-4.0",
    full_license: str = "",
    robot: str = "",
    robot_type: str = "",
    modality: str = "",
    info: dict[str, Any] | None = None,
    full_size_bytes: int | None = None,
    exclude: set[Path] | None = None,
) -> SampleSummary:
    """Materialize an N-episode preview sample into ``out_dir`` ready to commit to Hugging Face.

    The episodes are picked at random (``seed`` makes the pick repeatable). They keep their original episode
    indices and file names, so the sample's ``meta/`` files list exactly those indices.
    """
    if sample_episodes < 1:
        raise DatasetError("--sample-episodes must be at least 1")
    if sample_frames is not None and sample_frames < 1:
        raise DatasetError("--sample-frames must be at least 1")

    insp = inspection or inspect_folder(folder, exclude=exclude)
    if not insp.episodes:
        raise DatasetError(f"{folder}: could not find any episodes to sample")

    chosen_keys, seed = pick_episodes(list(insp.episodes.keys()), sample_episodes, seed)
    chosen_set = set(chosen_keys)

    out_dir.mkdir(parents=True, exist_ok=True)
    repo_files: dict[str, Path] = {}
    sliced_rows_total = 0
    counted_parquet = False
    sampled_video_count = 0

    # 1. Copy (or slice) every file belonging to the selected N episodes.
    for ep_idx in chosen_keys:
        for src in insp.episodes[ep_idx]:
            rel = src.relative_to(folder).as_posix()
            dst = out_dir / rel
            suffix = src.suffix.lower()
            if suffix in _VIDEO_EXTS:
                sampled_video_count += 1
            if sample_frames is not None and suffix == ".parquet":
                sliced_rows_total += _slice_parquet(src, dst, sample_frames)
                counted_parquet = True
                repo_files[rel] = dst
            elif sample_frames is not None and suffix == ".jsonl":
                sliced_rows_total += _slice_jsonl(src, dst, sample_frames)
                repo_files[rel] = dst
            elif sample_frames is not None and suffix in _VIDEO_EXTS:
                _trim_video(src, dst, sample_frames / insp.fps)
                repo_files[rel] = dst
            elif sample_frames is None:
                # Zero-copy reference straight to the source file when unmodified!
                repo_files[rel] = src
            else:
                repo_files[rel] = src

    # 2. Copy/adapt metadata files (rewriting LeRobot episode counts so loaders work out of the box).
    jsonl_frames: int | None = None
    for src in insp.metadata_files:
        rel = src.relative_to(folder).as_posix()
        if rel.upper() == "README.MD":
            continue  # replaced by the generated sample Dataset Card below
        if rel in ("meta/episodes.jsonl", "meta/episodes_stats.jsonl"):
            dst = out_dir / rel
            frames = _filter_episode_jsonl(src, dst, chosen_set, sample_frames)
            if rel == "meta/episodes.jsonl" and frames is not None:
                jsonl_frames = frames
            repo_files[rel] = dst
        elif rel == "meta/info.json" and insp.info_json:
            dst = out_dir / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            patched = dict(insp.info_json)
            patched["total_episodes"] = len(chosen_keys)
            known_frames = jsonl_frames if jsonl_frames is not None else (sliced_rows_total if counted_parquet else None)
            if known_frames is not None:
                patched["total_frames"] = known_frames
            if "total_videos" in patched and sampled_video_count:
                patched["total_videos"] = sampled_video_count
            if isinstance(patched.get("splits"), dict):
                if chosen_keys == list(range(len(chosen_keys))):
                    patched["splits"] = {"train": f"0:{len(chosen_keys)}"}
                else:  # a range cannot describe a random pick; the loader reads the episodes from meta/episodes.jsonl
                    patched.pop("splits")
            dst.write_text(json.dumps(patched, indent=2) + "\n", encoding="utf-8")
            repo_files[rel] = dst
        else:
            repo_files[rel] = src

    sampled_frames = jsonl_frames if jsonl_frames is not None else (sliced_rows_total if counted_parquet else None)
    if sampled_frames is not None and (out_dir / "meta" / "info.json").is_file() and insp.info_json:
        # Ensure meta/info.json has jsonl_frames even if meta/info.json was visited before meta/episodes.jsonl.
        patched = _read_json(out_dir / "meta" / "info.json")
        if patched.get("total_frames") != sampled_frames:
            patched["total_frames"] = sampled_frames
            (out_dir / "meta" / "info.json").write_text(json.dumps(patched, indent=2) + "\n", encoding="utf-8")

    # 3. Always include a clear Hugging Face Dataset Card README.md.
    cover_rel = ""
    if cover is not None and cover.is_file():
        cover_rel = f"assets/cover{cover.suffix.lower()}"
        repo_files[cover_rel] = cover
    tasks, total_tasks = example_tasks(folder, chosen_set, insp.info_json)
    readme = out_dir / "README.md"
    readme.write_text(
        render_sample_readme(
            dataset_id=dataset_id,
            name=name,
            description=description,
            license_name=license_name,
            full_license=full_license,
            robot=robot,
            robot_type=robot_type,
            modality=modality,
            sampled_episodes=len(chosen_keys),
            total_episodes=insp.total_episodes,
            sample_frames=sample_frames,
            full_size_bytes=full_size_bytes,
            info=info or insp.auto_info,
            hf_repo=hf_repo,
            episode_indices=chosen_keys,
            sampled_total_frames=sampled_frames,
            lerobot="codebase_version" in insp.info_json,
            codebase_version=str(insp.info_json.get("codebase_version", "")),
            origin=origin,
            features=insp.info_json.get("features"),
            tasks=tasks,
            total_tasks=total_tasks,
            cover_path=cover_rel,
        ),
        encoding="utf-8",
    )
    repo_files["README.md"] = readme

    total_bytes = sum(p.stat().st_size for p in repo_files.values())
    return SampleSummary(
        files=repo_files,
        sampled_episodes=len(chosen_keys),
        total_episodes=insp.total_episodes,
        total_bytes=total_bytes,
        sampled_frames=sampled_frames,
        episode_indices=list(chosen_keys),
        seed=seed,
    )


def _probe_duration(video: Path) -> float | None:
    if shutil.which("ffprobe") is None:
        return None
    try:
        proc = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration",
             "-of", "default=noprint_wrappers=1:nokey=1", str(video)],
            check=True, capture_output=True, text=True, timeout=15,
        )
        val = float(proc.stdout.strip())
        return val if val > 0 else None
    except (OSError, ValueError, subprocess.CalledProcessError, subprocess.TimeoutExpired):
        return None


def _probe_height(video: Path) -> int | None:
    if shutil.which("ffprobe") is None:
        return None
    try:
        proc = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=height",
             "-of", "default=noprint_wrappers=1:nokey=1", str(video)],
            check=True, capture_output=True, text=True, timeout=15,
        )
        val = int(proc.stdout.strip().splitlines()[0])
        return val if val > 0 else None
    except (OSError, ValueError, IndexError, subprocess.CalledProcessError, subprocess.TimeoutExpired):
        return None


# The preview is an intermediate: the server encodes the upload once more for the pages, so this pass keeps the
# original resolution and stays close to lossless. A lossy first pass here would be compressed twice. The
# later values are only for a clip that would not fit the upload limit.
_PREVIEW_CRFS = (14, 20, 26)


def _encode_preview_clip(inputs: list[str], filter_args: list[str], out: Path) -> str | None:
    """Encode the preview at the source resolution. None on success, otherwise why it failed."""
    error: str | None = None
    for crf in _PREVIEW_CRFS:
        cmd = ["ffmpeg", "-y", "-nostdin", "-hide_banner", "-loglevel", "error", *inputs, *filter_args,
               "-c:v", "libx264", "-preset", "veryfast", "-crf", str(crf), "-pix_fmt", "yuv420p",
               "-an", "-movflags", "+faststart", str(out)]
        try:
            subprocess.run(cmd, check=True, capture_output=True, timeout=300)
        except (OSError, subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
            out.unlink(missing_ok=True)
            error = str(exc)
            break
        if out.is_file() and 0 < out.stat().st_size <= VIDEO_MAX_BYTES:
            return None
    if error is None and not (out.is_file() and out.stat().st_size > 0):
        error = "ffmpeg produced no output"
    return error


def auto_extract_media(
    folder: Path,
    out_dir: Path,
    *,
    inspection: FolderInspection | None = None,
    clip_seconds: float = 15.0,
    need_cover: bool = True,
    need_video: bool = True,
    exclude: set[Path] | None = None,
) -> tuple[Path | None, Path | None]:
    """Extract a thumbnail image and/or short preview MP4 clip from the first episode of ``folder``."""
    insp = inspection or inspect_folder(folder, exclude=exclude)
    ordered_paths: list[Path] = []
    for ep_paths in insp.episodes.values():
        ordered_paths.extend(ep_paths)
    ordered_paths.extend(p for p in insp.files if p not in set(ordered_paths))

    videos = [p for p in ordered_paths if p.suffix.lower() in _VIDEO_EXTS]
    images = [p for p in ordered_paths if p.suffix.lower() in _IMAGE_EXTS]

    # Videos belonging to the very first episode (for multi-camera side-by-side preview when >=2 views exist).
    first_ep_videos: list[Path] = []
    if insp.episodes:
        first_ep = next(iter(insp.episodes.values()))
        first_ep_videos = [p for p in first_ep if p.suffix.lower() in _VIDEO_EXTS]
    if not first_ep_videos and videos:
        first_ep_videos = [videos[0]]

    has_ffmpeg = shutil.which("ffmpeg") is not None
    out_dir.mkdir(parents=True, exist_ok=True)
    cover_out: Path | None = None
    video_out: Path | None = None

    if need_cover:
        if first_ep_videos and has_ffmpeg:
            primary = first_ep_videos[0]
            dur = _probe_duration(primary)
            seek_s = min(2.0, dur * 0.3) if dur else 0.0
            candidate = out_dir / "cover.png"
            cmd = [
                "ffmpeg", "-y", "-nostdin", "-hide_banner", "-loglevel", "error",
                *(["-ss", f"{seek_s:.2f}"] if seek_s > 0 else []),
                "-i", str(primary), "-frames:v", "1", str(candidate),
            ]
            try:
                subprocess.run(cmd, check=True, capture_output=True, timeout=60)
            except (OSError, subprocess.CalledProcessError, subprocess.TimeoutExpired):
                pass
            if candidate.is_file() and candidate.stat().st_size > 0:
                cover_out = candidate
        if cover_out is None and images:
            cover_out = images[0]
        if cover_out is None:
            raise DatasetError(
                "--auto-media could not generate a thumbnail (no image files found, or ffmpeg is missing); "
                "pass --thumbnail <file> or install ffmpeg"
            )

    if need_video:
        if not first_ep_videos:
            raise DatasetError(
                "--auto-media could not find an MP4/WebM episode video in the folder; pass --video <file>"
            )
        primary = first_ep_videos[0]
        if not has_ffmpeg:
            # If the raw first-episode video is already under 50 MB, upload it directly; server transcodes it.
            if primary.stat().st_size <= VIDEO_MAX_BYTES:
                video_out = primary
            else:
                raise DatasetError(
                    "--auto-media needs ffmpeg on PATH to trim a short preview clip; "
                    "install ffmpeg or pass --video <file>"
                )
        else:
            clip_dur = f"{max(1.0, min(clip_seconds, 30.0)):.2f}"
            candidate = out_dir / "preview.mp4"
            if len(first_ep_videos) >= 2:
                # Try a 2-camera side-by-side preview clip first (e.g. exterior + wrist view). The second
                # view is scaled to the first one's height, so neither is shrunk below its own resolution.
                height = (_probe_height(first_ep_videos[0]) or 720) // 2 * 2
                _encode_preview_clip(
                    ["-t", clip_dur, "-i", str(first_ep_videos[0]), "-t", clip_dur, "-i", str(first_ep_videos[1])],
                    ["-filter_complex",
                     f"[1:v]scale=-2:{height}:flags=lanczos[v1];[0:v][v1]hstack=inputs=2,"
                     "crop=trunc(iw/2)*2:trunc(ih/2)*2[v]", "-map", "[v]"],
                    candidate)
            if not candidate.is_file() or candidate.stat().st_size == 0:
                error = _encode_preview_clip(
                    ["-t", clip_dur, "-i", str(primary)], ["-vf", "crop=trunc(iw/2)*2:trunc(ih/2)*2"], candidate)
                if error:
                    raise DatasetError(f"--auto-media failed to build preview clip: {error}")
            video_out = candidate

    return cover_out, video_out

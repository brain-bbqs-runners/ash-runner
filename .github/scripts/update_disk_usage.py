#!/usr/bin/env python3
"""Record disk usage of the drive holding WORK_DIR on the tracking dataset's
disk-usage branch.

Each call appends a row to disk-usage.csv and redraws disk-usage.svg (the
current usage plus its history), then replaces the local disk-usage branch
with a single parentless commit holding just those two files. The workflow
force-pushes that branch, so it never accumulates history. The CSV is the
history. The README on the dataset's main branch embeds the chart by URL.

Each row records the host it came from (`--runner`, which tracking.sh sets
to the machine's short hostname, so all runners of one host share it, and
HOST_NAMES maps to the name the host's line already has), since every runner
host has its own drive. The chart
draws one line per runner and drive, and its headline shows only the runner
that just measured, so swapping hosts never reads as lost data.

Inside a GitHub Actions step it also sets the outputs `percent` (used, as a
bare number) and `summary` (one line for notifications). Both describe this
run's measurement, so alerts only ever look at the current runner.

On ZFS the reading comes from `zfs list` rather than `df`, so data in child
datasets and snapshots counts as used (see zfs_space).

    update_disk_usage.py TRACKING_DIR WORK_DIR [--threshold PERCENT] [--runner NAME]

Standard library only, since it runs on the runner host's own python3.
"""

from __future__ import annotations

import argparse
import csv
import io
import math
import os
import re
import shutil
import socket
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from xml.sax.saxutils import escape

BRANCH = "disk-usage"
CSV_NAME = "disk-usage.csv"
SVG_NAME = "disk-usage.svg"
# Where earlier versions committed these on the records branch itself.
LEGACY_PATHS = (
    "disk-usage/disk-usage.csv",
    "disk-usage/disk-usage.svg",
    "disk-usage.csv",
    "disk-usage.svg",
)
FIELDS = (
    "timestamp_utc",
    "runner",
    "filesystem",
    "mount",
    "size_bytes",
    "used_bytes",
    "avail_bytes",
    "use_percent",
)
START, END = "<!-- runner-disk-usage:start -->", "<!-- runner-disk-usage:end -->"
# Rows written before the runner column existed all came from one of these.
LEGACY_RUNNERS = {"sdz/ember": "upenn"}
# Short hostnames to chart under an earlier name. The UPenn machine's is
# "storage", but its line was named "upenn" (its runner) before every runner
# on a host shared one name, so its rows keep that name and one line.
HOST_NAMES = {"storage": "upenn"}

WIDTH, HEIGHT = 720, 318
LEGEND_TOP = 270
# Categorical slots in fixed order (light, dark). Series take them by first
# appearance in the CSV, so a runner keeps its color as history grows.
SERIES_COLORS = (
    ("#257de0", "#338ced"),
    ("#f47230", "#e76624"),
    ("#00b894", "#00a888"),
    ("#f2a600", "#d28e05"),
    ("#ee7fac", "#e24d8b"),
    ("#008a17", "#0aac23"),
)
PLOT_LEFT, PLOT_RIGHT, PLOT_TOP, PLOT_BOTTOM = 56, 690, 136, 232


def human(n: int, /) -> str:
    """Bytes in powers of 1000, rounded up the way `df -H` prints them."""
    value = float(n)
    for unit in ("B", "K", "M", "G", "T", "P", "E"):
        if value < 1000 or unit == "E":
            break
        value /= 1000
    if unit == "B":
        return f"{int(value)}B"
    text = (
        f"{math.ceil(value * 10) / 10:.1f}{unit}"
        if value < 10
        else f"{math.ceil(value)}{unit}"
    )
    return text


def zfs_space(dataset: str, /) -> dict[str, int] | None:
    """The dataset's space as ZFS counts it, or None without a usable `zfs`.

    `df` on a ZFS mount reports only what that one dataset holds itself
    (REFER): data in child datasets and in snapshots is left out, so moving
    data into a child dataset reads as freed space. `zfs list` needs no root.
    """
    zfs = shutil.which("zfs") or next(
        (path for path in ("/usr/sbin/zfs", "/sbin/zfs") if os.access(path, os.X_OK)),
        None,
    )
    if zfs is None:
        return None
    props = (
        "used",
        "available",
        "quota",
        "usedbydataset",
        "usedbychildren",
        "usedbysnapshots",
    )
    result = subprocess.run(
        [zfs, "list", "-Hp", "-o", ",".join(props), dataset],
        capture_output=True,
        text=True,
        check=False,
    )
    values = result.stdout.split()
    if result.returncode != 0 or len(values) != len(props):
        print(f"::notice::zfs list {dataset} failed: {result.stderr.strip()}")
        return None
    space = {
        prop: int(value) if value.isdigit() else 0 for prop, value in zip(props, values)
    }
    return space


def child_mounts(dataset: str, /) -> list[tuple[str, int, str]]:
    """(source, used, mount) of every mounted dataset under *dataset*."""
    output = subprocess.run(
        ["df", "-B1", "--output=source,fstype,used,target"],
        capture_output=True,
        text=True,
        check=False,
    ).stdout
    children = []
    for line in output.strip().splitlines()[1:]:
        parts = line.split(None, 3)
        if len(parts) == 4 and parts[1] == "zfs" and parts[0].startswith(dataset + "/"):
            children.append((parts[0], int(parts[2]), parts[3]))
    return children


def log_filesystems() -> None:
    """Print every real filesystem on the host to the job log, so a drive
    that moves or is renamed can be found without logging in."""
    zfs = shutil.which("zfs") or next(
        (path for path in ("/usr/sbin/zfs", "/sbin/zfs") if os.access(path, os.X_OK)),
        None,
    )
    commands = [
        [
            "df",
            "-hT",
            "-x",
            "tmpfs",
            "-x",
            "devtmpfs",
            "-x",
            "overlay",
            "-x",
            "squashfs",
        ],
        [
            "findmnt",
            "-rn",
            "-o",
            "TARGET,SOURCE,FSTYPE",
            "-t",
            "zfs,xfs,ext4,nfs,nfs4,btrfs,lustre,gpfs",
        ],
    ]
    if zfs is not None:
        commands.append([zfs, "list", "-o", "name,used,avail,refer,quota,mountpoint"])
    print("::group::Filesystems on this host")
    for command in commands:
        print(f"$ {' '.join(command)}")
        try:
            result = subprocess.run(
                command, capture_output=True, text=True, check=False
            )
            print(result.stdout + result.stderr, end="")
        except OSError as error:
            print(error)
    print("::endgroup::")


def measure(*, work_dir: Path, runner: str) -> dict[str, str]:
    output = subprocess.run(
        [
            "df",
            "-B1",
            "--output=source,fstype,size,used,avail,pcent,target",
            str(work_dir),
        ],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    source, fstype, size, used, avail, percent, mount = (
        output.strip().splitlines()[-1].split(None, 6)
    )
    if fstype == "zfs":
        print(
            f"df on {mount} ({source}): {human(int(used))} used, {human(int(avail))} free"
        )
        space = zfs_space(source)
        if space is not None:
            # USED counts the dataset, its children and its snapshots.
            used, avail = space["used"], space["available"]
            print(
                f"zfs list {source}: {human(used)} used"
                f" ({human(space['usedbydataset'])} in the dataset,"
                f" {human(space['usedbychildren'])} in child datasets,"
                f" {human(space['usedbysnapshots'])} in snapshots),"
                f" {human(avail)} available, quota"
                f" {human(space['quota']) if space['quota'] else 'none'}"
            )
        else:
            # Without the zfs command, add what mounted child datasets hold.
            children = child_mounts(source)
            for child, child_used, child_mount in children:
                print(
                    f"child dataset {child} on {child_mount}: {human(child_used)} used"
                )
            used = int(used) + sum(child_used for _, child_used, _ in children)
            avail = int(avail)
        size = int(used) + int(avail)
        percent = f"{math.ceil(100 * int(used) / size) if size else 0}"
    row = {
        "timestamp_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "runner": runner,
        "filesystem": source,
        "mount": mount,
        "size_bytes": str(size),
        "used_bytes": str(used),
        "avail_bytes": str(avail),
        "use_percent": percent.rstrip("%"),
    }
    return row


def git(
    tracking: Path, /, *args: str, input: str | None = None, check: bool = True
) -> str:
    result = subprocess.run(
        ["git", "-C", str(tracking), *args],
        input=input,
        capture_output=True,
        text=True,
        check=check,
    )
    output = result.stdout if result.returncode == 0 else ""
    return output


def previous_csv(tracking: Path, /) -> str:
    """The history so far: the local branch (newest, if a push failed), the
    pushed branch, or the CSV an earlier version committed on HEAD."""
    git(
        tracking,
        "fetch",
        "-q",
        "origin",
        f"+refs/heads/{BRANCH}:refs/remotes/origin/{BRANCH}",
        check=False,
    )
    candidates = [
        f"refs/heads/{BRANCH}:{CSV_NAME}",
        f"refs/remotes/origin/{BRANCH}:{CSV_NAME}",
    ]
    candidates += [f"HEAD:{path}" for path in LEGACY_PATHS if path.endswith(".csv")]
    for candidate in candidates:
        text = git(tracking, "show", candidate, check=False)
        if text:
            return text
    return ""


def legacy_runner(*, row: dict[str, str], current: dict[str, str]) -> str:
    """A runner name for a row written before the runner column existed."""
    if row["filesystem"] in LEGACY_RUNNERS:
        return LEGACY_RUNNERS[row["filesystem"]]
    # The same drive as this run's, so most likely the same host.
    if (row["filesystem"], row["mount"]) == (current["filesystem"], current["mount"]):
        return current["runner"]
    name = re.sub(r"[^A-Za-z0-9._-]+", "-", row["filesystem"]).strip("-") or "unknown"
    return name


def append_row(
    previous: str, /, *, row: dict[str, str]
) -> tuple[str, list[dict[str, str]]]:
    rows = list(csv.DictReader(io.StringIO(previous))) if previous else []
    for old in rows:
        if not old.get("runner"):
            old["runner"] = legacy_runner(row=old, current=row)
        old["runner"] = HOST_NAMES.get(old["runner"], old["runner"])
    rows.append(row)
    buffer = io.StringIO()
    writer = csv.DictWriter(buffer, fieldnames=FIELDS, lineterminator="\n")
    writer.writeheader()
    writer.writerows(rows)
    return buffer.getvalue(), rows


def series_key(row: dict[str, str], /) -> tuple[str, str, str]:
    key = (row["runner"], row["filesystem"], row["mount"])
    return key


def render_svg(*, rows: list[dict[str, str]], threshold: int) -> str:
    latest = rows[-1]
    percent = int(latest["use_percent"])
    used, size, avail = (
        int(latest[key]) for key in ("used_bytes", "size_bytes", "avail_bytes")
    )
    times = [
        datetime.strptime(r["timestamp_utc"], "%Y-%m-%dT%H:%M:%SZ").replace(
            tzinfo=timezone.utc
        )
        for r in rows
    ]

    span = (times[-1] - times[0]).total_seconds() or 1.0

    def x(t: datetime) -> float:
        offset = (t - times[0]).total_seconds() / span if len(times) > 1 else 1.0
        position = PLOT_LEFT + offset * (PLOT_RIGHT - PLOT_LEFT)
        return position

    def y(v: float) -> float:
        position = PLOT_BOTTOM - v / 100 * (PLOT_BOTTOM - PLOT_TOP)
        return position

    series: dict[tuple[str, str, str], list[tuple[datetime, dict[str, str]]]] = {}
    for t, r in zip(times, rows):
        series.setdefault(series_key(r), []).append((t, r))
    keys = list(series)
    current = series_key(latest)
    runners = [key[0] for key in keys]

    def slot(index: int, /) -> int:
        # Past the palette, series fold into one neutral "other" color rather
        # than cycling hues.
        number = index + 1 if index < len(SERIES_COLORS) else 0
        return number

    light_vars = " ".join(
        f"--series-{i + 1}: {light};" for i, (light, _) in enumerate(SERIES_COLORS)
    )
    dark_vars = " ".join(
        f"--series-{i + 1}: {dark};" for i, (_, dark) in enumerate(SERIES_COLORS)
    )
    marks = []
    legend = []
    legend_x = 24.0
    legend_y = LEGEND_TOP
    for index, key in enumerate(keys):
        points = series[key]
        n = slot(index)
        line = " ".join(f"{x(t):.1f},{y(int(r['use_percent'])):.1f}" for t, r in points)
        if len(points) > 1:
            marks.append(f'<polyline class="series s{n}" points="{line}"/>')
        last_t, last_r = points[-1]
        radius = 4 if key == current else 3
        marks.append(
            f'<circle class="dot d{n}" cx="{x(last_t):.1f}" cy="{y(int(last_r["use_percent"])):.1f}" r="{radius}"/>'
        )
        series_runner, _filesystem, mount = key
        name = (
            series_runner
            if runners.count(series_runner) == 1
            else f"{series_runner} · {mount}"
        )
        label = f"{name} ({human(int(last_r['size_bytes']))})"
        if key == current:
            label += " · current"
        width = 22 + 6.6 * len(label) + 18
        if legend_x + width > WIDTH - 24 and legend_x > 24:
            legend_x, legend_y = 24.0, legend_y + 18
        marks_y = legend_y - 4
        legend.append(
            f'<line class="series s{n}" x1="{legend_x:.1f}" x2="{legend_x + 14:.1f}" y1="{marks_y}" y2="{marks_y}"/>'
            f'<text x="{legend_x + 20:.1f}" y="{legend_y}">{escape(label)}</text>'
        )
        legend_x += width
    height = max(HEIGHT, int(legend_y) + 30)

    over = percent >= threshold
    status = (
        f'<text class="critical" x="{WIDTH - 24}" y="44" text-anchor="end">⚠ At or above the {threshold}% alert threshold</text>'
        if over
        else ""
    )
    gridlines = "".join(
        f'<line class="grid" x1="{PLOT_LEFT}" x2="{PLOT_RIGHT}" y1="{y(v):.1f}" y2="{y(v):.1f}"/>'
        f'<text class="tick" x="{PLOT_LEFT - 8}" y="{y(v) + 4:.1f}" text-anchor="end">{v}%</text>'
        for v in (0, 100)
    )
    first_label, last_label = times[0].strftime("%Y-%m-%d"), times[-1].strftime(
        "%Y-%m-%d"
    )
    x_labels = f'<text class="tick" x="{PLOT_RIGHT}" y="{PLOT_BOTTOM + 18}" text-anchor="end">{last_label}</text>'
    if len(times) > 1 and first_label != last_label:
        x_labels += f'<text class="tick" x="{PLOT_LEFT}" y="{PLOT_BOTTOM + 18}">{first_label}</text>'
    runner = escape(latest["runner"])
    mount = escape(latest["mount"])
    updated = times[-1].strftime("%Y-%m-%d %H:%M UTC")
    series_css = "\n".join(
        f"  .s{i} {{ stroke: var(--series-{i}); }} .d{i} {{ fill: var(--series-{i}); }}"
        for i in range(len(SERIES_COLORS) + 1)
    )

    svg = f"""<svg xmlns="http://www.w3.org/2000/svg" width="{WIDTH}" height="{height}" viewBox="0 0 {WIDTH} {height}" role="img" aria-labelledby="title desc">
<title id="title">Runner disk usage</title>
<desc id="desc">Runner {runner}: {percent}% used, {human(used)} of {human(size)}, {human(avail)} free on {mount}. Updated {updated}. One line per runner and drive.</desc>
<style>
  svg {{ --surface: #fcfcfb; --text-primary: #0b0b0b; --text-secondary: #52514e; --grid: #e2e1dc; --critical: #d03b3b; --series-0: #8a8984; {light_vars} }}
  @media (prefers-color-scheme: dark) {{
    svg {{ --surface: #1a1a19; --text-primary: #ffffff; --text-secondary: #c3c2b7; --grid: #383835; --critical: #e66767; --series-0: #8a8984; {dark_vars} }}
  }}
  text {{ font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Helvetica, Arial, sans-serif; fill: var(--text-secondary); font-size: 12px; }}
  .surface {{ fill: var(--surface); }}
  .label {{ font-size: 13px; }}
  .hero {{ fill: var(--text-primary); font-size: 40px; font-weight: 600; }}
  .detail {{ fill: var(--text-primary); font-size: 15px; }}
  .tick {{ font-size: 11px; font-variant-numeric: tabular-nums; }}
  .grid {{ stroke: var(--grid); stroke-width: 1; }}
  .threshold {{ stroke: var(--text-secondary); stroke-width: 1; stroke-dasharray: 4 4; }}
  .series {{ fill: none; stroke-width: 2; stroke-linejoin: round; stroke-linecap: round; }}
  .dot {{ stroke: var(--surface); stroke-width: 2; }}
{series_css}
  .critical {{ fill: var(--critical); font-size: 13px; font-weight: 600; }}
</style>
<rect class="surface" width="{WIDTH}" height="{height}" rx="8"/>
<text class="label" x="24" y="28">Runner work drive · {runner} · {mount}</text>
{status}
<text class="hero" x="24" y="74">{percent}% used</text>
<text class="detail" x="24" y="98">{human(used)} of {human(size)} used · {human(avail)} free</text>
<text class="label" x="24" y="124">Use over time, per runner</text>
{gridlines}
<line class="threshold" x1="{PLOT_LEFT}" x2="{PLOT_RIGHT}" y1="{y(threshold):.1f}" y2="{y(threshold):.1f}"/>
<text class="tick" x="{PLOT_LEFT - 8}" y="{y(threshold) + 4:.1f}" text-anchor="end">{threshold}%</text>
<text class="tick" x="{PLOT_LEFT + 6}" y="{y(threshold) - 6:.1f}">alert threshold</text>
{"".join(marks)}
{x_labels}
{"".join(legend)}
<text x="24" y="{height - 12}">Updated {updated}</text>
</svg>
"""
    return svg


def replace_branch(tracking: Path, /, *, files: dict[str, str], message: str) -> None:
    """Point the local disk-usage branch at one parentless commit holding *files*."""
    entries = []
    for name, content in sorted(files.items()):
        blob = git(tracking, "hash-object", "-w", "--stdin", input=content).strip()
        entries.append(f"100644 blob {blob}\t{name}\n")
    tree = git(tracking, "mktree", input="".join(entries)).strip()
    commit = git(tracking, "commit-tree", tree, "-m", message).strip()
    git(tracking, "update-ref", f"refs/heads/{BRANCH}", commit)


def remove_legacy_files(tracking: Path, /) -> None:
    """Take the files and README section earlier versions committed off the records branch, once."""
    tracked = [
        path for path in LEGACY_PATHS if git(tracking, "ls-files", "--", path).strip()
    ]
    readme = tracking / "README.md"
    text = readme.read_text() if readme.exists() else ""
    if START in text:
        before, rest = text.split(START, 1)
        after = rest.split(END, 1)[1] if END in rest else ""
        readme.write_text(
            f"{before.rstrip()}\n{after.lstrip()}"
            if after.strip()
            else f"{before.rstrip()}\n"
        )
        git(tracking, "add", "--", "README.md")
    if tracked:
        git(tracking, "rm", "-q", "--", *tracked)
    if tracked or START in text:
        git(
            tracking,
            "commit",
            "-q",
            "-m",
            f"Moved runner disk usage to the {BRANCH} branch",
        )


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument(
        "tracking", type=Path, help="The tracking dataset's local clone."
    )
    parser.add_argument("work", type=Path, help="Any path on the drive to measure.")
    parser.add_argument(
        "--threshold",
        type=int,
        default=50,
        help="Alert threshold drawn on the chart, in percent.",
    )
    parser.add_argument(
        "--runner",
        default=os.environ.get("RUNNER_NAME") or socket.gethostname(),
        help="Name of the runner measuring, $RUNNER_NAME by default.",
    )
    args = parser.parse_args()

    log_filesystems()
    row = measure(work_dir=args.work, runner=HOST_NAMES.get(args.runner, args.runner))
    text, rows = append_row(previous_csv(args.tracking), row=row)
    svg = render_svg(rows=rows, threshold=args.threshold)
    replace_branch(
        args.tracking,
        files={CSV_NAME: text, SVG_NAME: svg},
        message=f"Runner disk usage ({row['use_percent']}% used)",
    )
    remove_legacy_files(args.tracking)

    percent = row["use_percent"]
    summary = f"{human(int(row['used_bytes']))} of {human(int(row['size_bytes']))} used ({percent}%), {human(int(row['avail_bytes']))} free on {row['mount']} (runner {row['runner']})"
    if "GITHUB_OUTPUT" in os.environ:
        with open(os.environ["GITHUB_OUTPUT"], "a") as handle:
            handle.write(f"percent={percent}\nsummary={summary}\n")
    print(f"Runner work drive: {summary}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

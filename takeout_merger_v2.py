#!/usr/bin/env python3
"""GUI Google Takeout sidecar matcher and read-only ExifTool merger."""

from __future__ import annotations

from collections import defaultdict
import csv
import ctypes
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import queue
import re
import shutil
import subprocess
import sys
import threading
import time
import tkinter as tk
from tkinter import filedialog, messagebox, ttk
import unicodedata

MEDIA_EXTS = {
    ".jpg", ".jpeg", ".png", ".heic", ".heif", ".webp",
    ".tif", ".tiff", ".gif", ".dng", ".raw",
    ".mp4", ".mov", ".m4v", ".avi", ".3gp", ".mkv",
}
VIDEO_EXTS = {".mp4", ".mov", ".m4v", ".avi", ".3gp", ".mkv"}
DUP_RE = re.compile(r"\((\d+)\)$")
EDITED_RE = re.compile(r"-edited$", re.IGNORECASE)
SUPP_PREFIX = "supplemental-metadata"
CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

@dataclass
class SidecarInfo:
    path: Path
    folder: Path
    title: str | None
    data: dict

@dataclass
class ScanResult:
    source: Path
    matched: list[tuple[Path, SidecarInfo, str]]
    orphan_media: list[tuple[Path, str]]
    orphan_jsons: list[Path]
    reasons: dict[str, int]

def norm_text(text: str) -> str:
    return unicodedata.normalize("NFC", text).lower()

def find_exiftool() -> str | None:
    bases: list[Path] = []
    if hasattr(sys, "_MEIPASS"):
        bases.append(Path(sys._MEIPASS))
    bases.append(Path(sys.executable).resolve().parent)
    bases.append(Path(__file__).resolve().parent)
    for base in bases:
        for exe_name in ("exiftool.exe", "exiftool"):
            candidate = base / exe_name
            if candidate.is_file():
                return str(candidate)
    return shutil.which("exiftool")


def fmt_secs(seconds: float) -> str:
    total = max(0, int(seconds))
    hours, rem = divmod(total, 3600)
    mins, secs = divmod(rem, 60)
    return f"{hours:d}:{mins:02d}:{secs:02d}" if hours else f"{mins:02d}:{secs:02d}"


def apply_app_icon(win: tk.Tk) -> None:
    try:
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(
            "dob3k.TakeoutMergerTool"
        )
    except Exception:
        pass
    bases = [
        Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent)),
        Path(sys.executable).resolve().parent,
    ]
    for base in bases:
        ico = base / "app_icon.ico"
        if ico.is_file():
            try:
                win.iconbitmap(default=str(ico))
            except Exception:
                pass
            break


def parse_sidecar_name(json_path: Path) -> tuple[str, str]:
    name = json_path.name[:-5]  # strip .json
    dup = ""

    m = DUP_RE.search(name)
    if m:
        dup = m.group(1)
        name = name[: m.start()]

    if "." in name:
        prefix, last_part = name.rsplit(".", 1)
        clean_last = last_part.lower()
        if clean_last and SUPP_PREFIX.startswith(clean_last):
            name = prefix

    # Handle counter placed before the media extension, e.g. foo(1).jpg
    if not dup and "." in name:
        stem, ext = name.rsplit(".", 1)
        m_stem = DUP_RE.search(stem)
        if m_stem:
            dup = m_stem.group(1)
            name = f"{stem[: m_stem.start()]}.{ext}"

    # Handle counter placed after the media extension, e.g. foo.jpg(1)
    if not dup:
        m2 = DUP_RE.search(name)
        if m2:
            dup = m2.group(1)
            name = name[: m2.start()]

    return norm_text(name), dup

def parse_media_name(media_path: Path) -> tuple[str, str]:
    stem, ext = media_path.stem, media_path.suffix.lower()
    edited = ""
    if EDITED_RE.search(stem):
        edited = "-edited"
        stem = EDITED_RE.sub("", stem)
    dup = ""
    m = DUP_RE.search(stem)
    if m:
        dup = m.group(1)
        stem = stem[: m.start()]
    return norm_text(f"{stem}{edited}{ext}"), dup


def index_all_sidecars(
    source: Path,
) -> tuple[
    dict[tuple[str, str], list[SidecarInfo]],
    dict[str, list[SidecarInfo]],
    dict[str, list[SidecarInfo]],
    list[SidecarInfo],
]:
    by_key: dict[tuple[str, str], list[SidecarInfo]] = defaultdict(list)
    by_base: dict[str, list[SidecarInfo]] = defaultdict(list)
    by_title: dict[str, list[SidecarInfo]] = defaultdict(list)
    all_items: list[SidecarInfo] = []

    for root, _, files in os.walk(source):
        folder = Path(root)
        for fname in files:
            entry = folder / fname
            if entry.suffix.lower() != ".json":
                continue
            if fname.lower() in {"metadata.json", "print-subscriptions.json"}:
                continue
            try:
                data = json.loads(entry.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            if not isinstance(data, dict) or (
                "photoTakenTime" not in data and "title" not in data
            ):
                continue
            info = SidecarInfo(
                path=entry,
                folder=folder,
                title=data.get("title"),
                data=data,
            )
            all_items.append(info)
            base_key, dup = parse_sidecar_name(entry)
            by_key[(base_key, dup)].append(info)
            by_base[base_key].append(info)
            if isinstance(info.title, str) and info.title:
                by_title[norm_text(info.title)].append(info)

    return by_key, by_base, by_title, all_items

def choose_candidate(
    candidates: list[SidecarInfo],
    media_folder: Path,
    used: set[Path],
    prefer_unused_only: bool = False,
) -> tuple[SidecarInfo | None, bool]:
    """Prefer unused same-folder match, then unused cross-folder match."""
    unused = [c for c in candidates if c.path not in used]
    if prefer_unused_only and not unused:
        return None, False
    pool = unused if unused else candidates
    for c in pool:
        if c.folder == media_folder:
            return c, False
    if pool:
        return pool[0], True
    return None, False

def find_match(
    media: Path,
    by_key: dict[tuple[str, str], list[SidecarInfo]],
    by_base: dict[str, list[SidecarInfo]],
    by_title: dict[str, list[SidecarInfo]],
    used: set[Path],
) -> tuple[SidecarInfo | None, str]:
    base, dup = parse_media_name(media)
    checks: list[tuple[list[SidecarInfo], str, bool]] = [
        (by_key.get((base, dup), []), "exact/supplemental", False),
        (by_title.get(norm_text(media.name), []), "json-title", False),
    ]

    stem = Path(base).stem
    ext = Path(base).suffix
    if EDITED_RE.search(stem):
        orig_base = f"{EDITED_RE.sub('', stem)}{ext}"
        checks.append((by_key.get((orig_base, dup), []), "edited-fallback", False))

    if ext in VIDEO_EXTS:
        for still_ext in (".heic", ".jpg", ".jpeg", ".png"):
            checks.append(
                (by_key.get((f"{stem}{still_ext}", dup), []), "live-photo-still", False)
            )

    if dup:
        checks.append((by_base.get(base, []), "dup-shifted", True))
        checks.append((by_base.get(base, []), "dup-shared", False))

    for candidates, label, unused_only in checks:
        if not candidates:
            continue
        chosen, is_cross = choose_candidate(candidates, media.parent, used, unused_only)
        if chosen is not None:
            return chosen, f"{label} (cross-folder)" if is_cross else label

    return None, "no matching sidecar"

def scan_takeout(source: Path) -> ScanResult:
    by_key, by_base, by_title, all_items = index_all_sidecars(source)
    matched: list[tuple[Path, SidecarInfo, str]] = []
    orphan_media: list[tuple[Path, str]] = []
    used: set[Path] = set()
    reasons: dict[str, int] = defaultdict(int)

    for root, _, files in os.walk(source):
        folder = Path(root)
        for fname in sorted(files):
            entry = folder / fname
            if entry.suffix.lower() not in MEDIA_EXTS:
                continue
            info, reason = find_match(entry, by_key, by_base, by_title, used)
            if info:
                matched.append((entry, info, reason))
                used.add(info.path)
                reasons[reason] += 1
            else:
                orphan_media.append((entry, reason))

    orphan_jsons = sorted(
        (item.path for item in all_items if item.path not in used),
        key=lambda p: str(p).lower(),
    )
    return ScanResult(
        source=source,
        matched=matched,
        orphan_media=orphan_media,
        orphan_jsons=orphan_jsons,
        reasons=dict(reasons),
    )

def pick_coords(data: dict) -> tuple[float, float, float] | None:
    for field in ("geoDataExif", "geoData"):
        geo = data.get(field)
        if not isinstance(geo, dict):
            continue
        lat = float(geo.get("latitude", 0.0) or 0.0)
        lon = float(geo.get("longitude", 0.0) or 0.0)
        alt = float(geo.get("altitude", 0.0) or 0.0)
        if lat != 0.0 or lon != 0.0:
            return lat, lon, alt
    return None

def build_exiftool_args(target: Path, data: dict) -> tuple[list[str], float | None]:
    args: list[str] = ["-overwrite_original", "-P"]
    ts_raw = (data.get("photoTakenTime") or {}).get("timestamp")
    unix_ts: float | None = None
    if ts_raw is not None:
        unix_ts = float(ts_raw)
        dt = datetime.fromtimestamp(unix_ts, tz=timezone.utc)
        exif_dt = dt.strftime("%Y:%m:%d %H:%M:%S")
        if target.suffix.lower() in VIDEO_EXTS:
            args += [
                "-api", "QuickTimeUTC=1",
                f"-QuickTime:CreateDate={exif_dt}",
                f"-QuickTime:ModifyDate={exif_dt}",
                f"-Keys:CreationDate={dt.strftime('%Y:%m:%d %H:%M:%S+00:00')}",
            ]
        else:
            args += [
                f"-DateTimeOriginal={exif_dt}",
                f"-CreateDate={exif_dt}",
                f"-ModifyDate={exif_dt}",
            ]

    coords = pick_coords(data)
    if coords is not None:
        lat, lon, alt = coords
        lat_ref = "N" if lat >= 0 else "S"
        lon_ref = "E" if lon >= 0 else "W"
        if target.suffix.lower() in VIDEO_EXTS:
            args.append(f"-Keys:GPSCoordinates={lat}, {lon}, {alt}")
        else:
            args += [
                f"-GPSLatitude={abs(lat)}",
                f"-GPSLatitudeRef={lat_ref}",
                f"-GPSLongitude={abs(lon)}",
                f"-GPSLongitudeRef={lon_ref}",
                f"-GPSAltitude={abs(alt)}",
                f"-GPSAltitudeRef={'0' if alt >= 0 else '1'}",
            ]

    desc = (data.get("description") or "").strip()
    if desc:
        args += [f"-ImageDescription={desc}", f"-XMP-dc:Description={desc}"]

    people = data.get("people")
    if isinstance(people, list):
        names: list[str] = []
        for person in people:
            if isinstance(person, dict):
                name = str(person.get("name") or "").strip()
                if name and name not in names:
                    names.append(name)
        for name in names:
            args.append(f"-XMP-dc:Subject+={name}")
            args.append(f"-XMP-mwg-rs:RegionName+={name}")

    if data.get("favorited") is True:
        args += ["-XMP:Rating=5", "-XMP-xmp:Label=Favorite"]

    return args, unix_ts

class TakeoutMergerApp(tk.Tk):
    def __init__(self) -> None:
        super().__init__()
        apply_app_icon(self)
        self.title("Takeout Merger Tool")
        self.geometry("760x540")
        self.minsize(680, 480)

        self.source_var = tk.StringVar()
        self.dest_var = tk.StringVar()
        self.status_var = tk.StringVar(value="Pick your extracted Takeout folder to begin.")
        self.events: queue.Queue[tuple[str, object]] = queue.Queue()
        self.last_scan: ScanResult | None = None
        self.busy = False

        self._build_ui()
        self.after(100, self._poll_events)

    def _build_ui(self) -> None:
        pad = {"padx": 10, "pady": 6}
        top = ttk.Frame(self)
        top.pack(fill="x", **pad)
        top.columnconfigure(1, weight=1)

        ttk.Label(top, text="Takeout source (read-only):").grid(row=0, column=0, sticky="w", pady=4)
        ttk.Entry(top, textvariable=self.source_var).grid(row=0, column=1, sticky="ew", padx=6, pady=4)
        ttk.Button(top, text="Browse...", command=self._pick_source).grid(row=0, column=2, pady=4)

        ttk.Label(top, text="Output folder (copies):").grid(row=1, column=0, sticky="w", pady=4)
        ttk.Entry(top, textvariable=self.dest_var).grid(row=1, column=1, sticky="ew", padx=6, pady=4)
        ttk.Button(top, text="Browse...", command=self._pick_dest).grid(row=1, column=2, pady=4)

        btns = ttk.Frame(self)
        btns.pack(fill="x", padx=10, pady=(2, 6))

        self.scan_btn = ttk.Button(btns, text="1. Scan Only", command=self._start_scan)
        self.scan_btn.pack(side="left", padx=(0, 6))

        self.merge_btn = ttk.Button(btns, text="2. Copy & Merge", command=self._start_merge)
        self.merge_btn.pack(side="left", padx=(0, 6))

        self.csv_btn = ttk.Button(
            btns,
            text="Export Orphan CSV",
            command=self._export_csv,
            state="disabled",
        )
        self.csv_btn.pack(side="left")
        et_label = "ExifTool ready" if find_exiftool() else "ExifTool missing"
        ttk.Label(btns, text=et_label).pack(side="right")

        self.progress = ttk.Progressbar(self, mode="determinate")
        self.progress.pack(fill="x", padx=10, pady=(0, 4))

        ttk.Label(self, textvariable=self.status_var).pack(anchor="w", padx=10, pady=(0, 4))

        log_frame = ttk.Frame(self)
        log_frame.pack(fill="both", expand=True, padx=10, pady=(0, 10))
        self.log = tk.Text(log_frame, wrap="word", state="disabled")
        scroll = ttk.Scrollbar(log_frame, command=self.log.yview)
        self.log.configure(yscrollcommand=scroll.set)
        self.log.pack(side="left", fill="both", expand=True)
        scroll.pack(side="right", fill="y")

    def _pick_source(self) -> None:
        chosen = filedialog.askdirectory(initialdir=str(Path.home()), title="Select extracted Google Takeout folder")
        if chosen:
            self.source_var.set(chosen)

    def _pick_dest(self) -> None:
        chosen = filedialog.askdirectory(initialdir=str(Path.home()), title="Select output folder for merged copies")
        if chosen:
            self.dest_var.set(chosen)

    def _append_log(self, line: str) -> None:
        self.log.configure(state="normal")
        self.log.insert("end", line + "\n")
        self.log.see("end")
        self.log.configure(state="disabled")

    def _set_busy(self, busy: bool) -> None:
        self.busy = busy
        state = "disabled" if busy else "normal"
        self.scan_btn.configure(state=state)
        self.merge_btn.configure(state=state)
        self.csv_btn.configure(state="normal" if (not busy and self.last_scan) else "disabled")

    def _validate_source(self) -> Path | None:
        raw = self.source_var.get().strip()
        if not raw:
            messagebox.showwarning("Missing folder", "Select a Takeout source folder first.")
            return None
        path = Path(raw)
        if not path.is_dir():
            messagebox.showerror("Invalid folder", f"Folder not found:\n{path}")
            return None
        return path

    def _start_scan(self) -> None:
        source = self._validate_source()
        if not source or self.busy:
            return
        self._set_busy(True)
        self.progress.configure(mode="indeterminate")
        self.progress.start(12)
        self.status_var.set("Scanning source folders...")
        self._append_log(f"--- Scanning {source} ---")
        threading.Thread(target=self._run_scan_worker, args=(source,), daemon=True).start()

    def _run_scan_worker(self, source: Path) -> None:
        try:
            result = scan_takeout(source)
            self.events.put(("scan_done", result))
        except Exception as exc:
            self.events.put(("error", str(exc)))

    def _start_merge(self) -> None:
        source = self._validate_source()
        if not source or self.busy:
            return
        dest_raw = self.dest_var.get().strip()
        if not dest_raw:
            messagebox.showwarning("Missing output", "Select an output folder for merged copies.")
            return
        dest = Path(dest_raw)
        if dest.resolve() == source.resolve() or source.resolve() in dest.resolve().parents:
            messagebox.showerror(
                "Unsafe output folder",
                "Pick an output folder outside the Takeout source folder.",
            )
            return
        if find_exiftool() is None:
            messagebox.showerror(
                "ExifTool missing",
                "exiftool was not found on your PATH.\nInstall ExifTool and restart this app.",
            )
            return

        self._set_busy(True)
        self.progress.configure(mode="indeterminate")
        self.progress.start(12)
        self.status_var.set("Preparing merge...")
        self._append_log(f"--- Merging {source} -> {dest} ---")
        threading.Thread(
            target=self._run_merge_worker,
            args=(source, dest),
            daemon=True,
        ).start()

    def _run_merge_worker(self, source: Path, dest: Path) -> None:
        try:
            result = (
                self.last_scan
                if (self.last_scan and self.last_scan.source == source)
                else scan_takeout(source)
            )
            self.events.put(("scan_done", result))
            total = len(result.matched)
            t0 = time.monotonic()
            self.events.put(("progress_init", total))

            for idx, (media_path, info, _) in enumerate(result.matched, start=1):
                rel = media_path.relative_to(source)
                out_path = dest / rel
                out_path.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(media_path, out_path)
                et_args, unix_ts = build_exiftool_args(out_path, info.data)
                if len(et_args) > 2:
                    subprocess.run(
                        [find_exiftool() or "exiftool", *et_args, str(out_path)],
                        check=False,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        creationflags=CREATE_NO_WINDOW,
                    )
                if unix_ts is not None:
                    os.utime(out_path, (unix_ts, unix_ts))
                if idx == total or idx % 5 == 0:
                    elapsed = time.monotonic() - t0
                    eta = (elapsed / idx) * (total - idx) if idx else 0.0
                    label = f"{rel} | Elapsed {fmt_secs(elapsed)} | ETA {fmt_secs(eta)}"
                    self.events.put(("progress", (idx, total, label)))

            self.events.put(("merge_done", (total, dest)))
        except Exception as exc:
            self.events.put(("error", str(exc)))

    def _export_csv(self) -> None:
        if not self.last_scan:
            return
        save_path = filedialog.asksaveasfilename(
            initialdir=str(Path.home()),
            title="Save orphan report CSV",
            defaultextension=".csv",
            initialfile="takeout_orphans.csv",
            filetypes=[("CSV files", "*.csv"), ("All files", "*.*")],
        )
        if not save_path:
            return
        with open(save_path, "w", newline="", encoding="utf-8-sig") as fh:
            writer = csv.writer(fh)
            writer.writerow(["type", "relative_path", "reason"])
            for path, reason in self.last_scan.orphan_media:
                writer.writerow(
                    ["orphan_media", str(path.relative_to(self.last_scan.source)), reason]
                )
            for path in self.last_scan.orphan_jsons:
                writer.writerow(
                    ["orphan_json", str(path.relative_to(self.last_scan.source)), "unused sidecar"]
                )
        self._append_log(f"Saved orphan report to {save_path}")

    def _poll_events(self) -> None:
        try:
            while True:
                kind, payload = self.events.get_nowait()
                if kind == "scan_done":
                    assert isinstance(payload, ScanResult)
                    self.last_scan = payload
                    self.progress.stop()
                    self.progress.configure(
                        mode="determinate",
                        value=0,
                        maximum=max(len(payload.matched), 1),
                    )
                    self._append_log(f"Matched media: {len(payload.matched)}  {payload.reasons}")
                    self._append_log(f"Orphan media:  {len(payload.orphan_media)}")
                    self._append_log(f"Orphan JSONs:  {len(payload.orphan_jsons)}")
                    self.status_var.set(
                        f"Scan ready: {len(payload.matched)} matched, "
                        f"{len(payload.orphan_media)} orphan media, "
                        f"{len(payload.orphan_jsons)} orphan JSONs."
                    )
                    if not self.dest_var.get().strip():
                        self._set_busy(False)
                elif kind == "progress_init":
                    total = int(payload)
                    self.progress.stop()
                    self.progress.configure(
                        mode="determinate",
                        value=0,
                        maximum=max(total, 1),
                    )
                elif kind == "progress":
                    idx, total, rel = payload  # type: ignore[misc]
                    self.progress.configure(value=idx)
                    self.status_var.set(f"Merging {idx}/{total}: {rel}")
                elif kind == "merge_done":
                    total, dest = payload  # type: ignore[misc]
                    self._append_log(f"Done. Copied and updated {total} files in {dest}.")
                    self.status_var.set(f"Complete: {total} files written (source untouched).")
                    self._set_busy(False)
                elif kind == "error":
                    self.progress.stop()
                    self._append_log(f"ERROR: {payload}")
                    self.status_var.set("Stopped due to an error.")
                    messagebox.showerror("Error", str(payload))
                    self._set_busy(False)
        except queue.Empty:
            pass
        self.after(100, self._poll_events)

if __name__ == "__main__":
    app = TakeoutMergerApp()
    app.mainloop()

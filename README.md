# Takeout Merger Tool

A read-only Windows desktop tool that matches Google Takeout `.supplemental-metadata.json` (and legacy `.json`) sidecar files back to your photos and videos, copies matched files into a separate output folder, and embeds capture dates, GPS coordinates, descriptions, people tags, and favourites via ExifTool.

Your original Google Takeout folder is never modified or deleted.

## What Takeout quirks it solves

- **`.supplemental-metadata.json` & truncated suffixes** — matches both legacy `photo.jpg.json` and newer `photo.jpg.supplemental-metadata.json`, including suffixes clipped by long filenames (such as `.supplemental-metada.json`).
- **Unicode / accented filenames** — normalises filenames with Unicode `NFC` so accented characters (such as Polish `ę`, `ó`, `ł`, `ś`, `ź`, `ż`) match reliably.
- **Duplicate numbering edge cases** — handles counters after the suffix (`(1)`), before the extension (`name(20).jpg`), before `-edited` (`name(1)-edited.JPG`), off-by-one counters, and shared duplicate sidecars.
- **Edited copies & Live Photos** — falls back to the unedited sidecar for `-edited` files and pairs companion `.MOV` videos with their matching still image sidecar.
- **Split archives (cross-folder matching)** — prefers a sidecar in the same folder and falls back to matching sidecars in other extracted folders.
- **Internal `title` fallback** — checks the `title` field inside each JSON file when filenames no longer line up directly.

## Metadata written (to copies only)

- **Capture timestamps:** writes `photoTakenTime.timestamp` (UTC) to EXIF (`DateTimeOriginal`, `CreateDate`, `ModifyDate`) on photos, QuickTime/Keys tags on videos, and updates file modification times.
- **GPS coordinates:** prefers non-zero `geoDataExif` over `geoData` and skips `0.0, 0.0` coordinates.
- **Descriptions:** writes non-empty `description` text to `ImageDescription` and `XMP-dc:Description`.
- **People & favourites:** appends `people` names to `XMP-dc:Subject` and `XMP-mwg-rs:RegionName`, and sets `XMP:Rating=5` plus `XMP-xmp:Label=Favorite` when `favorited` is `true`.

## How to use

1. **Extract all Takeout `.zip` archives** into one parent folder (subfolders are fine).
2. **Launch `Takeout Merger Tool.exe`** from the `Takeout Merger Tool` folder (on first run, Windows SmartScreen may prompt for an unsigned app—choose **More info** -> **Run anyway**). Check that **`ExifTool ready`** appears in the top-right corner.
3. Click **Browse...** next to **Takeout source (read-only)** and pick your extracted folder.
4. Click **1. Scan Only** to review matched counts, orphan media, and orphan JSONs without copying anything. Optionally click **Export Orphan CSV** to save a UTF-8 CSV report (`utf-8-sig` for Excel).
5. Click **Browse...** next to **Output folder (copies)**, choose a separate empty folder outside the source folder, and click **2. Copy & Merge**. A live progress bar displays elapsed time and ETA.
6. Spot-check dates and locations in the output folder before archiving or deleting your original Takeout files.

## Privacy

- No paths, filenames, or scan logs are saved inside `Takeout Merger Tool.exe` or sent over the network.
- Folder pickers open at the current user's home directory by default.
  
## Build from source (Windows)

Requires Python 3.9+ and [ExifTool](https://exiftool.org). Run from a normal (non-administrator) PowerShell window in the folder containing `takeout_merger_v2.py`:

```powershell
py -m pip install pyinstaller

\$et = (Get-Command exiftool -ErrorAction SilentlyContinue).Source
\$extra = @()
if (Test-Path ".\app_icon.ico") {
    \$extra += @("--icon", ".\app_icon.ico", "--add-data", ".\app_icon.ico;.")
}
if (\$et) {
    etDir = Split-Path et
    \(extra += @("--add-binary", "\)et;.")
    etFiles = Join-Path etDir "exiftool_files"
    if (Test-Path \$etFiles) {
        \(extra += @("--add-data", "\)etFiles;exiftool_files")
    }
}

py -m PyInstaller --clean --noconfirm --onefile --noconsole --name "Takeout Merger Tool" @extra takeout_merger_v2.py
```

The standalone executable is written to `dist\Takeout Merger Tool.exe`.

## License

MIT License — see [LICENSE](LICENSE). Copyright (c) 2026 dob3k.

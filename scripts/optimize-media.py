#!/usr/bin/env python3
"""Compress images and convert WAV audio to MP3 in exported course folders.

Usage:
    scripts/optimize-media.py COURSE_DIR [COURSE_DIR ...] [options]

Examples:
    scripts/optimize-media.py pm-employees-goal-setting
    scripts/optimize-media.py pm-* ta-hiring-managers --dry-run
    scripts/optimize-media.py new-course --no-audio

What it does (see AGENTS.md, "Media optimization"):

Images (.png, .jpg, .jpeg), anywhere in each course folder:
  * PNG: tries lossless max-compression and 256-colour dithered quantization.
    Quantization is used only when it stays visually identical
    (PSNR >= --min-psnr, default 40 dB). Otherwise lossless is used.
  * JPEG: re-encodes at --jpeg-quality (default 82), progressive, no metadata.
  * A file is replaced only if the result is smaller. Filenames and
    extensions never change, so nothing that references them breaks.
  * Identical files (same content hash) are processed once and the result
    is copied to every copy, including copies in other course folders.
  * GIF and SVG files are left alone.

Audio (.wav):
  * Converts to mono MP3 at --mp3-bitrate (default 64k), which suits narration.
  * Updates every reference from NAME.wav to NAME.mp3: plain text in the
    course's .html/.js/.json files, and the base64 course data that Genially
    stores in index.html (window.dataBase64). It also changes
    type="audio/wav" to type="audio/mpeg" in <source> tags.
  * A WAV whose name can't be found in any of those places is skipped
    (left as-is) with a warning, because we can't safely update its reference.
  * The WAV is deleted once its MP3 exists and every reference is updated.

Before changing anything it copies every file it will touch into a backup
folder outside the repo (printed at the end). Pass --no-backup to skip that.

Afterwards, preview the course in a browser (python3 -m http.server) and play
an audio clip to confirm it works.

Requires: python3, ImageMagick (6 or 7), ffmpeg.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

IMAGE_EXTS = {".png", ".jpg", ".jpeg"}
TEXT_EXTS = {".html", ".htm", ".js", ".json"}
SKIP_DIRS = {"node_modules", ".git"}
DATA_B64_RE = re.compile(rb'(window\.dataBase64\s*=\s*")([A-Za-z0-9+/=]+)(")')


# --------------------------------------------------------------------------- #
# Tool discovery
# --------------------------------------------------------------------------- #

def find_tools(need_images: bool, need_audio: bool) -> dict[str, list[str]]:
    tools: dict[str, list[str]] = {}
    if need_images:
        if shutil.which("magick"):  # ImageMagick 7
            tools["convert"] = ["magick"]
            tools["compare"] = ["magick", "compare"]
        elif shutil.which("convert") and shutil.which("compare"):  # ImageMagick 6
            tools["convert"] = ["convert"]
            tools["compare"] = ["compare"]
        else:
            sys.exit("error: ImageMagick not found (need `magick`, or `convert` + `compare`).")
    if need_audio:
        if not shutil.which("ffmpeg"):
            sys.exit("error: ffmpeg not found.")
        tools["ffmpeg"] = ["ffmpeg"]
    return tools


def run(cmd: list[str]) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, text=True)


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #

def walk_files(root: Path):
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS]
        for name in filenames:
            yield Path(dirpath) / name


def md5(path: Path) -> str:
    h = hashlib.md5()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def human(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if abs(n) < 1024 or unit == "GB":
            return f"{n:.1f} {unit}" if unit != "B" else f"{int(n)} B"
        n /= 1024
    return f"{n:.1f} GB"


class Backup:
    def __init__(self, enabled: bool, repo_root: Path):
        self.enabled = enabled
        self.repo_root = repo_root
        self.dir: Path | None = None
        self.saved: set[Path] = set()

    def save(self, path: Path) -> None:
        if not self.enabled:
            return
        path = path.resolve()
        if path in self.saved:
            return
        if self.dir is None:
            stamp = time.strftime("%Y%m%d-%H%M%S")
            self.dir = Path(tempfile.gettempdir()) / f"optimize-media-backup-{stamp}"
        try:
            rel = path.relative_to(self.repo_root)
        except ValueError:
            rel = Path(*path.parts[1:])
        dest = self.dir / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(path, dest)
        self.saved.add(path)


# --------------------------------------------------------------------------- #
# Images
# --------------------------------------------------------------------------- #

def psnr(tools, a: Path, b: Path) -> float:
    # `compare` writes the metric to stderr and exits 1 when images differ.
    res = run(tools["compare"] + ["-metric", "PSNR", str(a), str(b), "null:"])
    token = (res.stderr.strip().split() or ["0"])[0]
    if token.lower() in ("inf", "1.#inf"):
        return float("inf")
    try:
        return float(token)
    except ValueError:
        return 0.0


def optimize_image(tools, src: Path, workdir: Path, args) -> tuple[Path | None, str]:
    """Return (path to smaller candidate or None, method description)."""
    ext = src.suffix.lower()
    orig = src.stat().st_size
    best: Path | None = None
    best_size = orig
    method = "kept"
    conv = tools["convert"]

    def consider(candidate: Path, label: str):
        nonlocal best, best_size, method
        if candidate.exists() and 0 < candidate.stat().st_size < best_size:
            best, best_size, method = candidate, candidate.stat().st_size, label

    if ext == ".png":
        lossless = workdir / "lossless.png"
        run(conv + [str(src), "-strip",
                    "-define", "png:compression-level=9",
                    "-define", "png:compression-strategy=1",
                    str(lossless)])
        consider(lossless, "lossless")

        if not args.lossless_only:
            quant = workdir / "quant.png"
            run(conv + [str(src), "-strip", "-dither", "FloydSteinberg", "-colors", "256",
                        "-define", "png:compression-level=9", f"PNG8:{quant}"])
            if quant.exists() and 0 < quant.stat().st_size < best_size:
                score = psnr(tools, src, quant)
                if score >= args.min_psnr:
                    consider(quant, f"256 colours (PSNR {score:.0f})" if score != float("inf") else "256 colours (identical)")
    elif ext in (".jpg", ".jpeg"):
        jpg = workdir / "out.jpg"
        run(conv + [str(src), "-strip", "-quality", str(args.jpeg_quality),
                    "-sampling-factor", "4:2:0", "-interlace", "Plane", str(jpg)])
        consider(jpg, f"JPEG q{args.jpeg_quality}")

    return best, method


def process_images(tools, courses: list[Path], args, backup: Backup) -> tuple[int, int, int]:
    groups: dict[str, list[Path]] = {}
    for course in courses:
        for f in walk_files(course):
            if f.suffix.lower() in IMAGE_EXTS and not f.is_symlink():
                groups.setdefault(md5(f), []).append(f)

    total_files = sum(len(v) for v in groups.values())
    print(f"\nImages: {total_files} files ({len(groups)} unique)")
    if not groups:
        return 0, 0, 0

    before = after = replaced = 0
    tmp_root = Path(tempfile.mkdtemp(prefix="optimize-media-"))

    def job(item):
        digest, paths = item
        work = tmp_root / digest
        work.mkdir()
        return digest, paths, *optimize_image(tools, paths[0], work, args)

    try:
        with ThreadPoolExecutor(max_workers=args.jobs) as pool:
            for digest, paths, best, method in pool.map(job, groups.items()):
                size = paths[0].stat().st_size
                new = best.stat().st_size if best else size
                before += size * len(paths)
                after += new * len(paths)
                rel = paths[0]
                dup = f" (x{len(paths)})" if len(paths) > 1 else ""
                if best:
                    pct = 100 * (1 - new / size)
                    print(f"  {human(size):>9} -> {human(new):>9}  -{pct:4.0f}%  {method:<24} {rel}{dup}")
                    if not args.dry_run:
                        for p in paths:
                            backup.save(p)
                            shutil.copyfile(best, p)
                    replaced += len(paths)
                elif args.verbose:
                    print(f"  {human(size):>9}   (no gain)                          {rel}{dup}")
    finally:
        shutil.rmtree(tmp_root, ignore_errors=True)

    print(f"  Total: {human(before)} -> {human(after)}  ({replaced} files {'would be ' if args.dry_run else ''}replaced)")
    return before, after, replaced


# --------------------------------------------------------------------------- #
# Audio
# --------------------------------------------------------------------------- #

def replace_refs(data: bytes, names: list[str]) -> tuple[bytes, int]:
    """Replace NAME.wav -> NAME.mp3 (and the matching MIME type) in bytes."""
    count = 0
    for name in names:
        stem = re.escape(name[: -len(".wav")].encode())
        pattern = re.compile(rb"(" + stem + rb")\.wav\b", re.IGNORECASE)
        data, n = pattern.subn(rb"\1.mp3", data)
        count += n
        # <source src="...NAME.mp3" type="audio/wav"> -> type="audio/mpeg"
        data = re.sub(rb'(' + stem + rb'\.mp3"\s+type=")audio/(?:x-)?wav(")', rb"\1audio/mpeg\2", data)
    return data, count


def find_refs(course: Path, names: list[str]) -> dict[str, list[Path]]:
    """Map each WAV name to the text files that reference it (plain or in the base64 blob)."""
    found: dict[str, list[Path]] = {n: [] for n in names}
    for f in walk_files(course):
        if f.suffix.lower() not in TEXT_EXTS:
            continue
        data = f.read_bytes()
        blobs = [data]
        m = DATA_B64_RE.search(data)
        if m:
            try:
                blobs.append(base64.b64decode(m.group(2)))
            except ValueError:
                pass
        for name in names:
            needle = name.encode()
            if any(needle.lower() in b.lower() for b in blobs):
                found[name].append(f)
    return found


def update_text_file(path: Path, names: list[str]) -> int:
    data = path.read_bytes()
    data, n = replace_refs(data, names)

    m = DATA_B64_RE.search(data)
    if m:
        raw = base64.b64decode(m.group(2))
        new_raw, n_blob = replace_refs(raw, names)
        if n_blob:
            data = data[: m.start(2)] + base64.b64encode(new_raw) + data[m.end(2):]
            n += n_blob
    if n:
        path.write_bytes(data)
    return n


def process_audio(tools, courses: list[Path], args, backup: Backup) -> tuple[int, int, int]:
    before = after = converted = 0
    for course in courses:
        wavs = sorted(f for f in walk_files(course) if f.suffix.lower() == ".wav")
        if not wavs:
            continue
        print(f"\nAudio in {course}: {len(wavs)} WAV file(s)")

        refs = find_refs(course, [w.name for w in wavs])
        todo = []
        for w in wavs:
            if refs[w.name]:
                todo.append(w)
            else:
                print(f"  SKIP {w.relative_to(course)}: no reference found, so it can't be updated safely")

        for w in todo:
            mp3 = w.with_suffix(".mp3")
            size = w.stat().st_size
            if args.dry_run:
                print(f"  {human(size):>9} -> (mp3)      {w.relative_to(course)}  refs in: "
                      + ", ".join(str(p.relative_to(course)) for p in refs[w.name]))
                before += size
                continue
            res = run(tools["ffmpeg"] + ["-hide_banner", "-loglevel", "error", "-y", "-i", str(w),
                                         "-ac", "1", "-c:a", "libmp3lame", "-b:a", args.mp3_bitrate, str(mp3)])
            if res.returncode != 0 or not mp3.exists() or mp3.stat().st_size == 0:
                print(f"  FAIL {w.relative_to(course)}: {res.stderr.strip()[:200]}")
                mp3.unlink(missing_ok=True)
                continue
            new = mp3.stat().st_size
            before += size
            after += new
            print(f"  {human(size):>9} -> {human(new):>9}  -{100 * (1 - new / size):4.0f}%  {w.relative_to(course)}")

        if args.dry_run or not todo:
            continue

        done = [w for w in todo if w.with_suffix(".mp3").exists()]
        names = [w.name for w in done]
        files = sorted({p for w in done for p in refs[w.name]})
        total_refs = 0
        for f in files:
            backup.save(f)
            n = update_text_file(f, names)
            total_refs += n
            print(f"  updated {n} reference(s) in {f.relative_to(course)}")

        # Verify, then delete the WAVs.
        remaining = find_refs(course, names)
        for w in done:
            if remaining[w.name]:
                print(f"  WARN {w.name} is still referenced in "
                      + ", ".join(str(p.relative_to(course)) for p in remaining[w.name])
                      + "; keeping the WAV")
                continue
            backup.save(w)
            w.unlink()
            converted += 1

    if before:
        label = "would convert" if args.dry_run else "converted"
        print(f"\n  Audio total: {human(before)}" + ("" if args.dry_run else f" -> {human(after)}")
              + f"  ({label} {converted if not args.dry_run else 'see above'})")
    return before, after, converted


# --------------------------------------------------------------------------- #
# Main
# --------------------------------------------------------------------------- #

def main() -> None:
    p = argparse.ArgumentParser(
        description="Compress images and convert WAV to MP3 in exported course folders.",
        epilog="See the docstring at the top of this file, and AGENTS.md, for details.")
    p.add_argument("courses", nargs="+", type=Path, help="course folder(s) to process")
    p.add_argument("--dry-run", action="store_true", help="report what would change; modify nothing")
    p.add_argument("--no-images", action="store_true", help="skip image optimization")
    p.add_argument("--no-audio", action="store_true", help="skip WAV -> MP3 conversion")
    p.add_argument("--no-backup", action="store_true", help="don't back up files before changing them")
    p.add_argument("--lossless-only", action="store_true", help="never reduce PNGs to 256 colours")
    p.add_argument("--min-psnr", type=float, default=40.0,
                   help="minimum PSNR (dB) to accept a 256-colour PNG (default: 40)")
    p.add_argument("--jpeg-quality", type=int, default=82, help="JPEG quality (default: 82)")
    p.add_argument("--mp3-bitrate", default="64k", help="MP3 bitrate (default: 64k)")
    p.add_argument("-j", "--jobs", type=int, default=os.cpu_count() or 4,
                   help="parallel image jobs (default: CPU count)")
    p.add_argument("-v", "--verbose", action="store_true", help="also list images with no gain")
    args = p.parse_args()

    courses = []
    for c in args.courses:
        if not c.is_dir():
            sys.exit(f"error: not a directory: {c}")
        courses.append(c)

    tools = find_tools(not args.no_images, not args.no_audio)
    repo_root = Path(__file__).resolve().parent.parent
    backup = Backup(enabled=not args.no_backup and not args.dry_run, repo_root=repo_root)

    if args.dry_run:
        print("Dry run: nothing will be changed.")

    if not args.no_images:
        process_images(tools, courses, args, backup)
    if not args.no_audio:
        process_audio(tools, courses, args, backup)

    if backup.dir:
        print(f"\nOriginals backed up to: {backup.dir}")
        print("Delete that folder once you've checked the courses in a browser.")
    if not args.dry_run:
        print("\nNext: preview with `python3 -m http.server`, open each course, and play an audio clip.")


if __name__ == "__main__":
    main()

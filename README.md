# UHR HR Training

Stanford University Human Resources e-learning courses, published at
https://hrtraining.stanford.edu/ through GitHub Pages. Each top-level folder is
an exported course, and the root `index.html` lists them. See
[AGENTS.md](AGENTS.md) for the full repository guide.

## Optimizing course media

New course exports (especially Genially ones) often ship with large images and
uncompressed WAV audio. Run `scripts/optimize-media.py` on a new course folder
before committing it.

**Requirements:** Python 3, ImageMagick (6 or 7), and ffmpeg.

```bash
# Preview what would change, without modifying anything
scripts/optimize-media.py my-new-course --dry-run

# Apply (accepts several folders, e.g. pm-*)
scripts/optimize-media.py my-new-course

# All options
scripts/optimize-media.py --help
```

What it does:

- **Images (PNG/JPEG):** compresses each image and replaces it only if the
  result is smaller. A PNG is reduced to 256 colours only when that is visually
  identical to the original; otherwise it is compressed losslessly. JPEGs are
  re-saved at quality 82. Filenames never change, so nothing that links to them
  breaks.
- **Audio (WAV):** converts each WAV to a 64 kbps mono MP3, which is plenty for
  narration, and updates every reference to it. That includes the base64 course
  data Genially stores inside `index.html`, which a normal search can't see. A
  WAV with no reference the script can find is left alone, with a warning.
- **Backups:** before changing anything it copies the originals to a temp
  folder outside the repo and prints that path when it finishes.

Useful options: `--no-audio`, `--no-images`, `--lossless-only` (never reduce
PNG colours), `--mp3-bitrate 96k`, `--jpeg-quality 85`, `--no-backup`.

After running it, preview the course locally and play an audio clip:

```bash
python3 -m http.server 8000
# open http://localhost:8000/my-new-course/
```

Once you're happy with the result, delete the backup folder.

## Landing page styles

```bash
corepack enable
yarn install
yarn build-css
```

CI builds the CSS on every push to `main`, then deploys.

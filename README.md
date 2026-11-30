# Image Analyzer

Find exact duplicates, near-duplicates and visually similar images in local folders.
Python (FastAPI) backend, Next.js + MUI frontend. See [DESIGN.md](DESIGN.md) and [PLAN.md](PLAN.md).

![Duplicates page in Similar mode: groups of burst shots and copies, with the suggested keeper outlined in green](docs/image-analyzer-duplicates.png)

## What it does

You register one or more local folders as **libraries**. The app scans each one recursively,
extracts several fingerprints from every image, and then answers three questions:

| Match level | Meaning | Example |
|---|---|---|
| **Exact** | Byte-identical files | The same photo copied into two folders |
| **Near-duplicate** | The same picture, re-encoded or lightly edited | Resized, recompressed, converted to PNG, rotated, mirrored, brightened, watermarked |
| **Similar** | A different photo of the same subject or scene | Burst shots, the same landmark from a different angle, a heavy crop |

In the web UI you can:

- **Browse** a library as a virtualized thumbnail gallery, and see which files failed to decode.
- **Open an image** to see its closest matches, ranked by perceptual distance or by visual
  similarity, each labelled with a verdict.
- **Review duplicate groups** at any level. Each group highlights the best copy to keep and shows
  how much disk space the other copies use. Groups can be exported to CSV.
- **Compare two images** side by side, with a swipe overlay, a heatmap of where they differ, and a
  table of every score.
- **Search by image** by dropping in a file that isn't in any library.
- **Tune the thresholds** that decide each verdict on the Settings page.
- **Watch** a library so changes on disk trigger an incremental rescan.

The app is **read-only** on your folders: it never deletes, moves or renames anything. Everything
it produces (database, thumbnails) goes to its own data directory.

Supported formats: JPEG, PNG, WebP, GIF (first frame), BMP, TIFF, and HEIC/HEIF when
`pillow-heif` is installed.

## Architecture

```mermaid
flowchart LR
  Browser["Browser<br/>Next.js app (React, MUI, TanStack Query)"]
  Next["Next.js server :3000<br/>Host check, then /api/* rewrite"]
  subgraph Backend["FastAPI backend 127.0.0.1:8001"]
    API["REST API + SSE progress"]
    Jobs["Scan jobs<br/>process pool + embed thread"]
    Index["Per-library index<br/>FAISS (hashes + embeddings)"]
    Compare["Pair compare<br/>SSIM + heatmap"]
  end
  DB[("SQLite<br/>images, hashes, embeddings")]
  Data[["Data dir<br/>thumbnails, thresholds.json"]]
  Folders[["Your image folders<br/>read-only"]]

  Browser --> Next --> API
  API --> Jobs --> Folders
  Jobs --> DB
  Jobs --> Data
  API --> Index
  DB --> Index
  API --> Compare --> Folders
```

**Frontend** (`frontend/`): a Next.js App Router app written in TypeScript. The browser only ever
talks to the Next.js server, which forwards `/api/*` to the backend. The UI and API therefore
share an origin, so no CORS setup is needed and the backend can stay bound to `127.0.0.1`. API
types are generated from the backend's OpenAPI schema (`make gen`).

**Backend** (`backend/src/image_analyzer/`):

| Package | Role |
|---|---|
| `api/` | FastAPI routers: libraries, images, jobs (SSE), similar, groups, compare, search, settings, health |
| `pipeline/` | Folder walking and change detection, safe decoding, hashing, embeddings, thumbnails |
| `jobs/` | Background scan runner and the filesystem watcher |
| `search/` | Per-library FAISS index, verdict rules, union-find grouping, SSIM comparison |
| `core/` | Settings, SQLite schema, Pydantic models, editable thresholds, localhost-only middleware |

**Storage:** a single SQLite file holds libraries, jobs and one row per image: size, mtime,
SHA-256, dimensions, perceptual hashes and a float16 embedding. The search index is built in
memory from these rows and rebuilt automatically whenever a library's rows change.

### Scan pipeline

A scan runs as a background **job**. The API returns a job ID at once and streams progress over
Server-Sent Events.

1. **Walk and diff.** The scanner lists supported files and compares each `(size, mtime)` with the
   stored row. Only new or changed files, or rows produced by an older pipeline version, are
   processed. Rows for deleted files are removed.
2. **Decode once, extract everything (CPU).** A process pool (CPU cores − 4 workers by default)
   decodes each file a single time and produces its SHA-256, perceptual hashes, a 224 × 224 model
   input and a 256-px WebP thumbnail. JPEGs are decoded at reduced scale straight from their DCT
   blocks (`Image.draft`), because no feature needs more than 512 px. This is several times faster
   than a full decode.
3. **Embed and write (GPU).** A second thread batches the model inputs (32 at a time) through
   DINOv2 on CUDA, or on the CPU if no GPU is available, and writes rows to SQLite in batches of
   200. CPU decoding and GPU inference overlap instead of taking turns.

Every image is normalised the same way before any feature is computed: EXIF orientation applied,
converted to RGB, and transparency flattened onto white. Without the EXIF step, a phone photo and
its correctly rotated copy would hash differently. Corrupt files and decompression bombs are
recorded as errors for that file and never fail the whole scan.

## How images are compared

Each image carries three fingerprints, from cheapest and strictest to most expensive and
fuzziest. A fourth comparison runs only on demand, for one pair at a time.

### 1. SHA-256: exact duplicates

A cryptographic hash of the file bytes. Equal hashes mean identical files. Exact duplicate groups
come straight from a SQL `GROUP BY sha256`, with no index needed.

### 2. Perceptual hashes: near-duplicates

Two 64-bit hashes summarise how an image *looks* rather than its bytes
(`pipeline/hashing.py`):

- **pHash** shrinks the image to 32 × 32 grayscale, takes a 2-D discrete cosine transform, keeps
  the 8 × 8 lowest-frequency coefficients and sets each bit by whether that coefficient is above
  the median. It captures the overall structure and ignores fine detail, noise and compression
  artefacts.
- **dHash** shrinks to 9 × 8 grayscale and sets each bit by whether a pixel is brighter than its
  right-hand neighbour. It captures the direction of gradients.

Two images are compared by the **Hamming distance** between their hashes: the number of differing
bits, from 0 (identical) to 64. Resizing, recompression and format changes typically move the
distance by only a few bits.

**Rotation and mirroring.** Perceptual hashes don't survive rotation, so every image is hashed in
all **8 orientations** (4 rotations × mirrored or not). Rotating and flipping only permute pixels,
so the app shrinks the image once and transforms the tiny 32 × 32 version, which costs almost
nothing. Comparing a pair takes the orientation with the smallest pHash distance (dHash breaks
ties), checking A's orientations against B and B's against A. The UI reports the orientation that
matched, for example "rotated 90°".

**Finding candidates fast.** Comparing every pair is O(N²). Instead, each library keeps a FAISS
`IndexBinaryFlat` of upright pHashes. A range search for every orientation of every image returns
all pairs within a distance of 20 bits, the candidate radius.

### 3. Neural embeddings: similar images

Each image is passed through **DINOv2 ViT-S/14** (`facebook/dinov2-small`, 22M parameters), a
self-supervised vision transformer. Its 384-dimensional CLS-token output is L2-normalised, so the
**cosine similarity** between two images is a dot product. DINOv2 is trained on images alone, so
it is good at recognising *the same thing*: the same object, scene or landmark, even across
crops, angle changes and edits.

The image is squashed to 224 × 224 rather than centre-cropped, so a cropped copy is still compared
with everything that was in the original frame. Embeddings are stored as float16 to halve storage.

**Finding candidates fast.** Each library keeps a FAISS `IndexFlatIP` (exact inner-product
search). For each image it takes the 20 nearest neighbours with cosine ≥ 0.5. Libraries with more
than 500,000 embeddings switch automatically to `IndexHNSWFlat`, an approximate graph index with
about 99% recall that is much faster per query.

### Verdicts

Every candidate pair, whichever index found it, is scored on **all** fingerprints. The scores are
then classified by one function (`search/verdict.py`), in order:

| Verdict | Rule (defaults) |
|---|---|
| `exact` | Same SHA-256 |
| `near_duplicate` | pHash distance ≤ 12 **and** dHash distance ≤ 14, at the best orientation |
| `similar` | Embedding cosine ≥ 0.85 |
| `different` | Anything else |

Requiring both hashes to agree cuts false positives, because pHash and dHash fail on different
kinds of image. The defaults were chosen with the evaluation harness (`make eval`) on a labelled
fixture set. On that set, the near-duplicate rule caught 97% of edited copies, and the similar
rule caught about 80% of same-scene pairs while flagging 57 of 127,000 unrelated pairs. The
thresholds are editable on the Settings page and saved to `<data dir>/thresholds.json`, so the
server and `make eval` always use the same numbers.

### Grouping duplicates

Groups are the connected components of the "matches at this level or better" graph:

1. Collect candidate pairs from both indexes (the pHash range search and the embedding kNN).
2. Classify each pair, and keep the edges whose verdict meets the requested level. "Similar"
   groups therefore also absorb near-duplicate and exact pairs.
3. Join the edges with **union-find** (with path halving) to get clusters.

Within each group, the app picks the **best copy** to keep, in priority order: most pixels, then
largest file at that resolution (least compressed), then an untouched camera name such as
`IMG_1234.jpg` over `IMG_1234 (1).jpg`, then the shallowest folder, then the oldest file. Groups
are sorted by reclaimable bytes, which is everything except the best copy.

### Pixel comparison (on demand)

The Compare page shows exactly *where* two images differ (`search/compare.py`):

1. **Align.** Image B is tried in all 8 orientations against A on 64 × 64 grayscale thumbnails.
   Another orientation replaces "as is" only if it cuts the mean squared error by at least 20%.
   Both images are then resized to A's frame, with the longer side capped at 1024 px.
2. **SSIM.** The app computes the structural similarity index with Gaussian weighting
   (σ = 1.5). SSIM compares local luminance, contrast and structure, so recompression noise barely
   registers while an added watermark or a changed face stands out. It returns a mean score and a
   per-pixel map.
3. **Heatmap.** The SSIM map becomes a transparent PNG that is increasingly red where local SSIM
   drops. The share of pixels below 0.75 is reported as the changed fraction.

This costs about 300 ms per pair, so it is never used for search, only when you compare a pair.

### Performance

Measured on a 12-thread laptop with a GTX 1650 and 10,000 3-megapixel JPEGs: about **200
images/s** for hashes only, and about **90 images/s** with DINOv2 embeddings, where the GPU is the
limit. That is roughly 2 minutes per 10,000 photos. Similar-image queries take a few milliseconds,
and 100,000 embeddings use about 150 MB of memory. See [DESIGN.md §6](DESIGN.md) for the full
benchmarks.

### Security

The backend binds to `127.0.0.1` only. Both the Next.js proxy and a backend middleware reject
requests whose `Host`, `Origin` or `X-Forwarded-Host` isn't localhost, which blocks DNS-rebinding
attacks from other websites. Images are only ever served by ID, never by a client-supplied path,
and every resolved path is checked to stay inside its library root. CSV exports neutralise
spreadsheet formulas.

## Setup

You need [uv](https://docs.astral.sh/uv/) and Node.js 20+. An NVIDIA GPU is optional (CPU works, just slower).

```bash
cd backend && uv sync        # first run downloads ~3 GB (Python 3.14, PyTorch)
cd ../frontend && npm install
```

## Run

Start each in its own terminal:

```bash
cd backend && uv run python -m image_analyzer   # API on http://127.0.0.1:8001
cd frontend && npm run dev                       # UI on http://localhost:3000
```

Then open http://localhost:3000.

On Windows with Smart App Control turned on, use `uv run python -m …` as shown rather than
`uv run image-analyzer` or `uv run pytest`. Smart App Control blocks the unsigned `.exe`
launchers that uv creates in `.venv\Scripts`, but it allows `python.exe`.

With `make` installed, `make install` and `make dev` do the same in one command each.

## Common tasks

| Command | What it does |
|---|---|
| `make test` | Backend pytest, frontend typecheck and lint |
| `make gen` | Regenerate frontend API types from the running backend's OpenAPI schema |
| `make fixtures` | Generate a synthetic labelled test set in `fixtures/` |
| `make fixtures SOURCE=~/Pictures/sample` | Build the test set from your own photos (~30 recommended) |
| `make eval` | Score the matcher against the fixture labels (uses the saved thresholds) |
| `make bench-set` / `make bench` / `make bench-clean` | Build a 10k-image benchmark set (~4 GB), time scans, delete the set |

## Configuration

| Variable | Default |
|---|---|
| `IMAGE_ANALYZER_DATA_DIR` | `~/.cache/image-analyzer` (database, thumbnails, indexes) |
| `IMAGE_ANALYZER_HOST` / `IMAGE_ANALYZER_PORT` | `127.0.0.1` / `8001` |
| `IMAGE_ANALYZER_EMBEDDER` | `dinov2` (`fake` for tests, `none` to skip embeddings) |
| `IMAGE_ANALYZER_WORKERS` | CPU cores − 4 (fastest with embeddings on 12 threads; see DESIGN.md §6) |
| `IMAGE_ANALYZER_EMBED_BATCH` / `IMAGE_ANALYZER_WRITE_BATCH` | `32` / `200` |
| `IMAGE_ANALYZER_API` (frontend) | `http://127.0.0.1:8001` |

Match thresholds are edited on the **Settings** page and saved to `<data dir>/thresholds.json`.

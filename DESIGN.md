# Image Analyzer: Design

A local application that scans image folders, extracts features from each image, and finds images
that are identical, near-identical or visually similar. The backend is written in Python and serves
a Next.js (React) web UI.

This document describes the application as built. [PLAN.md](PLAN.md) records how it got there.

## 1. Goals and non-goals

**Goals**
- Register one or more local folders ("libraries") and scan them recursively.
- Find three kinds of match, reported separately:
  1. **Exact duplicates:** byte-identical files.
  2. **Near-duplicates:** the same image after resizing, recompression, format change, rotation,
     mirroring or mild edits.
  3. **Similar images:** the same subject, scene or style, but a different photo.
- Browse a library, open an image and see its closest matches, with a similarity threshold you can
  adjust.
- Show groups (clusters) of duplicates across a library, with a suggested copy to keep.
- Compare any two images side by side with a breakdown of their scores and a difference heatmap.
- Search by dropping in an image that isn't in a library.
- Rescan incrementally, processing only new or changed files, either on demand or automatically
  when files change (watch mode).
- Tune the verdict thresholds at runtime.

**Non-goals (v1)**
- Deleting, moving or renaming files. The app is **read-only** on your image folders. Duplicate
  groups can be exported as CSV instead.
- Multiple users, login or deployment beyond `localhost`.
- Video files.
- Cloud storage. Local or mounted paths only.
- Text search ("red car at night"). This would need a CLIP-style model, and only DINOv2 is
  implemented. The `Extractor` protocol leaves room to add one.

## 2. Similarity model

| Layer | Technique | Catches | Misses | Cost per image |
|---|---|---|---|---|
| Exact | SHA-256 of file bytes | Copies, renamed files | Any re-encoding | Trivial (I/O-bound) |
| Near-duplicate | Perceptual hashes: **pHash** (DCT) and **dHash** (gradient), 64 bits each, in all 8 orientations; compared by Hamming distance | Resizing, JPEG recompression, format conversion, rotation by 90° steps, mirroring, mild brightness and contrast changes, watermarks | Large crops, different shots of the same scene | ~1 ms (CPU) |
| Similar | **Neural embeddings** (DINOv2 ViT-S/14, 384-d), L2-normalized, stored as float16, compared by cosine similarity | Same object or scene, burst shots, crops, edits | It's fuzzy: two different beaches can score high | ~11 ms on a GTX 1650 in batches of 32 |
| Pairwise (on demand) | **SSIM** plus a per-pixel difference heatmap, after aligning orientation and size | Exactly *where* two near-duplicates differ | Not suitable for search, because it's O(N²) | ~300 ms per pair |

**Preprocessing for every image** (`pipeline/decode.py`): decode with Pillow, apply the EXIF
orientation (`ImageOps.exif_transpose`), convert to RGB and flatten transparency onto white.
Without the EXIF step, a phone photo and its correctly rotated copy produce different hashes. Only
the first frame of animated GIF and WebP files is used. For features, JPEGs are decoded at reduced
size (`Image.draft`, at least 512 px a side), because no feature needs more. Scans, uploads and the
evaluation harness all go through the same `open_for_features()`, so their scores are comparable.

**Orientations** (`pipeline/hashing.py`). Perceptual hashes don't survive rotation or mirroring,
so each image is hashed in all 8 orientations of the square (4 rotations, each mirrored or not).
The image is shrunk to 32 × 32 grayscale once and the tiny version is transposed, which gives the
same hashes as transposing the full image at almost no cost. A pair's score uses the orientation
with the smallest pHash distance (dHash breaks ties), comparing A's orientations with B and B's
with A.

**Embeddings** (`pipeline/embeddings.py`). `facebook/dinov2-small`: the CLS token (pooler
output) is the embedding. The input is the whole frame squashed to 224 × 224 rather than resized
and centre-cropped, so a cropped copy is still compared with everything that was in the original.
The model runs in fp32 on CUDA when available, otherwise on the CPU. A deterministic `fake`
extractor (a 4 × 4 colour grid) stands in for tests, and `none` skips embeddings entirely.

**Match classification** (`search/verdict.py`). Each candidate pair gets a verdict computed from
its scores, checked in this order:

| Verdict | Rule (defaults) |
|---|---|
| `exact` | Same SHA-256 |
| `near_duplicate` | pHash distance ≤ 12 **and** dHash distance ≤ 14, at the best orientation |
| `similar` | cosine ≥ 0.85 |
| `different` | Anything else, including pairs where either image has no embedding yet |

The defaults were chosen with the evaluation harness (`make eval`) on fixtures built from
`~/Pictures/sample`. The near-duplicate rule catches 97% of edited copies. Requiring pHash and
dHash to agree cuts false positives, because the two hashes fail on different kinds of image.
The similar rule catches about 80% of same-scene pairs (about 96% excluding rotated copies) and
flags 57 of 127,000 unrelated pairs.

The three numbers live in `core/thresholds.py`. They are editable on the Settings page and saved
atomically to `<data dir>/thresholds.json`, so the server and `make eval` always use the same
values.

**Candidate bounds.** `classify()` only ever sees pairs that one of the indexes returns: pHash
distance ≤ 20 (`CANDIDATE_RADIUS`), or among an image's 20 nearest embedding neighbours
(`SEMANTIC_K`) with cosine ≥ 0.5 (`MIN_COSINE`). Thresholds can't be loosened past these.

## 3. Architecture

```mermaid
flowchart LR
  subgraph Browser
    UI[Next.js app<br/>React + MUI + TanStack Query]
  end
  subgraph Next[Next.js server :3000]
    PX[proxy.ts: Host check]
    RW[rewrites /api/* → :8001]
  end
  subgraph Backend[Python FastAPI 127.0.0.1:8001]
    MW[Localhost-only middleware]
    API[REST API + SSE]
    JOBS[Job runner<br/>scan thread + process pool<br/>+ embed/write thread]
    WATCH[Watcher<br/>watchdog, debounced]
    FEAT[Feature extraction<br/>sha256 · phash/dhash ×8 · DINOv2]
    IDX[Per-library index<br/>FAISS, in memory]
    GRP[Grouping<br/>candidate pairs + union-find]
    CMP[Pair compare<br/>SSIM + heatmap]
  end
  DB[(SQLite<br/>libraries, images, jobs)]
  FS[[Image folders<br/>read-only]]
  DATA[[Data dir<br/>thumbs/, thresholds.json]]

  UI --> PX --> RW --> MW --> API
  API --> JOBS --> FEAT
  WATCH --> JOBS
  FEAT --> FS
  JOBS --> DB
  FEAT --> DATA
  DB --> IDX
  API --> IDX & GRP & CMP
  GRP --> IDX
  CMP --> FS
```

- The browser only talks to Next.js. Next.js `rewrites` forwards `/api/*` to FastAPI, so the UI and
  API share an origin: no CORS setup, and the backend stays bound to `127.0.0.1`.
- Feature extraction is CPU- and GPU-heavy, so it never runs on the request path. A scan is a
  **job**. The API returns the job at once and streams progress over Server-Sent Events.
- The search index isn't stored on disk. It's built in memory from SQLite and rebuilt whenever a
  library's rows change.

## 4. Backend

**Stack:** Python 3.14, `uv`, FastAPI, Pydantic v2, Pillow (+ optional `pillow-heif` for HEIC),
`imagehash`, NumPy, PyTorch + `transformers` (DINOv2), `faiss-cpu`, `scikit-image` (SSIM),
`watchdog` (watch mode), SQLite via the `sqlite3` standard library module, and `pytest`.

### 4.1 Package layout

```
backend/
  pyproject.toml
  src/image_analyzer/
    __init__.py          # main(): uvicorn entry point (`uv run python -m image_analyzer`)
    __main__.py          # `python -m image_analyzer` (works where Smart App Control blocks .exe launchers)
    main.py              # FastAPI app: routers, middleware, re-arms watched libraries on startup
    eval.py              # `make eval`: score classify() against the labelled fixtures
    api/                 # routers: health, libraries, jobs, images, groups, compare, search, settings
    core/
      config.py          # settings from IMAGE_ANALYZER_* environment variables
      db.py              # SQLite connection, WAL, append-only migrations (PRAGMA user_version)
      models.py          # Pydantic schemas (also the source of the frontend's TS types)
      thresholds.py      # verdict thresholds, editable at runtime, saved to thresholds.json
      localhost_only.py  # DNS-rebinding defence: reject non-localhost Host/Origin/X-Forwarded-Host
    pipeline/
      scanner.py         # walk folders, diff against the database
      decode.py          # safe open, EXIF transpose, RGB, reduced-size decode, size limits
      hashing.py         # pHash and dHash in 8 orientations, Hamming distance
      embeddings.py      # Extractor protocol + DINOv2 and fake implementations
      process.py         # per-file work in the process pool: sha256, hashes, model input, thumbnail
    search/
      index.py           # per-library FAISS indexes, candidate pairs, neighbours, upload matching
      verdict.py         # scores → exact / near_duplicate / similar / different
      grouping.py        # exact groups by SQL; linked groups by union-find; best-copy choice
      compare.py         # orientation alignment, SSIM, diff heatmap
    jobs/
      runner.py          # scan jobs, progress events, cancellation
      watcher.py         # watch mode: debounced rescans on file changes
    devtools/
      make_fixtures.py   # `make fixtures`: labelled test set (synthetic or from your photos)
      bench.py           # `make bench-set` / `make bench`: scan throughput benchmarks
  tests/
```

### 4.2 Data model (SQLite)

The database is `<data dir>/image-analyzer.db`, in WAL mode. Migrations are append-only and
tracked in `PRAGMA user_version`.

```sql
libraries (id, root_path UNIQUE, name, created_at, last_scan_at,
           watch)                 -- 1 = rescan automatically on file changes
images    (id, library_id, rel_path, size_bytes, mtime_ns, sha256, width, height, format,
           status,                -- ok | error
           error, indexed_at,
           phash8, dhash8,        -- BLOB: 8 orientations x 8 bytes, orientation 0 (as displayed) first
           features_version,      -- which pipeline produced the row (see below)
           embedding,             -- BLOB: float16, L2-normalized; NULL if not embedded
           embedding_model,       -- e.g. facebook/dinov2-small
           UNIQUE(library_id, rel_path))
jobs      (id, kind, library_id, status, total, done, failed, message, started_at, finished_at)
           -- status: running | completed | cancelled | failed
```

- **Why SQLite:** it's a single local file with no server, and it's fast enough for hundreds of
  thousands of rows. Hashes and vectors are kept as BLOBs, which are the durable copy. The FAISS
  indexes are a cache built from them.
- **Embeddings as float16:** half the storage of float32. They're widened to float32 when the
  index is built, and cosines are rounded to 4 decimal places.
- **Thumbnails** are 256-px WebP files at `<data dir>/thumbs/<sha[:2]>/<sha256>.webp`. Naming them
  by content hash means exact duplicates share one thumbnail, a moved file keeps its thumbnail, and
  they can be served with an immutable cache header.
- **Incremental rescans:** a file is reprocessed when its `(size_bytes, mtime_ns)` changes, or when
  its `features_version` is older than the pipeline's. Rows for files that have disappeared are
  deleted. A moved file is reprocessed at its new path (its thumbnail is reused).
- **Feature versions:** `HASHES_VERSION = 5` (hashes only) and `FEATURES_VERSION = 6` (hashes and
  embedding). When the model can't load, scans aim for version 5. Rows that should have an
  embedding but don't stay at version 5, so a later scan with a working model fills them in.

### 4.3 API

| Method | Path | Purpose |
|---|---|---|
| `GET` | `/api/health` | Version, Python, data dir, PyTorch and CUDA status, and embedder status (including load errors). |
| `GET` | `/api/libraries` | List libraries with counts and last scan time. |
| `POST` | `/api/libraries` | Register a folder `{path, name}`. The path must be absolute, exist and be a directory. |
| `GET` | `/api/libraries/{id}` | One library. |
| `PATCH` | `/api/libraries/{id}` | Rename, or turn watch mode on or off. |
| `DELETE` | `/api/libraries/{id}` | Forget a library and its rows. Never touches the files. Refused while a scan runs. |
| `GET` | `/api/libraries/{id}/errors` | Unreadable files, grouped by kind of error. |
| `POST` | `/api/libraries/{id}/scan` | Start an incremental scan and return the job. `?full=true` reprocesses everything; `?retry_errors=true` retries unreadable files. |
| `GET` | `/api/jobs/{id}` | Job status. |
| `GET` | `/api/jobs/{id}/events` | SSE progress stream of job snapshots, ending when the job does. |
| `DELETE` | `/api/jobs/{id}` | Cancel a job. |
| `GET` | `/api/images?library_id=&cursor=&limit=&status=` | Gallery page, ordered by path, with a keyset cursor (stable while a scan adds rows). |
| `GET` | `/api/images/{id}` | Metadata. |
| `GET` | `/api/images/{id}/thumbnail` | Cached WebP thumbnail. |
| `GET` | `/api/images/{id}/file` | The original image. |
| `GET` | `/api/images/{id}/similar?method=perceptual\|semantic&limit=&max_distance=&min_cosine=` | Ranked matches in the same library, each with scores, matched orientation and verdict. |
| `GET` | `/api/groups?library_id=&level=exact\|near_duplicate\|similar` | Duplicate groups, most reclaimable bytes first. `library_id` is optional. |
| `GET` | `/api/groups/export?library_id=&level=` | The same groups as CSV, with a `keep` column. |
| `GET` | `/api/compare?a=&b=` | Every score for a pair: SHA match, hash distances, cosine, verdict, SSIM, changed fraction, aligned orientation. |
| `GET` | `/api/compare/image?a=&b=&kind=a\|b\|heatmap` | The aligned images and the difference heatmap. |
| `POST` | `/api/search/image` | Upload an image (≤ 50 MB, multipart, optional `library_id`) and get matches. Nothing about the upload is stored. |
| `GET` | `/api/settings` | Current and default thresholds, plus read-only configuration (data dir, model, workers, batch sizes, index constants). |
| `PUT` | `/api/settings/thresholds` | Save new thresholds. They take effect immediately with no rescan, because verdicts are computed from stored scores on every request. |

### 4.4 Processing pipeline

A scan runs in its own thread (`jobs/runner.py`):

1. **Walk** (`pipeline/scanner.py`): `os.scandir` recursively, keeping files with a supported
   extension (`jpg jpeg png webp gif bmp tif tiff`, plus `heic heif` with `pillow-heif`). Hidden
   files and folders and symlinks are skipped, so nothing outside the library is reachable through
   a link. The per-file `stat()` calls run on 16 threads, which matters on `/mnt/c` under WSL where
   each one is a round trip over the 9P bridge.
2. **Diff** against the `images` table (see §4.2). The model is loaded first, so the scan knows
   whether it is aiming for hashes only or hashes and embeddings.
3. **Decode once, extract everything (CPU):** a `ProcessPoolExecutor` with `cores − 4` workers
   runs `process_file()`: SHA-256 of the bytes, one reduced-size decode, the 8-orientation pHash and
   dHash, the 224 × 224 model input, and the thumbnail if it doesn't exist yet. At most
   `workers × 4` files are in flight, so finished results (about 150 KB of model input each) can't
   pile up in memory. A file that fails to read or decode becomes an `error` row; it never fails
   the job.
4. **Embed and write (GPU):** finished rows go in batches of 200 to a second thread, through a queue
   that holds at most 2 batches. That thread embeds them in chunks of 32 and upserts the batch in
   one transaction. The CPU workers and the GPU run at the same time, and if the GPU falls behind
   the queue blocks and the workers pause.
5. **Progress:** job snapshots are pushed to the event loop with `call_soon_threadsafe`, at most
   about 10 per second, and each SSE client reads from its own `asyncio.Queue`.

Cancelling a job stops submitting work, cancels queued futures and keeps what has already been
written.

**Watch mode** (`jobs/watcher.py`): a `watchdog` observer per watched library queues an incremental
scan when supported files change. Events are debounced (5 s), so copying 500 photos causes one scan
rather than thousands. If a scan is already running, the timer re-arms. inotify events don't cross
WSL's 9P bridge, so folders on Windows drives (`/mnt/<letter>/…`) can't be watched; the API refuses
with that reason. Watched libraries are re-armed when the server starts.

### 4.5 Search and grouping

**Index** (`search/index.py`). Each library gets a `LibraryIndex`, built from its `ok` rows and
cached until the library's row count, newest `indexed_at` or highest id changes:

- A FAISS `IndexBinaryFlat` over the upright (orientation 0) pHashes. Querying it with all 8
  orientations of every image makes the range search orientation-aware.
- A FAISS `IndexFlatIP` over the embeddings: exact search, where the inner product of normalized
  vectors is the cosine. Above 500,000 embeddings it switches to `IndexHNSWFlat` (M = 32,
  efSearch = 64), an approximate graph index with about 99% recall.

**Candidate pairs.** Comparing every pair is O(N²) and doesn't scale. Instead, candidates are the
union of every pair within pHash distance 20 (a range search) and each image's 20 nearest
embedding neighbours with cosine ≥ 0.5. Every candidate is then scored on all features, so
`classify()` always sees the full picture whichever index found the pair.

**Matches for one image** (`/similar`): `perceptual` scores the image against every row in the
library and keeps pHash distance ≤ `max_distance`, closest first. `semantic` asks the embedding
index for the nearest neighbours above `min_cosine`, highest cosine first.

**Upload search** (`/api/search/image`): the upload goes through the same decode, hashing and
embedding as a scan, and is scored against every row of each library. Results are sorted by
verdict, then cosine, then pHash distance.

**Groups** (`search/grouping.py`):
- **Exact** groups come straight from SQL: rows sharing a `sha256`.
- **Near-duplicate** and **similar** groups are the connected components of the candidate pairs
  whose verdict is at that level *or better*, joined with **union-find** (with path halving). A
  similar group therefore also absorbs near-duplicate and exact pairs.
- **Best copy:** within each group the app suggests one to keep: most pixels, then largest file at
  that resolution, then an untouched camera name (`IMG_1234.jpg` over `IMG_1234 (1).jpg`), then
  the shallowest folder, then the oldest file. `reclaimable_bytes` is the size of everything else,
  and groups are sorted by it.

Groups are computed on request, not cached. The underlying index is cached.

### 4.6 Pair comparison

`search/compare.py`, used by the Compare page:

1. **Align orientation.** If the hashes matched the pair in a rotated or mirrored orientation,
   B is tried in all 8 orientations against A on 64 × 64 grayscale thumbnails. Another orientation
   replaces "as is" only if it cuts the mean squared error by at least 20%. Pairs the hashes didn't
   match rotated are left as is, because for unrelated images the "best" orientation would be noise.
2. **Align size.** Both images are resized to A's frame, with the longer side capped at 1024 px.
3. **SSIM** with Gaussian weights (σ = 1.5), on grayscale. It returns a mean score and a local map.
   SSIM compares local structure rather than raw pixel values, so recompression noise barely
   registers while an added watermark or a changed face does.
4. **Heatmap:** a transparent PNG that becomes more opaque red as local SSIM drops. The share of
   pixels with local SSIM below 0.75 is reported as `changed_fraction`.

Results are cached (16 pairs) by path and SHA-256, because the page fetches the scores and then
three images for the same pair. A changed file gets a new hash, so the cache can't go stale.

### 4.7 Safety and robustness

- **Path safety:** images are only ever served by **ID**, never by a client-supplied path. Every
  resolved path is checked to stay inside its library root (`Path.resolve().is_relative_to(root)`).
  The scanner never follows symlinks.
- **DNS rebinding:** binding to `127.0.0.1` keeps other machines out, but not other websites: a page
  can re-point its own domain at `127.0.0.1` and call the API from your browser. The Next.js
  `proxy.ts` rejects requests whose `Host` isn't localhost before the rewrite. The backend's
  `LocalhostOnlyMiddleware` requires `Host`, `Origin` and `X-Forwarded-Host`, when present, to name
  localhost.
- **CSV injection:** exported cells starting with `= + - @`, tab or carriage return are prefixed
  with a quote, because file names are attacker-controllable.
- **Decompression bombs:** Pillow's `MAX_IMAGE_PIXELS` warning is treated as an error, so oversized
  files are recorded as `error` rows and skipped.
- **Uploads** are capped at 50 MB, processed in memory and discarded.
- **Read-only:** the backend never writes inside library folders. Everything it produces goes to
  the data directory: `IMAGE_ANALYZER_DATA_DIR`, or `$XDG_CACHE_HOME/image-analyzer`, or
  `~/.cache/image-analyzer`.
- **Atomic writes:** thumbnails and `thresholds.json` are written to a temporary file and renamed,
  so a half-written file is never served.

## 5. Frontend

**Stack:** Next.js 16 (App Router, TypeScript), React 19, MUI 9, TanStack Query for server state,
`react-virtuoso` for the virtualized gallery, and `openapi-typescript` to generate API types from
FastAPI's `/openapi.json` (`make gen`).

### 5.1 Pages

| Route | Purpose |
|---|---|
| `/` | Libraries dashboard: health card, add a folder, start or cancel a scan with live progress from SSE, toggle watch mode, link to unreadable files. |
| `/libraries/[id]` | Virtualized thumbnail gallery, filterable to unreadable files. |
| `/libraries/[id]/errors` | Unreadable files grouped by kind of error, with a retry option. |
| `/images/[id]` | Large preview and metadata, with a strip of matches. Toggle **Near-duplicates / Similar** and use a **threshold slider** that re-queries as you drag. |
| `/duplicates?library=&level=` | Group list at the chosen level (Exact, Near-duplicate, Similar). Each group is a row of thumbnails, with the suggested copy to keep highlighted and the reclaimable space shown. Export CSV button. |
| `/compare?a=&b=` | Side by side, swipe, and differences (heatmap) views, plus a score table: SHA match, pHash/dHash distance, cosine, SSIM, changed fraction, verdict. |
| `/search` | Drop an image and get ranked results across all libraries or one. |
| `/settings` | Edit the verdict thresholds or restore the defaults, and see the read-only configuration. |

### 5.2 Structure

```
frontend/
  next.config.ts          # rewrites: /api/:path* → $IMAGE_ANALYZER_API (default http://127.0.0.1:8001)
  src/proxy.ts            # DNS-rebinding defence: reject requests whose Host isn't localhost
  src/app/                # routes above; each page.tsx wraps a client view (Gallery, ImageDetail, ...)
  src/components/         # Thumbnail, MatchCard, VerdictChip, NavBar, Link
  src/hooks/useJobEvents.ts  # EventSource for scan progress, falling back to polling
  src/lib/api.ts          # typed fetch wrapper and URL builders over the generated types
  src/lib/types.gen.ts    # generated by openapi-typescript; don't edit
  src/lib/format.ts       # sizes, dates, labels
  src/theme.ts            # MUI theme
```

- Thumbnails are plain `<img>` tags pointing at `/api/images/{id}/thumbnail?v=<sha256>`. The backend
  already resizes and caches them, so `next/image` optimization would only process them a second
  time, and the hash in the URL lets the browser cache them forever.
- Interactive pages are client components that use TanStack Query.

## 6. Performance

Measured in Phase 5 with `image_analyzer.devtools.bench` on this machine (12 threads, GTX 1650
4 GB, WSL2). The set: 10,000 JPEGs (4.1 GB) generated from `~/Pictures/sample`, **3 MP each**
(2049×1537). It's a first scan with a fresh data directory (thumbnails included) and warm OS
page cache. Runs vary by about ±15% on this laptop.

| 10,000 images, Linux filesystem | images/s | Bottleneck |
|---|---|---|
| Phase 4 pipeline, hashes only | 84 | CPU (full-resolution decode) |
| Phase 4 pipeline, + DINOv2 (CPU and GPU taking turns) | 51 (2k set) | CPU + GPU *added together* |
| + overlapped embed/write thread | 68 | CPU |
| + reduced-size JPEG decode (`draft`) | **199** hashes only / **90** with DINOv2 | **GPU** (~93 images/s ceiling) |

| 2,000 images, final pipeline | Linux | `/mnt/c` before | `/mnt/c` after threaded stat |
|---|---|---|---|
| Listing (walk + stat) | 0.0 s | 13.5 s | 0.5 s |
| Hashes only | 213 images/s | 72 | 134 |
| With DINOv2 | 85 images/s | 54 | 81 |

What was tuned, and why:
- **Workers = cores − 4** (8 here). With embeddings, 8 workers beat 10–12, because extra decoders
  starve the thread feeding the GPU. Without embeddings, more workers help a little.
- **Embed batch 32.** 64 gave no gain; the GPU is already saturated.
- **fp32, not fp16:** 4.5× faster on this GPU, which has no tensor cores. **Normalising on the
  GPU** gave +7%. `torch.compile` fails under Python 3.14 (Triton can't find `Python.h`); not pursued.
- **Write batch 200:** database writes total about 1 s per 10k images, which is negligible.

For other photos: 12 MP phone photos decode at ¼ scale through `draft`, so the CPU stages slow
down much less than the 4× pixel count suggests. The GPU stage doesn't depend on photo size
(always 224×224), so expect roughly 90 images/s with embeddings: about 2 minutes per 10,000 images.

| Query | Latency |
|---|---|
| `/similar` (pHash, 517-image library) | a few ms |
| `/api/compare` (decode two 3 MP images, SSIM at 1024 px) | ~300 ms |
| `/api/search/image` (3 MP upload, hash + embed + score) | ~200 ms |

Memory: 100k images × 384 floats × 4 bytes is about 150 MB for the vectors, which fits comfortably.

## 7. Risks

| Risk | Mitigation |
|---|---|
| Thresholds that suit one photo collection fail on another (screenshots, scanned documents, art) | Thresholds are editable at runtime on the Settings page, the image page has a threshold slider, and `make eval` scores any threshold set against labelled pairs. |
| PyTorch or CUDA setup friction | CPU fallback; the model is small. `/api/health` reports CUDA availability and any model load error. If the model can't load, scans fall back to hashes only and fill in embeddings later. |
| Folders on Windows drives under WSL are slow and can't be watched | Threaded `stat()` cuts listing time about 25×. Watch mode refuses `/mnt/<letter>/…` with a clear reason; rescan those manually. |
| HEIC and unusual formats | `pillow-heif` is optional, and unreadable files are recorded as errors (grouped on the errors page, retryable), never fatal. |
| Large libraries (>500k) | The embedding index switches to `IndexHNSWFlat` automatically. The binary pHash index is still exact (`IndexBinaryFlat`), and `perceptual` matches for one image scan every row; both are fast at this size but are the next things to revisit. |
| Changing the pipeline makes stored features incomparable | `features_version` on every row; a scan reprocesses rows from an older pipeline automatically. |

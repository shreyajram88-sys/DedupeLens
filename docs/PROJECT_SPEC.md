# DedupeLens: Project Specification

**Status:** Approved. Phases 1 (scanner, CLI, sample data), 2 (history, metrics, quarantine), 3 (near-duplicates), 4 (web dashboard, links, permanent delete) and 5 (demo mode, Docker, README) are built. Chunk-level analysis is optional and not built.
**Name:** DedupeLens

> DedupeLens finds exact and near-duplicate files and records, shows how much space they waste, and cleans them up reversibly.

## 1. Purpose

People keep identical or almost identical files under different names. DedupeLens finds them, explains why they match, and lets the user reclaim space without risking the only copy.

It is also a portfolio project for software engineering and AI/ML internships. Every design choice should therefore be explainable in an interview, and every published number must come from a benchmark in this repository.

### Goals

- Detect exact duplicates in files of any size using constant memory.
- Detect near-duplicate text documents and CSV rows, with **measured** precision and recall.
- Make every cleanup previewable, logged and, by default, reversible.
- Run locally with one command and no paid APIs.

### Non-goals

- Audio or video similarity.
- Automatic removal of near-duplicates. They are shown for human review only.
- Multi-user accounts, cloud storage or background syncing.
- Replacing a real backup or storage system.

### What would count as failure

- Losing a user's only copy of a file.
- Claiming accuracy or speed that was not measured.

## 2. Key decisions

| Decision | Choice | Alternatives | Why |
|---|---|---|---|
| Web layer | FastAPI + plain HTML/CSS/JS | Gradio, Streamlit | Shows API design and separates UI from logic. Gradio is quicker but hides that work. |
| Storage | SQLite | JSON files, PostgreSQL | Transactions and indexes with no server to run. |
| Exact match | SHA-256, after grouping by size | MD5, byte-by-byte comparison | Files of different sizes cannot match, so most need no hashing. MD5 has known collisions. |
| Similar documents | TF-IDF + cosine similarity | Embeddings, MinHash | Explainable, runs offline, and is a sound ML baseline. MinHash is a later scaling step. |
| PDF text | pypdf | PyMuPDF, pdfplumber | Pure Python, so nothing for Windows to block, with built-in limits for harmful files. |
| Word text | Python's own `zipfile` and XML reader, and olefile for `.doc` | python-docx, automating Word | Only the text is needed, and users may not have Word. |
| Locked files | pypdf and msoffcrypto-tool | | Used only with a password the user types, which is never saved. |
| Scanned PDFs | Text recognition built into Windows, or Tesseract in Docker and on Linux | A large AI model | Windows needs no extra program. A model that reads handwriting would be a large download and slow without a graphics card. |
| Similar photos | 64-bit difference hash with Pillow | SHA-256, an image embedding model | Fast, explainable, and needs no model. |
| Related documents (optional) | all-MiniLM-L6-v2 on ONNX Runtime | PyTorch, FastEmbed, a paid API | Small and offline. Windows Smart App Control blocked a part of FastEmbed on the development PC. |
| Similar CSV rows | RapidFuzz with blocking | Compare every pair | Blocking compares only plausible pairs, avoiding O(n²) work. |
| Default cleanup | Quarantine | Permanent delete | Reversible. |
| Replace with a link | Hard link or symlink | Symlink only | Windows normally restricts symlinks to administrators or Developer Mode. |

## 3. Architecture

```mermaid
flowchart TD
    CLI[Command line] --> SVC[Service layer]
    UI[Web dashboard] --> API[FastAPI]
    API --> SVC
    SVC --> SCAN[Scanner and SHA-256 hasher]
    SVC --> SIM[Similarity engine]
    SVC --> CHUNK[Chunk analyzer, optional]
    SVC --> RES[Resolver: preview, quarantine, link, delete]
    SCAN --> DB[(SQLite)]
    SIM --> DB
    CHUNK --> DB
    RES --> DB
    RES --> BIN[Quarantine folder]
```

The CLI and API are thin. Both call the same service layer, so rules such as "always keep one copy" live in one place and can be tested without a web server.

### Folder structure

```text
dedupelens/
├── src/dedupelens/
│   ├── cli.py             # Command-line entry point
│   ├── samples.py         # Sample files with known duplicates
│   ├── service.py         # Coordinates scans and cleanup
│   ├── scanner.py         # Walks folders safely
│   ├── hashing.py         # Streaming SHA-256
│   ├── database.py        # SQLite schema and queries
│   ├── resolver.py        # Checks, moves, links and deletes files
│   ├── metrics.py         # Space and ratio calculations
│   ├── similarity/        # documents.py, records.py, photos.py, meaning.py, extract.py, ocr.py
│   └── api/               # app.py, security.py, jobs.py and static/ UI files
├── tests/
├── scripts/               # Benchmarks and accuracy checks
├── sample_data/           # Generated, safe to delete
├── docs/
├── Dockerfile
├── compose.yml            # Demo
├── compose.files.yml      # Docker on one real folder
├── pyproject.toml
└── README.md
```

## 4. Detection

### Exact duplicates

1. Walk the folder without following links. Record unreadable files as errors and continue.
2. Group files by size.
3. Hash only files that share a size, reading in fixed-size chunks.
4. Group by `(size, SHA-256)`.

Files already hard-linked together use the same disk space, so they are not counted as savings. Zero-byte files are reported separately because removing them saves nothing.

### Near-duplicates

- **Documents (`.txt`, `.md`, `.pdf`, `.docx`, `.doc`):** take out the text, normalize the text, build TF-IDF vectors from single words, and report pairs above a cosine similarity threshold.
- **CSV and TSV rows:** detect the separator, normalize fields, group rows by a blocking key, then score pairs with RapidFuzz. Columns with many different values, such as email, count for more. Rows are compared within and across files, matching columns by heading. A different first name lowers the score, so relatives who share a phone and city are not mixed up. `Jon Doe` and `John Doe` should match.
- **Similar photos:** compare 64-bit difference hashes, and report pairs with at most 10 different bits. The cut-off was chosen on 60 drawn scenes and scored on 200 others. A cut-off of 12 scored slightly higher in tuning, but 10 gives fewer false matches. Review only. Run `scripts/evaluate_photos.py` to reproduce this.
- **Related documents (optional):** an embedding model finds texts on the same topic. In a test of 24 unseen topics it found 18 rewrites that TF-IDF missed, but also matched 28 of 48 texts that state different facts. Matches are therefore a separate, review-only list, with no percentage. Run `scripts/evaluate_meaning.py` to reproduce this.
- **Evaluation:** the sample generator records which items it altered. That gives labelled pairs for measuring precision, recall and F1 across thresholds. The default threshold is chosen on one generated dataset and scored on five others. Run `scripts/evaluate_similarity.py` to reproduce this.

Generated labels are easier than real-world data, and the README must say so.

Files can be UTF-8, UTF-16 or Windows-1252, up to 100 MB each, with up to 200,000 table rows in total.

### Chunk-level analysis (optional, after Phase 5)

Compare fixed-size and content-defined chunking. Inserting one byte near the start of a file shifts every later fixed block, while content-defined boundaries recover. This module only **reports** potential savings. It does not rewrite user files.

## 5. Safe cleanup

Scanning never changes files. Cleanup works in these steps:

1. **Preview:** list each file, the copy being kept, and bytes to be reclaimed.
2. **Confirm:** the user confirms that specific preview.
3. **Re-check:** hash both files again, because either may have changed since the scan. Skip any mismatch.
4. **Act:** quarantine, replace with a link, or permanently delete.
5. **Log:** record the result for each file.

| Action | Reversible | Space reclaimed |
|---|---|---|
| Quarantine | Yes, restores to the original path | Only once the quarantine is emptied |
| Hard link | Yes, by making a separate copy again | Immediately |
| Symlink | Yes, by making a separate copy again | Immediately |
| Permanent delete | **No** | Immediately |

Rules:

- At least one verified copy in every group must remain.
- Emptying the quarantine deletes only the files listed in the confirmation, and only if another copy still exists outside DedupeLens's own folder.
- A link is created under a temporary name, then swapped in, so a failure leaves the duplicate unchanged.
- Restore never overwrites an existing file.
- Hard-linked names share content, so editing one in place changes all of them. The UI must say this before the user confirms.
- Permanent delete requires a separate typed confirmation.

## 6. Data model

| Table | Main columns |
|---|---|
| `scans` | `id`, `root_path`, `started_at`, `finished_at`, `status`, `files_scanned`, `total_bytes`, `duplicate_count`, `reclaimable_bytes` |
| `files` | `id`, `scan_id`, `path`, `size_bytes`, `modified_ns`, `sha256`, `error` |
| `similar_pairs` | `id`, `scan_id`, `kind`, `left_ref`, `right_ref`, `score`, `method` |
| `actions` | `id`, `scan_id`, `file_id`, `kept_file_id`, `action`, `original_path`, `quarantine_path`, `size_bytes`, `sha256`, `status`, `message`, `created_at` |

The database and quarantine live in `~/.dedupelens`, or in `DEDUPELENS_HOME` if set. Scans always skip this folder.

Indexes: `files(scan_id, size_bytes, sha256)`, `similar_pairs(scan_id, score)` and `actions(scan_id, status)`.

## 7. Metrics

- **Files scanned**, **duplicate files** and **near-duplicate pairs**
- **Reclaimable bytes:** total size minus unique size, exact duplicates only
- **Bytes actually reclaimed:** from completed actions, kept separate from the estimate
- **Deduplication ratio:** `total size / unique size`, shown as `1.00` when there is no data

## 8. API

| Method | Path | Purpose |
|---|---|---|
| `GET` | `/api/folders` | Browse the allowed folders |
| `POST` | `/api/scans` | Start a scan of an allowed folder |
| `GET` | `/api/scans` | Scan history |
| `GET` | `/api/scans/{id}` | Status and metrics |
| `GET` | `/api/scans/{id}/duplicates` | Exact duplicate groups |
| `POST` | `/api/scans/{id}/similar` | Compare documents, rows and photos. `meaning: true` also lists related documents, `read_scans: true` reads scanned PDFs, and `passwords` opens locked files |
| `GET` | `/api/scans/{id}/similar` | Saved near-duplicate pairs |
| `GET` | `/api/scans/{id}/photos/{number}/{side}` | Small preview of a photo in a saved pair |
| `GET` | `/api/jobs/{id}` | Progress and result of a background task |
| `POST` | `/api/uploads` | Upload files into an isolated temporary folder |
| `POST` | `/api/cleanup/preview` | Create a dry-run plan |
| `POST` | `/api/cleanup/{plan_id}/confirm` | Execute that plan |
| `GET` | `/api/about` | Whether this is the online version |
| `GET` | `/sign-in`, `/sign-in/callback` | Online only: go to the sign-in service, and come back |
| `POST` | `/api/sign-out` | Online only: end this visit |
| `DELETE` | `/api/my-files` | Online only: delete the visitor's files and history |
| `GET` | `/api/actions` | Everything that can still be undone |
| `POST` | `/api/actions/{id}/restore` | Restore from quarantine, or undo a link |
| `POST` | `/api/quarantine/empty` | Permanently delete the listed quarantined files |

Slow work (scans, comparisons, cleanups) runs as a background job, one at a time, so two cleanups can never overlap. Each plan can be confirmed only once.

## 9. Security

- Scan only inside configured allowed folders (`dedupelens web --allow FOLDER`, by default the user's home folder). Resolve paths before checking them, which blocks `..` and link escapes.
- Bind to `127.0.0.1` by default. Docker needs `--host 0.0.0.0` inside the container, but the compose files publish the port on `127.0.0.1` only. The app has no login and must not be exposed to a network.
- Reject cross-site requests: every request that is not a `GET` needs a custom header, and the `Host` must be this computer.
- Send a Content Security Policy, so the page can only load its own scripts.
- Row contents from near-duplicate matches are shown but never saved.
- Limit uploads to 200 files and 100 MB, delete them at the next start, and never use an uploaded filename as a path.
- Use parameterized SQL and escape filenames before displaying them.

**Demo mode** (`dedupelens web --demo`) allows only generated samples and temporary uploads, and deletes both at the end. It is for one person on one computer. It must not be public, because history and uploads are shared.

**Online version** (`dedupelens online`) serves many visitors:

- Each visitor gets a separate copy of the app, with its own folder, SQLite file, jobs and plans. The other choice was one shared database with an owner on every row. That scales further, but a single forgotten check would leak files.
- A random `__Host-` cookie (Secure, HttpOnly, SameSite=Lax) finds the space. Only its SHA-256 hash is kept in memory.
- No folders are allowed, so visitors can only check uploads. Cleanup, the AI model and scanned PDFs are off.
- Limits: 200 MB and one job per visitor, 100 visitors and 2 GB in total.
- Spaces are deleted after an hour without use, on request, and at every start. A space that is still in use is deleted as soon as its work ends.
- It must run as one process, because the spaces are remembered in memory.
- Sign-in uses OpenID Connect: the authorization code flow with PKCE, `state` and `nonce`. An outside service checks who people are, so no passwords are handled. People are told apart by the service's permanent ID, not by email. Names, emails and sessions are kept in memory only, for up to a day.
- `--domain` is refused until sign-in is set up.
- Files are scanned and compared in a separate process with a two-minute limit and, on Linux, 1 GB of memory. Python cannot stop a thread, but a process can be stopped at any time. The process is not given the sign-in secret. It limits damage, but it is not a full sandbox: it runs as the same user as the server.
- Requests are limited to 1,200 a minute and 60 sign-ins per 10 minutes for each internet address. Uploads and comparisons are limited to 60 an hour for each person and 300 for each address.
- `X-Forwarded-For` is used only with `--proxies`, and only the part that the host's own servers added, because visitors can send that header too.
- Google sign-in has been tested with a real Kinde account. It is ready for Google Cloud Run, but not public yet.
- Cloud Run has no disk, so files use memory. `--memory` divides a fixed amount between files, checks and the server. In a 2 GB container, tests that filled the storage and opened huge files peaked at 556 MB. A photo that runs out of memory while others are open is tried again alone.

## 10. Phases

Tests are written in every phase. Phase 5 fills gaps and packages the project.

| Phase | Deliverable | Done when |
|---|---|---|
| 1 | Sample generator, streaming scanner, CLI | Known duplicates are found, and one-byte changes are not matched |
| 2 | SQLite history, metrics, quarantine and restore | A file can be quarantined and restored with an identical hash |
| 3 | Document and CSV similarity | Precision, recall and F1 are reported on labelled samples |
| 4 | FastAPI and dark dashboard, link and delete actions | Scan, preview, confirm and restore all work in the browser |
| 5 | Remaining tests, Docker, benchmarks, README | A fresh clone runs with `docker compose up` |
| Optional | Chunk-level analysis | Fixed and content-defined results are compared |

### Required test cases

Zero-byte files, renamed duplicates, one-byte changes, same-size different-content files, unreadable files, Unicode filenames, files changed after a scan, path traversal, link escapes, restore conflicts, and attempts to remove every copy.

## 11. README and resume

The README will include the architecture diagram, demo GIF, quick start, benchmark table, evaluation results and known limitations.

Resume bullets, using only measured values:

- Built a file deduplication tool in Python, FastAPI and SQLite that scanned **10,000 files (974 MB)** in **0.77 seconds** and hashes a 1 GB file using **137 KB** of Python memory.
- Developed near-duplicate detection with TF-IDF and RapidFuzz, reaching an average **F1 of 0.92** on five unseen synthetic datasets each.
- Designed a reversible cleanup workflow with dry-run previews and pre-action hash checks, covered by **350 automated tests** on Windows and Linux.

## 12. Development constraints

- Windows 11, PowerShell, VS Code, Python 3.13 in `.venv`, Docker Desktop.
- No paid APIs.
- No AI contributor, co-author or credit in Git commits or the README.
- Keep the repository outside OneDrive. Syncing `.venv`, SQLite and quarantine files can cause locks and conflicts, and scanning cloud-only files can trigger downloads.

# DedupeLens

DedupeLens finds duplicate and almost-duplicate files, shows how much space they waste, and cleans them up without risking your only copy.

It runs on your own computer, with a command line and a web dashboard. It uses no paid services and never sends your files anywhere.

![The dashboard after a scan: 4 duplicate files, 609.8 KB to free, and which copy of each will be kept](docs/images/dashboard.png)

## Try it in one command

With Docker running, open a terminal:

```text
git clone https://github.com/shreyajram88-sys/DedupeLens.git
cd DedupeLens
docker compose up
```

Then open <http://127.0.0.1:8400> and click **Scan folder**. The demo uses made-up files inside the container, so you can click anything, including Delete.

## What it does

- **Finds exact duplicates** by comparing contents, not names. Files of any size are read in small pieces, so memory use stays flat.
- **Finds similar photos**, even if one was resized, compressed or turned black and white, and shows them side by side.
- **Finds near-duplicates**: edited documents, even when one is a PDF and the other a Word file, and table rows such as `John Doe` and `Jon Doe` with the same email.
- **Lists possibly related documents** (optional): a small AI model on your computer finds texts on the same topic, even in different words.
- **Opens what other tools skip**: locked PDF and Word files if you type the password, and the text in scanned PDFs.
- **Previews every cleanup** and lets you choose which copy to keep.
- **Cleans up four ways**: quarantine, hard link, symbolic link or permanent delete. All but the last can be undone.
- **Installs like an app** on a computer, with its own window and icon.
- **Keeps a history** of scans and actions in SQLite.

![Near-duplicates: edited documents and matching table rows, side by side](docs/images/near-duplicates.png)

## Results

Measured with the scripts in this repository, on an Intel i7-14650HX laptop with 24 GB of memory, an SSD, Windows 11 and Python 3.13.

| Speed and memory | Result |
|---|---|
| Scan 10,000 files (974 MB) | 0.77 s |
| Hash every one of those files instead | 1.11 s |
| Planted copies found | 3,000 of 3,000 |
| Peak Python memory while hashing a 1 GB file | 137 KB |

The files had just been written, so Windows still had them in memory. Expect a first scan of an old folder to be slower.

| Near-duplicate accuracy | Precision | Recall | F1 |
|---|---|---|---|
| Text documents | 0.968 | 0.875 | 0.918 |
| Table rows | 0.936 | 0.915 | 0.925 |

These are averages over five generated datasets that were not used to choose the settings. **Generated data is easier than real data**, so expect lower scores on messy files.

| Similar photos | Result |
|---|---|
| Precision / recall / F1 | 0.992 / 0.986 / 0.989 |
| Different shots of one scene wrongly matched | 9 of 200 |
| Unrelated scenes wrongly matched | 0 of 19,900 |
| Fingerprint 360 photos (7.6 megapixels on average) | 1.5 s |

The photo scores come from 200 drawn scenes that were not used to choose the cut-off. Each was compressed, resized, brightened, turned black and white, captioned, and cropped by 5%. Real photos are more varied, so expect lower scores. The speed was measured on the wallpapers that come with Windows.

### Can an AI model find rewritten text?

TF-IDF compares words, so it misses a text rewritten in different words. I tested whether a small embedding model, all-MiniLM-L6-v2, does better. The test has 36 made-up topics, each with an original, a rewrite, and a trap that uses similar words but states different facts. The settings were chosen on 12 topics, and the table shows the other 24.

| Method | Rewrites found | Traps wrongly matched | Unrelated pairs matched |
|---|---|---|---|
| TF-IDF, as the app uses it | 0 of 24 | 0 of 48 | 0 |
| TF-IDF, retuned for this test | 7 of 24 | 35 of 48 | 271 |
| AI model | 18 of 24 | 28 of 48 | 0 |

**The model recognises the same topic, not the same facts.** It scored two reviews that disagree about a phone at 0.94. So the app calls these matches "possibly related", shows no percentage, and never offers them for cleanup. The test is small and was written to be hard, so it compares methods and does not predict accuracy on real files.

### Do real PDFs work as well as plain text?

I had Microsoft Edge print 32 made-up documents as PDFs, some with two or three columns, and mixed them with 15 Word and 16 text files. This was a one-off check, so it has no script here.

| Same 63 documents | True pairs found | Wrong matches |
|---|---|---|
| As PDF, Word and text files | 28 of 35 | 0 |
| All as plain text | 33 of 35 | 0 |

The difference came from the title, date and file path that were added to each page, not from damaged words. It matters most for short documents.

On a made-up 8-page scan, slightly tilted and blurred, Windows text recognition got 99.8% of the words right. A 120-page scan took 26 seconds. Real scans vary.

Handwriting is not reliable. I tried pages in handwriting-style fonts, which are tidier than real handwriting. Neat print got 93% of the words right, a looser style 67%, and joined-up writing 4%. Pages that are clearly unreadable are reported, not compared.

To repeat the other measurements, install the project as shown below, then run:

```text
python scripts/benchmark.py
python scripts/evaluate_similarity.py
python scripts/evaluate_photos.py
python scripts/evaluate_meaning.py     # needs the AI model, see below
```

## Install without Docker

You need Python 3.12 or newer. In PowerShell, from this folder:

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -e ".[dev]"
```

On Linux or macOS, use `source .venv/bin/activate` for the second line. The tests run on Windows and Linux. macOS has not been tested.

If Windows blocks `dedupelens.exe` because it is new and unsigned, use `python -m dedupelens` in its place. It does the same thing.

### Optional: related documents

```text
python -m pip install -e ".[meaning]"
python -m dedupelens download-model
```

The second command downloads 91 MB from huggingface.co, once, and checks that the files are exactly the expected ones. After that the model works offline. Use it with `dedupelens similar SCAN_ID --meaning`, or tick the box on the Near-duplicates tab. It is not included in the Docker image.

### Dashboard

```text
dedupelens web --demo
dedupelens web --allow "C:\Users\you\Downloads"
```

The dashboard can open only the folders you allow. Without `--allow`, that is your user folder.

To install it as an app, open the dashboard in Chrome or Edge and click **Install app**. The app is a window onto the dashboard, so DedupeLens must still be running on your computer. Press `?` in the dashboard for keyboard shortcuts.

### Online version

```text
dedupelens online
```

This runs DedupeLens as a website where people check files they upload. Each visitor gets a private space with its own folder, database and jobs. A space is deleted an hour after its last use, when the visitor clicks **Delete my files now**, or when the server restarts. Without `--domain`, only this computer can open it.

People sign in with Google or a code sent to their email, through a service such as Kinde. [Setting up sign-in](docs/SIGN_IN.md) explains how to connect one. Until you do, each browser is a separate guest, and a public address is refused.

Each visitor's files are read in a separate process. If a file takes longer than two minutes, uses too much memory (on Linux) or crashes, only that check fails. There are also limits on how often one person or internet address can connect. If your host puts its own server in front of this one, add `--proxies 1`. Otherwise all visitors share one limit.

On a host that keeps files in memory, `--memory 2048` makes the app stay within 2 GB. [Putting it online](docs/DEPLOY.md) explains how to use Google Cloud Run.

It is **not public yet**. Google sign-in has been tested with a real Kinde account.

### Command line

```text
dedupelens scan FOLDER           Find exact duplicates. Changes nothing.
dedupelens similar SCAN_ID       Find near-duplicates and similar photos
dedupelens similar SCAN_ID --meaning    Also list related documents
dedupelens similar SCAN_ID --password   Ask for passwords to open locked files
dedupelens similar SCAN_ID --scans      Read scanned PDFs too
dedupelens clean SCAN_ID         Preview a cleanup
dedupelens clean SCAN_ID --quarantine
dedupelens quarantine            List quarantined files
dedupelens restore ID            Put a file back
dedupelens history               List past scans
```

Links and permanent delete are available in the dashboard only.

### Use Docker on a real folder

```powershell
docker compose down
$env:DEDUPELENS_FOLDER = "C:\Users\you\Downloads"
docker compose -f compose.files.yml up
```

The container can reach that one folder and nothing else on your computer. Your files appear under `/files`.

## How it works

```mermaid
flowchart TD
    CLI[Command line] --> SVC[Service layer]
    UI[Web dashboard] --> API[FastAPI]
    API --> SVC
    SVC --> SCAN[Scanner and SHA-256 hasher]
    SVC --> SIM[Near-duplicate matching]
    SVC --> RES[Resolver: move, link, delete]
    SVC --> DB[(SQLite)]
    RES --> FILES[Your files and the quarantine]
```

The command line and the API are thin. Both use the same service layer, so a rule such as "always keep one copy" is written and tested once.

**Exact duplicates.** Files of different sizes cannot match, so only files that share a size are hashed. Files are the same when size and SHA-256 agree.

**Similar documents.** Text is taken out of PDFs with pypdf. A Word file is a ZIP archive of XML, so Python reads it without an extra package. The older `.doc` format stores its text in scattered pieces, which are put back in order. Scanned pages are drawn as pictures and read with the text recognition built into Windows, or with Tesseract in Docker and on Linux. Each document becomes a TF-IDF vector, which gives rare words more weight. Cosine similarity then compares the vectors.

**Similar photos.** Each photo is shrunk to 9 x 8 grey pixels. Each bit of a 64-bit fingerprint says whether one pixel is brighter than the pixel to its left. Two photos match when at most 10 bits differ. SHA-256 changes completely after a tiny edit, while this "difference hash" barely changes.

**Related documents.** The optional model turns each text into 384 numbers that describe its topic, and cosine similarity compares them. It runs with ONNX Runtime, which is much smaller than PyTorch.

**Similar rows.** Comparing every pair of rows would be too slow. On one test set, first grouping rows that share a word cut 857,395 possible pairs to 26,462 and kept 562 of the 565 true matches. RapidFuzz scores the rest, and columns with many different values, such as email, count for more.

### Safety

- Scanning never changes files. Near-duplicates are only ever shown for review.
- Both files are hashed again just before a cleanup. If either has changed, the file is skipped.
- Every action is saved to the database before it starts, so a crash halfway can be repaired at the next start.
- Restoring never overwrites a file.
- Permanent deletes need a typed confirmation. Emptying the quarantine skips any file that might be the last copy.

### Security

The dashboard has no login, so it accepts connections from your own computer only. Changes need a custom header that other websites cannot send. Paths are fully resolved before they are checked, which stops `..` and links from leaving the allowed folders. File names are always shown as plain text. Photo previews are made fresh as small JPEGs without details such as location, and other websites cannot display them.

Passwords for locked files are used once, kept in memory only, and never saved or logged.

**Do not put `dedupelens web` on the internet.** It is made for one person, so every visitor would share the same history and uploads. The online version keeps visitors apart by giving each one a separate copy of the app, found through a random cookie that scripts cannot read. Signing in follows OpenID Connect with PKCE, and the signed answer is checked for who issued it, who it is for, its age, and which sign-in it belongs to. It cannot open folders or change files, and it limits storage per visitor and in total.

## Tests

```text
python -m pytest
```

There are 350 tests. The ones for the AI model use a stand-in, so they need no download. They cover crashes halfway through a cleanup, full disks, files edited after a scan, online visitors trying to reach each other's files, forged and reused sign-ins, files that never finish, links that try to escape the folder, and requests from other websites. A few run only on Windows or only where links are allowed.

To run them on Linux through Docker:

```text
docker build --target test .
```

## Known limits

- Near-duplicate matching reads `.txt`, `.md`, `.pdf`, `.docx`, `.doc`, `.csv` and `.tsv` files, up to 100 MB each and 200,000 table rows in total.
- Scanned PDFs are read only when you ask, because it is slow. The first 1,000 pages of each are read. Docker expects English text, and is slower than Windows. Linux and macOS need Tesseract and Poppler installed. A PDF that mixes typed and scanned pages is judged by its typed pages.
- Near-duplicate matching compares words, so it misses a document rewritten in different words. The optional AI model finds many of these, but also matches texts that disagree.
- The AI model is made for English, and reads about the first 3,000 words of a document.
- Similar photos can be `.jpg`, `.png`, `.webp`, `.gif`, `.bmp` or `.tif`, up to 89 megapixels. iPhone `.heic` files are not supported yet.
- Photos that were mirrored, turned on their side by an editor, or cropped a lot are usually missed. Colour is ignored, so recoloured versions match. Plain, one-colour images are left out.
- Hard links work only within one drive, and editing one linked name changes them all.
- "Freed so far" can be too high if a deleted file had other hard links.
- Scanning OneDrive files that are stored only online may download them.

## Built with

Python, FastAPI, SQLite, scikit-learn, RapidFuzz, Pillow, pypdf, msoffcrypto-tool, PyJWT, Windows OCR, Tesseract, ONNX Runtime (optional), plain HTML, CSS and JavaScript, pytest and Docker. The reasoning behind each choice is in the [project specification](docs/PROJECT_SPEC.md).

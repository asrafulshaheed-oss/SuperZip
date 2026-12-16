# SuperZip

**SuperZip** is a fast, parallel, cross-platform archive compressor and decompressor written in a single Python script: [`superzip.py`](superzip.py).

It is designed as a modern alternative to tools like WinRAR and 7-Zip, with a focus on:

- **Speed** — parallel compression and extraction across CPU cores.
- **Live progress** — percentage, files, bytes, speed, ETA, and the position of each input/archive when compressing or extracting several items.
- **Strong compression** — content-aware wide LZMA streams for fonts and HTML, solid packing of small files in path order, per-chunk codec racing (tuned LZMA2/XZ with optional per-architecture BCJ or DELTA pre-filters, bz2-9, zstd-13 on Python 3.14+, zlib-9/store), LPT scheduling, memory-budgeted dictionaries, and chunk/file deduplication.
- **Efficiency** — bounded memory use, atomic writes, and streaming-friendly handling of large files.
- **Simplicity** — only Python is required; **no external tools and no third-party packages**.
- **Cross-platform** — the Python core works on Linux, Windows, macOS, Android/Termux, and iOS; an optional `superzip` bash launcher is included for Linux and macOS.
- **Safety** — optional password encryption, path traversal protection, tamper detection, and lossless metadata restoration.
- **Nothing ignored** — hidden files and folders whose names start with `.` or `_` are compressed and extracted normally.

Individual inputs are stored as `<name>.superzip`. Combined archives use a `.zip` filename (for example `hello.zip`), but they use SuperZip's own **SZP1** format and are extracted with `superzip.py --unzip`.

**Benchmark at a glance** — 999 MiB mixed corpus (1,046,972,787 bytes, 21,748 files): v2.0.0 compresses it to **465.65 MB (2.25×)** in **15.28 s** and extracts in **3.4 s**. That is **3.42 MB smaller and ~1.9 s faster than v1.6.0** (469.07 MB / 17.20 s) and **21.17 MB smaller than v1.5.0** (486.82 MB / 12.90 s). Full results and methodology are in [Benchmarks](#benchmarks).

---

## Repository Layout

- **Root** — current **v2.0.0** (`superzip.py`, `superzip` launcher, `README.md`). Use this version.
- **`Backup/Faster_and_high_compression/`** — archived copy of **v2.0.0** (`superzip.py`, launcher, README).
- **`Backup/Faster_but_little_high_compression/`** — older **v1.5.0**: fast 2 MiB chunks, larger archives.
- **`Backup/Slower_but_little_bit_more_high_compression/`** — older **v1.6.0**: adaptive chunks up to 16 MiB, slower but smaller archives than v1.5.0.
- **`Extra/`** — original feature requests, bug notes, and task notes.
- **`progress/PROGRESS.md`** — development log with measurements, benchmark sweeps, and regression notes.
- **`Big_files/`** — placeholder for large local benchmark inputs (large ISO files are not committed).
- **`_work/`** — local benchmark/test harness and fixtures (not tracked in Git).

---

## Requirements

- Python 3 (standard library only).
- Core `superzip.py`: works on Linux, Windows, macOS, Android/Termux, and iOS Python where the platform permits subprocesses and symlinks.
- Optional `superzip` bash launcher: Linux and macOS (it finds Python 3, or offers to install it first). On Windows, run `python superzip.py ...` directly.
- No installation, `pip`, or external programs needed. Just run `superzip.py`.

---

## Quick Start

```bash
# Compress a file or a folder (asks whether to set a password)
python superzip.py file.txt
python superzip.py my_folder

# Compress immediately with a password (2–20 characters)
python superzip.py file.txt --pass secret

# Extract an archive
python superzip.py --unzip file.txt.superzip

# Extract a password-protected archive
python superzip.py --unzip file.txt.superzip --pass secret

# Combine multiple files/folders into one archive
python superzip.py file1.txt my_folder --combine backup --pass secret

# Put the result in a chosen directory
python superzip.py my_folder --location /path/to/output

# Remove originals after successful zipping / archives after successful unzipping
python superzip.py my_folder -rm
python superzip.py --unzip my_folder.superzip -rm

# Linux/macOS launcher: finds Python 3 (or offers to install it), then runs superzip.py
./superzip my_folder
./superzip --unzip my_folder.superzip
```

Use `--` before a path that starts with `-`.

---

## Command Syntax

```text
python superzip.py <file-or-folder> [--pass <password>] [-rm] [--location <dir>]
python superzip.py <path1> <path2> ... [--pass <password>] [-rm] [--location <dir>]
python superzip.py <path1> <path2> ... --combine [name] [--pass <password>] [-rm] [--location <dir>]
python superzip.py --unzip <archive> [<archive> ...] [--pass <password>] [-rm] [--location <dir>]
python superzip.py --help
python superzip.py --version
```

### Options

| Option | Description |
|---|---|
| `--pass <password>` | Use the given password (2 to 20 characters, any characters allowed) and start immediately without prompting. |
| `--pass=<password>` | Same as `--pass <password>`. |
| `--unzip` | Extract one or more archives. May be combined with `--pass`, `-rm`, and `--location`. |
| `--combine [name]` | Combine multiple inputs into one `.zip` archive. Without a name, uses automatic naming (`combine.zip`, `combine1.zip`, ...). |
| `--combine=<name>` | Same as `--combine <name>`. |
| `-rm` | Permanently remove original input(s) after successful zipping, or archive(s) after successful unzipping. |
| `--location <dir>` | Put final zip file(s) or unzipped files/folders into `<dir>`. Missing directories are created. |
| `--location=<dir>` | Same as `--location <dir>`. |
| `--help` | Show usage. |
| `--version` | Show version. |

---

## All Features

### 1. Compressing Any File or Folder

```bash
python superzip.py target
```

- Accepts any regular file or folder, at any size.
- Folders can contain files, empty folders, symlinks, and arbitrarily nested folders (no recursion-depth limit).
- **Hidden files and folders are always included.** Names beginning with `.` or `_` (for example `.env`, `.git`, `.hidden`, `_work`, `_secret`) are archived and restored like any other file; SuperZip never silently ignores them.
- Files are stored losslessly — content, folder structure, permission bits, modification times, and symlinks are preserved.
- Small files are packed together into solid chunks so LZMA sees cross-file context, while large files are split into parallel chunks; duplicate small/large content is deduplicated.
- Font and HTML inputs use wide (up to 26 MiB / 16 MiB) LZMA streams for stronger long-range matches, while other data uses 4 MiB chunks; wide chunks are scheduled first (longest-processing-time order) so they never form a slow tail.
- Compression runs in parallel and adapts its codec per chunk automatically.
- A single input `target` produces `target.superzip` (or `target` + `.superzip` when it has an extension, e.g. `photo.jpg` → `photo.jpg.superzip`).

#### Output Destination: CWD or `--location`

By default, **all final zip files and unzipped content go to the user's current working directory** — the directory where the command is run — regardless of where `superzip.py` or the input paths are located.

```bash
cd /some/workdir
python /path/to/superzip.py /other/place/notes.txt
# Creates /some/workdir/notes.txt.superzip
```

Use `--location` to choose one output directory instead:

```bash
python superzip.py /path/a/target.txt /other/dir/folder --location /path/to/output
```

- The destination directory is created automatically if it does not exist.
- An existing non-directory at the location is rejected with an error.
- Compression happens through a temporary file and an atomic replace, so a failed or interrupted compression does not leave a half-written archive and does not damage the original.
- Duplicate archive names for separate inputs from different folders are detected upfront and rejected safely; use `--combine` or rename one input if they share a basename.
- SuperZip refuses to write an archive over one of the selected input files.

### 2. Optional Password Protection

Passwords are optional. Every password can be **2 to 20 characters long**, with no complexity rules — letters, digits, symbols, spaces, and characters of any kind are allowed.

#### Interactive password prompt

Running compression without `--pass` asks:

```text
Wanna set password? (y/n): 
```

- Pressing Enter or typing `n` (default) compresses without a password.
- Typing `y` asks for the password:

```text
password: 
```

- If the password length is not 2–20, SuperZip prints `Password must be 2 to 20 characters.` and asks again.

#### CLI password

```bash
python superzip.py secret.txt --pass mypass
```

Starts immediately with no prompt.

#### Wrong password on extraction

When extracting a protected archive, if the supplied or typed password does not match, SuperZip prints exactly:

```text
Password doesn't match , try again or press ctrl + c to exit .
```

It then asks `password: ` again and keeps looping until the correct password is entered or the user presses Ctrl+C (which exits without extracting). This applies both to interactive password entry and to an incorrect `--pass` argument.

#### What encryption protects

With a password set:

- File contents are encrypted.
- The archive index — including file/folder names, structure, sizes, and chunk references — is compressed and then encrypted.
- Chunk digests and the index tag are keyed/authenticated, and the header has a verifier and MAC.
- A wrong password cannot decrypt the index or contents, and a tampered password-protected archive is rejected.

### 3. Multiple Inputs (From Any Directories)

You can compress several files and/or folders in one command, including paths from completely different directories, relative or absolute:

```bash
python superzip.py /path/a/file.txt ./local_folder /other/dir/report.pdf
```

For more than one unique input (without `--combine`), SuperZip first asks:

```text
Want to combine them? (y/n): 
```

Default is **no** (Enter or `n`).

- **`n` / Enter** — each input is compressed into its own archive in the output directory: `<basename>.superzip` for each input.
- **`y`** — the inputs are combined into one `.zip` archive (see below). SuperZip then asks `combine name: ` before the password rules.

SuperZip refuses overlapping selections where one selected folder contains another selected input.

### 4. Combining Inputs Into One Archive

You can combine multiple inputs either interactively (`y` above) or directly from the command line:

```bash
# Rule 2: automatic name
python superzip.py file1.txt folder2 --combine --pass secret

# Rule 1: chosen name
python superzip.py file1.txt folder2 --combine backup --pass secret
python superzip.py file1.txt folder2 --combine=backup.zip --pass secret
```

Combined archives are named with `.zip`, for example `backup.zip`. They contain selected files/folders at the top level of the combined archive.

When the command line does not include `--pass`, the password prompt follows the combine name rules.

#### Combine Rule 1 — User-Supplied Name

If you type a name at `combine name: ` or pass it after `--combine`:

| You enter | Resulting archive |
|---|---|
| `Hello` | `hello.zip` |
| `Hello.zip` | `hello.zip` |
| `Hello.txt` | `hello.txt.zip` |

Names are normalized to lowercase; `.zip` is kept if already present, otherwise `.zip` is appended.

If that archive **already exists in the output directory**:

```text
hello.zip already exist in same directory
give another name please
combine name: 
```

SuperZip loops and asks for another name until you give a non-existing name or press Enter for automatic naming. When a collision occurs via `--combine NAME`, you are prompted for a new name interactively in the same way.

#### Combine Rule 2 — Automatic Naming

Leave the combine name blank (just press Enter), or use `--combine` without a name:

- First available name: `combine.zip`
- If `combine.zip` exists: `combine1.zip`
- If `combine1.zip` exists: `combine2.zip`, and so on.

Auto-numbering checks the destination directory case-insensitively so it never overwrites an existing archive.

#### Combined Archive Extraction Folder

When extracting a **combined** archive, SuperZip creates a folder named after the combine name inside the destination and puts the archived files/folders inside it:

- `hello.zip` → `<destination>/hello/`
- `hello.txt.zip` → `<destination>/hello.txt/`
- Renamed archive `renamed.zip` → `<destination>/renamed/`
- Extensionless archive `archive` → `<destination>/archive_extracted/`

So combining `file1.txt` and `folder2` into `backup.zip` and extracting gives `backup/file1.txt` and `backup/folder2/...`.

If the folder already exists, extraction writes into it; unrelated existing files are kept.

> **Important:** Combined `.zip` files use SuperZip's SZP1 format, not the standard ZIP format. Extract them with `python superzip.py --unzip backup.zip` (standard zip tools cannot open them).

### 5. Unzipping

```bash
python superzip.py --unzip archive.superzip
python superzip.py --unzip archive1.superzip archive2.superzip
python superzip.py --unzip backup.zip
```

- **Unprotected archives** extract directly without any password prompt.
- **Protected archives** ask `password: ` unless `--pass` is supplied; `--pass` is tried first, and if wrong, the exact wrong-password message is printed and SuperZip prompts repeatedly until correct or Ctrl+C.
- **Uncombined archives** recreate their original top-level files/folders directly in the destination directory.
- **Combined archives** extract into a folder named after the combine name (see above).
- If the archive path you give does not exist as written, SuperZip also tries `<path>.superzip` and `<path>.zip`; for example `--unzip backup` finds `backup.zip` or `backup.superzip`.
- Duplicate paths in one command are deduplicated.

#### Multiple Archives With Mixed Passwords

You can select several archives at once, including a mix of protected and unprotected archives:

```bash
python superzip.py --unzip plain.superzip secret1.superzip secret2.superzip
```

SuperZip handles this in phases:

1. **Ask passwords first only for password-protected archives.**
   - Each protected archive gets up to two password attempts.
   - If `--pass` was given, it counts as that archive's first attempt; if wrong, you are prompted once more.
   - A wrong attempt prints the exact `Password doesn't match , try again or press ctrl + c to exit .` message.
   - If both attempts for a protected archive fail, it is deferred.
2. **Unprotected archives are extracted** without prompting. Successfully unlocked protected archives are extracted as well.
3. **Deferred protected archives are prompted again.** SuperZip prints:

   ```text
   Press ctrl + c to exit without unzipping the remaining password-protected archive(s).
   ```

   It then keeps asking `password: ` for each deferred archive until the correct password is entered or you press Ctrl+C. Pressing Ctrl+C exits with code 130 without extracting the remaining protected archives.

If you press Ctrl+C at any password prompt, extraction stops and no originals/archives are removed for incomplete steps.

#### Extraction Output Destination

Like compression, extraction defaults to the **current working directory**, not the archive's folder. To extract somewhere else:

```bash
python superzip.py --unzip /path/to/archive.superzip --location /path/to/destination
```

The destination directory is created if needed.

### 6. `-rm` — Remove Originals After Success

```bash
# Compression: remove originals after successful zipping
python superzip.py file.txt -rm
python superzip.py folder1 folder2 --combine backup --pass secret -rm

# Extraction: remove archive(s) after successful unzipping
python superzip.py --unzip archive.superzip -rm
python superzip.py --unzip a.superzip b.superzip --location /out -rm
```

- **During compression**, original file(s)/folder(s) are permanently deleted only after the archive is successfully written. Combined mode removes all selected inputs after the combined archive succeeds; separate mode removes each input after its archive succeeds.
- **During unzipping**, each archive is permanently deleted only after its own extraction succeeds. If extraction fails, the password is not provided, or you press Ctrl+C, the archive is preserved.
- Safety checks:
  - SuperZip refuses to use `-rm` if the output archive would end up inside a selected input folder (otherwise deleting the original folder would delete the new archive too).
  - With `-rm`, compression scans strictly: if a folder cannot be read, a file cannot be stat'ed, or an unsupported special file is present, the operation aborts before creating an archive and leaves originals untouched, so `-rm` never deletes data that could not be archived.
  - Removing read-only files/directories is handled safely, and symlinks are never followed when deleting.
  - Top-level symlink inputs are removed by unlinking the link itself, not its target.

### 7. Help, Version, Errors, and Exit Codes

- `--help` / `-h` prints usage.
- `--version` prints `superzip.py 2.0.0`.
- Errors are printed to stderr as `Error: ...` and return exit code `1`.
- Ctrl+C exits cleanly with code `130`; partial temp archives are removed and originals preserved.
- Unexpected failures are reported cleanly instead of dumping a raw traceback.

### 8. Live Progress for Large and Multiple Inputs

Compression and extraction report progress on **stderr** while they work, with the final success line on stdout. A terminal run redraws one line in place:

```text
[2/3] Compressing photos  47.3%  (1240/2600 files, 720.00 MiB/1.50 GiB, 84.20 MiB/s, ETA 00:10)
[1/2] Unzipping backup.zip  63.1%  (2210/3500 files, 1.24 GiB/1.97 GiB, 210.55 MiB/s, ETA 00:03)
```

- **Percentage** — bytes completed against total input (or total output for extraction); files completed/total are shown too.
- **Multiple inputs/archives** — the label includes `[current/total]`. For example, compressing three folders separately shows `[1/3] Compressing folder1`, `[2/3] ...`, and unzipping four archives shows `[3/4] Unzipping ...`.
- **Combined archives** show how many inputs are being combined (`Compressing 3 item(s) -> backup.zip`) plus file/byte progress.
- **Speed and ETA** — average throughput and estimated time remaining, so a multi-gigabyte operation on a slow USB/network drive does not look hung.
- **Compression percentage counts completed chunks**, not merely bytes read ahead, so it does not sit at 100% while compression is still running. Extraction counts bytes written.
- When stderr is redirected to a log or file, it prints plain milestone lines at 0%, 10%, 20%, … 100% instead of carriage-return redraws.
- Progress never pollutes the archive output or prompts; disable it with `SUPERZIP_PROGRESS=0` (for example in cron jobs).

```bash
SUPERZIP_PROGRESS=0 python superzip.py huge_folder
```

Ctrl+C stops cleanly: temporary archives are deleted, originals are preserved, and `-rm` cleanup does not run for the incomplete item.

### 9. Cross-Platform Behavior

- Pure Python standard library core; no OS-specific compressor, archive tool, or shell command is needed by `superzip.py`.
- Works on Linux, Windows, macOS, Android/Termux, and iOS Python where the platform permits subprocesses and symlinks.
- On Linux, Windows, and macOS, parallel compression uses a bounded `ThreadPoolExecutor` (no inter-process data copies); parallel extraction uses `ProcessPoolExecutor` when beneficial. On iOS or where pools are unavailable, SuperZip automatically runs inline.
- Paths, hidden names beginning with `.` or `_`, symlinks, permissions, and separators are handled with portable `os`/`os.path` APIs; extraction rejects Windows drive-like/unsafe names and reserved device names.
- Symlink creation on platforms where it is not permitted emits a warning and continues rather than failing the whole extraction.
- The optional `superzip` bash launcher is for Linux and macOS; Windows users run `python superzip.py ...` directly.

### 10. Bash Launcher (`superzip`) — Linux & macOS

`superzip` is a small executable bash launcher kept next to `superzip.py` in the project directory:

```bash
./superzip my_folder --pass secret
./superzip --unzip my_folder.superzip --pass secret
```

- **Python already installed:** the launcher checks `python3` (then `python` for a Python 3 interpreter) and immediately runs `python3 superzip.py <all your arguments...>`. It preserves your current working directory, so output/extraction still defaults to where you ran the command.
- **Python 3 missing:** it prints

  ```text
  Python 3 is not installed. Wanna install Python 3? (y/n): 
  ```

  - **Enter or `y` (default yes):** it detects your Linux package manager (`apt-get`, `dnf`, `yum`, `pacman`, `zypper`, `apk`, `xbps-install`, `eopkg`, `emerge`, `swupd`) or macOS package manager (Homebrew `brew` / MacPorts `port`), asks for your administrator password through the standard system tool (`sudo -v` or `doas true`; the launcher never reads or stores your password; root skips this step and Homebrew also validates admin rights without running the installer as root), installs Python 3, then starts SuperZip with your arguments.
  - **`n`:** it prints `Cancelled. Python 3 is required to run SuperZip.` and exits without changing anything.
  - Invalid answers ask again; pressing Enter accepts the default yes.
- `superzip.py` is expected to sit in the same directory as `superzip` (symlinked launchers are resolved too). To point somewhere else, either edit the commented `SUPERZIP_PY=` line at the top of the script or set an environment override:

  ```bash
  SUPERZIP_PY=/path/to/superzip.py ./superzip my_folder
  ```

- If `superzip.py` cannot be found, the launcher prints a clear error (including the expected path and `SUPERZIP_PY` hint) and exits with code `1`.

---

## Technical Details

### File Format: SZP1

SuperZip uses one custom, single-file container format named **SZP1**, identified by the 8-byte magic `SZP1\r\n\x1a\n`. All integers are little-endian.

Layout:

```text
MAGIC                     8 bytes  b"SZP1\r\n\x1a\n"
header_len                uint32   length of header JSON
header JSON               UTF-8/ASCII JSON
chunk data blobs          back-to-back (offsets/sizes recorded in index)
index blob                compressed JSON (encrypted if password set)
footer                    65 bytes
```

Footer format: `struct "<8sQQQB16s16s"` (65 bytes):

- `footer_magic` — `b"SZPEND1\n"` (8 bytes)
- `index_offset`, `index_stored_size`, `index_raw_size` (three `uint64`)
- `index_codec` (`uint8`: `0=store`, `1=zlib`, `2=lzma/XZ`)
- `index_nonce` (16 bytes; all zero when unencrypted)
- `index_tag` (16-byte BLAKE2b digest; keyed when encrypted)

Header JSON fields: format version, encryption flag, adaptive chunk size, and when encrypted the KDF parameters, password verifier, and header MAC.

The index JSON contains the chunk table and entry table:

- **Chunk table**: `[offset, stored_size, raw_size, codec, nonce_hex, digest_hex]` for each unique chunk.
- **Entry table**: path, type (`f` regular file, `d` directory, `l` symlink), permission bits, modification time in nanoseconds, file size plus data references, or symlink target.
  - New archives use index version `2`. Small files packed into a solid chunk store a span list `"r": [[chunk_index, offset, length], ...]`; larger files store direct chunk references `"c": [chunk_index, ...]`.
  - Legacy index version `1` archives (direct chunk references only) remain fully readable.
- Combined archives also set `"combined": 1`, which tells extraction to create the combine-name container folder.

The index itself is LZMA/XZ-compressed (or stored if compression does not help), optionally XOR-encrypted, and authenticated by the keyed tag.

### Parallelism and Memory Bounding

- **Compression workers**: `ThreadPoolExecutor` with up to `min(16, cpu_count - 1)` threads (minimum 2 CPUs needed to use a pool). Can be overridden with the `SUPERZIP_WORKERS` environment variable (1–64). Set `SUPERZIP_NO_MP=1` to force inline execution. On iOS pools are disabled; any pool creation failure falls back to inline compression with a warning.
- **Extraction workers**: large chunks (> 128 KiB both stored and raw) are prefetched and decompressed in parallel using a `ProcessPoolExecutor` with an initializer that opens the archive and holds keys once per worker. Small chunks are decoded inline.
- **Bounded memory**: compression limits in-flight raw bytes to `max(64 MiB, min(512 MiB, workers × widest_chunk × 2))` and caps pending futures at `2 × workers + 2`. LZMA dictionaries are budgeted in aggregate: `416 MiB / workers` (1 MiB granularity, clamped to `1–32 MiB`, so 26 MiB per worker at 16 workers); font chunks are `min(26 MiB, cap)`, HTML chunks `min(16 MiB, cap)`, and other chunks 4 MiB. Extraction bounds pending raw bytes and uses a bounded ready-chunk cache (`64 MiB`) for chunks referenced multiple times. Workers are cancelled and joined on error or interrupt.
- **Atomic outputs**: archives are written to a hidden `.<name>.tmp-<pid>-<random>` file in the destination and atomically replaced into place after fsync. Extracted files are written to hidden `.szp-tmp-...` files, metadata is applied, then they are atomically replaced; failed temp files are removed.
- **Exit cleanup**: partial archive temp files and worker pools are cleaned up on errors, `SuperZipError`, Ctrl+C, and other exceptions.

### Content-Aware Chunking, LPT Scheduling, Solid Packing, and Deduplication

- **Per-class chunk sizes:** font extensions (`.ttf`, `.otf`, `.ttc`, `.otc`, `.woff`, `.woff2`, `.pfb`, `.pfm`, `.pfa`, `.dfont`, `.fon`) use **26 MiB** streams, HTML (`.html`, `.htm`, `.xhtml`) uses **16 MiB**, and all other data uses **4 MiB**. The wide sizes are capped by the per-worker dictionary budget on machines with very high worker counts, and each chunk's LZMA dictionary covers the whole chunk. Wide streams give long-range matches across large font tables and HTML templates — on the mixed benchmark corpus they save ~21 MB versus v1.5's 2 MiB chunks — at the cost of slower per-byte LZMA; 4 MiB for other data keeps parallel granularity fine.
- **LPT scheduling:** long chunks are read and submitted first: wide direct files (largest first), then wide solid streams (fonts, then HTML), then narrow direct files (largest first), then narrow solid streams, flushing solid buffers between classes. Since 26 MiB font chunks take 10–15 s under full-core contention, submitting them first instead of behind dozens of narrow blocks removes a 4 s drain tail (measured wall time 16.1 s → 14.8 s on the mixed corpus).
- **Solid packing for small files:** small files of each class are packed in path order into shared contiguous solid chunks (class-specific sizes as above), so one LZMA stream sees many small files together instead of resetting its dictionary for each file. Each file entry then references byte spans inside one or more chunks (`"r"` span references in index v2). Large files are split into direct chunks (`"c"` references).
- **Chunk-level deduplication:** each unique direct chunk is identified by a **128-bit BLAKE2b digest**. Identical chunks are stored only once in the archive; file entries reference chunks by index, so duplicate content across or within large files is deduplicated.
- **File-level deduplication for small files:** solid-packed files are hashed with BLAKE2b; an identical later small file reuses the earlier file's span list instead of being added to the solid stream again.
- When encryption is enabled, hashes use a keyed BLAKE2b key (`id_key`) to avoid exposing plaintext content fingerprints; deduplication still works within that archive.
- Small individual chunks (≤ 128 KiB) are batched into groups (up to 1 MiB / 256 items) before being sent to workers to reduce IPC overhead.
- **Algorithmic complexity:** archive scanning/reading is linear in input bytes and file count (`O(total_bytes + entries)`, sorting only within each directory), compression is dominated by LZMA on parallel chunks (`O(total_bytes)` work split across workers), dedupe hashing is linear, and span extraction is linear in bytes written plus spans processed (`O(total_output + span_count)`), with ready-chunk caching avoiding repeated decompression of shared chunks.

### Codec Selection (v2.0.0: per-chunk sample racing + wide fast path)

No single codec wins everywhere (measured: bz2 beats LZMA by ~17% on structured JSON logs and is 4× faster there; delta+LZMA wins ~14% on real WAV; BCJ+LZMA wins ~3% on binaries; zstd is 3–6× faster than BT4 LZMA at near-equal size on easy chunks; LZMA wins on source/docs). So each unique chunk **races full-strength candidate configs on a small sample** and compresses the full chunk only with the predicted winner:

1. **Store probe (large chunks):** a spread-out sample (four 16 KiB windows across the chunk) and a contiguous 256 KiB middle segment are compressed with zstd-7 (or zlib-1). The chunk is stored raw only if *both* look incompressible (≥0.999) — spread sampling avoids misclassifying heterogeneous chunks (disk images, media containers) whose compressible region sits between contiguous windows.
2. **Sample race:** candidates are LZMA2 plain, LZMA2+BCJ, LZMA2+DELTA, bz2-9, zlib-9, and zstd-13, raced on a 64 KiB spread sample (chunks ≤192 KiB race on their full data). Racing costs ~2–6% of a chunk's compression time and measured oracle-equal choices on real corpora.
   - **LZMA2/XZ tuned config:** `lc=3`, `lp=0`, `pb=2`, `MODE_NORMAL`, `MF_BT4`, `nice_len=128` (see below), `depth=0` auto, `dict_size = min(chunk length, memory-budgeted cap)` (see Parallelism).
   - **BCJ pre-filter:** an executable header is sniffed in the chunk (ELF machine types EM_386/EM_X86_64/EM_ARM/EM_AARCH64/EM_PPC(64)/EM_IA_64/EM_SPARCV9, PE/COFF `MZ`+`PE` machine, or Mach-O magic+cputype) and the matching XZ BCJ filter (`FILTER_X86`/`FILTER_ARM`/`FILTER_POWERPC`/`FILTER_IA64`/`FILTER_SPARC`) is raced — the XZ stream records its filter chain, so decoding stays generic. For large direct files the header is sniffed once from the first chunk and passed as a hint to later chunks (which contain no header).
   - **DELTA pre-filter:** a C-speed stride screen (`frac_small(d)` = fraction of sample bytes whose XOR with the byte `d` places earlier is <16, via bigint shifts) detects PCM-like data (a clear stride peak, e.g. mono/stereo 16-bit audio → `dist` 2/4); the top screened stride is raced. This costs a ~2 ms screen on ordinary data and only wins when it truly helps.
   - **`nice_len=64` speed option:** when LZMA wins the race, `nice_len=64` (8–20% faster at +0.1–0.3% size on typical chunks) is raced on the sample against `nice_len=128` and used only when the sample predicts ≤0.3% loss.
   - **Wide fast path (v2.0.0):** chunks from the wide classes (fonts, HTML) are known to be LZMA-friendly, so after the LZMA pre-filter race they skip the bz2/zlib/zstd sample races and go straight to `nice_len=64` LZMA2; narrow chunks keep the full race. This saves ~0.4–0.9 s on the mixed corpus with negligible ratio change.
3. **Margins:** zstd-13 wins ties within 0.2% of the best sample (it is several times faster per core); bz2 must beat the LZMA sample by >1.5% (it decompresses slower); zlib-9 must beat LZMA by >1%. The winner's full output is kept only if smaller than the raw chunk, otherwise the chunk is stored. Any unexpected compressor failure falls back to plain LZMA2 → zlib-9 → store.
4. **Zstd portability:** zstd encoding uses Python 3.14+'s stdlib `compression.zstd` when present. Archives containing zstd chunks (codec 4) therefore need Python 3.14+ to extract; set `SUPERZIP_NO_ZSTD=1` to write archives that extract on older Pythons (bz2 chunks, codec 3, likewise need SuperZip ≥1.6.0 to read, and any Python with the stdlib `bz2` module at ≥1.6.0). Extracting a zstd/bz2 archive without the module fails with a clear error naming the requirement. All older archives (codecs 0–2, index v1/v2) remain readable by v1.6.0.
5. If encryption is enabled, the stored/compressed blob is XORed with a per-chunk keystream using a random 16-byte nonce.

This balances parallel speed with much stronger compression than per-file weak presets: solid sharing removes per-file overhead/dictionary resets, BT4 + long nice length gets closer to `-9e`-class ratios, BCJ helps executable code, delta helps PCM/audio, bz2 helps structured text logs, and zstd/store keep already-compressed data fast. Benchmarked deltas vs v1.5.0 are in Performance Notes.

### Password Cryptography

Passwords are optional; when enabled, all security primitives come from Python's standard `hashlib`/`hmac`:

1. **Key derivation**: a random 16-byte salt; default **scrypt** with `n=16384, r=8, p=1, dklen=32`. If scrypt is unavailable or fails, SuperZip falls back to **PBKDF2-HMAC-SHA256** with 250,000 iterations, 32-byte output. The actual algorithm and parameters are stored in the archive header and validated when reading (bounds-checked against unsafe values).
2. **Subkeys**: master key is expanded with keyed BLAKE2b under fixed labels into:
   - `enc_key` (stream encryption),
   - `auth_key` (password verifier, header MAC, index tag),
   - `id_key` (keyed chunk digests).
3. **Password verifier**: `BLAKE2b("szp-verify-v1", key=auth_key)` stored in header; constant-time comparison via `hmac.compare_digest`.
4. **Header authentication**: a sorted-JSON header MAC (excluding the MAC field) keyed with `auth_key`, checked after the verifier passes.
5. **Stream encryption**: contents are encrypted with a **SHAKE-256** keystream: `SHAKE256("szp-xor-v1" || enc_key || nonce)`, XORed against chunk blobs (16-byte random nonce per unique chunk) and the index blob (16-byte random index nonce). Encrypt-then-authenticate style chunk digests and index tag: index tag is keyed BLAKE2b of the stored encrypted index; chunk digest is a keyed digest of the decompressed raw chunk, checked during extraction.
6. **Unencrypted archives**: chunk digests and index tags are plain BLAKE2b-128/16-byte tags for corruption detection; footer magic/offsets/bounds and index consistency are validated on read.

Passwords are never written to the archive; only KDF parameters, verifier, and MACs are stored.

### Extraction Safety and Validation

Before touching the filesystem, SuperZip validates the index and all entries:

- Rejects unsupported/corrupt indexes (only index versions `1` and `2` are accepted), wrong chunk table shapes, out-of-range chunk offsets/sizes, chunks larger than `64 MiB` raw or stored, unknown codecs, invalid nonces/digests, invalid entry types, bad chunk/span references, span offsets or lengths outside their chunk, and mismatched file sizes.
- Path validation (`_validate_rel_path`) rejects:
  - empty paths, NUL bytes, leading `/` or `\\`, absolute paths,
  - `.` and `..` components and empty components,
  - overly long components,
  - on Windows: backslashes/colons (drive-like/UNC paths), trailing dots/spaces, control characters, and reserved device names (CON, PRN, AUX, NUL, COM1–9, LPT1–9, including suffixes).
- `_safe_target` refuses to extract through any existing symlink component in the destination; symlinks from the archive are created **last**, after all regular files and directories, so no file can be written through an extracted symlink.
- The archive file itself cannot be overwritten by an extracted entry.
- Combined container names are validated and fall back safely for unusual archive names.
- **Bounded decompression** checks exact expected size and rejects trailing/unconsumed stream data, preventing decompression bombs and exploiting declared-size mismatches (for zstd chunks the decompression window is additionally capped from the declared raw size via `window_log_max`).
- Each chunk's digest is recomputed after decoding/decryption; tampering with chunk data, index, footer, or header is detected and reported as an error.
- Repeated extraction into read-only directories temporarily adds owner rwx and restores directory modes in a `finally` block; directory metadata is restored deepest-first after files/symlinks so mtimes are not clobbered by child creation.
- Only regular files, directories, and symlinks are archived. Special files (FIFOs, sockets, devices) are skipped with a warning (or cause an abort when `-rm` is used so originals are never removed after an incomplete scan).

### Data Preservation

- File contents are stored byte-for-byte losslessly; repeated zip/unzip cycles do not alter file data.
- Stored metadata: file type, POSIX permission bits, modification time in nanoseconds (fallback compatible conversion), directory structure including empty directories, symlink targets, and symlink mtimes where the platform supports it.
- Not stored: ownership/UID/GID, ACLs, extended attributes, hardlink relationships (identical chunks are deduplicated by content, not by inode), sparse-file holes, or special device/FIFO/socket files.
- On Windows, POSIX mode bits and symlinks are subject to platform limitations; symlink creation failures emit a warning rather than aborting.

## Benchmarks

Benchmarks were measured on the development test machine with an AMD Ryzen 7 7700 (8 cores / 16 threads, 16 vCPUs) and Python 3.14.10, using real CLI runs on local NVMe (including interpreter startup and scrypt password KDF). All roundtrips below were verified byte-identically with metadata preserved.

### v2.0.0 benchmark — 1 GB mixed corpus (999 MiB / 1,046,972,787 bytes, 21,748 files)

The corpus mixes fonts (230 MB `.ttf` + 122 MB `.ttc`), HTML (190 MB across 10,772 files), video (197 MB `.mp4`), Python bytecode (55 MB `.pyc`), WebP/JPG/PNG images (~98 MB), `.so`/`.py`/`.pdf`/`.json`/`.a` and small files. Archive sizes are decimal MB; ratio = input / archive:

| Version | Archive size | Ratio | Compress time | Extract time |
|---|---|---|---|---|
| v1.5.0 (fast, 2 MiB chunks) | 486.82 MB | 2.15× | 12.90 s | 3.00 s |
| v1.6.0 (adaptive up to 16 MiB) | 469.07 MB | 2.23× | 17.20 s | 3.38 s |
| **v2.0.0 (26 MiB fonts / 16 MiB HTML / 4 MiB base, LPT, wide fast path)** | **465.65 MB** | **2.25×** | **15.28 s** (repeat 15.56 s) | **3.40 s** |

- v2.0.0 is **3.42 MB smaller and ~1.7–1.9 s faster than v1.6.0** (465.65 MB / 15.28 s vs 469.07 MB / 17.20 s), and **21.17 MB smaller than v1.5.0**.
- The settings are the best point on the frontier measured across configuration sweeps (fonts 20–32 MiB, base 2–4 MiB, wide fast path on/off): fonts 2 MiB gives 132.7 MB / 6.7 s in the 353.7 MB font microbenchmark, 16 MiB gives 119.2 MB / 9.8 s, 32 MiB gives 115.6 MB / 12.9 s; end-to-end, fonts 32 MiB reaches 463.2–463.6 MB but takes 16.8–17.2 s (no longer clearly faster than v1.6.0), while fonts 24 MiB gives 468.14 MB / 14.77 s. 26/16/4 is the best combined trade-off; 16 workers (all logical CPUs) beat 10/12/14 on every config.
- **Honest Pareto note (why <469 MB in <12.9 s is not reachable here):** the target was strictly better than *both* v1.5 and v1.6 on both axes — under 469.07 MB *and* under 12.90 s on this corpus. Reaching the v1.5 size class requires 16+ MiB LZMA dictionaries on the 352 MB font and 190 MB HTML streams, and full-strength LZMA over those chunks is memory-bandwidth-bound on 8 cores × 2 SMT: measured microbench font curves are 132.7 MB output at 2 MiB / 6.7 s, 119.2 MB at 16 MiB / 9.8 s, 115.6 MB at 32 MiB / 12.9 s, i.e. the ratio gain costs ~4 s over v1.5 before HTML and narrow chunks. zstd-19/LDM, bz2, zlib, BCJ/delta filters, dedupe, and 10–32 worker counts were all probed and none close the gap; strict Pareto is therefore physically out of reach with stdlib codecs on this corpus. v2.0.0 delivers the closest strictly-better-than-v1.6 point (faster *and* smaller than v1.6.0) and documents the remaining speed/ratio tradeoff honestly. Ratios and times vary with CPU/SMT/memory bandwidth and `SUPERZIP_WORKERS`.
- **Regression suite for v2.0.0:** full encrypted roundtrip of the 21,748-file corpus (contents, modes, mtimes, directories, symlinks all identical); 1,000 plain + 30 encrypted in-process zip/unzip cycles on a fixture with hidden/underscore names, symlinks, random data and custom metadata; all CLI paths (`--pass`, wrong password, `-rm` on compress/extract, `--location`, multi-input separate and `--combine`, interactive prompts, multi-archive extraction with mixed protected/unprotected archives, single file, top-level symlink, duplicate-chunk dedupe, empty dirs, `SUPERZIP_NO_ZSTD=1`, `SUPERZIP_NO_MP=1`, `SUPERZIP_WORKERS=1`); tamper/truncation/oversized-declaration/path-traversal/symlink-escape rejection; v1.5 and v1.6 archives read by v2.0.0; and v2.0.0 archives read by v1.6.0.

**Earlier benchmarks (v1.4/v1.5 compression core and v1.6 A/B):**

On the same machine, verified real CLI benchmarks with the v1.4.0 compression core (v1.5.0 keeps it and adds progress/live stats); all roundtrips were checked:

- **Python 3.14 library tree (123.95 MiB, 4,700 files)**
  - Compressed to **23.20 MiB** (ratio **5.34x**) in **2.12 s**; extract **0.55 s**.
  - Previous v1.3.0 baseline: 34.04 MiB in 3.58 s → faster and ~32% smaller.
- **`/usr/share/doc` tree (244.73 MiB, 14,058 files)**
  - Compressed to **38.05 MiB** (ratio **6.43x**) in **3.46 s**; extract **1.43 s**.
  - Previous v1.3.0 baseline: 62.24 MiB in 13.50 s → ~3.9x faster and ~39% smaller.
- **Lossless cycles:** 1,000 plain + 30 encrypted in-process zip/unzip pairs on a tree with hidden/underscore names, symlink, random data, and custom metadata finished with byte-identical contents, modes, and mtimes.
- **v1.6.0 A/B vs v1.5.0 (same machine, CLI, all roundtrips verified):**
  - Python 3.14 library (123.95 MiB): **23.20 → 23.06 MiB** in **2.14 s → 2.14 s** (extract 0.58 s → 0.58 s).
  - `/usr/share/doc` (244.73 MiB): **38.05 → 36.85 MiB** in **3.50 s → 3.75 s** (extract 1.46 s → 1.34 s).
  - Structured JSON log (64 MiB single file): **4.86 → 3.97 MiB** in **1.90 s → 0.74 s** (bz2 chunks; extract 0.25 s → 0.83 s).
  - PCM16 synthetic audio (64 MiB): **37.35 → 33.49 MiB** in **1.48 s → 1.79 s** (delta pre-filter; ratio-first trade on PCM-like data).
  - Long-range shifted repeats (40 MiB): **29.78 → 29.62 MiB** in **0.37 s → 0.28 s**.
  - Already-compressed/incompressible mix (256 MiB): **256 MiB → 256 MiB** in **0.59 s → 0.55 s** (store/zstd fast path; no regression).
  - Highly repetitive tree (268.6 MiB of repeated pattern files): **0.009 MiB (v1.5) vs 0.044 MiB (v1.6)** — both >6000× via deduplication; the 36 KiB absolute difference is larger solid chunks compressing the same pattern independently.
- **Compression limits (honest note):** lossless compression depends on redundancy, not on how many times a file is compressed. Incompressible/random/encrypted media cannot shrink below its information content (SuperZip stores such chunks with ratio ~1.0x); no lossless algorithm can guarantee turning arbitrary 1 GB into 5 MB. Highly repetitive or structured data can shrink enormously — SuperZip's solid packing, strong LZMA2, BCJ, and deduplication push typical source/doc trees to ~5–7x and repetitive data much further. When an input of at least 16 MiB finishes within 2% of its original size, SuperZip prints a short note that the data appears already compressed/incompressible, so a ~1.0x result is not mistaken for a bug.
- **Real already-compressed example:** a 6.00 GiB Omarchy 4.6.0 x86 live ISO (6,438,563,840 bytes; tested locally from `Big_files/`, not committed to the repository); SuperZip produced **5.96 GiB** (6,401,094,632 bytes, ratio **1.01x**) in **11.52 s** on local NVMe, and extraction restored the ISO **byte-identically** in **4.34 s**. Inspection shows it is overwhelmingly zstd-compressed SquashFS images and zstd layers: `omarchy-root.sfs` is 4.06 GB, `airootfs.sfs` 1.56 GB, plus `omarchy-try-nvidia-open.sfs`, try/root images, initramfs, kernels, and `.tar.zst` layers. A full independent zlib probe over every 2 MiB chunk found only **31.6 MiB (0.5%)** removable, matching the result. That is the entropy floor for generic outer compression; a byte-identical ISO cannot be reduced to a few MB unless the inner SquashFS/zstd streams are decoded and rebuilt, which is format-specific, changes the ISO, and is not something a general lossless archiver can do. On a slow USB/Ventoy drive the 6 GiB read plus ~6 GiB write dominates (the reported ~1156 s is I/O-bound, not a compression hang); progress/ETA now makes this visible.

Results vary with CPU cores, storage speed, data compressibility, and worker settings. Parallelism is automatically reduced for small inputs (inline mode for totals up to 1 MiB) to avoid process startup overhead.

## Technology Stack

- Single-file Python 3 script (~3,100 lines), standard library only:
  `collections`, `concurrent.futures`, `getpass`, `hashlib`, `hmac`, `json`, `lzma`, `os`, `secrets`, `stat`, `struct`, `sys`, `time`, `zlib`, `bz2` (optional stdlib module), and `compression.zstd` (Python 3.14+ stdlib, optional — see Codec Selection for the `SUPERZIP_NO_ZSTD=1` portability switch).
- No external binaries, no native extensions, no network access.
- Modular internal sections: utilities, crypto helpers, compression workers/codec selection, iterative input scanning, parallel archive creation, archive metadata/index parsing, parallel extraction/path safety, multi-archive password orchestration, CLI parsing and interactive prompts.

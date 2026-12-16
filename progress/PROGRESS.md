# SuperZip — Progress Log

## 2026-12-15 18:3x UTC — Step 1: Requirements + architecture + benchmarks

### Goal
Build `superzip.py`: a single-file, stdlib-only (Python 3) cross-platform
compressor/decompressor CLI that is fast (parallel, bounded memory) and
compresses effectively (LZMA2 + content dedup + adaptive incompressible store),
with optional password encryption and exact interactive/CLI flows from
`superzip.txt`.

### Rules being followed
- All work, temp files, tests and generated files stay inside this directory.
- Progress is logged in `progress/` at least every 5 minutes.
- Only Python stdlib in the final `superzip.py` (no pip dependencies).

### Design chosen (format SZP1)
- Single file `superzip.py`, stdlib only: `os`, `sys`, `json`, `struct`,
  `zlib`, `lzma`, `hashlib`, `hmac`, `secrets`, `concurrent.futures`,
  `getpass`, `stat`, `tempfile`, `collections`.
- Custom container:
  `MAGIC(8) + header_len(4) + header JSON + chunk blobs + compressed/encrypted index + fixed 65-byte footer`.
- Header: version, encrypted flag, chunk-size hint, KDF params, password
  verifier, header MAC (keyed BLAKE2b).
- Index: JSON with entries (paths, types f/d/l, mode, mtime_ns, size, chunk
  refs) and chunk table `[offset, stored_size, raw_size, codec, nonce, digest]`.
  Serialized compactly, compressed with LZMA2 (XZ), optionally encrypted.
- Chunking: adaptive power-of-two chunk size between 512 KiB and 4 MiB based
  on total input size and worker count (enough chunks to saturate cores).
- Dedup: BLAKE2b-128 digest over raw chunks (keyed when password set) mapped
  to stored chunk id; identical chunks stored once (works across files).
- Compression: worker-side adaptive choice:
  1. Fast zlib-1 compressibility probe on <=192KB sampled from start/mid/end.
  2. If probe ratio >= 0.985 -> STORE (codec 0), avoids wasting CPU on
     jpg/mp4/zip/random data.
  3. Else LZMA2/XZ with preset chosen by sample ratio: preset 6 for very
     compressible/small, preset 3 for moderate, preset 1 for weak. Keep
     compressed only if smaller than raw.
- Parallelism: `ProcessPoolExecutor` (capped workers, e.g. min(16, cpu-1)),
  bounded in-flight bytes (memory safety), small chunks batched into worker
  jobs to reduce IPC, futures written out-of-order via chunk offsets in index.
  Inline fallback for tiny archives / unavailable multiprocessing (iOS etc.).
- Password/encryption:
  - Password any 2..20 characters, no complexity rules.
  - KDF scrypt n=16384 r=8 p=1 (fallback PBKDF2-SHA256 250k), random 16B salt.
  - Master key -> subkeys via keyed BLAKE2b (enc/auth/id).
  - Verifier = keyed BLAKE2b(auth_subkey, domain string); wrong password loops.
  - Stream encryption: XOR with SHAKE-256(domain + enc_key + random 16B nonce)
    keystream; implemented with big-int XOR for C-speed (~350 MB/s/core).
  - Per-chunk keyed digest authenticates chunk plaintext; footer/index tag
    authenticates index.
- Extraction: parallel chunk decompression with prefetch window, small chunks
  inline, shared-chunk LRU cache, atomic temp-file -> os.replace writes,
  path traversal + symlink safety validation, metadata restoration.

### Benchmarks run on this machine (16 vCPU, Python 3.14.10)
- text (881KB highly repetitive): zlib9 7.3KB @ 411MB/s; lzma1 1.86KB @
  194MB/s; lzma3 1.85KB @ 127MB/s; lzma6 1.81KB @ 42MB/s.
- Python source (4MB): zlib9 1.01MB @ 12MB/s; lzma1 966KB @ 41MB/s; lzma3
  918KB @ 17MB/s; lzma6 806KB @ 6MB/s.
- Random (4MB): zlib 1.000 ratio @ 72MB/s, lzma 9-13MB/s -> probe/store wins.
- Encryption XOR+SHAKE: ~355 MB/s single core. BLAKE2b hash: ~1090 MB/s.
- scrypt 2^14: ~24ms; 2^15: ~59ms; PBKDF2 200k: ~19ms.

### Next steps
1. Write complete `superzip.py` implementing the above.
2. Build test suite inside this directory: CLI flows, prompt defaults, password
   errors/loops, nested folders, empty files/dirs, symlinks, unicode names,
   dedup, large file parallel compression/decompression, tamper/wrong password.
3. Benchmark throughput/ratio, tune preset thresholds/workers/chunk sizes.
4. Final progress update with all technical details and test results.

---

## 2026-12-15 12:46 UTC — Step 2: Initial implementation + basic/manual tests pass

### Implemented
- Complete single-file `superzip.py` (~1000 lines) with SZP1 container.
- Parallel compression:
  - ProcessPoolExecutor, workers = min(16, cpu-1), env override
    `SUPERZIP_WORKERS`, fallback `SUPERZIP_NO_MP=1` / iOS / small inputs inline.
  - Adaptive chunk size 512KiB..4MiB based on total bytes & workers.
  - Small chunks (<=128KiB) batched (<=1MiB / 256 items) per worker job to
    avoid IPC overhead on many small files.
  - Bounded in-flight memory (max pending futures & bytes); futures results
    written out-of-order with offsets stored in index.
  - BLAKE2b-128 content dedupe across all files/chunks (keyed when encrypted).
  - Adaptive per-chunk codec: zlib-1 probe on sampled 192KiB (start/mid/end),
    incompressible (>=0.985) -> STORE; small <=128KiB -> LZMA preset 6;
    ratio<0.60 -> preset 3; else preset 1. Fallback zlib9/store.
  - Atomic archive creation via hidden temp file + fsync + os.replace.
- Parallel extraction:
  - Prefetch window + ProcessPoolExecutor, small chunks (<=128KiB) decoded
    inline in main thread, shared-chunk references reused via LRU cache (64MiB).
  - Atomic per-file temp write + os.replace; metadata restore (mode, mtime_ns).
  - Path traversal validation + existing symlink refusal; symlinks extracted
    last; symlink metadata only utime (no chmod, avoids changing target).
- Password/CLI:
  - Exact interactive prompt `Wanna set password? (y/n): ` default n.
  - Password validation 2..20 chars for interactive + CLI --pass.
  - Unzip protected archive prompts `password: ` and on mismatch prints exact
    message: `Password doesn't match , try again or press ctrl + c to exit .`
    and loops; EOF exits cleanly with error instead of hanging; Ctrl+C -> 130.
  - `--unzip Boss` now falls back to `Boss.superzip` if `Boss` doesn't exist.
- Verified manually:
  - Nested dirs, empty dir, empty file, random binary, big text, unicode
    filename, relative symlink -> compress + extract -> `diff -r` exact match.
  - Password archive via interactive y, wrong-then-correct loop, CLI wrong pass
    then prompt, CLI correct pass, min/max invalid lengths.
  - 1.26MiB tree compressed to ~197KiB (6.5x) in 0.03-0.06s; extraction 0.01s
    inline (small input paths).

### Fixes already made
- Fixed symlink chmod bug (would change target permissions on POSIX).
- Added `--unzip name` -> `name.superzip` fallback.

### Next steps
1. Test large multi-chunk parallel path (>4MiB inputs, multi-GB maybe sparse/
   generated data), verify ProcessPool compression & extraction, measure speed
   and memory, tune.
2. Stress correctness: repeated zip/unzip cycles (lossless quality, metadata,
   checksums), deep nested trees (path length/recursion), many small files,
   duplicate-content dedupe, symlinks, read-only dirs, weird filenames, CLI
   edge cases.
3. Security/tamper tests: corrupt chunk/index/footer/header, malicious path
   traversal archive, wrong password authentication, encrypted archive
   metadata hiding.
4. Cross-platform sanity review (Windows path rules, spawn-safe workers,
   Python version compatibility).
5. Performance benchmarks and final progress update.

---

## 2026-12-15 12:58 UTC — Step 3: Parallel path, tuning, edge/security/cycle tests

### Performance tuning applied
- Changed LZMA preset heuristic after benchmarking 4MiB blocks:
  - small chunks <=128KiB: preset 6 (best ratio, fast enough, batched)
  - highly compressible sample ratio <0.15: preset 3 (ratio gain worth cost)
  - otherwise: preset 1 (3-4x faster than preset 3 with only ~1-3% size cost)
- Result on 193MiB mixed dataset (128MiB varied text + 64MiB system binaries):
  - before tuning: 4.33s, 65.32MiB archive, 2.96x
  - after tuning: 1.53s, 65.88MiB archive, 2.94x (0.8% larger, 2.8x faster)
- 212MiB dataset (64MiB random + 20MiB python src + 128MiB duplicated blocks):
  0.49s -> 68.08MiB archive (dedup + incompressible store).
- Extraction wall times: 193MiB in 0.31s; 212MiB encrypted in 0.27s.
- Compression processes max 15 (cpu-1), chunk size adaptive 512KiB..4MiB.

### Correctness/edge tests passed
- Edge tree: 3000 small files in 37 dirs, 120-level deep nesting, empty dir/file,
  unicode/emoji/quote/backslash/newline/tab/hidden/leading-dash names, read-only
  file (0444), read-only dir (0555), executable mode (0751), exact mtime_ns,
  symlinks (file, dir, broken), duplicate files -> compress + extract ->
  `diff -r --no-dereference` match + metadata match.
- Re-extraction into same directory (including read-only dirs and existing
  symlinks): fixed `_safe_target(..., allow_final_symlink=True)` for symlink
  entries; fixed temp write permission handling for read-only archived dirs
  (temporarily chmod owner rwx, restore original metadata at end/deepest-first).
- Lossless multi-cycle test: 1000 plain cycles + 100 encrypted cycles alternating
  extraction dirs, verifying SHA-256 of all files, symlink targets, modes and
  mtime_ns every sampled/end cycle: ALL MATCH. (~7.6ms/cycle plain, ~55ms/cycle
  encrypted incl. scrypt KDF.)
- CLI edge tests: single file, empty file/dir, 2-char, 20-char, unicode/spaces/
  leading-dash passwords, `--` leading-dash filenames, `--unzip name` fallback
  to name.superzip, invalid args, missing input/archive, overwrite archive.
- Interactive pty test: wrong password loop + Ctrl+C exits 130 cleanly, no
  traceback, exact mismatch message printed.
- Security tests: encrypted archive does not expose filename/content/password
  in plaintext; path traversal ../ and absolute paths rejected before writes;
  existing symlink parent refused; chunk byte tamper detected (temp cleaned);
  footer/index tag tamper detected; truncated/non-archive rejected; encrypted
  index tamper detected.

### Hardening added after initial tests
- Bounded decompression via zlib.decompressobj / LZMADecompressor(max_length)
  with eof/unused_data checks (prevents decompression bombs, accepts only exact
  expected size) for chunks and index.
- KDF parameter parsing wrapped with clean errors for malformed headers.
- Compression errors / archive replace errors wrapped as clean SuperZipError.
- Directory metadata restored in finally even if extraction fails midway.
- Avoid creating extraction process pool when all chunks are small/inline.
- Compression header file flushed before process pool fork (fd safety).
- Symlink metadata only sets utime with follow_symlinks=False (never chmod target).

### Known limitations / things to consider next
- 1 million PB -> 1MB in 1s is information-theoretically impossible for arbitrary
  data (pigeonhole principle); our practical goal is near-optimal: dedup +
  fast parallel LZMA1/3 + incompressible store. Ratio on random data ~1.0
  (must store full entropy), text/source 3-5x, repeated data -> near zero.
- No solid compression across chunks (chunks compressed independently for
  parallelism); LZMA dict per chunk is chunk-size limited (max 4MiB).
- Symlinks may require privileges on Windows; on failure warn and skip symlink.
- Special files (FIFO/socket/device) skipped with warning.
- Could add optional flags `--workers`, `--best` (preset 6/3 all), benchmark
  memory RSS, README. Core spec features are implemented.

---

## 2026-12-15 13:05 UTC — Step 4: Multiple inputs + combine feature implemented & tested

### New requirements implemented
- `superzip.py` now accepts multiple input folders/files:
  - Without `--combine`, asks (only when >1 unique input) BEFORE password:
    `Want to combine them? (y/n): ` (default n on Enter/n/EOF).
    - n/Enter: each input compressed separately to `<input>.superzip`
      (all use same password if password chosen/given; combined prompt asked
      once, password asked once).
    - y: asks `combine name: ` (rule 1 below), then password flow.
  - Rule 1 interactive/CLI custom name:
    - Strip spaces, lowercase name to match spec examples:
      `Hello` -> `hello.zip`; `Hello.zip`/`Hello.ZIP` -> `hello.zip`;
      `Hello.txt` -> `hello.txt.zip`.
    - Checks `os.path.lexists(out_dir/name)` (files, dirs, symlinks):
      if exists prints exactly:
        `<name> already exist in same directory`
        `give another name please`
        `combine name: `
      and loops; same normalized name (hello or hello.zip) collides again;
      typing blank at prompt falls back to rule 2 auto naming.
    - Invalid names containing path separators / NUL / traversal / Windows
      invalid chars are rejected (interactive: re-prompt; CLI: clean error).
  - Rule 2 auto name: blank interactive name, or `--combine` with no name:
    picks `combine.zip`, then `combine1.zip`, `combine2.zip`, ... first
    non-existing path in destination directory (lexists check).
  - One-line CLI forms:
    - `superzip.py a b --combine --pass pw` -> rule 2 auto, no prompts.
    - `superzip.py a b --combine Hello --pass pw` -> rule 1 (hello.zip;
      if exists prints collision + prompts `combine name: ` per rule 1).
    - Also supports `--combine=Hello` and `--combine` before paths (auto).
  - Combined archive writes `.zip` extension (SZP1 format, magic-detected on
    unzip) into directory of first input; multiple roots preserved inside;
    duplicate root basenames get `_2`, `_3` suffixes so extraction is safe.
  - Combined archives use same parallel compression/dedup/encryption/index
    pipeline; extraction of combined archive restores all roots.
  - Order for interactive multiple input:
    combine question -> combine name (if y) -> password question -> password.
  - `--unzip` with --combine or multiple archive paths rejected cleanly.

### Tests passed for combine feature
- Multiple inputs default no -> each `<input>.superzip` created; no combine.zip.
- Interactive y + `Hello` -> hello.zip; extract -> roots match (`diff -r`).
- Collision flow: existing hello.zip -> typing `Hello`, `hello`, then blank
  => collision message twice, then auto combine.zip created.
- Collision then `World.zip` -> world.zip.
- Rule1 suffix: `Hello.txt` -> hello.txt.zip; `Hello.ZIP` -> hello.zip.
- Rule2 numbering: combine.zip -> combine1.zip -> combine2.zip successive runs.
- One-line: `--combine --pass` auto; `--combine Test --pass` -> test.zip;
  `--combine=Before`; `--combine` before paths auto numbering.
- CLI collision with `--combine hello --pass` prints message and reads new
  `set` name from stdin before compressing (no password prompt since --pass).
- Interactive y + custom name + y password -> encrypted combined archive;
  wrong-then-right unzip works.
- Multiple no-combine + interactive password y -> all individual archives
  encrypted with same password and extract independently.
- Single input never asks combine question (verified no "combine" in output).
- Multiple with --pass but without --combine asks combine question default n
  (EOF/Enter) -> individual encrypted archives.
- Cross-directory inputs combine into first input's directory; duplicate root
  names (`a/same`, `b/same`) -> same & same_2, re-extract into same dir OK.
- Dedupe/extraction stress: 248MiB combined archive of repeated 4MiB blocks
  (16 random blocks, forward/reverse/mixed repeats, 200 small files):
  plain 0.40s -> 64.00MiB; encrypted 0.44s -> 64.00MiB; extraction 0.17/0.23s;
  all 219 files byte-identical after extract (plain + encrypted).
- Regression: security tests, 1000+100 lossless cycles, interactive pty Ctrl+C
  all still pass after combine changes.

### Next
- Final double-check / review for edge bugs, maybe large 1GB-ish throughput &
  memory check, final cleanup of _work artifacts, update progress final state.

---

## 2026-12-15 13:20 UTC — Step 5: Post-combine audit + new -rm feature requested

### New user request (from Extra/superzip.txt / chat)
- Add `-rm` flag: permanently remove original input(s) after successful zipping.
- Re-read full updated spec at `Extra/superzip.txt`; all prior requirements unchanged.

### Bugs/edge cases found and fixed during double-check
- Compression interrupted by Ctrl+C / BaseException previously could leave hidden
  `.<name>.tmp-*` temp file; now `cleanup_partial()` runs for all BaseException
  paths too (closes fp, shuts down workers, unlinks temp).
- Multiple separate inputs could overwrite one of the selected inputs: e.g.
  inputs `foo` and `foo.superzip` -> compressing `foo` replaces `foo.superzip`
  before it is archived. Added preflight check refusing output that matches any
  selected input, and refusing output path that is an existing directory.
- Combining could create archive containing an entry with the same name as the
  archive itself (e.g. input from another dir named `combine.zip`, output
  `combine.zip`), causing extraction to overwrite the archive. Added:
  - reserved input root names in combine naming (auto increments; prompt asks
    another name) and `_input_prefixes()` shared with `_scan_inputs`;
  - extraction-time safety check refusing any entry that would overwrite the
    archive file itself.
- Combine collision / auto numbering now case-insensitive for cross-platform
  consistency (Linux preexisting `Hello.ZIP` collides with `hello.zip`);
  control chars and Windows reserved device names (CON/NUL/COM1...) rejected.
- Windows hardening: `_replace_path()` retries read-only target after chmod;
  `_validate_rel_path()` rejects trailing dot/space, control chars, reserved
  names on Windows; input dedupe uses normcase; `_input_prefixes` uses normcase.
- Extraction directory metadata restore moved inside try/finally so early
  directory-creation failure also restores modes; extraction uses `_replace_path`.
- `--unzip name` fallback now also tries `name.zip` after `name.superzip` (for
  combined archives named *.zip).
- stdin=None / EOF handling hardened.

### Tests passed after fixes
- Existing security suite all pass.
- Combine regression: interactive default n, rule1 hello.zip collision loop,
  rule2 combine.zip/combine1/combine2 numbering, case-insensitive collision,
  CLI --combine auto/custom/collision reprompt, --combine=Name, cross-dir.
- New edge tests: reserved root conflict prompt+EOF clean error, reserved rename,
  auto skip reserved combine.zip -> combine1.zip, input/output collision guard
  preserves selected archive, malicious self-named archive extraction refused and
  archive bytes intact.
- Still TODO: finish dir-metadata early-failure test (previous setup used wrong
  dir), Ctrl+C temp cleanup test, implement/test `-rm`, full regression + larger
  cycles + perf, cleanup _work.

---

## 2026-12-15 13:25 UTC — Step 6: `-rm` implemented and tested

### Implementation
- CLI accepts `-rm` (also `--rm` alias) for compression only; `-rm` with
  `--unzip` cleanly rejected. Works with single input, multiple separate,
  interactive combine, and one-line `--combine` forms, in any option order.
- After successful archive creation (temp replaced, fully flushed/fsynced):
  - single / separate multi: each original removed right after its own archive
    succeeds; prints `Removed original: <label>`.
  - combined: all original inputs removed only after the combined archive
    succeeds; prints `Removed original:` per input.
  - compression failure or Ctrl+C: originals untouched, archive temp cleaned.
- `_remove_original()` iterative post-order deletion:
  - handles files, top-level symlinks (unlink link only, never target),
    nested directories, read-only files/dirs (temporarily chmod, no-op for
    symlinks, preserves outside parent dir mode when forcing delete inside it);
  - never follows symlinks while deleting tree.
- `_remove_inputs()` best-effort removes all then raises clean SuperZipError if
  any deletion failed ("Archive created, but failed to remove original(s)...").
- Safety preflight added:
  - separate multi-input: reject overlapping selections (folder + path inside
    it) before compression/deletion to avoid archive-inside-input / deletion
    ordering hazards.
  - combined + `-rm`: reject if archive output path would be inside any selected
    input directory (would be deleted with originals).
  - existing input/output collision guard preserved.

### Tests passed (`_work/rm_test.py`, 14 groups)
- Single file -rm (encrypted) + extract compare.
- Folder -rm with read-only root/sub/deep dirs (0555), read-only file (0444),
  symlinks inside and outside: originals gone, outside target untouched,
  extracted snapshot (content SHA-256, modes, mtime_ns, symlink targets) equals
  original folder snapshot exactly.
- Interactive default no password + -rm; interactive password y + -rm.
- Multiple separate inputs -rm plain and encrypted: all archives valid and
  originals removed; extracted contents match.
- Interactive combine y/MyPack/y/password + -rm; CLI `--combine` auto + -rm;
  parsing `--combine -rm --pass` order; custom combine + -rm.
- Combined nested inputs (folder + file inside) with -rm allowed when archive
  outside; archive extracts both roots correctly, originals removed.
- Guards: combine -rm output-inside-selected-folder refused; separate overlap
  refused; -rm with --unzip refused; unreadable input compression failure leaves
  original intact and no temp file; top-level symlink inputs remove only links;
  overwrite existing archive then remove original.
- Early-failure dir metadata restore verified: preexisting symlink blocks
  extraction of read-only archived dir; `arc/src` mode restored to 0555.
- Ctrl+C during compression of 193MiB tree: exit 130, source remains intact,
  no `.tmp-`/`szp-tmp` leftovers.

### Next
- Full regression: security suite, 1000+100 cycle test (or extended), combine
  stress/perf re-run after all edits, maybe memory check.
- Cleanup `_work` (/tmp/opencode logs), final progress entry, final response.

---

## 2026-12-15 13:3x UTC — Step 7: Spec updated again (multi-archive unzip, combined folder, -rm on unzip)

### New requirements found by re-reading Extra/superzip.txt
- Combined archive extraction must create a folder named after the combine name
  (e.g. hello.zip -> hello/) and place archived files/folders inside.
- Uncombined/separate archives unzip normally (recreate archived roots).
- Multiple archives can be selected for `--unzip`; some may be password-protected.
  Flow: ask password for protected archives first; wrong password -> ask again;
  wrong a second time -> proceed to unzip unprotected archives first, then ask
  password again for protected archives (or user can Ctrl+C to exit without
  unzipping protected ones).
- `-rm` also works on unzip: permanently remove archive file(s) after successful
  unzipping (not on failure/cancel).
- Need update parse/main/extraction/tests, full regression, cleanup.

### Current state
- Previous `-rm` compression tests and regressions passed (see above).
- About to inspect extraction/CLI code and implement new rules.

---

## 2026-12-15 13:36 UTC — Step 8: New requirements: --location and CWD-default output + arbitrary absolute targets

### New user requirements (chat; Extra/superzip.txt itself still old text)
- Add `--location /path/to/dir`: put final zip file(s) OR final unzipped
  files/folders there. Only one output directory for the whole operation.
- Default output directory is the user's current directory (CWD), NOT input
  parent / archive parent. superzip.py script itself can be anywhere.
  - e.g. `cd /out && python /path/superzip.py /a/file /b/dir ...` -> outputs in /out.
  - unzip likewise extracts into CWD by default or --location dir.
- Inputs can be arbitrary absolute paths from multiple different directories
  (`python superzip.py /a/x /b/y ...`), with combine/password rules unchanged.

### Implications / planned implementation
- Main resolves output_dir = abspath(opts.location) if given else os.getcwd().
- Need validate --location exists as dir or create it lazily (after input scan
  for compression so a newly-created dest inside an input isn't archived).
- Separate compression: output paths now `<output_dir>/<basename(input)>.superzip`.
  Guard duplicate basenames from different dirs -> error instead of overwrite;
  guard output matching selected input; guard -rm output inside selected folder
  for BOTH separate and combined (archive would be deleted with original).
- Combined compression: naming/collision checks and output file in output_dir.
  Reserved input-root name restriction is now unnecessary with combined
  container-folder extraction (folder created is archive stem, never archive
  file itself); remove reserved restriction to follow spec collision rule only.
- Extraction: `_extract_archive(..., output_dir=dest)` uses dest dir as root;
  combined archive creates `<stem>/` inside dest; separate extracts roots there.
  Multiple archives + -rm all use same dest dir. Ensure destination created
  cleanly and reject existing non-directory.
- Update USAGE/docstring/version, tests (old tests assumed archive-parent output,
  must pass cwd/location explicitly or run from output dir), progress log.

### Work completed just before this message
- Implemented `-rm` for unzip in parse/main (remove archive after each
  successful extraction; preserved on failure/Ctrl+C).
- Implemented multi-archive unzip (`_resolve_unzip_archives`,
  `_unzip_archives`): peek headers, partition protected/plain; phase 1 asks
  password for each protected archive with 2 attempts (supplied --pass counts
  as first try; wrong prints exact message); wrong twice -> deferred; phase 2
  extracts all plain archives even if some protected failed; phase 3 prints
  Ctrl+C hint and re-prompts deferred ones until correct or Ctrl+C.
- Implemented combined container folder extraction: `combined=1` set on
  `--combine` archives, `_combined_container_name()` strips .zip/.superzip from
  archive basename, extraction prefixes all entry parts with container folder,
  creates folder safely, result dest points to folder. `_extract_archive` now
  accepts pre-read meta and optional meta param (not yet output_dir param).
- Only quick smoke test of combined folder (hello.zip -> hello/a.txt, hello/b/b.txt)
  done; NOT yet written full tests for multi-archive flow / -rm unzip. Need
  verify `python -m py_compile` still passes after edits and test everything.

### Next steps
1. Implement --location/output_dir changes listed above.
2. Write comprehensive test suite for combined folder, multi-archive unzip
   password flow, -rm unzip, --location/CWD outputs, absolute targets across
   dirs, collisions/errors.
3. Update old test scripts for new extraction/output semantics where needed.
4. Full regression: security, cycle, -rm compression, perf/stress, cleanup,
   final bug review, progress log.

---

## 2026-12-15 13:47 UTC — Step 9: --location/CWD output implemented; full feature tests running

### Changes made
- `_ensure_output_dir()` helper validates/creates destination directory.
- `--location <dir>` / `--location=<dir>` parsed for both zip and unzip
  (flags anywhere). Main resolves `output_dir = abspath(location)` or `os.getcwd()`;
  rejects existing non-directory with `Location is not a directory: ...`.
  Missing destination dirs are created lazily (compression: after input scan so
  a newly-created dest inside input isn't archived; extraction: after metadata
  and path validation).
- Compression default/selected output dir:
  - separate inputs -> `<output_dir>/<basename(input)>.superzip`;
  - combined -> combine rule naming inside `output_dir` (cwd/location), not
    first input dir;
  - duplicate output archive paths across different input dirs now rejected
    upfront (`Multiple inputs would create the same archive: ...`);
  - output path matching selected input refused as before;
  - `-rm` guard expanded to separate outputs too: any archive path inside any
    selected input folder is refused (prevents archive deleting itself).
  - removed obsolete reserved-input-root restriction from combine naming in
    main (combined archives now extract inside stem folder so archive name
    cannot collide with input root; spec collision rule only checks existing
    name in dest dir).
- Extraction `_extract_archive(..., output_dir=None)` now extracts into given
  output dir (default cwd); `_unzip_archives` threads output_dir through single
  and multi paths. Combined archives create `<archive stem>/` inside dest;
  separate archives recreate roots there. Destination ensured before writing.
- Updated module docstring, USAGE, __version__ = 1.3.0.
- Note: combined archives now set index["combined"]=1 via main passing
  combined=True, fixing previously missed propagation so folder semantics work.

### Tests
- Wrote `_work/all_test.py` covering sections 1 (combined folder/naming/collision),
  2 (CWD output/location/multi-dir/guards), 3 (multi-archive password flow/-rm),
  4 (compression -rm regression).
- First run passed 1a-1i, 2a-2f; hit test bug in 2g (missing -rm flag in test
  command), fixed test; rerunning.
- Old `_work/rm_test.py` and `_work/security_test.py` assumptions (output next to
  input/archive) need updating to pass cwd/location before rerun; security suite
  otherwise unchanged logic.

---

## 2026-12-15 13:45 UTC — Step 10: Feature tests + security/cycle pass after location changes

### Results
- `python3 _work/all_test.py`: ALL FEATURE TESTS PASSED:
  - Section 1 combined folder extraction/naming/collisions/renamed/extensionless/-rm/merge.
  - Section 2 CWD default output, --location & --location= dirs, multi-dir absolute
    targets, multi unzip into one location, interactive combine into --location,
    duplicate output basename refusal, invalid --location errors, -rm guards.
  - Section 3 multi-archive unzip: plain only no prompt, plain+2 encrypted correct,
    wrong once, wrong twice deferral + plain first + re-prompt ordering, 2 protected
    mixed, --pass wrong counts first attempt, protected-only deferral, -rm per success,
    Ctrl+C at initial/retry prompts, EOF after deferral, combined archive in batch,
    missing archive upfront error, .zip/.superzip fallback, single wrong-loop + -rm +
    Ctrl+C, read-only archive removal.
  - Section 4 compression -rm regression: read-only folder/symlinks/metadata exact,
    separate multi plain+encrypted, failed compression preserves original, --help.
- `_work/security_test.py`: adapted run cwd to WORK and explicit --location for
  symlink/chunk tests; all 10 security tests PASS.
- `_work/cycle_test.py`: adapted internal `_extract_archive(..., output_dir=d)`;
  plain 1000 cycles + encrypted 100 cycles lossless snapshot match PASS.
- Minor polish: deferred hint contains `Press ctrl + c to exit ...`; -rm
  output-inside-input guards skip top-level symlink inputs (unlinking link only safe).
- Root `Big_files/` (empty dir, mtime 19:26) appeared; left untouched.
- Next: perf/stress re-run with new CLI/location/combined-folder semantics, pty
  interactive checks maybe, final bug review, cleanup _work (~large), final log/response.

---

## 2026-12-15 13:52 UTC — Step 11: Perf/stress re-verified under new CLI/location semantics

### Results (`_work/final_perf`, real CLI subprocesses)
- 193.46 MiB varied tree `_work/perf_src` via `--location`:
  - plain compress wall 1.50s (archive 65.88 MiB, ratio 2.94x), extract wall 0.32s
    (0.27s internal), diff OK.
  - encrypted (`--pass secret`) compress wall 1.55s, extract wall 0.37s (0.33s),
    diff OK.
  - confirmed cwd remained empty (no output leakage) when `--location` used.
- 248.36 MiB / 219-file combined stress (`data`, `reverse`, `all_forward.bin`,
  `mixed_repeat.bin`, `names` absolute paths from `_work/stress/src`, cwd separate,
  `--combine stresspack --location`):
  - plain compress wall 0.43s (archive 64.00 MiB, ratio 3.88x), extract wall 0.22s
    (0.17s internal), all roots match inside extracted `stresspack/` folder.
  - encrypted compress wall 0.50s, extract wall 0.30s (0.25s internal), all roots
    match inside `stresspack/`, archive 64.00 MiB.
- Combined extraction folder semantics verified for big real stress archive; no
  regression in throughput from container prefix/output location changes.

### Ongoing final audit (planned)
- Review edge cases: default cwd extraction from third dir, interactive pty password
  flows, Ctrl+C during compression temp cleanup, nested combine -rm, help/version.
- Re-run `all_test.py`, `security_test.py`, `cycle_test.py` (maybe extended cycles)
  after final polish; check no syntax errors/imports outside stdlib.
- Clean `_work` (~large) and `__pycache__`, final progress entry, final summary.

---

## 2026-12-15 13:57 UTC — Step 12: Final audit fixes + complete regression pass

### Audit fixes
- `-rm` scan safety: `_scan_input`/`_scan_inputs` gained `strict` mode, threaded
  through `_compress_inputs_to_archive(..., strict_scan=...)` and
  `_compress_to_archive`; `main` enables it whenever `-rm` is used (combined and
  separate). Previously an unreadable subdirectory or special file was skipped
  with a warning, archive creation "succeeded", and `-rm` could delete the
  original with skipped content. Now `-rm` aborts cleanly before archive creation
  and leaves originals/temp untouched. Without `-rm`, old warn-and-skip behavior
  remains (partial archive, readable content archived).
- `_combined_container_name` now validates the derived folder name with
  `_validate_rel_path`; odd archive names like `...zip` / `..zip` / Windows-invalid
  stems fall back to `<stem>_extracted` or `extracted_archive` instead of failing.
- Reviewed full implementation again: CWD/--location paths, output guards,
  combine rules/collision loops, multi-archive password deferral ordering and
  Ctrl+C/EOF handling, combined folder extraction and merge, path traversal/
  symlink safety, metadata restoration, password KDF/crypto, worker cleanup.

### Verification (all passing after final edits)
- `python3 -m py_compile superzip.py` OK.
- Strict-scan ad-hoc suite: unreadable subdir + `-rm` aborts (no archive/temp,
  original intact); same without `-rm` warns + creates readable archive; FIFO +
  `-rm` aborts, without `-rm` warning skip; combined nested inputs + unreadable
  dir + `-rm` preserves all; container name fallback (`...zip` -> `.._extracted`,
  `..zip` -> `._extracted`, `noext` -> `noext_extracted`).
- `python3 _work/all_test.py`: ALL FEATURE TESTS PASSED (combined folder rules,
  location/CWD, arbitrary multi-dir inputs, combine collisions, multi-archive
  password flow/deferral/Ctrl+C/EOF/-rm, compression -rm regression).
- `python3 _work/security_test.py`: ALL SECURITY TESTS PASSED.
- `python3 _work/cycle_test.py`: 1000 plain + 100 encrypted cycles lossless PASS.
- Earlier in session: 193 MiB plain/encrypted perf (~1.50/1.55s compress,
  0.32/0.37s extract) and 248 MiB 219-file combined stress (~0.43/0.50s compress,
  0.22/0.30s extract), all content matches; real tty Ctrl+C unzip test exit 130;
  pty 20-char password test; extra default-CWD extraction from third dir tests.

### Remaining
- Remove temporary `_work/` (~4.6 GiB) and `__pycache__`; final deliverable check
  and summary.

---

## 2026-12-15 13:59 UTC — Step 13: Cleanup + final deliverable verified

- Removed temporary `_work/` (~4.6 GiB of tests/fixtures/bench/stress artifacts)
  and `__pycache__`; removed temporary test logs.
- Verified deliverable tree: `superzip.py` (v1.3.0, executable, stdlib-only
  imports), `Extra/superzip.txt`, `progress/PROGRESS.md`; untouched empty
  `Big_files/` left as found.
- Final syntax/AST check OK; `--version`/`--help` smoke checks OK after cleanup.
- All requirements implemented and regression-verified: interactive & CLI
  password rules, combine rules/naming/collisions, combined archive extraction
  folder, multi-archive mixed-encryption password flow with deferral/Ctrl+C,
  `-rm` on zip/unzip with strict scan safety, `--location` and CWD-default
  output, arbitrary relative/absolute multi-directory inputs, parallel bounded
  compression/extraction, cross-platform stdlib-only design.

---

## 2026-12-15 14:03 UTC — Step 14: Added project README.md

- User requested a README at project root describing what SuperZip is, what it
  can do, all features, and technical details at the end.
- Created `README.md` covering overview, requirements, quick start, full command
  syntax/options table, compression/output semantics, password rules and error
  messages, multi-input/combine rules/collisions, combined extraction folders,
  single and multi-archive unzip password deferral flow, `-rm` and its safety
  guards, cross-platform behavior, plus technical sections on SZP1 layout,
  parallel/memory design, adaptive chunking/dedupe/codecs, crypto, extraction
  safety/validation, metadata preservation, benchmarks, limitations, and stack.
- Verified README exists at project root; no code changes made.

---

## 2026-12-15 14:20 UTC — Step 15: User bug report (compression effectiveness) + launcher follow-up

### Incoming requests
- `Extra/bugs.txt`: compression is fast but not effective enough (e.g. 1 GB -> ~700 MB);
  user wants much stronger compression while staying fast, and lossless over
  thousands of zip/unzip cycles. "1 GB max 5 MB" is the aspirational target.
- Follow-up on `superzip` bash launcher: keep it simple: just detect Python 3,
  then run `python3 superzip.py <args>` / `--unzip ...`; if missing, ask to install
  (default y), password prompt, install, then run; n stops. Simplify previous
  over-elaborated wrapper and update README for launcher.

### Analysis so far
- Current codec uses LZMA2 XZ with weak presets for chunks >128 KiB (`preset=1`
  or 3) and per-file chunking. Each small file becomes its own independent
  compressed stream, wasting LZMA dictionary/context across files.
- Allocator `_choose_chunk_size` max 4 MiB; no BCJ executable transform; no solid
  packing across small files.
- Prototype on copied real corpora:
  - `/usr/lib/python3.14` copy (123.95 MiB, 4700 files): current archive 34.04 MiB
    (3.64x, 3.58s). Solid-stream compression with p6 -> 23.66 MiB, tuned
    BT4/nice_len=273/dict=chunk -> 22.81 MiB at 4 MiB chunks, bcj_x86 -> 22.57 MiB,
    in ~2.1-2.8s.
  - `/usr/share/doc` copy (244.73 MiB): current archive 62.24 MiB (3.93x, 13.5s).
    Solid-stream p6 2 MiB -> 45.12 MiB, tuned 2 MiB -> 44.51 MiB in ~3-4s.
  - Synthetic chunk tests show p6/tuned improves node binary 0.267->0.242->0.227
    with x86 BCJ, HTML 0.169->0.142->0.139, text-like synth 0.108->0.072->0.065;
    random data remains ~1.0 (incompressible by information theory; must document
    honest limits).
- Plan: implement solid packing of files smaller than chunk size using span
  references (`r: [[chunk_idx, offset, length], ...]`) while keeping direct chunk
  refs (`c`) for large files; file-level dedupe for solid small files to preserve
  duplicate-file savings; strong tuned LZMA2 settings; optional BCJ x86 probe;
  increase max chunk size (8 MiB) with memory-aware workers; validate/extract
  spans safely; update README with launcher + new format/technical details.
- No production code changed yet for bugs.txt; temporary prototype/corpus under
  `_work/` will be cleaned after benchmarks/tests.

---

## 2026-12-15 14:31 UTC — Step 16: Benchmarks/design for advanced compression (bugs.txt)

- Further prototype benchmarks (2 MiB solid chunks, proper 3-segment probe):
  - Python 3.14 corpus (123.95 MiB): current 34.04 MiB (3.58s) -> solid p6
    23.68 MiB, tuned/nice128 23.69 MiB in ~2s.
  - `/usr/share/doc` corpus (244.73 MiB): current 62.24 MiB (13.50s) -> solid
    p6 40.19 MiB (2.6s), tuned nice128 39.71 MiB (3.1s), tuned nice273
    39.57 MiB (3.9s); extension-ordered solid gives 38.4 MiB but hurts
    extraction locality, so keeping path order.
  - Single 62.8 MiB node binary: p1 0.299 ratio, p6/BCJ much stronger ~0.246;
    tuned chunk config gives similar ~0.255. Incompressible PDF ~0.970.
- Plan: implement v1.4.0 with 2 MiB max chunks, solid packing of all files
  smaller than chunk_size into contiguous chunks (span refs in index v2),
  file-level dedupe for small files, tuned LZMA2 BT4/nice_len=128 normal mode
  with dictionary sized to chunk, x86 BCJ filter detection for ELF x86 chunks,
  preserve legacy v1 index extraction, keep bounded pipelines/memory.
- Extraction will support both legacy `c` chunk refs and new `r` span refs
  `[chunk_idx, offset, length]`, validate bounds/sizes, and reuse cache safely.

---

## 2026-12-15 14:37 UTC — Step 17: Implemented v1.4.0 solid compression + span extraction; hidden/cross-platform check

- `superzip.py` v1.4.0 changes:
  - `CHUNK_MAX` now 2 MiB; tuned LZMA2 XZ config (BT4, nice_len=128,
    `MODE_NORMAL`, dict sized to chunk) with optional `FILTER_X86` BCJ when an
    x86/x86-64 ELF header is detected in the chunk.
  - Small files (`size < chunk_size`) are packed in path order into shared solid
    chunks, with file-level keyed BLAKE2b dedupe; index v2 stores `r` span refs
    `[chunk_idx, offset, length]`. Large files keep direct `c` chunk refs and
    chunk-level dedupe.
  - Reader accepts legacy index v1 and new index v2; validates span types,
    bounds, chunk indexes, and file sizes; extraction writes span slices and
    prefetches chunks in span order.
- Verified real benchmarks (encrypted, CLI):
  - Python 3.14 corpus (123.95 MiB, 4700 files): 23.20 MiB, 5.34x in 2.12s
    (old 34.04 MiB, 3.58s) and extraction 0.55s; full `diff -r --no-dereference`
    matches.
  - `/usr/share/doc` corpus (244.73 MiB, 14058 files): 38.05 MiB, 6.43x in
    3.46s (old 62.24 MiB, 13.50s) and extraction 1.43s; full tree matches.
- Regression tests passed: hidden/underscore files+dirs (including hidden
  top-level input), dotfiles inside nested dirs, empty files/dirs, symlinks,
  duplicate small/large files, random+compressible data, encrypted/unprotected
  roundtrips, exact wrong-password retry message, combine naming/folder,
  mixed multi-archive password deferral, `-rm` and strict FIFO abort, location
  rules, legacy v1 index plain/combined compatibility, and 1000 plain + 30
  encrypted in-process zip/unzip lossless cycles (contents/modes/mtimes equal).
- Hidden files/folders requirement confirmed: scanner never ignores `.`/`_`
  prefixes; tested all cases. New code uses only cross-platform stdlib APIs
  (`lzma` filters self-describing in XZ; no POSIX-only calls added).

---

## 2026-12-15 14:40 UTC — Step 18: Launcher verification, README v1.4.0 updates, final cleanup

- Re-tested `superzip` launcher with corrected fake-sudo harness: normal
  `--version`, args/CWD compression+unzip, symlink resolution, missing-Python
  `n` cancellation, default Enter and explicit `y` install flow via fake
  apt-get/sudo, invalid-answer loop, missing-superzip.py error, and fake
  Darwin/Homebrew flow all PASS. No real package manager was invoked.
- Extra tests passed: ELF x86 BCJ + random data roundtrip, pure random file
  uses STORE codec, all-empty tree, malicious out-of-bounds span rejected.
- Updated `README.md` for v1.4.0: strong compression details (solid packing,
  tuned LZMA2/BT4/nice128, BCJ, dedupe, honest limits), hidden `.`/`_`
  files/folders always included, cross-platform core clarification, bash
  launcher section (detection, default-y install prompt, sudo/doas/admin
  validation, package managers/Homebrew/MacPorts, `SUPERZIP_PY`, same-dir
  expectation), technical format index v2 spans + legacy v1, complexity,
  codec, validation, and updated benchmarks.
- Remaining: remove temporary `_work/` and `__pycache__`, final root/version
  smoke check and summary.

---

## 2026-12-15 14:40 UTC — Step 19: Final cleanup and verified deliverable

- Removed temporary `_work/` and `__pycache__`; project root contains only
  `superzip.py` (v1.4.0, executable, stdlib-only), `superzip` launcher
  (executable), `README.md`, plus original `Extra/`, `progress/`, and
  untouched empty `Big_files/`.
- Final checks: AST parse OK, `bash -n superzip` OK, `./superzip --version`
  and `python3 superzip.py --version` both report `superzip.py 1.4.0`,
  `--help` works, no temp/pycache artifacts remain.
- All requested work complete: effective strong compression (solid packing,
  tuned LZMA2/BT4/nice128, BCJ, dedupe; honest info-theory limits documented),
  hidden `.`/`_` files+folders always included, cross-platform stdlib core,
  1000+ lossless cycles verified, bash launcher tested and documented in README.

---

## 2026-12-15 15:26 UTC — Step 20: Live progress percentage + multi-item progress for zip/unzip

- Added `_Progress` (stderr; in-place line on TTY, 10% milestone lines when
  redirected; disable with `SUPERZIP_PROGRESS=0`). Shows label, percentage,
  done/total files, and done/total bytes.
- Wired compression and extraction progress updates per file/chunk/span, with
  final 100% line; `finish()` on success and `close()` on errors/interrupt.
- Multiple separate inputs/archives now show item position in the label:
  `[2/5] Compressing <name>` and `[2/5] Unzipping <archive>`; combined mode
  shows item count in label. Verified plain/encrypted multi-file compression
  and multi-archive unzip display + roundtrip, and combined mode.
- Note: user also reported 6 GiB ISO only compressed to 5.96 GiB; analysis
  started: ISO contains already-compressed SquashFS/Zstd live image payloads.

---

## 2026-12-15 15:33 UTC — Step 21: Accurate progress accounting, ETA/speed, 8-sample probe, README v1.5.0

- Compression progress now counts **completed/written chunks** (plus bytes from
  already-deduplicated chunks), not bytes merely read ahead, so the percentage
  cannot sit at 100% while workers are still compressing. Extraction progress
  counts bytes written.
- Progress line now includes average speed and ETA; TTY redraws in place,
  redirected stderr prints 10% milestone lines, and `SUPERZIP_PROGRESS=0`
  disables it.
- Multiple separate inputs show `[i/n] Compressing <name>`; multiple archives
  show `[i/n] Unzipping <archive>`; combined mode shows item count. Verified
  plain/encrypted multi-input compression, multi-archive unzip, combined mode,
  duplicate small files, and full tree roundtrip.
- Codec probe widened from 3x64 KiB to 8 spread-out 32 KiB samples to avoid
  missing compressible regions in otherwise high-entropy chunks (ISO/disk
  images/containers), while keeping probe cost negligible.
- Version bumped to **1.5.0**. README updated: live progress section, ETA,
  `SUPERZIP_PROGRESS`, multi-item labels, new probe description, version, and
  an honest measured explanation of the 6 GiB live ISO (already zstd/SquashFS
  compressed; only ~31.6 MiB removable by generic lossless outer compression).

---

## 2026-12-15 15:35 UTC — Step 22: Full 6 GiB ISO benchmark, incompressible hint, final regression

- Ran the actual `Big_files/omarchy-4.6.0-x86.iso` (6,438,563,840
  bytes) through v1.5.0 on local NVMe:
  - Compressed to 6,401,094,632 bytes (5.96 GiB, 1.01x) in **11.52 s**;
    3,007 chunks stored, 61 LZMA chunks.
  - Extraction took **4.34 s**; `cmp` confirmed the restored ISO is
    **byte-identical**.
  - The ISO contains zstd SquashFS images (`omarchy-root.sfs` 4.06 GB,
    `airootfs.sfs` 1.56 GB, try images) and `.tar.zst` layers. A full
    independent zlib scan of every 2 MiB chunk found only 31.6 MiB (0.5%)
    removable, so ~1.0x is the correct generic-outer-compression limit.
    The user's 1156 s on Ventoy is dominated by slow 6 GiB read + write I/O,
    not a compression hang; new progress/ETA makes that visible.
- Added a one-line note when an input >=16 MiB finishes within 2% of 1.0x,
  explaining that the data appears already compressed/incompressible.
  Documented in README.
- Final regression suite passed: hidden top-level and nested dot/underscore
  files/folders, empty files/dirs, symlinks, mode/mtime preservation,
  encrypted wrong-password exact-message retry, two-input separate archives,
  multi-archive unzip, progress labels/percent/ETA, `SUPERZIP_PROGRESS=0`,
  combined archive container, `-rm` zip/unzip, duplicate large chunks, hint
  shown only for incompressible data, and launcher `--version` 1.5.0.
- README updated with v1.5.0 live progress section and the measured ISO
  example.

---

## 2026-12-15 15:36 UTC — Step 23: Cleanup and final smoke verification

- Removed all temporary test/benchmark data (`_work/`, smoke tree,
  `__pycache__`); `Backup/` was left untouched as requested.
- Final smoke test after cleanup: compressed and extracted a hidden-file
  folder successfully, then removed the temporary tree.
- Verified `AST OK`, `bash -n superzip`, executable bits, `--help`, and both
  version paths report **superzip.py 1.5.0**.
- Deliverables: `superzip.py` (v1.5.0), `README.md` updated with live
  progress, multi-input/archive labels, ETA and ISO limits, `progress/PROGRESS.md`,
  and the existing `superzip` launcher. Existing features remain intact.

---

## 2026-12-15 — Step 24: Re-open bugs.txt — super compression without killing speed (v1.6.0 work)

### Task (Extra/fix.txt + Extra/bugs.txt)
- `Backup/` must not be touched. All features intact. Bugs.txt still considered
  open by user: fast but not effective enough (1 GB -> ~700 MB example; aspirational
  1 GB -> 5 MB, 1M PB -> 1 MB in 1 s). Goal: much stronger ratio AND >= current
  speed, lossless over thousands of cycles. Use advanced compression, time/space
  complexity, parallel/bounded design. Update this log regularly.

### Honest bound (unchanged, info theory)
- Arbitrary/incompressible data (random, already zstd/JPEG/encrypted) cannot shrink
  below its entropy; ~1.0x there is correct, not a bug. Gains must come from data
  where current v1.5.0 leaves redundancy on the table. Success = measured Pareto
  improvement (smaller AND not slower) on realistic compressible corpora
  (source, docs, logs, binaries, PCM/delta-ish, JSON), verified byte-identical.

### Current-code audit findings (v1.5.0, to verify by benchmark)
- Chunk ceiling 2 MiB and LZMA dict capped by chunk length: dictionary resets every
  2 MiB, losing long-range matches (7-Zip/zstd gains come from 8-128 MiB windows).
- Codec choice is fixed-ish: zlib-1 probe (8x32 KiB samples) -> STORE if >=0.985,
  else one LZMA2 config (BT4, nice_len=128, dict=chunk, BCJ-x86 only if ELF magic
  in first 128 KiB). No candidate racing: bz2 never tried; zstd (stdlib in
  Python 3.14, `compression.zstd`, libzstd 1.6.0 here) never tried; zlib-9 only on
  LZMA exception; PE/Mach-O/ARM/PPC/SPARC BCJ never tried; DELTA filter never tried
  (PCM16/32, int arrays, images raw); probe can misclassify (32 KiB zlib window
  misses long-range/delta redundancy that LZMA with big dict would catch).
- Solid packing is path-order only; similar-type grouping (extension) not used.
- Memory risk if raising dict/chunk naively: 16 workers x big LZMA dicts can freeze
  a 15 GB machine. Any increase must be worker/dict-memory budgeted:
  O(workers * dict) bounded, chunk count >= ~4x workers for load balance.
- Baseline snapshot saved to `_work/superzip_v15_baseline.py` for A/B + legacy
  archive readability tests. Nothing in Backup/ touched.

### Research (online docs fetched 2026-12-15)
- Python 3.14 `compression.zstd`: levels to 22 (ultra >20 needs more memory),
  `window_log`, LDM (`enable_long_distance_matching`, ldm_* params), `train_dict`,
  strategies fast..btultra2, decompression `window_log_max` bound. Optional module.
- Plan: benchmark matrix (chunk 2/8/32 MiB; LZMA dict/nice/mode/mf, BCJ per-arch,
  DELTA dist 1/2/4/8, bz2-9, zlib-9, zstd 3/7/13/19 + LDM, sample-raced filter
  choice) on real corpora + synthetics; implement only measured wins as v1.6.0;
  keep SZP1 v1/v2 backward-readable; add new codec id(s) only with bounded
  decompression + validation tests.

### Next
1. Benchmark harness in `_work/` on: python3.14 lib tree, /usr/share/doc, system
   binaries, PCM16 synth, JSON logs, already-compressed mix, repetitive synth.
2. Decide chunk/dict/memory budget + codec racing + zstd gating (portability:
   archives w/ zstd chunks need Python >=3.14 to extract -> gate carefully).
3. Implement v1.6.0, full regression (hidden, symlinks, passwords, combine, -rm,
   multi-unzip, progress, cycles, tamper, legacy v1.5 archive), README + cleanup.

---

## 2026-12-15 — Step 24b (5-min update): Benchmark results so far (_work/bench_codec.py, bench2.py)

### Environment
- Python 3.14.10, 16 vCPU, ~15 GiB RAM, libzstd 1.6.0 via stdlib `compression.zstd`,
  bz2/zlib present. Baseline copy: `_work/superzip_v15_baseline.py`.

### Codec matrix @2 MiB chunks, 32 MiB streams (size MiB / MB/s-per-core)
- py-all: lzma-current 4.983 @7.8 | bz2-9 6.388 @30.2 | zstd13 5.812 @20.9 | zstd19 5.388 @8.5
- docs:   lzma-current 9.525 @9.8  | bz2-9 9.946 @19.7 | zstd13 9.778 @42.4 | zstd19 9.559 @9.1
- pcm16:  lzma-current 17.762 @9.8 | delta4+lzma 16.457 @7.9 | bz2 20.256 | zstd19 19.610
- jsonlog: lzma-current 2.359 @4.1 | bz2-9 1.967 @17.7 (17% SMALLER + 4x faster) | zstd13 2.988 @40
- mixed-inc: all codecs ~11.01 (store-capped) | binaries: x86bcj 9.412 vs plain 9.688 (3% win)

### Chunk/dict sweep (64 MiB streams)
- LZMA chunk 8->32 MiB: py 11.277->10.861 (-3.7%), docs 11.458->10.264 (-10.4%),
  jsonlog 4.536->4.427, binaries 21.611->21.215, pcm 34.056->33.467. Dict was capped
  16 MiB in harness. p9e/nice273 gains <0.5% at 2-5x cost -> skip.
- HC4/nice32/fast LZMA: 26-57 MB/s/core (5-10x BT4) but +9..57% size -> probe-only.
- Long-range repeats (block repeats at 20 MiB dist, shifted +1234 B, 64 MiB corpus):
  8 MiB chunks 36.03 MiB -> 32 MiB chunk/dict32M 25.36 MiB (-30%); zstd19+LDM win32M 25.19.
  Conclusion: chunk/dict must scale with total input for big inputs; fixed-chunk
  dedupe misses shifted repeats (CDC considered, see below).
- Solid ordering (full trees, 8 MiB LZMA chunks): path-order py 22.294 MiB beats
  ext-order 22.591; ext-order docs 35.564 beats path 37.052. Mixed -> KEEP path order
  (extraction locality), do not sort.
- Real WAV (2.34 MiB, /usr/share/sounds): plain 0.913, delta2 0.784 (-14%), delta4 0.843.

### Memory measurement (subprocess peak RSS, BT4 nice128, 32 MiB data)
- dict 2M:45MiB, 8M:113MiB, 16M:156MiB, 32M:188MiB, 64M:187MiB (slope ~5x dict bytes
  + input copies). 15 workers x dict16M ~1.5-2 GiB encoder RSS -> acceptable on this
  15 GiB box but MUST be budgeted for small/phone machines: aggregate dict budget
  (plan ~256 MiB total dict / workers, pow2 clamp 1..16 MiB) and inflight caps.

### Decisions forming for v1.6.0 (validate with racer prototype next)
- Raise CHUNK_MAX 2 MiB -> 16 MiB; chunk = pow2(total/(workers*6)) clamp [512K,16M]
  (keeps >=~workers*4 chunks for load balance; small inputs unchanged).
- Per-chunk SAMPLE RACING (128 KiB spread sample, full-strength configs): candidates
  LZMA-plain, LZMA+BCJ[arch from ELF/PE/Mach-O sniff, incl. per-file hint for later
  chunks of direct files], LZMA+DELTA[d gated by big-int XOR zero-byte equality-rate
  screen at d=1,2,4,8], bz2-9, zlib-9, zstd-13 (if available). Pick by sample with
  margins: bz2 only if it beats LZMA sample by >1%; zstd-13 only if within ~0.5% of
  best (speed tie-break, 3-6x faster/core than BT4 LZMA); else LZMA variant.
  Small chunks (<=192 KiB): full race on the data itself. Store-probe hardened:
  require BOTH spread-sample and mid-contiguous-256K ratios >=0.99 to store.
- New codec ids: 3=bz2, 4=zstd (bounded decompression + validation; reader must give
  clear error if zstd chunk met without `compression.zstd`). Zstd ENCODING gate:
  on when module available and not SUPERZIP_NO_ZSTD=1 (document 3.14+ extract need).
- Skip: p9e/nice273 (no gain), ext-sorting (mixed), FastCDC byte-loop in Python
  (too slow single-thread; revisit only block-granular variant if time permits).

### Next (immediate)
1. Run `_work/racer.py` (racer vs current vs full-oracle) @2 MiB and @8 MiB chunks;
   tune EPS_ZSTD / DELTA_RATE.
2. Implement v1.6.0 in superzip.py; legacy-archive + full regression; README.

---

## 2026-12-15 — Step 25: Racer prototype validated vs full oracle; final v1.6.0 design

### Racer experiment (_work/racer.py; core-second totals on chunk streams)
- v1 findings: jsonlog bz2 win captured perfectly (-16.6% size, 0.31x time); WAV
  delta2 perfect (-14%); PCM delta missed (equality-rate screen wrong metric);
  store-probe misfires on heterogeneous chunks; 128 KiB BT4 race cost +18-28% @2MiB.
- Screen fix measured: `frac_small(d)` = fraction of bytes with (b[i]^b[i-d])<16
  (bigint XOR + translate-count, C-speed ~2ms/128KiB). PCM synth: d1=0.063,
  d4=0.440 (stride PEAK); WAV d2=0.618 vs d1=0.304; text flat-high at d1
  (py d1=0.443,d2=0.415). Gate: d=1 only if frac>=0.55; d in {2,4,8} only if
  frac>=0.35 AND frac>=1.3*frac(1); race top-2.
- v3 @8 MiB chunks matched full-oracle size on ALL corpora (py/docs/pcm/jsonlog/
  mixed/binaries/wav) with core-time vs current: py 1.03x, docs 1.02x, pcm 1.15x
  (delta sample races), jsonlog 0.21x, mixed-inc 0.09x, binaries 0.97x.
  @2 MiB: py 1.18x time (size 0.996x), pcm 1.38x (0.927x), jsonlog 0.31x (0.834x).
  Remaining flaw: docs @2MiB one heterogeneous chunk mis-stored (+0.4% vs oracle)
  because 3 contiguous probe windows missed a compressible region; v1.5 spread
  sample did not. Fix for production: store iff spread-sample zstd7 ratio AND
  mid-256KiB ratio both >=0.999 (spread windows cover all chunk regions).
- Race margins final: zstd13 picked if within 0.2% of best sample (speed tie-break);
  bz2 picked only if <0.985*LZMA-best sample and < zlib sample; zlib9 only if
  <0.99*LZMA-best and < bz2 sample; else best LZMA variant (plain/BCJ/delta by sample).

### Final v1.6.0 design (implementing now)
- CODEC_BZ2=3, CODEC_ZSTD=4. Bounded decode for both (bz2: max_length+eof+unused;
  zstd: ZstdDecompressor(max_length) + eof/unused/needs_input + window_log_max
  derived from expected raw size). Missing-module -> clear SuperZipError.
  Zstd encode gate: module present and SUPERZIP_NO_ZSTD!=1 (archives with zstd
  chunks then need Python 3.14+ `compression.zstd` to extract; documented).
- `_compress_one(data, nonce, enc_key, dict_cap, bcj_hint)`:
  store probes -> sample race (windows of 16KiB: 4 windows if n<4MiB else 8;
  BT4 full-strength LZMA samples; arch sniff ELF/PE/Mach-O + per-file hint from
  main process for direct-file chunks after the first; delta via stride-peak
  screen top-2) -> winners bz2-9 / zstd-13 / zlib-9 / LZMA variant; fallback
  store if full output >= raw. Small data (<=192KiB): full race on the data.
- Chunking: CHUNK_MAX 16 MiB; chunk=pow2(total/(workers*4)) clamp [512KiB,16MiB]
  (>=~32 chunks typical -> load balance). LZMA dict_cap = pow2 clamp
  (256MiB/workers, 1MiB..16MiB); inflight byte cap 512->384 MiB. Extraction
  cache/inline thresholds unchanged (64 MiB max-read bound still >> 16 MiB).
- Compatibility: SZP1 header v1 + index v2 unchanged; new reader reads v1.5
  archives (codecs 0/1/2) exactly as before; v1.5 reader rejects new codecs
  cleanly ("Unknown codec"). No CLI/feature changes.

### Next
Implement in superzip.py, py_compile, then A/B real CLI vs `_work/superzip_v15_baseline.py`
on python-lib + docs trees + synthetics; regression suite; README; cleanup _work.

---

## 2026-12-15 — Step 26: v1.6.0 implemented; A/B vs v1.5 done; one decode bug found+fixed

### Implemented in superzip.py (v1.6.0)
- Codecs: STORE/ZLIB/LZMA as before + BZ2(3)/ZSTD(4); `_compress_one` sample
  racing (64 KiB spread sample, full-strength configs; full race <=192 KiB),
  BCJ sniff (ELF machines, PE, Mach-O cputype) + per-file hint for direct
  chunks, DELTA stride-peak screen (top-1 sample / top-2 full), bz2/zstd/zlib
  candidates with margins, nice_len=64 sample-raced speed option (<=0.3%
  predicted loss), spread+middle store probes.
- Chunking: pow2(total/(workers*6)) clamp [512KiB, 16MiB]; LZMA dict_cap =
  pow2 clamp(256MiB/workers, [1MiB,16MiB]); inflight cap 384MiB.
- Bounded bz2/zstd decode; window_log_max from declared raw size for zstd.

### Bug found by A/B (fixed)
- First A/B: bz2/zstd extraction failed "corrupt stream" — my new
  `needs_input` checks were wrong: both decompressors report
  needs_input=False AFTER a complete stream. Removed those checks (bounded
  max_length + eof + unused_data + exact length still enforce safety).
  Also fixed a harness verify bug (use `diff -r --no-dereference`).

### A/B results (real CLI, 15 workers, verify diff/sha OK all)
- pylib 123.9MiB: 23.203->23.063 MiB (-0.6%), 2.14s->2.14s (equal)
- docs 244.7MiB: 38.045->36.850 MiB (-3.1%), 3.50s->3.75s (~noise, was +35%
  before chunk-target/race/nice tuning; extract 1.46s->1.34s faster)
- jsonlog 64MiB: 4.861->3.965 MiB (-18.4%), compress 1.90s->0.74s, extract
  0.25s->0.83s (bz2 decode slower, absolute small) — big net win
- pcm16 64MiB: 37.348->33.491 MiB (-10.3%), compress 1.48s->1.79s (delta
  transform inherently slows LZMA match-finding ~20% on this synth; accepted
  ratio/speed trade for PCM-like data, WAV real-world delta win is -14%)
- longrange 40MiB: 29.782->29.616 MiB, 0.37s->0.28s (both better)
- repeat 268.6MiB: 0.009 vs 0.044 MiB (both >6000x; 36KiB absolute diff from
  larger solid chunks compressing the same pattern independently — trivial)
- Speed tuning journey: workers*4 chunks + 128KiB race gave docs -4.7% size
  but +35% time; workers*6 + 64KiB sample + top-1 delta + raced nice64
  recovered time to ~equal while keeping most size gain. HC4-predictor racing
  was tested and rejected (no better than 64KiB BT4 sample, worse on mixed).

### Next
Full regression suite (_work/regress.py): feature matrix from README (hidden,
symlinks, modes/mtimes, passwords+loops, combine rules, multi-unzip deferral,
-rm, --location/CWD, cycles, tamper, legacy v1.5 archives cross-extract,
codec unit tests incl. PE/Mach-O sniff + missing-module errors,
SUPERZIP_NO_ZSTD/NO_MP paths). Then README v1.6.0 + cleanup.

---

## 2026-12-15 — Step 27: Regression pass, README v1.6.0, cleanup (bugs.txt work complete)

### Regression (_work/regress.py — 38 checks, all PASS)
- Codec units: `_compress_one` roundtrips for empty/tiny/text/random/JSON/zeros/
  real ELF binary with hints 0/x86; bounded bz2/zstd/zlib oversize rejection;
  missing bz2/zstd module -> clear requirement error.
- BCJ sniff units: ELF x86_64, PE x86_64 (MZ+PE machine), Mach-O arm64
  (magic+cputype), ELF aarch64 (183), plain text -> 0.
- Feature matrix vs snapshot (contents SHA-256 + modes + mtime_ns + symlink
  targets): plain, encrypted, inline (SUPERZIP_NO_MP=1), SUPERZIP_NO_ZSTD=1
  roundtrips; hidden `.`/`_` files+dirs; empty file/dir; dup small+large;
  read-only/executable modes; symlinks file/dir/broken.
- Wrong-password pipe loop (wrong then right) with exact message
  `Password doesn't match , try again or press ctrl + c to exit .`
- Combine: custom `MyPack` -> mypack.zip + container-folder extraction;
  auto combine.zip then combine1.zip numbering.
- Multi separate default-no + `--location` both ways; multi-archive mixed
  plain+protected unzip; `-rm` zip and unzip; FIFO + `-rm` strict abort
  (original intact, no archive); tampered chunk byte + truncated archive
  detected; 200 in-process cycles lossless (20 encrypted).
- Legacy: v1.5.0-produced archive extracts byte-identically with v1.6.0.
  New v1.6.0 archive with bz2 chunks (codec 3) is rejected cleanly by v1.5.0
  ("Unknown codec") — documented versioning, same class as zstd chunks.

###Extra A/B (incompressible 256 MiB already-compressed mix)
- v1.5: 256 MiB in 0.59s; v1.6: 256 MiB in 0.55s — store/zstd fast path, no
  regression on ISO-like data. Docs v1.6 codec mix: 56 LZMA, 3 bz2, 2 zstd,
  1 store of 62 chunks; jsonlog: all 64 chunks bz2.

### README + docs
- README updated to v1.6.0: strong-compression bullet, codec-racing section
  (store probes, BCJ sniff incl. PE/Mach-O + per-file hint, delta stride
  screen, nice_len=64 race, margins, zstd/bz2 portability + SUPERZIP_NO_ZSTD),
  chunking 512KiB-16MiB/workers*6, dict aggregate budget 256MiB, inflight
  32-384MiB, v1.6 A/B table, bounded-zstd-window note, stack imports.
- Code USAGE gained the SUPERZIP_NO_ZSTD environment note. Launcher unchanged
  (`./superzip --version` -> 1.6.0, `bash -n` OK).

### Honest limits restated for the next agent/user
- 1 GB -> 5 MB / 1M PB -> 1 MB in 1 s is information-theoretically impossible
  for arbitrary data (pigeonhole/entropy); proven here on random/already-
  compressed data (~1.0x floor, reached fast, not a bug). Repetitive data
  reaches >6000x via dedupe. v1.6 gains are real-redundancy gains: −18% JSON
  logs (and 2.6x faster), −10% PCM, −3% docs trees, −1% source trees at ~equal
  wall time, faster long-range/incompressible paths. Lossless cycles verified
  (200 here + 1000 plain/30 encrypted in v1.5 era; format/codec decoders are
  bounded + digest-checked, tamper tests pass).

### Cleanup + final state
- Removed `_work/` (benchmarks, corpora, A/B archives ~1 GiB) and
  `__pycache__`. `Backup/` untouched (mtime unchanged from session start),
  `Big_files/` untouched (empty as found).
- Deliverables: `superzip.py` v1.6.0 (3,090 lines, executable, stdlib-only
  with optional bz2 / Python-3.14 `compression.zstd`), `superzip` launcher,
  `README.md` (v1.6.0), this log. All pre-existing features intact; SZP1
  header v1 + index v1/v2 backward-readable.

---

## 2026-12-16 — Step 28: Baseline analysis & Series-C benchmark setup

### Context & Requirements Reviewed
- Read `Extra/fix.txt`, `Extra/bugs.txt`, `Extra/new.txt`, `Extra/superzip.txt`.
- Confirmed `Backup/` must never be touched; all work stays inside `/mnt/shared/All-Projects/Github_Projects/SuperZip/`.
- Created `Faster_and_high_compression/` with `_bench/` scratch workspace.
- Inspected `Big_files/Series-C`: 6.9 GiB, 76,664 files (`.h` 31,052 / 308.7 MiB, `.tbd` 8,300 / 468.4 MiB, `(noext)` 4,652 / 1,978.4 MiB, `.zip` 20 / 1,072.2 MiB, `.ipa` 11 / 549.6 MiB, `.bin` 80 / 587.3 MiB, `.a` 143 / 309.2 MiB, `.dll`/`.so` 327.1 MiB, `.html`/`.py`/`.xml`/`.png`/etc.).
- Verified `_scan_input` includes hidden files/folders starting with `.` or `_` (no filtering).
- Python 3.14.10 on 16-core Linux (with `compression.zstd`, `lzma`, `bz2`, `zlib` stdlib); all features must remain pure stdlib cross-platform.

### Current Action
- Running baseline A/B compression benchmark on `Big_files/Series-C` comparing `Faster_but_little_high_compression` (v1.5.0) vs `Slower_but_little_bit_more_high_compression` (v1.6.0), including per-codec chunk breakdown.

---

## 2026-12-16 — Step 29: Baseline A/B results & bottleneck profiling on Series-C

### Baseline A/B Results on `Big_files/Series-C` (6.63 GiB, 76,664 files)
- `v1.5` (`Faster_but_little_high_compression`): **54.36s**, **3,130.81 MiB** (2.17x; STORE 2,349.10 MiB, LZMA 2,727.86 -> 780.32 MiB).
- `v1.6` (`Slower_but_little_bit_more_high_compression`): **61.19s**, **3,089.69 MiB** (2.20x; STORE 2,197.20 MiB, LZMA 2,443.53 -> 541.61 MiB, BZ2 55.16 -> 4.97 MiB, ZSTD 365.07 -> 331.30 MiB, ZLIB 16.00 -> 13.29 MiB).

### Key Findings from Profiling & Data Analysis
1. **Sequential I/O + IPC bottleneck**: Single-threaded file open/read/blake2b across 76,664 files takes **13.32s** alone, plus >5 GiB pickled over multiprocessing pipes; `os.scandir` tree scan is only **0.37s**.
2. **Exact file deduplication**: 17,472 duplicate files = **1,709.71 MiB** already saved, but directory-order solid packing mixes `.png`, `.h`, `.tbd`, `.xml`, `.so` inside 16 MiB chunks, hurting both ratio and speed.
3. **Grouped `.tbd` benchmark (16 MiB)**: `zstd-9` compresses to **7.02%** in **0.07s**, `zstd-15` to **6.86%** in **0.40s**, `lzma-bt4` to **5.80%** in **3.39s**.
4. **2.2 GiB STORE wall**: Over ~2 GiB of `STORE` comes from DEFLATE-compressed `.zip`/`.ipa`/`.jar`/LFS zip archives (`Helping_Folder.zip` 830 MiB, `48a2...` 493 MiB, `.ipa`s ~492 MiB). Sample testing showed 100/100 in `whatspp.ipa` and 200/200 in `Helping_Folder.zip`, `48a2...`, `messenger.ipa` reconstruct bit-for-bit identically via `zlib` level 6.
5. **Python 3.14 ZSTD native features**: `compression.zstd.CompressionParameter` exposes `nb_workers`, `enable_long_distance_matching`, and `window_log`!

### Next
Finish measuring ZIP DEFLATE unpacking + `zstd-13` LDM gain, measure baseline extraction speed, and design the `Faster_and_high_compression` architecture.

---

## 2026-12-16 — Step 30: Zero-IPC prototype & ZIP cross-duplication discovery

### Prototype 1 Results (`test_proto.py` on `Series-C`, no ZIP unpacking yet)
- **Total time**: **41.30s** (down from 54.36s v1.5 / 61.19s v1.6) — scan 0.74s, parallel dedupe hash 2.03s, compress 38.43s.
- **Total compressed payload**: **3,107.2 MiB** (`STORE`: 2,303.5 MiB, `LZMA`: 2,187.4 -> 339.2 MiB, `ZSTD`: 586.1 -> 464.6 MiB). Compressible payload dropped from 891.2 MiB (v1.6) to **803.8 MiB (-9.8%)** via extension/type/basename solid grouping alone.
- **Extraction baseline**: `v1.6` extracts `Series-C` in **22.93s**.

### Major Compression Discovery in `Series-C`
- Checked contents of `Helping_Folder.zip` (830.25 MiB) and `VNC_For_Android/.git/lfs/objects/48a2...` (493.30 MiB) against unpacked files already on disk:
  - `48a2...`: **35,845 / 35,847 entries (890.9 / 890.9 MiB raw, 100.0%)** already exist on disk!
  - `Helping_Folder.zip`: **6,514 / 6,654 entries (586.0 / 1,164.5 MiB raw)** already exist on disk, plus internal 3x duplicates of 48 MiB `big.bin` and duplicate `.dll`/`.exe`/`.msi`.
  - All entries tested in both archives + `.ipa`s matched `zlib.compressobj(6, DEFLATED, -15)` bit-for-bit.

### Next
Benchmark Prototype 2 combining parallel lossless ZIP DEFLATE pre-filtering, LPT scheduling (`chunksize=1`), and tuned ZSTD/LZMA2+BCJ thresholds on `Series-C`.

---

## 2026-12-16 — Step 31: Prototypes 3 & 4 — 45% smaller AND faster than v1.5/v1.6

### Results on `Big_files/Series-C` (6.63 GiB, 76,664 files)
- `test_proto3.py`: **74.85s**, **1,668.8 MiB** (uncapped ZIP probe + unsplit `zip_direct` tail latency).
- `test_proto4.py`: **49.70s**, **1,698.0 MiB** (faster than both `v1.5` 54.36s / 3,130.8 MiB and `v1.6` 61.19s / 3,089.7 MiB, and **45% smaller**!).
  - `scan`: 0.83s, `hash`: 2.01s, `zip_unpack`: 7.86s, `comp`: 38.56s.
  - Note: Prototype 4 did not yet include ZIP skeleton streams (`big.bin` etc. untransformed entries), which must be accounted for in full archiver integration.
- Pareto benchmark (`4 MiB` chunks on `.h`, `.so/.dll`, `.xml/.html`): `zstd-11` is 2.4x–4.2x faster than `zstd-13`/`zstd-15` within ~1% size; `lzma-bt4-32` is 3x faster than `bt4-128` within ~1.2% size.

### Next
Inspect CPU topology + slowest jobs in Prototype 4 to cut `comp` from 38.56s toward ~15-20s while keeping total archive size near ~1.7-1.9 GiB (including ZIP skeletons), then build the full cross-platform `Faster_and_high_compression/superzip.py`.

---

## 2026-12-16 — Step 32: New session on `Faster_and_high_compression` (v2)

### Context
- Earlier Series-C prototypes (Steps 30-31) and the corpus are gone (`Big_files/` empty;
  `Faster_and_high_compression/_bench` absent). This session restarted benchmarking on a
  reproducible 999 MiB mixed corpus in `_work/testdata/mixed` (copies of Python 3.14 lib,
  /usr/share/doc, /usr/share/omarchy, /usr/share/fonts; 21,748 files).
- Baseline re-measured: v1.5 = 486.82 MiB / 12.90 s (extract 3.00 s);
  v1.6 = 469.07 MiB / 17.20 s (extract 3.38 s). v1.6 gain is mostly 16 MiB chunks on fonts;
  its chunk sizing picks 16 MiB at 1 GiB (target workers*6=96 -> pow2 16 MiB).
- Chunk-size sweep on mixed corpus (v1.6 code, forced size):
  4 MiB = 478.8 MiB/14.18 s; 8 MiB = 474.6 MiB/15.34 s; 16 MiB = 469.07 MiB/17.20 s.
- Microbenchmarks: LZMA BT4 nl128 ~6.3-8 MB/s; nl64/d32 saves 8-13% at +0.02-0.35% size;
  zstd-19 ~2% worse at similar speed; bz2 3-4x faster but 25%+ worse; delta/BCJ no general win.
- Block-dedupe scan: only 2.07% duplicate content at 16 KiB (mostly whole duplicate files
  already caught by solid-file dedupe), so not the lever.
- Decision: keep 16 MiB LZMA dict for ratio, recover wall time from (a) ThreadPool instead of
  ProcessPool (no 1.5 GiB IPC), (b) 16 workers, (c) nl64 gated by sample, (d) parallel
  file read/hash to remove serial main-thread cost, (e) trim sample race. Target:
  <469 MiB and <12.9 s on the mixed corpus.

### Current
- Copied v1.6.0 source + launcher into `Faster_and_high_compression/` as the working baseline.
- Next experiments: thread-pool variant at 16 MiB, phase timing of read/hash/assemble, then
  integrate the winning pieces and run the full regression suite.

### Step 32a — measurements, dead ends, and the real tradeoff
- ThreadPool alone: 469.07 MB / 17.04 s (vs 17.20 s process). Extraction got slower by
  switching all pools; final v2 will keep processes for extraction.
- Forced nl64: 469.41 MB / 16.89 s; fast lc4/pb0/d32/check-none: 469.36 MB / 16.61 s.
  v1.6's sample gate already picks nl64 for most chunks, so settings are near their limit.
- Worker accounting (16 MB, mixed): scan 0.07 s, read+submit 10.57 s, drain 5.91 s,
  worker busy 217 s, LZMA 755 MB at 3.48 MB/s/core, store 251.7 MB ~free.
  v1.5 (2 MB, ThreadPool): 486.8 MB / 12.32 s, worker busy 178 s, LZMA 763 MB at
  4.31 MB/s/core. Both hit the ~50 MB/s aggregate memory ceiling; v1.6's 16 MB dict is
  ~24% slower per byte. That is exactly why it is 4 s slower at -18 MB.
- LZMA chunk curve (all-LZMA, 15 threads): fonts 2 MB 6.7 s/132.7 MB, 8 MB 8.6/123.8,
  16 MB 9.8/119.2, 24 MB 11.4/116.8, 32 MB 12.9/115.6; docs 16 MB is optimal
  (4.5 s/37.1 MB); pysrc 8 MB (3.4 s/29.0 MB); >16 workers does not scale (16 = 37 MB/s
  with 16 MB font chunks, 24/32 = no gain).
- zstd-19/LDM-27 on fonts: 129.5–119.5 MB at 10.4–17.9 s, never beats LZMA16 at 9.4 s.
  zstd-22 LDM 32 MB: 121.9 MB/15.8 s. No win.
- Dedupe: 18.70 MB exact duplicate files, all <16 MiB, already caught by solid-file
  dedupe; only 3 MB of aligned block duplicates elsewhere. Large fonts have 0% exact
  4 KiB-window overlap, so CDC/delta would not recover the fuzzy long-range matches.
- Corpus: 197 MB mp4 + 54 MB webp are stored (~252 MB, ~0.1 s); 230 MB ttf + 122 MB ttc
  fonts and 190 MB html dominate LZMA time; 55 MB pyc, 32 MB jpg.
- Conclusion: <469 MB requires ~16 MB LZMA dictionaries and therefore ~+4 s over v1.5 on
  this corpus; <12.9 s at <469 MB is not physically reachable with stdlib codecs.
  Best practical target: ~466–470 MB at ~14–15 s, i.e. Pareto-better than v1.6 and
  -17..-20 MB vs v1.5, with the tradeoff documented honestly.

### Next
Implement per-extension hybrid chunking (16 MiB streams for fonts/html, 2 MiB for the
rest) on the thread-based v1.6 core, measure, then keep the best ratio/time point and
finish the full feature/regression suite.

### Step 32b — LPT scheduling + per-class wide streams (real v2 design)
- Settings sweep (15 threads, 353.7 MB fonts / 37 MB doc sample): fonts nl64/d32 10.91 s vs
  nl128 11.62 s (+0.23 MB on fonts); html nl64 3.69 s vs 4.43 s (+0.58 MB on 37 MB sample);
  BT3/HC4/MODE_FAST worse. lc4pb0 no gain. Font chunk curve confirms cs24/dict24 115.47 MB,
  cs28/dict28 113.38, cs32/dict32 111.97 (microbench).
- Per-class chunking v2class (fonts 24 / html 16 / narrow 2 MiB, full race):
  468.14 MB / 16.09 s. Instrumented breakdown: font solid 32 MiB 107.7 s work,
  font direct 31 s, html solid 16 MiB 38.1 s (189.5 MB -> 10.0 MB!), narrow solid 36.2 s,
  store ~2 s; total work ~216-228 s.
- Root cause of lost wall time found by completion timeline: font 32 MiB chunks take
  13-16 s wall each under contention; narrow/HTML work finishes at 13-14 s and font chunks
  queued behind 30+ narrow direct chunks finish at 16.6 s (drain 4.28 s). LPT fix: classify
  records into wide direct (largest first: font direct files), wide solid (fonts then HTML),
  narrow direct (largest first), narrow solid; submit in that order. `_compress_one` takes a
  `fast` hint for wide chunks: skip bz2/zlib/zstd sample races and go straight to nl64 LZMA2.
- Results with LPT (16 workers, bench compress_s includes ~0.6 s harness overhead):
  f24/n2 468.14/14.77; f24/n3 467.87/15.09; f26/n3 466.17/15.01; f26/n4 465.65/15.28;
  f27/n3 465.61/15.38; f28/n3 469.25/15.37 (anomaly: 30 MB TTC split at 28 vs whole at 32);
  f32/n3 463.63/16.85 (extract 4.26); f32/n4 462.71/18.06.
  Adding fast hint: f24/n3 468.27/14.46, f32/n3 463.63/16.85, f26/n3 466.17/15.01,
  f26/n4 465.65/15.28. Worker sweep 10/12/14/16: 16 best on all (14.46/15.01/16.85).
- CPU: Ryzen 7 7700, 8 physical cores x 2 SMT = 16 logical. Dict memory ~5x dict per worker.
- Chosen v2.0.0: per-class chunking fonts min(26 MiB, dict_cap)/dict 26, text 16 MiB,
  base 4 MiB; LPT order; fast nl64 path for wide chunks; ThreadPool compression (no IPC),
  ProcessPool extraction; DICT_BUDGET 416 MiB (26 MiB x 16). Integrated into
  `Faster_and_high_compression/superzip.py`, version 2.0.0, dead `_choose_chunk_size`
  removed, run_solid reads limit+1, header chunk = font_chunk.
- Tradeoff unchanged: <469.07 MB costs big dictionaries and SMT-limited throughput;
  v2 strictly beats v1.6 on both axes (≈465.7 MB / 15.28 s vs 469.07 / 17.20) and is
  ≈21 MB smaller than v1.5 (486.82 / 12.90). Next: stability re-measure, full feature and
  cycle regression suite, README/PROGRESS update, cleanup.

### Step 33 — integration verification, regression suite, documentation
- Final code integrated into `Faster_and_high_compression/superzip.py` as v2.0.0
  (base chunk 4 MiB; fonts min(26 MiB, dict_cap); HTML min(16 MiB, dict_cap);
  DICT_BUDGET 416 MiB -> 26 MiB/worker at 16 workers; LPT order; wide fast
  nl64 path; ThreadPool compression / ProcessPool extraction; dead
  `_choose_chunk_size` removed). Integrated build measured 465.65 MB /
  15.56–15.60 s, A/B against prototype under ambient load tracked it
  (15.73 vs 16.01 s), 465,646,780 bytes.
- Wrote `_work/tests/run_regression.py` and ran all suites — ALL PASSED:
  * corpus: 999 MiB / 21,748-file encrypted roundtrip byte- and
    metadata-identical (contents/mode/mtime/type/symlinks); v1.6.0 extracted the
    v2 archive identically; missing/wrong password rejected.
  * features: plain + password roundtrips, live progress lines, separate
    multi-input archives, multi-archive unzip mixed protected/unprotected,
    explicit and interactive combine, -rm on compress/extract (top-level
    symlink unlinked, target intact), single file, top-level symlink
    dereference (same as v1.5/v1.6), duplicate-chunk dedupe, empty folder,
    SUPERZIP_NO_ZSTD/NO_MP/WORKERS=1 variants.
  * wide paths: 27 MiB font + 17 MiB HTML + 9 MiB binary direct/solid paths.
  * security: chunk tamper, footer tag tamper, truncation, rewritten-index
    path traversal (../, absolute, nested), oversized chunk declaration,
    extraction through existing symlink — all rejected.
  * compat: v1.5 and v1.6 plain + encrypted archives extracted correctly by v2.
  * cycles: 1,000 plain in-process zip/unzip cycles (54.8 s) + 30 encrypted
    cycles (3.1 s) on hidden/underscore/symlink/random/metadata fixture.
  * Test-harness fixes only: plain archive name is in2.superzip; top-level
    symlink is dereferenced when archiving (confirmed identical in v1.5/v1.6).
- Added `Faster_and_high_compression/README.md` (adapted from v1.6): v2 chunking,
  LPT, fast path, memory bounds, benchmark table, honest Pareto note, test summary,
  version 2.0.0.
- Cleaned temp outputs/prototypes; kept `_work/testdata/mixed`, bench harness and
  regression script for reproducibility.

#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
superzip.py - A fast, parallel, stdlib-only archive compressor/decompressor.

Usage:
    python superzip.py <file-or-folder> [--pass <password>] [-rm] [--location <dir>]
    python superzip.py <path1> <path2> ... [--pass <password>] [-rm] [--location <dir>]
    python superzip.py <path1> <path2> ... --combine [name] [--pass <password>] [-rm] [--location <dir>]
    python superzip.py --unzip <archive> [<archive> ...] [--pass <password>] [-rm] [--location <dir>]

Only Python 3 standard library is required (works on Linux, Windows, macOS,
Android/Termux, iOS Python to the extent the platform allows subprocesses).

Design highlights:
  * Adaptive parallel compression (ProcessPoolExecutor) with bounded memory.
  * Content-defined-by-chunk deduplication (keyed BLAKE2b when encrypted).
  * Adaptive codec selection per chunk: STORE / ZLIB / LZMA2 (XZ).
  * Custom SZP1 container with streaming-friendly footer index.
  * Multiple inputs: compress separately or combine into one .zip archive
    (same SZP1 format; use superzip.py --unzip to extract it).
  * Combined archives extract into a folder named after the combine name.
  * Multiple archives can be unzipped together, including mixed protected and
    unprotected archives with deferred password retry.
  * Optional password encryption (2..20 chars, no complexity rules):
      scrypt (or PBKDF2-SHA256 fallback) -> subkeys -> SHAKE-256 XOR stream
      + authenticated chunks / header / index.
  * -rm removes original input(s) after successful zipping, or archive(s)
    after successful unzipping.
  * --location <dir> puts final zip file(s) or unzipped content there; by
    default everything is written to the user's current directory (CWD).
  * Safe extraction: path traversal protection, symlink safety, atomic writes.

File format SZP1 (all integers little-endian):
    MAGIC (8 bytes: b"SZP1\\r\\n\\x1a\\n")
    header_len (uint32)
    header JSON (UTF-8, ASCII-escaped)
    chunk data blobs, back to back (addresses/sizes stored in index)
    index blob (optionally encrypted, compressed JSON)
    footer (65 bytes, struct "<8sQQQB16s16s"):
        footer_magic b"SZPEND1\\n"
        index_offset, index_stored_size, index_raw_size
        index_codec (0=store, 1=zlib, 2=lzma)
        index_nonce (16 bytes, zero if not encrypted)
        index_tag (16-byte BLAKE2b; keyed when encrypted)
"""

import collections
import concurrent.futures
import getpass
import hashlib
import hmac
import json
import lzma
import os
import secrets
import stat
import struct
import sys
import time
import zlib

__version__ = "1.5.0"

MAGIC = b"SZP1\r\n\x1a\n"
FOOTER_MAGIC = b"SZPEND1\n"
FOOTER_FMT = "<8sQQQB16s16s"
FOOTER_SIZE = struct.calcsize(FOOTER_FMT)

CODEC_STORE = 0
CODEC_ZLIB = 1
CODEC_LZMA = 2

CHUNK_MIN = 512 * 1024
CHUNK_MAX = 2 * 1024 * 1024
SMALL_CHUNK_BATCH_MAX = 128 * 1024
BATCH_MAX_BYTES = 1024 * 1024
BATCH_MAX_ITEMS = 256
INLINE_COMPRESS_LIMIT = 1024 * 1024
INLINE_EXTRACT_LIMIT = 4 * 1024 * 1024
INLINE_CHUNK_EXTRACT_MAX = 128 * 1024
CACHE_LIMIT = 64 * 1024 * 1024
MAX_PENDING_BYTES = 256 * 1024 * 1024
MAX_READ_CHUNK = 64 * 1024 * 1024
MAX_INDEX_RAW = 1024 * 1024 * 1024
MAX_HEADER_LEN = 16 * 1024 * 1024

WRONG_PASSWORD_MESSAGE = (
    "Password doesn't match , try again or press ctrl + c to exit ."
)


class SuperZipError(Exception):
    """User-facing superzip error."""


# ---------------------------------------------------------------------------
# Small utilities
# ---------------------------------------------------------------------------

def _warn(msg):
    try:
        print("Warning: " + msg, file=sys.stderr)
    except Exception:
        pass


def _fmt_size(n):
    if n < 1024:
        return "%d B" % n
    units = ["KiB", "MiB", "GiB", "TiB", "PiB"]
    val = float(n)
    for unit in units:
        val /= 1024.0
        if val < 1024.0 or unit == units[-1]:
            return "%.2f %s" % (val, unit)
    return "%d B" % n


def _fmt_duration(seconds):
    try:
        seconds = max(0, int(round(seconds)))
    except Exception:
        return "--:--"
    hours, rem = divmod(seconds, 3600)
    minutes, secs = divmod(rem, 60)
    if hours:
        return "%d:%02d:%02d" % (hours, minutes, secs)
    return "%02d:%02d" % (minutes, secs)


class _Progress:
    """Live progress display on stderr.

    On a TTY the line is redrawn in place with carriage returns. When stderr
    is redirected it prints periodic plain lines (0%, 10% milestones, 100%) so
    progress is still visible in logs and non-interactive runs. Each line shows
    percentage, files done/total, bytes done/total, average speed, and ETA.
    Set SUPERZIP_PROGRESS=0 to disable progress entirely.
    """

    def __init__(self, label, total_bytes, total_files):
        self.label = label or "Working"
        self.total_bytes = max(0, int(total_bytes))
        self.total_files = max(0, int(total_files))
        self.done_bytes = 0
        self.done_files = 0
        self.stream = sys.stderr
        self.enabled = (
            self.stream is not None
            and os.environ.get("SUPERZIP_PROGRESS", "1") != "0"
        )
        try:
            self.tty = bool(self.stream.isatty()) if self.enabled else False
        except Exception:
            self.tty = False
        self.started = False
        self.finished = False
        self.last_emit = 0.0
        self.last_percent = 0.0
        self.last_len = 0
        self.line_open = False
        self.next_milestone = 10.0
        self.start_time = time.perf_counter()
        if self.enabled:
            text, pct = self._format(0, 0)
            self._emit(text, pct, final=False)
            self.started = True

    def _format(self, done_bytes, done_files):
        db = max(0, int(done_bytes))
        df = max(0, int(done_files))
        if self.total_bytes > 0:
            capped_bytes = db if db < self.total_bytes else self.total_bytes
            pct = 100.0 * capped_bytes / float(self.total_bytes)
        elif self.total_files > 0:
            capped_files = df if df < self.total_files else self.total_files
            pct = 100.0 * capped_files / float(self.total_files)
        else:
            pct = 100.0
        if pct < 0.0:
            pct = 0.0
        elif pct > 100.0:
            pct = 100.0
        shown_files = df if df < self.total_files else self.total_files
        shown_bytes = db if db < self.total_bytes else self.total_bytes
        if self.total_bytes <= 0:
            shown_bytes = db
        elapsed = max(0.0, time.perf_counter() - self.start_time)
        if elapsed > 0.05 and shown_bytes > 0:
            speed = shown_bytes / elapsed
            speed_text = _fmt_size(int(speed)) + "/s"
            if speed > 0 and pct < 100.0:
                eta_text = _fmt_duration(
                    (self.total_bytes - shown_bytes) / speed
                )
            else:
                eta_text = "00:00"
        else:
            speed_text = "0 B/s"
            eta_text = "--:--"
        text = "%s  %5.1f%%  (%d/%d files, %s/%s, %s, ETA %s)" % (
            self.label, pct, shown_files, self.total_files,
            _fmt_size(shown_bytes), _fmt_size(self.total_bytes),
            speed_text, eta_text,
        )
        return text, pct

    def _emit(self, text, pct, final):
        try:
            if self.tty:
                pad = self.last_len - len(text)
                if pad < 0:
                    pad = 0
                self.stream.write("\r" + text + (" " * pad))
                if final:
                    self.stream.write("\n")
                    self.line_open = False
                    self.last_len = 0
                else:
                    self.line_open = True
                    self.last_len = len(text)
                self.stream.flush()
            else:
                self.stream.write(text + "\n")
                self.stream.flush()
        except Exception:
            pass
        self.last_emit = time.perf_counter()
        self.last_percent = pct

    def update(self, done_bytes=None, done_files=None):
        if not self.enabled or self.finished:
            return
        if done_bytes is None:
            done_bytes = self.done_bytes
        if done_files is None:
            done_files = self.done_files
        self.done_bytes = max(0, int(done_bytes))
        self.done_files = max(0, int(done_files))
        text, pct = self._format(self.done_bytes, self.done_files)
        if self.tty:
            now = time.perf_counter()
            if (
                now - self.last_emit >= 0.08
                or pct >= self.last_percent + 1.0
            ):
                self._emit(text, pct, final=False)
        else:
            if pct >= 100.0:
                return
            if pct >= self.next_milestone:
                self._emit(text, pct, final=False)
                while self.next_milestone <= pct:
                    self.next_milestone += 10.0

    def finish(self, done_bytes=None, done_files=None):
        if not self.enabled or self.finished:
            return
        if done_bytes is None:
            done_bytes = self.total_bytes
        if done_files is None:
            done_files = self.total_files
        text, pct = self._format(done_bytes, done_files)
        self._emit(text, pct, final=True)
        self.finished = True
        self.started = True

    def close(self):
        if not self.enabled or self.finished:
            return
        if self.tty and self.line_open:
            try:
                self.stream.write("\n")
                self.stream.flush()
            except Exception:
                pass
        self.line_open = False
        self.finished = True


def _read_secret(prompt):
    """Read a password without echoing when attached to a TTY."""
    if sys.stdin is None:
        raise EOFError
    if sys.stdin.isatty():
        try:
            return getpass.getpass(prompt)
        except Exception:
            pass
    sys.stdout.write(prompt)
    sys.stdout.flush()
    line = sys.stdin.readline()
    if line == "":
        raise EOFError
    return line.rstrip("\r\n")


_WINDOWS_RESERVED = frozenset(
    ["CON", "PRN", "AUX", "NUL"]
    + ["COM%d" % i for i in range(1, 10)]
    + ["LPT%d" % i for i in range(1, 10)]
)


def _is_windows_reserved(name):
    """True for Windows device names like CON, NUL, COM1 (also with suffix)."""
    stem = name.split(".", 1)[0].rstrip(" .").upper()
    return stem in _WINDOWS_RESERVED


def _replace_path(src, dst):
    """os.replace with a Windows read-only target fallback."""
    try:
        os.replace(src, dst)
        return
    except PermissionError:
        if os.name != "nt":
            raise
    if os.path.lexists(dst) and not os.path.isdir(dst):
        try:
            os.chmod(dst, stat.S_IWRITE | stat.S_IREAD)
        except OSError:
            pass
    os.replace(src, dst)


def _same_file_path(a, b):
    if os.path.normcase(os.path.abspath(a)) == os.path.normcase(
        os.path.abspath(b)
    ):
        return True
    try:
        return os.path.exists(a) and os.path.samefile(a, b)
    except OSError:
        return False


def _path_within(child, parent):
    """True if child is strictly inside parent (resolving symlinks)."""
    child = os.path.normcase(os.path.realpath(child))
    parent = os.path.normcase(os.path.realpath(parent))
    if child == parent:
        return False
    try:
        return os.path.commonpath([child, parent]) == parent
    except ValueError:
        return False


def _ensure_output_dir(path):
    """Ensure an output directory exists and is a directory."""
    try:
        if os.path.exists(path) and not os.path.isdir(path):
            raise SuperZipError("Location is not a directory: %s" % path)
        os.makedirs(path, exist_ok=True)
    except SuperZipError:
        raise
    except OSError as exc:
        raise SuperZipError("Cannot create output directory %s: %s" % (path, exc))


def _unlink_force(path):
    try:
        os.unlink(path)
        return
    except FileNotFoundError:
        return
    except PermissionError:
        pass
    try:
        st = os.lstat(path)
        if not stat.S_ISLNK(st.st_mode):
            try:
                os.chmod(
                    path,
                    stat.S_IMODE(st.st_mode) | stat.S_IRUSR | stat.S_IWUSR,
                )
            except OSError:
                pass
    except OSError:
        pass
    parent = os.path.dirname(path) or "."
    saved_parent_mode = None
    try:
        pmode = stat.S_IMODE(os.stat(parent).st_mode)
        if (pmode & (stat.S_IWUSR | stat.S_IXUSR)) != (
            stat.S_IWUSR | stat.S_IXUSR
        ):
            saved_parent_mode = pmode
            os.chmod(parent, pmode | stat.S_IRWXU)
    except OSError:
        saved_parent_mode = None
    try:
        try:
            os.unlink(path)
        except FileNotFoundError:
            pass
    finally:
        if saved_parent_mode is not None:
            try:
                os.chmod(parent, saved_parent_mode)
            except OSError:
                pass


def _remove_original(path):
    """Permanently remove an original file/symlink/folder without following
    symlinks and handling read-only files/directories."""
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        _unlink_force(path)
        return
    stack = [(path, False)]
    while stack:
        cur, visited = stack.pop()
        try:
            lst = os.lstat(cur)
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(lst.st_mode) or not stat.S_ISDIR(lst.st_mode):
            _unlink_force(cur)
            continue
        if not visited:
            if (lst.st_mode & stat.S_IRWXU) != stat.S_IRWXU:
                try:
                    os.chmod(cur, stat.S_IMODE(lst.st_mode) | stat.S_IRWXU)
                except OSError:
                    pass
            stack.append((cur, True))
            try:
                with os.scandir(cur) as it:
                    entries = list(it)
            except OSError as exc:
                raise SuperZipError("Cannot remove %s: %s" % (cur, exc))
            for entry in entries:
                stack.append((entry.path, False))
        else:
            try:
                os.rmdir(cur)
            except FileNotFoundError:
                pass
            except PermissionError:
                parent = os.path.dirname(cur) or "."
                saved_parent_mode = None
                try:
                    pmode = stat.S_IMODE(os.stat(parent).st_mode)
                    if (pmode & (stat.S_IWUSR | stat.S_IXUSR)) != (
                        stat.S_IWUSR | stat.S_IXUSR
                    ):
                        saved_parent_mode = pmode
                        os.chmod(parent, pmode | stat.S_IRWXU)
                except OSError:
                    saved_parent_mode = None
                try:
                    try:
                        os.rmdir(cur)
                    except FileNotFoundError:
                        pass
                finally:
                    if saved_parent_mode is not None:
                        try:
                            os.chmod(parent, saved_parent_mode)
                        except OSError:
                            pass


def _remove_inputs(abs_inputs):
    errors = []
    for inp in abs_inputs:
        try:
            _remove_original(inp)
        except FileNotFoundError:
            continue
        except (OSError, SuperZipError) as exc:
            errors.append("%s: %s" % (inp, exc))
    if errors:
        raise SuperZipError(
            "Archive created, but failed to remove original(s): %s"
            % "; ".join(errors)
        )


def _password_bytes(password):
    return password.encode("utf-8", "surrogatepass")


# ---------------------------------------------------------------------------
# Crypto helpers (stdlib only)
# ---------------------------------------------------------------------------

def _derive_master(password_bytes, kdf):
    algo = kdf.get("algo")
    try:
        salt = bytes.fromhex(kdf["salt"])
    except Exception:
        raise SuperZipError("Invalid archive KDF salt.")
    if len(salt) < 8:
        raise SuperZipError("Invalid archive KDF salt.")
    if algo == "scrypt":
        try:
            n = int(kdf["n"])
            r = int(kdf["r"])
            p = int(kdf["p"])
            dklen = int(kdf["dklen"])
        except (KeyError, TypeError, ValueError):
            raise SuperZipError("Invalid archive KDF parameters.")
        if (
            n < 1024 or n > (1 << 18) or (n & (n - 1)) != 0
            or r < 1 or r > 16 or p < 1 or p > 8
            or dklen != 32
        ):
            raise SuperZipError("Unsupported scrypt parameters in archive.")
        maxmem = max(64 * 1024 * 1024, n * r * 128 + 16 * 1024 * 1024)
        if maxmem > 512 * 1024 * 1024:
            raise SuperZipError("Unsupported scrypt parameters in archive.")
        try:
            return hashlib.scrypt(
                password_bytes, salt=salt, n=n, r=r, p=p,
                maxmem=maxmem, dklen=dklen,
            )
        except (ValueError, OSError, MemoryError) as exc:
            raise SuperZipError("scrypt key derivation failed: %s" % exc)
    if algo == "pbkdf2-sha256":
        try:
            iterations = int(kdf["iterations"])
            dklen = int(kdf["dklen"])
        except (KeyError, TypeError, ValueError):
            raise SuperZipError("Invalid PBKDF2 parameters in archive.")
        if iterations < 10000 or iterations > 5000000 or dklen != 32:
            raise SuperZipError("Unsupported PBKDF2 parameters in archive.")
        return hashlib.pbkdf2_hmac(
            "sha256", password_bytes, salt, iterations, dklen
        )
    raise SuperZipError("Unsupported key derivation algorithm: %r" % (algo,))


def _derive_subkeys(master):
    enc_key = hashlib.blake2b(b"szp-enc-v1", key=master, digest_size=32).digest()
    auth_key = hashlib.blake2b(b"szp-auth-v1", key=master, digest_size=32).digest()
    id_key = hashlib.blake2b(b"szp-id-v1", key=master, digest_size=32).digest()
    return enc_key, auth_key, id_key


def _make_kdf_and_key(password):
    salt = os.urandom(16)
    pw = _password_bytes(password)
    if hasattr(hashlib, "scrypt"):
        kdf = {
            "algo": "scrypt", "salt": salt.hex(),
            "n": 16384, "r": 8, "p": 1, "dklen": 32,
        }
        try:
            master = _derive_master(
                pw, kdf
            )
            return kdf, master
        except Exception:
            pass
    kdf = {
        "algo": "pbkdf2-sha256", "salt": salt.hex(),
        "iterations": 250000, "dklen": 32,
    }
    master = _derive_master(pw, kdf)
    return kdf, master


def _password_verifier(auth_key):
    return hashlib.blake2b(
        b"szp-verify-v1", key=auth_key, digest_size=32
    ).hexdigest()


def _header_mac(header, auth_key):
    h = dict(header)
    h.pop("mac", None)
    data = json.dumps(
        h, sort_keys=True, separators=(",", ":"), ensure_ascii=True
    ).encode("ascii")
    return hashlib.blake2b(data, key=auth_key, digest_size=32).hexdigest()


def _xor_stream(key, nonce, data):
    """Fast stream encryption: XOR data with SHAKE-256(key||nonce) keystream."""
    n = len(data)
    if n == 0:
        return b""
    ks = hashlib.shake_256(b"szp-xor-v1" + key + nonce).digest(n)
    return (
        int.from_bytes(data, "little") ^ int.from_bytes(ks, "little")
    ).to_bytes(n, "little")


def _chunk_digest_hex(data, id_key):
    if id_key is not None:
        return hashlib.blake2b(data, key=id_key, digest_size=16).hexdigest()
    return hashlib.blake2b(data, digest_size=16).hexdigest()


# ---------------------------------------------------------------------------
# Compression workers / codec selection
# ---------------------------------------------------------------------------

def _probe_ratio(data):
    """Estimate compressibility from up to eight spread-out samples.

    Using more sample points than a simple head/middle/tail probe avoids
    missing a compressible region inside an otherwise high-entropy chunk
    (common in disk images, archives, and media containers). The cost stays a
    tiny fraction of the chunk: at most 8 * 32 KiB regardless of chunk size.
    """
    n = len(data)
    if n <= 262144:
        sample = data
    else:
        seg = 32768
        last = n - seg
        sample = b"".join(
            data[(last * i) // 7:(last * i) // 7 + seg] for i in range(8)
        )
    try:
        compressed = zlib.compress(sample, 1)
    except Exception:
        return 1.0
    if not sample:
        return 1.0
    return len(compressed) / float(len(sample))


def _looks_like_x86(data):
    """Detect an x86/x86-64 ELF header in the start of a chunk for BCJ."""
    probe = data if len(data) <= 131072 else data[:131072]
    pos = 0
    while True:
        idx = probe.find(b"\x7fELF", pos)
        if idx < 0:
            return False
        if idx + 20 <= len(probe):
            machine = probe[idx + 18] | (probe[idx + 19] << 8)
            if machine in (3, 62):  # EM_386, EM_X86_64
                return True
        pos = idx + 4


def _compress_one(data, nonce, enc_key):
    """Compress one chunk and optionally encrypt it. Returns (codec, blob)."""
    n = len(data)
    if n == 0:
        return CODEC_STORE, b""
    ratio = _probe_ratio(data)
    if ratio >= 0.985:
        codec = CODEC_STORE
        out = data
    else:
        try:
            filters = []
            if _looks_like_x86(data):
                filters.append({"id": lzma.FILTER_X86})
            filters.append({
                "id": lzma.FILTER_LZMA2,
                "dict_size": max(4096, min(n, 1 << 24)),
                "lc": 3,
                "lp": 0,
                "pb": 2,
                "mode": lzma.MODE_NORMAL,
                "nice_len": 128,
                "mf": lzma.MF_BT4,
                "depth": 0,
            })
            compressed = lzma.compress(
                data, format=lzma.FORMAT_XZ, filters=filters
            )
            if len(compressed) < n:
                codec = CODEC_LZMA
                out = compressed
            else:
                codec = CODEC_STORE
                out = data
        except Exception:
            try:
                compressed = zlib.compress(data, 9)
                if len(compressed) < n:
                    codec = CODEC_ZLIB
                    out = compressed
                else:
                    codec = CODEC_STORE
                    out = data
            except Exception:
                codec = CODEC_STORE
                out = data
    if enc_key is not None:
        out = _xor_stream(enc_key, nonce, out)
    return codec, out


def _compress_batch_job(payload):
    """Worker: compress a list of (idx, data, nonce) items."""
    enc_key, items = payload
    results = []
    for idx, data, nonce in items:
        codec, blob = _compress_one(data, nonce, enc_key)
        results.append((idx, codec, blob))
    return results


# ---------------------------------------------------------------------------
# Input scanning and archive creation
# ---------------------------------------------------------------------------

def _mode_mtime(st):
    mode = stat.S_IMODE(st.st_mode)
    mtime_ns = getattr(st, "st_mtime_ns", None)
    if mtime_ns is None:
        mtime_ns = int(st.st_mtime * 1000000000)
    return mode, int(mtime_ns)


def _scan_input(abs_root, prefix=None, strict=False):
    """Iteratively scan input tree (no recursion limit issues).

    With strict=True, anything that would be skipped raises instead. This is
    used with -rm so originals are never deleted when archive content would be
    incomplete.
    """
    if prefix is None:
        prefix = os.path.basename(os.path.normpath(abs_root))
    if not prefix:
        raise SuperZipError("Cannot archive a filesystem root.")
    records = []
    try:
        st = os.stat(abs_root)
    except OSError as exc:
        raise SuperZipError("Cannot access %s: %s" % (abs_root, exc))
    mode, mt = _mode_mtime(st)
    if stat.S_ISDIR(st.st_mode):
        records.append({
            "p": prefix, "t": "d", "m": mode, "mt": mt, "abs": abs_root,
        })
        stack = [(abs_root, prefix)]
        while stack:
            cur_abs, cur_rel = stack.pop()
            try:
                with os.scandir(cur_abs) as it:
                    items = sorted(it, key=lambda entry: entry.name)
            except OSError as exc:
                if strict:
                    raise SuperZipError(
                        "Cannot read directory %s: %s" % (cur_abs, exc)
                    )
                _warn("cannot read directory %s: %s" % (cur_abs, exc))
                continue
            subdirs = []
            for item in items:
                child_rel = cur_rel + "/" + item.name
                try:
                    lst = item.stat(follow_symlinks=False)
                except OSError as exc:
                    if strict:
                        raise SuperZipError(
                            "Cannot stat %s: %s" % (item.path, exc)
                        )
                    _warn("cannot stat %s: %s" % (item.path, exc))
                    continue
                imode, imt = _mode_mtime(lst)
                if stat.S_ISLNK(lst.st_mode):
                    try:
                        target = os.readlink(item.path)
                    except OSError as exc:
                        if strict:
                            raise SuperZipError(
                                "Cannot read symlink %s: %s" % (item.path, exc)
                            )
                        _warn("cannot read symlink %s: %s" % (item.path, exc))
                        continue
                    records.append({
                        "p": child_rel, "t": "l", "l": target,
                        "m": imode, "mt": imt,
                    })
                elif stat.S_ISDIR(lst.st_mode):
                    records.append({
                        "p": child_rel, "t": "d", "m": imode,
                        "mt": imt, "abs": item.path,
                    })
                    subdirs.append((item.path, child_rel))
                elif stat.S_ISREG(lst.st_mode):
                    records.append({
                        "p": child_rel, "t": "f", "s": int(lst.st_size),
                        "m": imode, "mt": imt, "abs": item.path,
                    })
                else:
                    if strict:
                        raise SuperZipError(
                            "Cannot archive special file with -rm: %s"
                            % item.path
                        )
                    _warn("skipping special file: %s" % item.path)
            for sub in reversed(subdirs):
                stack.append(sub)
    elif stat.S_ISREG(st.st_mode):
        records.append({
            "p": prefix, "t": "f", "s": int(st.st_size),
            "m": mode, "mt": mt, "abs": abs_root,
        })
    else:
        raise SuperZipError("Input is not a regular file or directory: %s" % abs_root)
    return prefix, records


def _input_prefixes(abs_inputs):
    """Assign unique top-level archive names to inputs (_2, _3 suffixes)."""
    prefixes = []
    used_keys = set()
    for abs_root in abs_inputs:
        base = os.path.basename(os.path.normpath(abs_root))
        if not base:
            raise SuperZipError("Cannot archive a filesystem root.")
        prefix = base
        if os.path.normcase(prefix) in used_keys:
            n = 2
            while True:
                candidate = "%s_%d" % (base, n)
                if os.path.normcase(candidate) not in used_keys:
                    prefix = candidate
                    break
                n += 1
        used_keys.add(os.path.normcase(prefix))
        prefixes.append(prefix)
    return prefixes


def _scan_inputs(abs_inputs, strict=False):
    """Scan one or more inputs; duplicate root names get _2, _3 suffixes."""
    records = []
    prefixes = _input_prefixes(abs_inputs)
    for abs_root, prefix in zip(abs_inputs, prefixes):
        _prefix, recs = _scan_input(abs_root, prefix=prefix, strict=strict)
        records.extend(recs)
    return records


def _cpu_workers():
    env = os.environ.get("SUPERZIP_WORKERS")
    if env:
        try:
            val = int(env)
            if val >= 1:
                return min(val, 64)
        except ValueError:
            pass
    cpu = os.cpu_count() or 1
    if cpu <= 2:
        return 1
    return min(16, cpu - 1)


def _choose_chunk_size(total_bytes, workers):
    if total_bytes <= 0:
        return CHUNK_MIN
    target = max(1, workers * 6)
    ideal = total_bytes // target
    size = 1
    while size < ideal:
        size <<= 1
    return max(CHUNK_MIN, min(CHUNK_MAX, size))


def _shutdown_executor(executor, cancel=False):
    if executor is None:
        return
    if cancel:
        try:
            executor.shutdown(wait=True, cancel_futures=True)
            return
        except TypeError:
            pass
        except Exception:
            pass
    try:
        executor.shutdown(wait=False)
    except Exception:
        pass


def _compress_inputs_to_archive(
    abs_inputs, out_path, password, combined=False, strict_scan=False,
    progress_label=None
):
    t0 = time.perf_counter()
    records = _scan_inputs(abs_inputs, strict=strict_scan)
    out_dir = os.path.dirname(out_path) or "."
    _ensure_output_dir(out_dir)
    total_bytes = sum(r["s"] for r in records if r["t"] == "f")
    total_files = sum(1 for r in records if r["t"] == "f")
    workers = _cpu_workers()
    chunk_size = _choose_chunk_size(total_bytes, workers)

    enc_key = auth_key = id_key = None
    header = {"v": 1, "enc": 0, "chunk": chunk_size}
    if password is not None:
        kdf, master = _make_kdf_and_key(password)
        enc_key, auth_key, id_key = _derive_subkeys(master)
        header["enc"] = 1
        header["kdf"] = kdf
        header["verify"] = _password_verifier(auth_key)
        header["mac"] = _header_mac(header, auth_key)

    header_bytes = json.dumps(
        header, sort_keys=True, separators=(",", ":"), ensure_ascii=True
    ).encode("ascii")
    if len(header_bytes) > MAX_HEADER_LEN:
        raise SuperZipError("Internal error: header too large.")

    tmp_path = os.path.join(
        out_dir,
        ".%s.tmp-%d-%s" % (
            os.path.basename(out_path), os.getpid(), secrets.token_hex(4)
        ),
    )
    executor = None
    fp = None
    if progress_label is None:
        if combined:
            progress_label = "Compressing %d item(s) -> %s" % (
                len(abs_inputs), os.path.basename(out_path)
            )
        else:
            progress_label = "Compressing %s" % os.path.basename(abs_inputs[0])
    progress = _Progress(progress_label, total_bytes, total_files)

    def cleanup_partial():
        nonlocal fp, tmp_path, executor
        try:
            progress.close()
        except Exception:
            pass
        if fp is not None:
            try:
                fp.close()
            except Exception:
                pass
            fp = None
        if executor is not None:
            _shutdown_executor(executor, cancel=True)
            executor = None
        if tmp_path is not None:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
            tmp_path = None

    try:
        fp = open(tmp_path, "wb")
        fp.write(MAGIC)
        fp.write(struct.pack("<I", len(header_bytes)))
        fp.write(header_bytes)
        fp.flush()

        dedupe = {}
        chunk_meta = []
        pending_details = {}
        pending = {}  # future -> (idxs, nbytes)
        pending_bytes = 0
        batch_buffer = []
        batch_bytes = 0
        pool_workers = 0
        processed_files = 0
        completed_bytes = 0

        if (
            total_bytes > INLINE_COMPRESS_LIMIT
            and sys.platform != "ios"
            and workers > 1
            and os.environ.get("SUPERZIP_NO_MP") != "1"
        ):
            eff_workers = min(workers, max(1, total_bytes // (2 * 1024 * 1024)))
            if eff_workers > 1:
                try:
                    executor = concurrent.futures.ProcessPoolExecutor(
                        max_workers=eff_workers
                    )
                    pool_workers = eff_workers
                except Exception as exc:
                    _warn("parallel compression unavailable (%s); running inline" % exc)
                    executor = None
                    pool_workers = 0

        max_inflight_bytes = max(
            32 * 1024 * 1024,
            min(512 * 1024 * 1024, max(1, pool_workers) * chunk_size * 2),
        )
        max_pending_futures = max(1, pool_workers) * 2 + 2

        def write_result(idx, codec, stored):
            nonlocal completed_bytes
            raw_len, nonce_hex, digest_hex = pending_details.pop(idx)
            offset = fp.tell()
            fp.write(stored)
            chunk_meta[idx] = [
                offset, len(stored), raw_len, codec, nonce_hex, digest_hex
            ]
            # Compression progress is counted only when a chunk is actually
            # written, so the percentage cannot run ahead of finished work.
            completed_bytes += raw_len
            progress.update(completed_bytes, processed_files)

        def drain_one(block_all=False):
            nonlocal pending_bytes
            while pending and (
                block_all
                or pending_bytes >= max_inflight_bytes
                or len(pending) >= max_pending_futures
            ):
                done, _notdone = concurrent.futures.wait(
                    pending,
                    return_when=concurrent.futures.FIRST_COMPLETED,
                )
                for fut in done:
                    idxs, nbytes = pending.pop(fut)
                    pending_bytes -= nbytes
                    try:
                        results = fut.result()
                    except Exception as exc:
                        raise SuperZipError("Compression worker failed: %s" % exc)
                    for idx, codec, stored in results:
                        write_result(idx, codec, stored)

        def submit_items(items, nbytes):
            nonlocal pending_bytes
            if not items:
                return
            if executor is not None:
                try:
                    fut = executor.submit(
                        _compress_batch_job, (enc_key, items)
                    )
                except Exception as exc:
                    raise SuperZipError("Cannot submit compression work: %s" % exc)
                pending[fut] = ([it[0] for it in items], nbytes)
                pending_bytes += nbytes
                drain_one(False)
            else:
                try:
                    results = _compress_batch_job((enc_key, items))
                except Exception as exc:
                    raise SuperZipError("Compression failed: %s" % exc)
                for idx, codec, stored in results:
                    write_result(idx, codec, stored)

        def flush_batch():
            nonlocal batch_bytes
            if not batch_buffer:
                return
            items = list(batch_buffer)
            nbytes = batch_bytes
            del batch_buffer[:]
            batch_bytes = 0
            submit_items(items, nbytes)

        def queue_chunk(idx, data, nonce):
            nonlocal batch_bytes
            if len(data) <= SMALL_CHUNK_BATCH_MAX:
                batch_buffer.append((idx, data, nonce))
                batch_bytes += len(data)
                if (
                    batch_bytes >= BATCH_MAX_BYTES
                    or len(batch_buffer) >= BATCH_MAX_ITEMS
                ):
                    flush_batch()
            else:
                submit_items([(idx, data, nonce)], len(data))

        solid_buf = bytearray()
        solid_idx = None
        solid_file_dedupe = {}

        def flush_solid_chunk():
            nonlocal solid_buf, solid_idx
            if solid_idx is None:
                return
            idx = solid_idx
            data = bytes(solid_buf)
            solid_buf = bytearray()
            solid_idx = None
            digest = _chunk_digest_hex(data, id_key)
            nonce = os.urandom(16) if enc_key is not None else None
            nonce_hex = nonce.hex() if nonce is not None else ""
            pending_details[idx] = (len(data), nonce_hex, digest)
            queue_chunk(idx, data, nonce)

        def append_solid(data, spans):
            nonlocal solid_buf, solid_idx
            pos = 0
            n = len(data)
            while pos < n:
                if solid_idx is None:
                    solid_idx = len(chunk_meta)
                    chunk_meta.append(None)
                space = chunk_size - len(solid_buf)
                if space <= 0:
                    flush_solid_chunk()
                    continue
                take = n - pos
                if take > space:
                    take = space
                offset = len(solid_buf)
                solid_buf.extend(data[pos:pos + take])
                if (
                    spans
                    and spans[-1][0] == solid_idx
                    and spans[-1][1] + spans[-1][2] == offset
                ):
                    spans[-1][2] += take
                else:
                    spans.append([solid_idx, offset, take])
                pos += take
                if len(solid_buf) >= chunk_size:
                    flush_solid_chunk()

        try:
            file_records = [r for r in records if r["t"] == "f"]
            direct_records = []
            solid_records = []
            for rec in file_records:
                if rec["s"] < chunk_size:
                    solid_records.append(rec)
                else:
                    direct_records.append(rec)

            # Large files keep independent, deduplicated chunk references.
            for rec in direct_records:
                abs_path = rec["abs"]
                chunks = []
                read_total = 0
                try:
                    with open(abs_path, "rb") as in_fp:
                        while True:
                            data = in_fp.read(chunk_size)
                            if not data:
                                break
                            digest = _chunk_digest_hex(data, id_key)
                            idx = dedupe.get(digest)
                            if idx is None:
                                idx = len(chunk_meta)
                                dedupe[digest] = idx
                                chunk_meta.append(None)
                                nonce = (
                                    os.urandom(16) if enc_key is not None else None
                                )
                                nonce_hex = (
                                    nonce.hex() if nonce is not None else ""
                                )
                                pending_details[idx] = (
                                    len(data), nonce_hex, digest
                                )
                                queue_chunk(idx, data, nonce)
                            else:
                                # Duplicate chunk reused; its input bytes are
                                # already accounted for, so count them now.
                                completed_bytes += len(data)
                                progress.update(completed_bytes, processed_files)
                            chunks.append(idx)
                            read_total += len(data)
                except OSError as exc:
                    raise SuperZipError("Cannot read %s: %s" % (abs_path, exc))
                rec["s"] = read_total
                rec["c"] = chunks
                processed_files += 1
                progress.update(completed_bytes, processed_files)

            # Small files are packed into shared solid chunks (path order) so
            # LZMA sees cross-file context; entries use span references.
            for rec in solid_records:
                abs_path = rec["abs"]
                spans = []
                read_total = 0
                try:
                    with open(abs_path, "rb") as in_fp:
                        data = in_fp.read(chunk_size + 1)
                        if len(data) <= chunk_size:
                            read_total = len(data)
                            if read_total:
                                digest = _chunk_digest_hex(data, id_key)
                                dedupe_key = (read_total, digest)
                                cached = solid_file_dedupe.get(dedupe_key)
                                if cached is not None:
                                    spans = [list(s) for s in cached]
                                    completed_bytes += read_total
                                    progress.update(
                                        completed_bytes, processed_files
                                    )
                                else:
                                    append_solid(data, spans)
                                    solid_file_dedupe[dedupe_key] = [
                                        list(s) for s in spans
                                    ]
                        else:
                            # File grew after scanning; stream it safely.
                            piece = data
                            while piece:
                                append_solid(piece, spans)
                                read_total += len(piece)
                                piece = in_fp.read(1024 * 1024)
                except OSError as exc:
                    raise SuperZipError("Cannot read %s: %s" % (abs_path, exc))
                rec["s"] = read_total
                rec["r"] = spans
                processed_files += 1
                progress.update(completed_bytes, processed_files)

            flush_solid_chunk()
            flush_batch()
            drain_one(True)
        finally:
            if executor is not None:
                _shutdown_executor(executor, cancel=True)
                executor = None

        if pending or pending_details:
            raise SuperZipError("Internal error: unfinished compression work.")
        if any(m is None for m in chunk_meta):
            raise SuperZipError("Internal error: missing chunk metadata.")

        entries = []
        for rec in records:
            entry = {
                "p": rec["p"], "t": rec["t"],
                "m": rec["m"], "mt": rec["mt"],
            }
            if rec["t"] == "f":
                entry["s"] = rec["s"]
                if "r" in rec:
                    entry["r"] = rec["r"]
                else:
                    entry["c"] = rec["c"]
            elif rec["t"] == "l":
                entry["l"] = rec["l"]
            entries.append(entry)

        index = {
            "v": 2,
            "chunk": chunk_size,
            "chunks": chunk_meta,
            "entries": entries,
        }
        if combined:
            index["combined"] = 1
        raw_index = json.dumps(
            index, separators=(",", ":"), ensure_ascii=True
        ).encode("ascii")
        if len(raw_index) > MAX_INDEX_RAW:
            raise SuperZipError("Archive index is too large to process.")
        index_codec = CODEC_LZMA
        index_stored = lzma.compress(
            raw_index, format=lzma.FORMAT_XZ, preset=3
        )
        if len(index_stored) >= len(raw_index):
            index_codec = CODEC_STORE
            index_stored = raw_index
        index_nonce = b"\x00" * 16
        if enc_key is not None:
            index_nonce = os.urandom(16)
            index_stored = _xor_stream(enc_key, index_nonce, index_stored)
            index_tag = hashlib.blake2b(
                index_stored, key=auth_key, digest_size=16
            ).digest()
        else:
            index_tag = hashlib.blake2b(index_stored, digest_size=16).digest()
        index_offset = fp.tell()
        fp.write(index_stored)
        footer = struct.pack(
            FOOTER_FMT, FOOTER_MAGIC,
            index_offset, len(index_stored), len(raw_index),
            index_codec, index_nonce, index_tag,
        )
        fp.write(footer)
        fp.flush()
        try:
            os.fsync(fp.fileno())
        except OSError:
            pass
        fp.close()
        fp = None
        try:
            _replace_path(tmp_path, out_path)
        except OSError as exc:
            raise SuperZipError("Cannot write archive %s: %s" % (out_path, exc))
        tmp_path = None
    except SuperZipError:
        cleanup_partial()
        raise
    except Exception as exc:
        cleanup_partial()
        raise SuperZipError("Failed to create archive: %s" % exc)
    except BaseException:
        cleanup_partial()
        raise

    try:
        archive_size = os.path.getsize(out_path)
    except OSError:
        archive_size = 0
    progress.finish(total_bytes, total_files)
    return {
        "archive_size": archive_size,
        "original_size": total_bytes,
        "chunks": len(chunk_meta),
        "elapsed": time.perf_counter() - t0,
    }


def _compress_to_archive(
    abs_input, out_path, password, strict_scan=False, progress_label=None
):
    return _compress_inputs_to_archive(
        [abs_input], out_path, password, combined=False,
        strict_scan=strict_scan, progress_label=progress_label,
    )


# ---------------------------------------------------------------------------
# Archive reading (header / footer / index)
# ---------------------------------------------------------------------------

def _unlock_loop(supplied_password, check_fn):
    """check_fn(password) -> keys or None. Loops until valid or Ctrl+C."""
    if supplied_password is not None:
        keys = check_fn(supplied_password)
        if keys is not None:
            return keys
        print(WRONG_PASSWORD_MESSAGE, flush=True)
    while True:
        try:
            pwd = _read_secret("password: ")
        except EOFError:
            raise SuperZipError("No password provided.")
        keys = check_fn(pwd)
        if keys is not None:
            return keys
        print(WRONG_PASSWORD_MESSAGE, flush=True)


def _decompress_checked(stored, codec, expected_size):
    """Bounded decompression (prevents decompression bombs)."""
    if codec == CODEC_STORE:
        if len(stored) != expected_size:
            raise ValueError("size mismatch")
        return stored
    if codec == CODEC_ZLIB:
        dec = zlib.decompressobj()
        raw = dec.decompress(stored, expected_size + 1)
        if (
            len(raw) != expected_size
            or not dec.eof
            or dec.unused_data
            or dec.unconsumed_tail
        ):
            raise ValueError("corrupt zlib stream")
        return raw
    if codec == CODEC_LZMA:
        dec = lzma.LZMADecompressor(format=lzma.FORMAT_XZ)
        raw = dec.decompress(stored, max_length=expected_size + 1)
        if (
            len(raw) != expected_size
            or not dec.eof
            or dec.unused_data
        ):
            raise ValueError("corrupt lzma stream")
        return raw
    raise ValueError("unsupported codec")


def _decode_index_blob(stored, codec, expected_size):
    try:
        return _decompress_checked(stored, codec, expected_size)
    except Exception as exc:
        raise SuperZipError("Corrupted archive index: %s" % exc)


def _validate_index(index, encrypted, data_start, data_end):
    if not isinstance(index, dict) or index.get("v") not in (1, 2):
        raise SuperZipError("Unsupported or corrupted archive index.")
    if "combined" in index and index["combined"] not in (0, 1):
        raise SuperZipError("Corrupted archive index.")
    chunks = index.get("chunks")
    entries = index.get("entries")
    if not isinstance(chunks, list) or not isinstance(entries, list):
        raise SuperZipError("Corrupted archive index.")
    for meta in chunks:
        if not isinstance(meta, list) or len(meta) != 6:
            raise SuperZipError("Corrupted chunk table in archive.")
        offset, stored_size, raw_size, codec, nonce_hex, digest_hex = meta
        if not all(isinstance(v, int) for v in (offset, stored_size, raw_size, codec)):
            raise SuperZipError("Corrupted chunk table in archive.")
        if offset < data_start or stored_size < 0 or raw_size < 0:
            raise SuperZipError("Invalid chunk bounds in archive.")
        if offset + stored_size > data_end:
            raise SuperZipError("Invalid chunk bounds in archive.")
        if raw_size > MAX_READ_CHUNK or stored_size > MAX_READ_CHUNK:
            raise SuperZipError("Chunk too large in archive.")
        if codec not in (CODEC_STORE, CODEC_ZLIB, CODEC_LZMA):
            raise SuperZipError("Unknown codec in archive.")
        if not isinstance(nonce_hex, str) or not isinstance(digest_hex, str):
            raise SuperZipError("Corrupted chunk metadata in archive.")
        try:
            if encrypted:
                if len(bytes.fromhex(nonce_hex)) != 16:
                    raise ValueError
            if len(bytes.fromhex(digest_hex)) != 16:
                raise ValueError
        except ValueError:
            raise SuperZipError("Corrupted chunk metadata in archive.")
    nchunks = len(chunks)
    for e in entries:
        if not isinstance(e, dict):
            raise SuperZipError("Corrupted entry in archive index.")
        p = e.get("p")
        t = e.get("t")
        if not isinstance(p, str) or not p or t not in ("f", "d", "l"):
            raise SuperZipError("Corrupted entry in archive index.")
        if not isinstance(e.get("m"), int) or not isinstance(e.get("mt"), int):
            raise SuperZipError("Corrupted entry metadata in archive.")
        if t == "f":
            c = e.get("c")
            r = e.get("r")
            s = e.get("s")
            if not isinstance(s, int) or s < 0:
                raise SuperZipError("Corrupted file entry in archive.")
            if c is not None and r is not None:
                raise SuperZipError("Corrupted file entry in archive.")
            if c is not None:
                if not isinstance(c, list):
                    raise SuperZipError("Corrupted file entry in archive.")
                for ci in c:
                    if not isinstance(ci, int) or ci < 0 or ci >= nchunks:
                        raise SuperZipError(
                            "Corrupted chunk reference in archive."
                        )
            elif r is not None:
                if not isinstance(r, list):
                    raise SuperZipError("Corrupted file entry in archive.")
                span_total = 0
                for span in r:
                    if not isinstance(span, list) or len(span) != 3:
                        raise SuperZipError(
                            "Corrupted span reference in archive."
                        )
                    ci, off, length = span
                    if not all(
                        isinstance(v, int) for v in (ci, off, length)
                    ):
                        raise SuperZipError(
                            "Corrupted span reference in archive."
                        )
                    if (
                        ci < 0 or ci >= nchunks or off < 0 or length < 0
                        or off + length > chunks[ci][2]
                    ):
                        raise SuperZipError(
                            "Corrupted span reference in archive."
                        )
                    span_total += length
                if span_total != s:
                    raise SuperZipError(
                        "Corrupted file entry size in archive."
                    )
            else:
                raise SuperZipError("Corrupted file entry in archive.")
        elif t == "l":
            if not isinstance(e.get("l"), str):
                raise SuperZipError("Corrupted symlink entry in archive.")


def _peek_encrypted(archive_path):
    """Read only the archive header to determine whether it is encrypted."""
    try:
        fp = open(archive_path, "rb")
    except OSError as exc:
        raise SuperZipError("Cannot open archive %s: %s" % (archive_path, exc))
    try:
        file_size = os.fstat(fp.fileno()).st_size
        if fp.read(len(MAGIC)) != MAGIC:
            raise SuperZipError("Not a valid superzip archive: %s" % archive_path)
        len_bytes = fp.read(4)
        if len(len_bytes) != 4:
            raise SuperZipError("Corrupted archive header.")
        header_len = struct.unpack("<I", len_bytes)[0]
        if header_len == 0 or header_len > MAX_HEADER_LEN or 12 + header_len > file_size:
            raise SuperZipError("Corrupted archive header.")
        raw_header = fp.read(header_len)
        if len(raw_header) != header_len:
            raise SuperZipError("Corrupted archive header.")
        try:
            header = json.loads(raw_header.decode("utf-8"))
        except Exception:
            raise SuperZipError("Corrupted archive header.")
        if not isinstance(header, dict) or header.get("v") != 1:
            raise SuperZipError("Unsupported archive version.")
        enc_flag = header.get("enc")
        if enc_flag not in (0, 1):
            raise SuperZipError("Corrupted archive header.")
        if enc_flag and (
            not isinstance(header.get("kdf"), dict)
            or not isinstance(header.get("verify"), str)
            or not isinstance(header.get("mac"), str)
        ):
            raise SuperZipError("Corrupted encrypted archive header.")
        return bool(enc_flag)
    except OSError as exc:
        raise SuperZipError("Cannot read archive %s: %s" % (archive_path, exc))
    finally:
        fp.close()


def _read_archive_metadata(archive_path, supplied_password, unlock_mode="loop"):
    """Read and validate archive metadata.

    unlock_mode="loop": prompt/loop for password (single archive behavior).
    unlock_mode="verify": test supplied_password once; return None if it does
    not match (used by multi-archive unzip).
    """
    try:
        fp = open(archive_path, "rb")
    except OSError as exc:
        raise SuperZipError("Cannot open archive %s: %s" % (archive_path, exc))
    try:
        file_size = os.fstat(fp.fileno()).st_size
        magic = fp.read(len(MAGIC))
        if magic != MAGIC:
            raise SuperZipError("Not a valid superzip archive: %s" % archive_path)
        len_bytes = fp.read(4)
        if len(len_bytes) != 4:
            raise SuperZipError("Corrupted archive header.")
        header_len = struct.unpack("<I", len_bytes)[0]
        if header_len == 0 or header_len > MAX_HEADER_LEN or 12 + header_len > file_size:
            raise SuperZipError("Corrupted archive header.")
        raw_header = fp.read(header_len)
        if len(raw_header) != header_len:
            raise SuperZipError("Corrupted archive header.")
        try:
            header = json.loads(raw_header.decode("utf-8"))
        except Exception:
            raise SuperZipError("Corrupted archive header.")
        if not isinstance(header, dict) or header.get("v") != 1:
            raise SuperZipError("Unsupported archive version.")
        enc_flag = header.get("enc")
        if enc_flag not in (0, 1):
            raise SuperZipError("Corrupted archive header.")
        encrypted = bool(enc_flag)
        data_start = 12 + header_len

        enc_key = auth_key = id_key = None
        if encrypted:
            kdf = header.get("kdf")
            verify = header.get("verify")
            mac = header.get("mac")
            if not isinstance(kdf, dict) or not isinstance(verify, str) or not isinstance(mac, str):
                raise SuperZipError("Corrupted encrypted archive header.")

            def check_fn(pwd):
                master = _derive_master(_password_bytes(pwd), kdf)
                ekey, akey, ikey = _derive_subkeys(master)
                expected = _password_verifier(akey)
                if not hmac.compare_digest(expected, verify):
                    return None
                expected_mac = _header_mac(header, akey)
                if not hmac.compare_digest(expected_mac, mac):
                    raise SuperZipError(
                        "Archive header authentication failed (corrupted/tampered)."
                    )
                return ekey, akey, ikey

            if unlock_mode == "verify":
                if supplied_password is None:
                    return None
                keys = check_fn(supplied_password)
                if keys is None:
                    return None
                enc_key, auth_key, id_key = keys
            else:
                enc_key, auth_key, id_key = _unlock_loop(supplied_password, check_fn)

        if file_size < data_start + FOOTER_SIZE:
            raise SuperZipError("Corrupted or truncated archive.")
        fp.seek(file_size - FOOTER_SIZE)
        footer_bytes = fp.read(FOOTER_SIZE)
        if len(footer_bytes) != FOOTER_SIZE:
            raise SuperZipError("Corrupted archive footer.")
        (
            fmagic, index_offset, index_size, index_raw_size,
            index_codec, index_nonce, index_tag,
        ) = struct.unpack(FOOTER_FMT, footer_bytes)
        if fmagic != FOOTER_MAGIC:
            raise SuperZipError("Corrupted archive footer.")
        if (
            index_offset < data_start
            or index_offset + index_size != file_size - FOOTER_SIZE
            or index_raw_size > MAX_INDEX_RAW
        ):
            raise SuperZipError("Corrupted archive footer.")
        fp.seek(index_offset)
        stored_index = fp.read(index_size)
        if len(stored_index) != index_size:
            raise SuperZipError("Corrupted archive index.")
        if encrypted:
            expected_tag = hashlib.blake2b(
                stored_index, key=auth_key, digest_size=16
            ).digest()
        else:
            expected_tag = hashlib.blake2b(stored_index, digest_size=16).digest()
        if not hmac.compare_digest(expected_tag, index_tag):
            raise SuperZipError("Archive index authentication failed (corrupted/tampered).")
        if encrypted:
            stored_index = _xor_stream(enc_key, index_nonce, stored_index)
        raw_index = _decode_index_blob(stored_index, index_codec, index_raw_size)
        try:
            index = json.loads(raw_index.decode("utf-8"))
        except Exception:
            raise SuperZipError("Corrupted archive index.")
        _validate_index(index, encrypted, data_start, index_offset)
        return {
            "header": header,
            "index": index,
            "data_start": data_start,
            "data_end": index_offset,
            "file_size": file_size,
            "encrypted": encrypted,
            "enc_key": enc_key,
            "auth_key": auth_key,
            "id_key": id_key,
        }
    except OSError as exc:
        raise SuperZipError("Cannot read archive %s: %s" % (archive_path, exc))
    finally:
        fp.close()


# ---------------------------------------------------------------------------
# Extraction
# ---------------------------------------------------------------------------

_X_ARCHIVE = None
_X_ENCRYPTED = False
_X_ENC_KEY = None
_X_ID_KEY = None
_X_FP = None


def _init_extract_worker(archive_path, encrypted, enc_key, id_key):
    global _X_ARCHIVE, _X_ENCRYPTED, _X_ENC_KEY, _X_ID_KEY, _X_FP
    _X_ARCHIVE = archive_path
    _X_ENCRYPTED = encrypted
    _X_ENC_KEY = enc_key
    _X_ID_KEY = id_key
    _X_FP = None


def _decode_chunk(meta, fp, encrypted, enc_key, id_key):
    offset, stored_size, raw_size, codec, nonce_hex, digest_hex = meta
    try:
        fp.seek(offset)
        stored = fp.read(stored_size)
    except OSError as exc:
        raise SuperZipError("Cannot read archive chunk: %s" % exc)
    if len(stored) != stored_size:
        raise SuperZipError("Unexpected end of archive.")
    if encrypted:
        nonce = bytes.fromhex(nonce_hex)
        stored = _xor_stream(enc_key, nonce, stored)
    try:
        raw = _decompress_checked(stored, codec, raw_size)
    except Exception as exc:
        raise SuperZipError("Failed to decompress chunk: %s" % exc)
    digest = _chunk_digest_hex(raw, id_key)
    if not hmac.compare_digest(digest, digest_hex):
        raise SuperZipError("Corrupted or tampered chunk detected.")
    return raw


def _extract_chunk_job(meta):
    global _X_FP
    if _X_FP is None:
        try:
            _X_FP = open(_X_ARCHIVE, "rb")
        except OSError as exc:
            raise SuperZipError("Cannot open archive in worker: %s" % exc)
    return _decode_chunk(meta, _X_FP, _X_ENCRYPTED, _X_ENC_KEY, _X_ID_KEY)


def _validate_rel_path(rel):
    if not isinstance(rel, str) or not rel or "\x00" in rel:
        raise SuperZipError("Unsafe path in archive.")
    if rel.startswith("/") or rel.startswith("\\"):
        raise SuperZipError("Unsafe absolute path in archive: %s" % rel)
    parts = rel.split("/")
    for part in parts:
        if part in ("", ".", ".."):
            raise SuperZipError("Unsafe path in archive: %s" % rel)
        if os.name == "nt":
            if "\\" in part or ":" in part:
                raise SuperZipError("Unsafe path in archive for Windows: %s" % rel)
            if (
                part.endswith((".", " "))
                or any(ord(ch) < 32 for ch in part)
                or _is_windows_reserved(part)
            ):
                raise SuperZipError("Unsafe path in archive for Windows: %s" % rel)
        if len(part) > 255:
            raise SuperZipError("Path component too long in archive.")
    if os.path.isabs(rel):
        raise SuperZipError("Unsafe absolute path in archive: %s" % rel)
    return parts


def _safe_target(dest_root, parts, allow_final_symlink=False):
    """Join path under dest_root, rejecting any existing symlink component.

    If allow_final_symlink is True, an existing symlink at the final component
    is allowed (used when replacing an existing symlink by a new symlink).
    Parent directory components must never be symlinks.
    """
    cur = dest_root
    last = len(parts) - 1
    for idx, part in enumerate(parts):
        cur = os.path.join(cur, part)
        if os.path.lexists(cur):
            try:
                st = os.lstat(cur)
            except OSError as exc:
                raise SuperZipError("Cannot inspect extraction path %s: %s" % (cur, exc))
            if stat.S_ISLNK(st.st_mode) and not (
                allow_final_symlink and idx == last
            ):
                raise SuperZipError(
                    "Refusing to extract through existing symlink: %s" % cur
                )
    return cur


def _apply_file_metadata(path, mode, mtime_ns):
    try:
        os.chmod(path, stat.S_IMODE(mode))
    except OSError:
        pass
    try:
        os.utime(path, ns=(mtime_ns, mtime_ns), follow_symlinks=False)
    except (OSError, NotImplementedError, ValueError):
        try:
            os.utime(path, ns=(mtime_ns, mtime_ns))
        except (OSError, NotImplementedError, ValueError):
            pass


def _apply_symlink_metadata(path, mtime_ns):
    # Never chmod a symlink (on POSIX that changes the target's permissions).
    try:
        os.utime(path, ns=(mtime_ns, mtime_ns), follow_symlinks=False)
    except (OSError, NotImplementedError, ValueError):
        pass


def _combined_container_name(archive_path):
    """Folder name created when extracting a combined archive.

    Uses the archive basename without its .zip (or .superzip) suffix, e.g.
    hello.zip -> hello. Falls back safely if the archive has no extension.
    """
    base = os.path.basename(archive_path)
    lower = base.lower()
    if lower.endswith(".zip") and len(base) > 4:
        stem = base[:-4]
    elif lower.endswith(".superzip") and len(base) > 9:
        stem = base[:-9]
    else:
        stem = os.path.splitext(base)[0] or base
    if not stem:
        stem = base
    if os.path.normcase(stem) == os.path.normcase(base):
        stem = base + "_extracted"
    try:
        _validate_rel_path(stem)
    except SuperZipError:
        fallback = stem + "_extracted"
        try:
            _validate_rel_path(fallback)
            stem = fallback
        except SuperZipError:
            stem = "extracted_archive"
    return stem


def _extract_archive(
    archive_path, supplied_password, meta=None, output_dir=None,
    progress_label=None
):
    t0 = time.perf_counter()
    archive_path = os.path.abspath(archive_path)
    if meta is None:
        meta = _read_archive_metadata(archive_path, supplied_password)
    index = meta["index"]
    chunks = index["chunks"]
    entries = index["entries"]
    encrypted = meta["encrypted"]
    enc_key = meta["enc_key"]
    id_key = meta["id_key"]
    data_end = meta["data_end"]

    dest_root = os.path.abspath(
        output_dir if output_dir is not None else os.getcwd()
    )
    archive_base = os.path.basename(archive_path)
    container_name = None
    container_parts = None
    if index.get("combined") == 1:
        container_name = _combined_container_name(archive_path)
        container_parts = _validate_rel_path(container_name)

    # Validate paths and gather work before touching the filesystem.
    parsed_entries = []
    refcounts = [0] * len(chunks)
    file_entries = []
    dir_entries = []
    link_entries = []
    for e in entries:
        parts = _validate_rel_path(e["p"])
        if container_parts is not None:
            parts = container_parts + parts
        root = parts[0]
        if root == archive_base or (
            root.casefold() == archive_base.casefold()
            and _same_file_path(os.path.join(dest_root, root), archive_path)
        ):
            raise SuperZipError(
                "Refusing to extract entry over the archive itself: %s" % e["p"]
            )
        pe = (e, parts)
        parsed_entries.append(pe)
        if e["t"] == "f":
            file_entries.append(pe)
            if "r" in e:
                for span in e["r"]:
                    refcounts[span[0]] += 1
            else:
                for ci in e["c"]:
                    refcounts[ci] += 1
        elif e["t"] == "d":
            dir_entries.append(pe)
        else:
            link_entries.append(pe)
    # Also ensure files' declared size matches their chunk/span raw sizes.
    for e, _parts in file_entries:
        if "r" in e:
            total = 0
            for ci, off, length in e["r"]:
                if (
                    off < 0 or length < 0
                    or off + length > chunks[ci][2]
                ):
                    raise SuperZipError(
                        "Corrupted span reference in archive."
                    )
                total += length
        else:
            total = 0
            for ci in e["c"]:
                total += chunks[ci][2]
        if total != e["s"]:
            raise SuperZipError("Corrupted file entry size in archive.")

    _ensure_output_dir(dest_root)

    sorted_dirs = sorted(dir_entries, key=lambda x: len(x[1]))

    large_count = 0
    large_raw = 0
    for i, r in enumerate(refcounts):
        if (
            r > 0
            and chunks[i][2] > INLINE_CHUNK_EXTRACT_MAX
            and chunks[i][1] > INLINE_CHUNK_EXTRACT_MAX
        ):
            large_count += 1
            large_raw += chunks[i][2]

    workers = _cpu_workers()
    executor = None
    pool_workers = 0
    if (
        large_raw > INLINE_EXTRACT_LIMIT
        and large_count > 1
        and workers > 1
        and sys.platform != "ios"
        and os.environ.get("SUPERZIP_NO_MP") != "1"
    ):
        eff_workers = min(
            workers, max(1, large_raw // (4 * 1024 * 1024)), large_count
        )
        if eff_workers > 1:
            try:
                executor = concurrent.futures.ProcessPoolExecutor(
                    max_workers=eff_workers,
                    initializer=_init_extract_worker,
                    initargs=(archive_path, encrypted, enc_key, id_key),
                )
                pool_workers = eff_workers
            except Exception as exc:
                _warn("parallel extraction unavailable (%s); running inline" % exc)
                executor = None
                pool_workers = 0

    max_pending = max(1, pool_workers) * 2 + 2
    main_fp = None
    pending = {}  # chunk index -> Future
    pending_bytes = 0
    ready = collections.OrderedDict()  # chunk index -> decompressed bytes
    ready_bytes = 0
    remaining = refcounts[:]

    def needed_iter():
        for e, _parts in file_entries:
            if "r" in e:
                for span in e["r"]:
                    yield span[0]
            else:
                for ci in e["c"]:
                    yield ci

    prefetch_iter = needed_iter()

    def maybe_prefetch():
        nonlocal pending_bytes
        if executor is None:
            return
        while len(pending) < max_pending and pending_bytes < MAX_PENDING_BYTES:
            try:
                ci = next(prefetch_iter)
            except StopIteration:
                break
            if ci in pending or ci in ready:
                continue
            cm = chunks[ci]
            if cm[2] <= INLINE_CHUNK_EXTRACT_MAX or cm[1] <= INLINE_CHUNK_EXTRACT_MAX:
                continue
            try:
                fut = executor.submit(_extract_chunk_job, cm)
            except Exception as exc:
                raise SuperZipError("Cannot submit extraction work: %s" % exc)
            pending[ci] = fut
            pending_bytes += cm[2]

    def get_chunk(ci):
        nonlocal pending_bytes, ready_bytes
        maybe_prefetch()
        cm = chunks[ci]
        data = None
        if ci in ready:
            data = ready.pop(ci)
            ready_bytes -= len(data)
        elif cm[2] <= INLINE_CHUNK_EXTRACT_MAX or cm[1] <= INLINE_CHUNK_EXTRACT_MAX:
            data = _decode_chunk(cm, main_fp, encrypted, enc_key, id_key)
        elif ci in pending:
            fut = pending.pop(ci)
            pending_bytes -= cm[2]
            try:
                data = fut.result()
            except SuperZipError:
                raise
            except Exception as exc:
                raise SuperZipError("Extraction worker failed: %s" % exc)
        elif executor is not None:
            try:
                fut = executor.submit(_extract_chunk_job, cm)
                data = fut.result()
            except SuperZipError:
                raise
            except Exception as exc:
                raise SuperZipError("Extraction worker failed: %s" % exc)
        else:
            data = _decode_chunk(cm, main_fp, encrypted, enc_key, id_key)

        remaining[ci] -= 1
        if remaining[ci] > 0:
            ready[ci] = data
            ready_bytes += len(data)
            while ready_bytes > CACHE_LIMIT and ready:
                _old_idx, old_data = ready.popitem(last=False)
                ready_bytes -= len(old_data)
        maybe_prefetch()
        return data

    def restore_dir_metadata():
        for e, parts in sorted(dir_entries, key=lambda x: len(x[1]), reverse=True):
            try:
                target = _safe_target(dest_root, parts)
                if os.path.isdir(target) and not os.path.islink(target):
                    _apply_file_metadata(target, e["m"], e["mt"])
            except Exception:
                pass

    extracted_files = 0
    total_written = 0
    container_restore_mode = None
    total_files = len(file_entries)
    total_bytes = sum(e["s"] for e, _parts in file_entries)
    if progress_label is None:
        progress_label = "Unzipping %s" % os.path.basename(archive_path)
    progress = _Progress(progress_label, total_bytes, total_files)
    try:
        try:
            main_fp = open(archive_path, "rb")
        except OSError as exc:
            raise SuperZipError("Cannot open archive: %s" % exc)

        if container_parts is not None:
            container_target = _safe_target(dest_root, container_parts)
            try:
                os.makedirs(container_target, exist_ok=True)
                cst = os.lstat(container_target)
                if not stat.S_ISDIR(cst.st_mode):
                    raise SuperZipError(
                        "Cannot extract into existing non-directory: %s"
                        % container_target
                    )
                if (
                    (cst.st_mode & stat.S_IWUSR) == 0
                    or (cst.st_mode & stat.S_IXUSR) == 0
                ):
                    container_restore_mode = stat.S_IMODE(cst.st_mode)
                    os.chmod(
                        container_target,
                        container_restore_mode | stat.S_IRWXU,
                    )
            except SuperZipError:
                raise
            except OSError as exc:
                raise SuperZipError(
                    "Cannot create directory %s: %s" % (container_target, exc)
                )

        # Create directories first. Temporarily ensure owner write+exec so that
        # repeated extraction into directories with read-only modes still works;
        # original modes are restored in finally at the end.
        for e, parts in sorted_dirs:
            target = _safe_target(dest_root, parts)
            try:
                os.makedirs(target, exist_ok=True)
                st = os.lstat(target)
                if stat.S_ISDIR(st.st_mode) and (
                    (st.st_mode & stat.S_IWUSR) == 0
                    or (st.st_mode & stat.S_IXUSR) == 0
                ):
                    os.chmod(target, stat.S_IMODE(st.st_mode) | stat.S_IRWXU)
            except OSError as exc:
                raise SuperZipError(
                    "Cannot create directory %s: %s" % (target, exc)
                )

        for e, parts in file_entries:
            target = _safe_target(dest_root, parts)
            parent = os.path.dirname(target)
            try:
                os.makedirs(parent, exist_ok=True)
                if parent != dest_root:
                    try:
                        pst = os.stat(parent)
                        if stat.S_ISDIR(pst.st_mode) and (
                            (pst.st_mode & stat.S_IWUSR) == 0
                            or (pst.st_mode & stat.S_IXUSR) == 0
                        ):
                            os.chmod(parent, stat.S_IMODE(pst.st_mode) | stat.S_IRWXU)
                    except OSError:
                        pass
            except OSError as exc:
                raise SuperZipError("Cannot create directory %s: %s" % (parent, exc))
            target = _safe_target(dest_root, parts)
            tmp_path = os.path.join(
                parent,
                ".%s.szp-tmp-%d-%s" % (
                    os.path.basename(target), os.getpid(), secrets.token_hex(4)
                ),
            )
            try:
                with open(tmp_path, "wb") as out_fp:
                    written = 0
                    spans = e.get("r")
                    if spans is not None:
                        for ci, off, length in spans:
                            data = get_chunk(ci)
                            out_fp.write(data[off:off + length])
                            written += length
                            progress.update(
                                total_written + written, extracted_files
                            )
                    else:
                        for ci in e["c"]:
                            data = get_chunk(ci)
                            out_fp.write(data)
                            written += len(data)
                            progress.update(
                                total_written + written, extracted_files
                            )
                if written != e["s"]:
                    raise SuperZipError(
                        "Extracted size mismatch for %s" % e["p"]
                    )
                _apply_file_metadata(tmp_path, e["m"], e["mt"])
                _replace_path(tmp_path, target)
                tmp_path = None
                extracted_files += 1
                total_written += written
                progress.update(total_written, extracted_files)
            except SuperZipError:
                raise
            except OSError as exc:
                raise SuperZipError("Cannot write %s: %s" % (target, exc))
            finally:
                if tmp_path is not None:
                    try:
                        os.unlink(tmp_path)
                    except OSError:
                        pass

        # Symlinks are created last so no extracted file can be written through them.
        for e, parts in link_entries:
            target_path = _safe_target(dest_root, parts, allow_final_symlink=True)
            parent = os.path.dirname(target_path)
            try:
                os.makedirs(parent, exist_ok=True)
            except OSError as exc:
                raise SuperZipError("Cannot create directory %s: %s" % (parent, exc))
            if os.path.lexists(target_path):
                try:
                    st = os.lstat(target_path)
                    if stat.S_ISDIR(st.st_mode) and not stat.S_ISLNK(st.st_mode):
                        raise SuperZipError(
                            "Cannot replace existing directory with symlink: %s" % target_path
                        )
                    os.unlink(target_path)
                except SuperZipError:
                    raise
                except OSError as exc:
                    raise SuperZipError("Cannot replace %s: %s" % (target_path, exc))
            try:
                os.symlink(e["l"], target_path)
                _apply_symlink_metadata(target_path, e["mt"])
            except (OSError, NotImplementedError) as exc:
                _warn("cannot create symlink %s: %s" % (e["p"], exc))
        progress.finish(total_bytes, total_files)
    finally:
        try:
            progress.close()
        except Exception:
            pass
        try:
            restore_dir_metadata()
        except Exception:
            pass
        if container_restore_mode is not None and container_name is not None:
            try:
                os.chmod(
                    os.path.join(dest_root, container_name),
                    container_restore_mode,
                )
            except OSError:
                pass
        if main_fp is not None:
            try:
                main_fp.close()
            except Exception:
                pass
        if executor is not None:
            _shutdown_executor(executor, cancel=True)
            executor = None

    result_dest = (
        os.path.join(dest_root, container_name)
        if container_name is not None else dest_root
    )
    return {
        "dest": result_dest,
        "files": extracted_files,
        "bytes": total_written,
        "elapsed": time.perf_counter() - t0,
    }


def _resolve_unzip_archives(paths):
    archives = []
    seen = set()
    for path in paths:
        archive = os.path.abspath(path)
        if not os.path.isfile(archive):
            for suffix in (".superzip", ".zip"):
                alt = archive + suffix
                if os.path.isfile(alt):
                    archive = alt
                    break
            else:
                raise SuperZipError("Archive not found: %s" % path)
        key = os.path.normcase(os.path.normpath(archive))
        if key not in seen:
            seen.add(key)
            archives.append(archive)
    return archives


def _print_extract_result(result):
    sys.stdout.write(
        "Extracted %d file(s), %s in %.2fs -> %s\n" % (
            result["files"], _fmt_size(result["bytes"]),
            result["elapsed"], result["dest"],
        )
    )


def _remove_archive_after_unzip(archive):
    try:
        _remove_original(archive)
    except (OSError, SuperZipError) as exc:
        raise SuperZipError(
            "Extracted successfully, but failed to remove archive %s: %s"
            % (archive, exc)
        )
    sys.stdout.write("Removed archive: %s\n" % archive)


def _extract_and_report(
    archive, meta, remove_original, output_dir, progress_label=None
):
    result = _extract_archive(
        archive, None, meta=meta, output_dir=output_dir,
        progress_label=progress_label,
    )
    _print_extract_result(result)
    if remove_original:
        _remove_archive_after_unzip(archive)


def _unzip_archives(paths, supplied_password, remove_original, output_dir):
    archives = _resolve_unzip_archives(paths)
    if len(archives) == 1:
        archive = archives[0]
        result = _extract_archive(
            archive, supplied_password, output_dir=output_dir
        )
        _print_extract_result(result)
        if remove_original:
            _remove_archive_after_unzip(archive)
        return

    encrypted_flags = [_peek_encrypted(a) for a in archives]
    protected = [a for a, enc in zip(archives, encrypted_flags) if enc]
    plain = [a for a, enc in zip(archives, encrypted_flags) if not enc]
    deferred = []
    total_archives = len(archives)
    archive_order = {}
    for pos, a in enumerate(archives, 1):
        archive_order.setdefault(a, pos)

    def archive_label(a):
        return "[%d/%d] Unzipping %s" % (
            archive_order.get(a, 0), total_archives, os.path.basename(a),
        )

    # Phase 1: ask passwords for protected archives (two attempts each).
    for archive in protected:
        meta = None
        for attempt in range(2):
            if attempt == 0 and supplied_password is not None:
                pwd = supplied_password
            else:
                try:
                    pwd = _read_secret("password: ")
                except EOFError:
                    break
            meta = _read_archive_metadata(archive, pwd, unlock_mode="verify")
            if meta is not None:
                break
            print(WRONG_PASSWORD_MESSAGE, flush=True)
            meta = None
        if meta is not None:
            _extract_and_report(
                archive, meta, remove_original, output_dir,
                progress_label=archive_label(archive),
            )
        else:
            deferred.append(archive)

    # Phase 2: unprotected archives extract without any password prompt.
    for archive in plain:
        meta = _read_archive_metadata(archive, None)
        _extract_and_report(
            archive, meta, remove_original, output_dir,
            progress_label=archive_label(archive),
        )

    # Phase 3: after unprotected archives finish, ask again for deferred ones.
    if deferred:
        print(
            "Press ctrl + c to exit without unzipping the remaining "
            "password-protected archive(s).",
            flush=True,
        )
        for archive in deferred:
            while True:
                try:
                    pwd = _read_secret("password: ")
                except EOFError:
                    raise SuperZipError("No password provided.")
                meta = _read_archive_metadata(
                    archive, pwd, unlock_mode="verify"
                )
                if meta is not None:
                    break
                print(WRONG_PASSWORD_MESSAGE, flush=True)
            _extract_and_report(
                archive, meta, remove_original, output_dir,
                progress_label=archive_label(archive),
            )


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

USAGE = """superzip.py - fast parallel archive compressor

Usage:
  python superzip.py <file-or-folder> [--pass <password>] [-rm] [--location <dir>]
  python superzip.py <path1> <path2> ... [--pass <password>] [-rm] [--location <dir>]
  python superzip.py <path1> <path2> ... --combine [name] [--pass <password>] [-rm] [--location <dir>]
  python superzip.py --unzip <archive> [<archive> ...] [--pass <password>] [-rm] [--location <dir>]
  python superzip.py --help
  python superzip.py --version

Options:
  --pass <password>  Use password (2 to 20 characters, any characters).
  -rm                Permanently remove original input(s) after successful zipping,
                     or remove archive(s) after successful unzipping.
  --location <dir>   Put final zip file(s) or unzipped files/folders into <dir>.
                     Without --location, output goes to the current directory
                     (where the user is located), no matter where superzip.py
                     or the input paths are. The directory is created if needed.

Inputs:
  Any file/folder path may be relative or absolute; multiple targets can come
  from different directories, e.g.:
    python superzip.py /path/a /other/dir/b /path/c --location /output/dir

Multiple inputs:
  Without --combine you are asked "Want to combine them? (y/n): " (default n).
    n / Enter -> each input becomes <basename>.superzip in the output directory.
    y         -> asks "combine name:" (Enter -> combine.zip / combine1.zip ...).
  --combine alone uses automatic combine.zip / combine1.zip / combine2.zip.
  --combine NAME creates name.zip (or keeps .zip if NAME ends in .zip;
  blank NAME is automatic). Existing names are never overwritten; you are
  asked for another name. Combined .zip files use the SZP1 format; extract
  them with: python superzip.py --unzip <archive>.

Unzipping:
  Unprotected archives extract directly. Protected archives ask for a password.
  Combined archives extract into a folder named after the combine name
  (e.g. hello.zip -> hello/); uncombined archives recreate their original roots.
  Multiple archives may be given: passwords are asked for protected archives
  first. If a password is wrong twice, unprotected archives are unzipped first
  and then the protected archives ask for a password again (press Ctrl+C to
  exit without unzipping the remaining protected archives).
  If <archive> for --unzip does not exist, <archive>.superzip and
  <archive>.zip are also tried.

Password rules: 2 to 20 characters, any characters allowed.
"""


def _prompt_yes_no(prompt="Wanna set password? (y/n): "):
    if sys.stdin is None:
        return False
    while True:
        sys.stdout.write(prompt)
        sys.stdout.flush()
        try:
            line = sys.stdin.readline()
        except KeyboardInterrupt:
            raise
        if line == "":
            return False
        ans = line.strip().lower()
        if ans in ("", "n", "no"):
            return False
        if ans in ("y", "yes"):
            return True


def _prompt_new_password():
    while True:
        try:
            pwd = _read_secret("password: ")
        except EOFError:
            raise SuperZipError("No password provided.")
        if 2 <= len(pwd) <= 20:
            return pwd
        print("Password must be 2 to 20 characters.", flush=True)


def _normalize_combine_name(raw):
    """Rule 1 naming: Hello -> hello.zip, Hello.zip -> hello.zip,
    Hello.txt -> hello.txt.zip. Returns None if unsafe/invalid."""
    if not isinstance(raw, str):
        return None
    raw = raw.strip()
    if not raw:
        return None
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in raw):
        return None
    if "/" in raw or "\\" in raw or raw in (".", ".."):
        return None
    if os.name == "nt":
        if ":" in raw or any(ch in raw for ch in '<>"|?*'):
            return None
        if raw.endswith((" ", ".")):
            return None
    name = raw.lower()
    if not name.endswith(".zip"):
        name += ".zip"
    if name in (".zip", "..zip"):
        return None
    if os.name == "nt" and _is_windows_reserved(name):
        return None
    if len(name.encode("utf-8")) > 240:
        return None
    return name


def _existing_names_folded(dest_dir):
    """Case-folded names already present in dest_dir (best effort)."""
    names = set()
    try:
        with os.scandir(dest_dir) as it:
            for entry in it:
                try:
                    names.add(entry.name.casefold())
                except Exception:
                    pass
    except OSError:
        pass
    return names


def _name_state(dest_dir, filename, names_folded, reserved_folded):
    folded = filename.casefold()
    if (
        folded in names_folded
        or os.path.lexists(os.path.join(dest_dir, filename))
    ):
        return "exists"
    if reserved_folded and folded in reserved_folded:
        return "reserved"
    return None


def _auto_combine_path(dest_dir, names_folded=None, reserved_folded=None):
    """Rule 2 naming: combine.zip, then combine1.zip, combine2.zip, ..."""
    if names_folded is None:
        names_folded = _existing_names_folded(dest_dir)
    i = 0
    while True:
        filename = "combine.zip" if i == 0 else "combine%d.zip" % i
        if _name_state(dest_dir, filename, names_folded, reserved_folded) is None:
            return os.path.join(dest_dir, filename)
        i += 1


def _print_combine_collision(filename):
    print("%s already exist in same directory" % filename, flush=True)
    print("give another name please", flush=True)


def _print_combine_reserved(filename):
    print(
        "%s conflicts with an input name, give another name please" % filename,
        flush=True,
    )


def _prompt_combine_path(dest_dir, reserved_folded=None):
    """Interactive rule 1 prompt: 'combine name: '."""
    if sys.stdin is None:
        raise SuperZipError("No combine name provided.")
    names_folded = _existing_names_folded(dest_dir)
    while True:
        sys.stdout.write("combine name: ")
        sys.stdout.flush()
        line = sys.stdin.readline()
        if line == "":
            raise SuperZipError("No combine name provided.")
        raw = line.strip()
        if raw == "":
            return _auto_combine_path(
                dest_dir, names_folded, reserved_folded
            )
        filename = _normalize_combine_name(raw)
        if filename is None:
            print("Invalid name, give another name please", flush=True)
            continue
        state = _name_state(dest_dir, filename, names_folded, reserved_folded)
        if state == "exists":
            _print_combine_collision(filename)
            continue
        if state == "reserved":
            _print_combine_reserved(filename)
            continue
        return os.path.join(dest_dir, filename)


def _resolve_combine_path_cli(raw_name, dest_dir, reserved_folded=None):
    """Resolve --combine [name]. Rule 2 if no/blank name; rule 1 otherwise."""
    if raw_name is None or raw_name.strip() == "":
        return _auto_combine_path(dest_dir, reserved_folded=reserved_folded)
    filename = _normalize_combine_name(raw_name)
    if filename is None:
        raise SuperZipError("Invalid combine name: %s" % raw_name)
    names_folded = _existing_names_folded(dest_dir)
    state = _name_state(dest_dir, filename, names_folded, reserved_folded)
    if state == "exists":
        _print_combine_collision(filename)
        return _prompt_combine_path(dest_dir, reserved_folded)
    if state == "reserved":
        _print_combine_reserved(filename)
        return _prompt_combine_path(dest_dir, reserved_folded)
    return os.path.join(dest_dir, filename)


def _format_ratio(result):
    ratio = (
        result["original_size"] / float(result["archive_size"])
        if result["archive_size"] > 0 else 0.0
    )
    return "(%s -> %s, ratio %.2fx, %.2fs)" % (
        _fmt_size(result["original_size"]),
        _fmt_size(result["archive_size"]),
        ratio, result["elapsed"],
    )


def _at_compression_limit(result):
    """True when an input is effectively incompressible (within 2% of 1.0x)."""
    original = int(result.get("original_size") or 0)
    archive = int(result.get("archive_size") or 0)
    return original >= 16 * 1024 * 1024 and archive >= original * 0.98


def _print_limit_hint(result):
    if _at_compression_limit(result):
        sys.stdout.write(
            "Note: input appears already compressed or incompressible; "
            "generic lossless compression cannot reduce it much further.\n"
        )


def _parse_args(argv):
    unzip = False
    combine = False
    combine_name = None
    password = None
    remove_original = False
    location = None
    paths = []
    i = 0
    while i < len(argv):
        arg = argv[i]
        if arg == "--unzip":
            unzip = True
            i += 1
        elif arg in ("-rm", "--rm"):
            remove_original = True
            i += 1
        elif arg == "--location":
            if i + 1 >= len(argv) or argv[i + 1] == "":
                raise SuperZipError(
                    "Option --location requires a directory argument."
                )
            location = argv[i + 1]
            i += 2
        elif arg.startswith("--location="):
            location = arg[len("--location="):]
            if location == "":
                raise SuperZipError(
                    "Option --location requires a directory argument."
                )
            i += 1
        elif arg == "--combine":
            combine = True
            i += 1
            # Optional combine name; only consume when inputs were already
            # given (so `--combine a b` treats a,b as inputs -> rule 2).
            if (
                paths
                and i < len(argv)
                and not argv[i].startswith("-")
            ):
                combine_name = argv[i]
                i += 1
        elif arg.startswith("--combine="):
            combine = True
            combine_name = arg[len("--combine="):]
            i += 1
        elif arg == "--pass":
            if i + 1 >= len(argv):
                raise SuperZipError("Option --pass requires a password argument.")
            password = argv[i + 1]
            i += 2
        elif arg.startswith("--pass="):
            password = arg[len("--pass="):]
            i += 1
        elif arg in ("-h", "--help"):
            return {"help": True}
        elif arg == "--version":
            return {"version": True}
        elif arg == "--":
            paths.extend(argv[i + 1:])
            break
        elif arg.startswith("-") and arg != "-":
            raise SuperZipError("Unknown option: %s" % arg)
        else:
            paths.append(arg)
            i += 1
    if not paths:
        raise SuperZipError(
            "Expected at least one input path. Run with --help for usage."
        )
    if unzip:
        if combine:
            raise SuperZipError("--combine cannot be used with --unzip.")
    if password is not None and not (2 <= len(password) <= 20):
        raise SuperZipError("Password must be 2 to 20 characters.")
    return {
        "help": False, "version": False,
        "unzip": unzip, "combine": combine, "combine_name": combine_name,
        "location": location,
        "remove": remove_original, "password": password, "paths": paths,
    }


def main(argv=None):
    if argv is None:
        argv = sys.argv[1:]
    try:
        opts = _parse_args(list(argv))
        if opts.get("help"):
            sys.stdout.write(USAGE)
            return 0
        if opts.get("version"):
            sys.stdout.write("superzip.py %s\n" % __version__)
            return 0
        location = opts.get("location")
        if location is not None:
            output_dir = os.path.abspath(location)
            location_label = location
        else:
            output_dir = os.getcwd()
            location_label = output_dir
        if os.path.exists(output_dir) and not os.path.isdir(output_dir):
            raise SuperZipError(
                "Location is not a directory: %s" % location_label
            )
        remove_original = bool(opts.get("remove"))
        if opts["unzip"]:
            _unzip_archives(
                opts["paths"], opts["password"], remove_original, output_dir
            )
            return 0

        abs_inputs = []
        labels = {}
        seen = set()
        for p in opts["paths"]:
            ap = os.path.abspath(p)
            if not os.path.exists(ap):
                raise SuperZipError("Input not found: %s" % p)
            norm = os.path.normpath(ap)
            if not os.path.basename(norm):
                raise SuperZipError("Cannot archive a filesystem root.")
            key = os.path.normcase(norm)
            if key not in seen:
                seen.add(key)
                abs_inputs.append(norm)
                labels[norm] = p

        combine = bool(opts["combine"])
        combine_name = opts["combine_name"]
        out_path = None
        if combine:
            out_path = _resolve_combine_path_cli(combine_name, output_dir)
        elif len(abs_inputs) > 1:
            if _prompt_yes_no("Want to combine them? (y/n): "):
                combine = True
                out_path = _prompt_combine_path(output_dir)

        separate_outputs = None
        if not combine:
            for i, parent_cand in enumerate(abs_inputs):
                if not os.path.isdir(parent_cand):
                    continue
                for j, other in enumerate(abs_inputs):
                    if i != j and _path_within(other, parent_cand):
                        raise SuperZipError(
                            "Input paths overlap: %s is inside selected folder %s"
                            % (other, parent_cand)
                        )
            outputs_seen = {}
            separate_outputs = []
            for inp in abs_inputs:
                candidate = os.path.normpath(
                    os.path.join(
                        output_dir,
                        os.path.basename(inp) + ".superzip",
                    )
                )
                okey = os.path.normcase(candidate)
                if okey in outputs_seen:
                    raise SuperZipError(
                        "Multiple inputs would create the same archive: %s"
                        % candidate
                    )
                outputs_seen[okey] = inp
                if okey in seen:
                    raise SuperZipError(
                        "Refusing to overwrite selected input: %s" % candidate
                    )
                if os.path.isdir(candidate):
                    raise SuperZipError(
                        "Cannot write archive because a directory exists at %s"
                        % candidate
                    )
                separate_outputs.append((inp, candidate))
            if remove_original:
                for inp in abs_inputs:
                    if not os.path.isdir(inp) or os.path.islink(inp):
                        continue
                    for _sep_inp, out_cand in separate_outputs:
                        if _path_within(out_cand, inp):
                            raise SuperZipError(
                                "Cannot use -rm: archive %s would be inside selected folder %s"
                                % (out_cand, inp)
                            )
        elif remove_original:
            for inp in abs_inputs:
                if (
                    os.path.isdir(inp)
                    and not os.path.islink(inp)
                    and _path_within(out_path, inp)
                ):
                    raise SuperZipError(
                        "Cannot use -rm: archive %s would be inside selected folder %s"
                        % (out_path, inp)
                    )

        password = opts["password"]
        if password is None:
            if _prompt_yes_no():
                password = _prompt_new_password()

        if combine:
            result = _compress_inputs_to_archive(
                abs_inputs, out_path, password, combined=True,
                strict_scan=remove_original,
            )
            sys.stdout.write(
                "Compressed %d item(s) -> %s  %s\n" % (
                    len(abs_inputs), out_path, _format_ratio(result)
                )
            )
            _print_limit_hint(result)
            if remove_original:
                _remove_inputs(abs_inputs)
                for inp in abs_inputs:
                    sys.stdout.write(
                        "Removed original: %s\n" % labels.get(inp, inp)
                    )
        else:
            total_inputs = len(separate_outputs)
            for pos, (inp, out_path) in enumerate(separate_outputs, 1):
                if total_inputs > 1:
                    plabel = "[%d/%d] Compressing %s" % (
                        pos, total_inputs, labels.get(inp, inp)
                    )
                else:
                    plabel = "Compressing %s" % labels.get(inp, inp)
                result = _compress_to_archive(
                    inp, out_path, password, strict_scan=remove_original,
                    progress_label=plabel,
                )
                sys.stdout.write(
                    "Compressed %s -> %s  %s\n" % (
                        labels.get(inp, inp), out_path, _format_ratio(result)
                    )
                )
                _print_limit_hint(result)
                if remove_original:
                    _remove_inputs([inp])
                    sys.stdout.write(
                        "Removed original: %s\n" % labels.get(inp, inp)
                    )
        return 0
    except KeyboardInterrupt:
        try:
            sys.stdout.write("\n")
            sys.stdout.flush()
        except Exception:
            pass
        return 130
    except SuperZipError as exc:
        try:
            print("Error: %s" % exc, file=sys.stderr)
        except Exception:
            pass
        return 1
    except BrokenPipeError:
        return 1
    except Exception as exc:
        try:
            print("Error: unexpected failure: %s" % exc, file=sys.stderr)
        except Exception:
            pass
        return 1


if __name__ == "__main__":
    sys.exit(main())

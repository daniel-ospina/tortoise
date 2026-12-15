#!/usr/bin/env python3
"""fix-python-runpath.py — heal a `setup-python` interpreter's dead DT_RUNPATH.

WHY THIS FILE EXISTS
--------------------

`actions/setup-python` builds its Linux interpreters with a *hard-coded*
``DT_RUNPATH`` pointing at GitHub-hosted tool-cache::

    $ readelf -d .../Python/3.12.16/x64/bin/python3.12 | grep -iE 'RUNPATH|NEEDED'
    0x0000000000000001 (NEEDED)  Shared library: [libpython3.12.so.1.0]
    0x000000000000001d (RUNPATH) Library runpath: [/opt/hostedtoolcache/Python/3.12.16/x64/lib]

On GitHub-hosted runners that directory exists, so the interpreter resolves its
matching ``libpython3.12.so.1.0``. On self-hosted ``pi-runner-x64-*`` runners the
tool cache lives at ``/opt/gh-runner-x64-*/_work/_tool`` and
``/opt/hostedtoolcache`` does NOT exist — so the dynamic linker silently falls
back to the system ``libpython3.12.so.1.0`` (Ubuntu 24.04 ships **3.12.3**) while
the interpreter is **3.12.16**.  The interpreter still *starts* (3.12.3 and
3.12.16 are ABI-compatible enough), but the moment a scrubbed-environment child
imports a C extension (``_ctypes``), the mixed ABI raises ``undefined symbol:
_PyErr_SetLocaleString`` and crashes with ``SIGSEGV`` (``rc=-11``).  See #16379 /
#16382.

This script rewrites the ``DT_RUNPATH`` string in ``.dynstr`` to ``$ORIGIN/../lib``
(relative to the interpreter's own ``bin/`` directory, which is exactly where
`setup-python` keeps ``libpython3.12.so.1.0``), so the interpreter always resolves
its *own* library regardless of where the tool cache lives.

It is deliberately a NO-OP everywhere the interpreter is already healthy:

* non-Linux / non-ELF64-little-endian binaries — no ELF ``DT_RUNPATH`` to patch;
* no ``DT_RUNPATH`` / ``DT_RPATH`` at all;
* a ``RUNPATH`` that already starts with ``$ORIGIN`` (already patched);
* a ``RUNPATH`` whose directory exists on disk (the GitHub-hosted case);
* an interpreter whose ``../lib`` carries no ``libpython*.so*`` (not the
  `setup-python` layout this heals).

It FAILS CLOSED (exit 1) rather than corrupting the binary when the patch cannot
be applied safely:

* the ``.dynstr`` slot is shorter than ``$ORIGIN/../lib``;
* another ``.dynsym`` ``st_name`` or a flat ``.dynamic`` string tag
  (``DT_NEEDED``/``DT_SONAME``/``DT_RPATH``/``DT_RUNPATH`` and the SVR4 extras
  ``DT_CONFIG``/``DT_DEPAUDIT``/``DT_AUDIT``/``DT_AUXILIARY``/``DT_FILTER``)
  references an offset inside the RUNPATH string's old slot. The check is
  deliberately CONSERVATIVE: a reference into ``[offset, offset+len]`` is refused
  for a ``.dynsym`` ``st_name`` or any tag other than the ``DT_RUNPATH``/
  ``DT_RPATH`` being rewritten (a reference AT ``offset`` would be rewritten just
  like one inside it); the ``DT_RUNPATH``/``DT_RPATH`` tag itself may point at
  ``offset`` — that is the string being rewritten, so it is the one reference
  excluded. A shared suffix or a NUL-term REUSE is therefore never silently
  overwritten. (A reference at ``ref < offset`` whose string EXTENDS into the
  slot — the RUNPATH shared as the SUFFIX of a longer string — is NOT walked;
  that is the same theoretical class as the version-name residual below and
  cannot fire for a ``setup-python`` interpreter, whose
  ``/opt/hostedtoolcache/...`` RUNPATH is a standalone slot no other string
  suffixes.)

  DECLARED RESIDUAL: the version-name strings reachable only through the
  ``DT_VERNEED``/``DT_VERDEF`` structs (``vna_name``/``vda_name``) are NOT
  walked — they are an extra indirection, not a flat string tag. A version
  dependency name that reused the RUNPATH slot would be overwritten, but the
  interpreters this heals never share the ``/opt/hostedtoolcache/...`` RUNPATH
  with a version name, so the residual is theoretical and the cost of walking
  the version structs is not paid for a case that cannot fire.

A binary whose section-header table cannot be located (``strip --strip-all``)
is reported as NO-OP rather than patched — the healer keys the ``.dynamic``
lookup off the section headers, so a binary it cannot parse is a binary it must
not touch.

USAGE
-----

    python3 .github/scripts/fix-python-runpath.py            # patch sys.executable
    python3 .github/scripts/fix-python-runpath.py --python /path/to/python

EXIT
----

    0  nothing to do, or the patch was applied and verified
    1  the interpreter needs the patch but it cannot be applied safely (or the
       post-patch verification failed) — the caller must NOT read on as if the
       interpreter were healthy, because the next scrubbed ``sys.executable``
       spawn would crash with ``rc=-11``.

STDLIB-ONLY by construction: it runs under the very interpreter it is about to
patch (``struct``/``os``/``pathlib``/``subprocess``/``tempfile`` are pure or
built-in, so the mixed-ABI startup never trips on a C extension).
"""

from __future__ import annotations

import argparse
import contextlib
import os
import stat
import struct
import subprocess
import sys
import tempfile
from pathlib import Path

# ELF identification bytes.
ELFCLASS64 = 2
ELFDATA2LSB = 1

# Section header types (`SHT_*`).
SHT_DYNSYM = 11
SHT_DYNAMIC = 6

# Dynamic tags (`DT_*`).
DT_NULL = 0
DT_NEEDED = 1
DT_SONAME = 14
DT_RPATH = 15
DT_RUNPATH = 29
# The remaining `.dynstr`-offset string tags (all positive, all OS/SVR4 extras):
DT_CONFIG = 0x6FFFFFFB
DT_DEPAUDIT = 0x6FFFFFFF
DT_AUDIT = 0x6FFFFFFC
DT_AUXILIARY = 0x7FFFFFFD
DT_FILTER = 0x7FFFFFFF

# Every dynamic tag whose value is an offset into `.dynstr`.  A patch must not
# overwrite a byte another one of these references.  Deliberately NOT here:
# `DT_VERNEED` / `DT_VERDEF` — their values point at version STRUCTS, and the
# `.dynstr` offsets live one level deeper in the aux entries' `vna_name` /
# `vda_name` (see the declared residual in the module docstring).
_STRING_TAGS = {
    DT_NEEDED,
    DT_SONAME,
    DT_RPATH,
    DT_RUNPATH,
    DT_CONFIG,
    DT_DEPAUDIT,
    DT_AUDIT,
    DT_AUXILIARY,
    DT_FILTER,
}

# The replacement we write into the existing RUNPATH/RPATH string slot.
NEW_RUNPATH = b"$ORIGIN/../lib"

#: The scrubbed environment the post-patch verification runs under — this is the
#: exact shape that reproduces the rc=-11 failure (#16379): PATH only, no
#: LD_LIBRARY_PATH.
_VERIFY_ENV = {"PATH": "/usr/bin:/bin"}


def _log(message: str) -> None:
    print(f"fix-python-runpath: {message}")


def _is_elf64_le(data: bytes) -> bool:
    """True when `data` is an ELF64 little-endian object (the only shape patched)."""
    return (
        len(data) >= 64
        and data[:4] == b"\x7fELF"
        and data[4] == ELFCLASS64
        and data[5] == ELFDATA2LSB
    )


def _section_header(data: bytes, shoff: int, shentsize: int, index: int) -> dict[str, int]:
    """Decode one ELF64 section header (`Elf64_Shdr`)."""
    base = shoff + index * shentsize
    return {
        "name": struct.unpack_from("<I", data, base + 0x00)[0],
        "type": struct.unpack_from("<I", data, base + 0x04)[0],
        "offset": struct.unpack_from("<Q", data, base + 0x18)[0],
        "size": struct.unpack_from("<Q", data, base + 0x20)[0],
        "entsize": struct.unpack_from("<Q", data, base + 0x38)[0],
    }


def _parse_sections(data: bytes) -> dict[str, tuple[int, int, int]]:
    """Map section name -> (offset, size, entsize), or {} when unparseable.

    A binary whose section-header table cannot be located (e.g. `strip
    --strip-all`) is reported as ``{}`` and the caller NO-OPs: a binary we cannot
    parse is a binary we must not touch.
    """
    if len(data) < 0x40:
        return {}
    e_shoff = struct.unpack_from("<Q", data, 0x28)[0]
    e_shentsize = struct.unpack_from("<H", data, 0x3A)[0]
    e_shnum = struct.unpack_from("<H", data, 0x3C)[0]
    e_shstrndx = struct.unpack_from("<H", data, 0x3E)[0]
    if e_shoff == 0 or e_shnum == 0 or e_shentsize < 0x40:
        return {}
    if e_shstrndx >= e_shnum:
        return {}

    shstr = _section_header(data, e_shoff, e_shentsize, e_shstrndx)
    shstr_off, shstr_size = shstr["offset"], shstr["size"]

    def name_at(off: int) -> str:
        stop = data.find(b"\x00", shstr_off + off, shstr_off + shstr_size)
        if stop == -1:
            stop = shstr_off + shstr_size
        return data[shstr_off + off:stop].decode("utf-8", "replace")

    sections: dict[str, tuple[int, int, int]] = {}
    for i in range(e_shnum):
        sh = _section_header(data, e_shoff, e_shentsize, i)
        sections[name_at(sh["name"])] = (sh["offset"], sh["size"], sh["entsize"])
    return sections


def _expand_rpath(rp: str, origin: Path) -> str:
    """Expand the ``$ORIGIN`` / ``$LIB`` tokens the same way GNU ``ld.so`` does.

    ``$ORIGIN`` is the directory of the object being loaded (the interpreter's
    own ``bin/`` here); ``$LIB`` is ``lib64`` on a 64-bit platform, ``lib`` on a
    32-bit one.  Only used for the *does the target already exist* NO-OP test.
    """
    origin_s = str(origin)
    lib = "lib64" if sys.maxsize > 2**32 else "lib"
    rp = rp.replace("${ORIGIN}", origin_s).replace("$ORIGIN", origin_s)
    return rp.replace("${LIB}", lib).replace("$LIB", lib)


def _any_rpath_dir_exists(rp: str, origin: Path) -> bool:
    """True when any colon-separated RUNPATH component resolves to an existing dir."""
    for part in rp.split(":"):
        if not part:
            continue
        if Path(_expand_rpath(part, origin)).is_dir():
            return True
    return False


def _atomic_replace(exe: Path, patched: bytes) -> bool:
    """Write `patched` over `exe` via a sibling temp file + ``os.replace``.

    A sibling ``mkstemp`` (same directory) is what makes the replace atomic on the
    same filesystem; the original mode (executable bit) is preserved, and the file
    is fsync'd before the rename so a crash cannot leave a torn interpreter.
    """
    try:
        orig_mode = stat.S_IMODE(exe.stat().st_mode)
    except OSError as exc:
        _log(f"REFUSED: cannot stat {exe}: {exc}")
        return False
    fd = tmp = None
    try:
        fd, tmp = tempfile.mkstemp(dir=str(exe.parent), prefix=".fix-python-runpath-")
        with os.fdopen(fd, "wb") as handle:
            handle.write(patched)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp, orig_mode)
        os.replace(tmp, exe)
        return True
    except OSError as exc:
        _log(f"REFUSED: could not replace {exe}: {exc}")
        if tmp is not None:
            with contextlib.suppress(OSError):
                os.unlink(tmp)
        return False


def _needs_patch(data: bytes, exe: Path, sections: dict[str, tuple[int, int, int]]):
    """Return ``(rpath_val, old_bytes, str_refs, dynsym)`` when a patch is needed.

    ``None`` means NO-OP (healthy interpreter or not the layout we heal).  The
    caller decides the exit code from the returned tuple.
    """
    dyn_off, dyn_size, _ = sections[".dynamic"]
    dynstr_off, dynstr_size, _ = sections[".dynstr"]

    rpath_val = None
    str_refs: list[tuple[int, int]] = []
    for off in range(dyn_off, dyn_off + dyn_size, 16):
        d_tag = struct.unpack_from("<q", data, off)[0]
        d_val = struct.unpack_from("<Q", data, off + 8)[0]
        if d_tag == DT_RUNPATH:
            rpath_val = d_val  # RUNPATH wins over RPATH (ld.so precedence)
        elif d_tag == DT_RPATH and rpath_val is None:
            rpath_val = d_val
        if d_tag in _STRING_TAGS:
            str_refs.append((d_tag, d_val))
        if d_tag == DT_NULL:
            break

    if rpath_val is None:
        _log(f"NO-OP (no DT_RUNPATH/DT_RPATH in {exe})")
        return None
    if rpath_val >= dynstr_size:
        _log(f"NO-OP (RUNPATH offset {rpath_val} outside .dynstr)")
        return None

    stop = data.find(b"\x00", dynstr_off + rpath_val, dynstr_off + dynstr_size)
    if stop == -1:
        stop = dynstr_off + dynstr_size
    old_bytes = data[dynstr_off + rpath_val:stop]
    rpath_str = old_bytes.decode("utf-8", "replace")

    if rpath_str.startswith("$ORIGIN") or rpath_str.startswith("${ORIGIN}"):
        _log(f"NO-OP (RUNPATH already relative: {rpath_str})")
        return None
    if _any_rpath_dir_exists(rpath_str, exe.parent):
        _log(f"NO-OP (RUNPATH target exists on disk: {rpath_str})")
        return None

    libdir = exe.parent.parent / "lib"
    if not any(libdir.glob("libpython*.so*")):
        _log(f"NO-OP (no libpython*.so* under {libdir})")
        return None

    dynsym = sections.get(".dynsym")
    return rpath_val, old_bytes, str_refs, dynsym


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Patch a setup-python interpreter's dead DT_RUNPATH to $ORIGIN/../lib."
    )
    parser.add_argument(
        "--python",
        default=sys.executable,
        help="path to the interpreter to inspect/patch (default: sys.executable)",
    )
    args = parser.parse_args(argv)

    exe = Path(args.python).resolve()

    if sys.platform != "linux":
        _log(f"NO-OP (non-Linux platform: {sys.platform})")
        return 0

    try:
        data = exe.read_bytes()
    except OSError as exc:
        _log(f"NO-OP (cannot read {exe}: {exc})")
        return 0

    if not _is_elf64_le(data):
        _log(f"NO-OP (not ELF64 little-endian: {exe})")
        return 0

    sections = _parse_sections(data)
    if ".dynamic" not in sections or ".dynstr" not in sections:
        _log(f"NO-OP (no .dynamic/.dynstr section headers in {exe})")
        return 0

    needed = _needs_patch(data, exe, sections)
    if needed is None:
        return 0
    rpath_val, old_bytes, str_refs, dynsym = needed

    # ── fail-closed safety checks ─────────────────────────────────────────────
    if len(NEW_RUNPATH) > len(old_bytes):
        _log(
            f"REFUSED: .dynstr slot is {len(old_bytes)} bytes but "
            f"{NEW_RUNPATH!r} needs {len(NEW_RUNPATH)} bytes ({exe})"
        )
        return 1

    end = rpath_val + len(old_bytes)
    if dynsym is not None:
        dynsym_off, dynsym_size, dynsym_entsize = dynsym
        entsize = dynsym_entsize or 24  # Elf64_Sym is 24 bytes
        for off in range(dynsym_off, dynsym_off + dynsym_size, entsize):
            st_name = struct.unpack_from("<I", data, off)[0]
            if st_name and rpath_val <= st_name <= end:
                _log(
                    f"REFUSED: .dynsym st_name {st_name} overlaps the RUNPATH "
                    f"slot [{rpath_val}, {end}]"
                )
                return 1
    for tag, ref in str_refs:
        # DT_RUNPATH / DT_RPATH legitimately reference `rpath_val` (that is the
        # string being rewritten); DT_NEEDED / DT_SONAME must not point anywhere
        # into the slot — a reference AT `rpath_val` from them would be corrupted
        # just like one inside it.
        if tag in (DT_RPATH, DT_RUNPATH):
            overlap = rpath_val < ref <= end
        else:
            overlap = rpath_val <= ref <= end
        if overlap:
            _log(
                f"REFUSED: .dynamic string tag {tag} offset {ref} overlaps the "
                f"RUNPATH slot ({rpath_val}, {end}]"
            )
            return 1

    # ── apply the patch ───────────────────────────────────────────────────────
    dynstr_off = sections[".dynstr"][0]
    start = dynstr_off + rpath_val
    pad = b"\x00" * (len(old_bytes) - len(NEW_RUNPATH))
    patched = bytearray(data)
    patched[start:start + len(old_bytes)] = NEW_RUNPATH + pad
    if not _atomic_replace(exe, patched):
        return 1

    # ── verify the patched interpreter under a scrubbed environment ───────────
    proc = subprocess.run(
        [str(exe), "-c", "import sys, _ctypes; print(sys.version)"],
        env=_VERIFY_ENV,
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        _log(
            f"patch applied but verification FAILED (rc={proc.returncode}): "
            f"{proc.stderr.strip()}"
        )
        return 1
    _log(f"PATCHED {exe} RUNPATH -> $ORIGIN/../lib (verified: {proc.stdout.strip()})")
    return 0


if __name__ == "__main__":
    sys.exit(main())

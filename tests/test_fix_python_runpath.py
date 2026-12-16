"""#16382 — the fix-python-runpath.py DT_RUNPATH healer is fail-closed and tested.

WHY THIS FILE EXISTS
--------------------

`.github/scripts/fix-python-runpath.py` rewrites a `setup-python` interpreter's
hard-coded ``DT_RUNPATH=/opt/hostedtoolcache/...`` to ``$ORIGIN/../lib`` so a
scrubbed-environment ``sys.executable`` spawn resolves the *matching*
``libpython3.12.so.1.0`` instead of the system 3.12.3 (the ``rc=-11`` SIGSEGV in
#16379/#16382).  Until this file existed nothing in the suite mentioned the
healer, and the PR body's "patched / idempotent / fail-closed" claims were
unverifiable — the exact shape every sibling `.github/scripts/` gate refuses.

WHAT IS PINNED, AND THE MUTATION EACH ARM REFUSES
-------------------------------------------------

Every arm drives the SHIPPED ``main()`` against a *synthetic* ELF64
little-endian object (built by ``_build_elf64`` below) with real
``.dynstr``/``.dynsym``/``.dynamic`` section headers — so the healer's own ELF
parser is exercised, not a re-implementation of it.  The post-patch
verification spawns the patched interpreter, which a synthetic object cannot
actually run, so that call is stubbed and the patch is asserted on the bytes
the healer wrote back:

  1. the positive patch  -> RUNPATH becomes ``$ORIGIN/../lib`` (asserted by
     re-parsing the patched bytes through the healer's own reader),
  2. idempotency        -> a second run is a NO-OP, changes no bytes, and does
     not re-run the verification spawn,
  3. existing-dir no-op -> a RUNPATH that already resolves on disk is left
     untouched (the GitHub-hosted case),
  4. short-slot refusal -> a RUNPATH slot shorter than ``$ORIGIN/../lib`` exits 1,
  5. `.dynamic` overlap  -> a ``DT_NEEDED`` whose string offset reuses bytes
     inside the RUNPATH slot exits 1,
  6. `.dynsym` overlap   -> a symbol ``st_name`` reusing bytes inside the
     RUNPATH slot exits 1,
  7. workflow wiring     -> all 9 ``pip-wedge.sh clear tortoise-graph`` sites in
     ``python-ci.yml`` chain the healer on the SAME line.

The positive and no-op arms never make the healer exit non-zero, so a false
"patched" print that did not write the bytes reds on the byte assertion.
"""

from __future__ import annotations

import importlib.util
import struct
import subprocess
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT_PATH = REPO_ROOT / ".github" / "scripts" / "fix-python-runpath.py"
WORKFLOW_PATH = REPO_ROOT / ".github" / "workflows" / "python-ci.yml"

# The builder below always writes the RUNPATH string FIRST (after the mandatory
# empty string at offset 0), so its `.dynstr` offset is 1.
RUNPATH_OFFSET = 1


def _load_healer():
    spec = importlib.util.spec_from_file_location("fix_python_runpath_16382", SCRIPT_PATH)
    assert spec and spec.loader, f"cannot load the healer at {SCRIPT_PATH}"
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


FIX = _load_healer()


def _section_header(name_off: int, sh_type: int, sh_offset: int, sh_size: int,
                    sh_entsize: int = 0) -> bytes:
    return struct.pack(
        "<IIQQQQIIQQ",
        name_off, sh_type, 0, 0, sh_offset, sh_size, 0, 0, 8, sh_entsize,
    )


def _elf_header(e_shoff: int, e_shnum: int, e_shstrndx: int) -> bytes:
    hdr = bytearray(64)
    hdr[0:4] = b"\x7fELF"
    hdr[4] = FIX.ELFCLASS64
    hdr[5] = FIX.ELFDATA2LSB
    hdr[6] = 1  # EI_VERSION
    hdr[16:18] = struct.pack("<H", 3)     # e_type = ET_DYN
    hdr[18:20] = struct.pack("<H", 0x3E)  # e_machine = x86-64
    hdr[20:24] = struct.pack("<I", 1)     # e_version
    hdr[40:48] = struct.pack("<Q", e_shoff)
    hdr[58:60] = struct.pack("<H", 64)    # e_shentsize
    hdr[60:62] = struct.pack("<H", e_shnum)
    hdr[62:64] = struct.pack("<H", e_shstrndx)
    return bytes(hdr)


def _build_elf64(*, runpath: str, needed: str | None = None,
                 dynsym_st_names: tuple[int, ...] = (),
                 extra_dyn_entries: tuple[tuple[int, int], ...] = ()) -> bytes:
    """Build a minimal ELF64-LE object the healer's parser can read.

    The layout is real section headers (`.shstrtab`/`.dynstr`/`.dynsym`/
    `.dynamic`) with correct names, offsets and sizes, but the object is never
    meant to execute — it only has to be parseable by ``_parse_sections`` and the
    patch path.  ``runpath`` is always the first string added, so its `.dynstr`
    offset is ``RUNPATH_OFFSET`` (1); ``extra_dyn_entries`` values are therefore
    expressible relative to it for the overlap arms.
    """
    dynstr = bytearray(b"\x00")

    def add_string(text: str) -> int:
        offset = len(dynstr)
        dynstr.extend(text.encode("utf-8") + b"\x00")
        return offset

    runpath_off = add_string(runpath)
    needed_off = add_string(needed) if needed is not None else None

    entries: list[tuple[int, int]] = []
    if needed_off is not None:
        entries.append((FIX.DT_NEEDED, needed_off))
    entries.append((FIX.DT_RUNPATH, runpath_off))
    entries.extend(extra_dyn_entries)
    entries.append((FIX.DT_NULL, 0))
    dynamic = b"".join(struct.pack("<qQ", tag, val) for tag, val in entries)

    dynsym = b"\x00" * 24  # symbol 0 (st_name == 0)
    for name_off in dynsym_st_names:
        dynsym += struct.pack("<IBBHQQ", name_off, 0, 0, 0, 0, 0)

    shstrtab = b"\x00.shstrtab\x00.dynstr\x00.dynsym\x00.dynamic\x00"

    dynstr_off = 64
    dynsym_off = dynstr_off + len(dynstr)
    dynamic_off = dynsym_off + len(dynsym)
    shstrtab_off = dynamic_off + len(dynamic)
    shoff = (shstrtab_off + len(shstrtab) + 7) & ~7  # 8-byte aligned

    def name_index(name: str) -> int:
        return shstrtab.index(name.encode("utf-8"))

    shstrtab_index = 1
    sections = (
        b"\x00" * 64,
        _section_header(name_index(".shstrtab"), 3, shstrtab_off, len(shstrtab)),
        _section_header(name_index(".dynstr"), 3, dynstr_off, len(dynstr)),
        _section_header(name_index(".dynsym"), FIX.SHT_DYNSYM, dynsym_off, len(dynsym), 24),
        _section_header(name_index(".dynamic"), FIX.SHT_DYNAMIC, dynamic_off, len(dynamic), 16),
    )

    blob = bytearray()
    blob += _elf_header(shoff, len(sections), shstrtab_index)
    blob += dynstr
    blob += dynsym
    blob += dynamic
    blob += shstrtab
    blob += b"\x00" * (shoff - len(blob))
    blob += b"".join(sections)
    return bytes(blob)


def _write_binary(tmp_path: Path, blob: bytes, *, with_libpython: bool = True) -> Path:
    bindir = tmp_path / "bin"
    bindir.mkdir()
    exe = bindir / "python3.12"
    exe.write_bytes(blob)
    exe.chmod(0o755)
    if with_libpython:
        libdir = tmp_path / "lib"
        libdir.mkdir()
        # The healer only tests for EXISTENCE (`libdir.glob("libpython*.so*")`).
        (libdir / "libpython3.12.so.1.0").write_bytes(b"")
    return exe


def _runpath_of(blob: bytes) -> str | None:
    """Re-read the DT_RUNPATH string through the healer's own section parser."""
    sections = FIX._parse_sections(blob)
    dyn_off, dyn_size, _ = sections[".dynamic"]
    dynstr_off, dynstr_size, _ = sections[".dynstr"]
    for off in range(dyn_off, dyn_off + dyn_size, 16):
        tag = struct.unpack_from("<q", blob, off)[0]
        val = struct.unpack_from("<Q", blob, off + 8)[0]
        if tag == FIX.DT_RUNPATH:
            stop = blob.find(b"\x00", dynstr_off + val, dynstr_off + dynstr_size)
            if stop == -1:
                stop = dynstr_off + dynstr_size
            return blob[dynstr_off + val:stop].decode("utf-8", "replace")
    return None


def _fake_verified_run(calls: list):
    def run(*args, **kwargs):
        calls.append(args[0] if args else [])
        return subprocess.CompletedProcess(args[0] if args else [], 0,
                                           stdout="3.12.16\n", stderr="")
    return run


def test_patches_runpath_to_origin(tmp_path, monkeypatch):
    blob = _build_elf64(
        runpath="/nonexistent-hostedtoolcache/Python/3.12.16/x64/lib",
        needed="libpython3.12.so.1.0",
    )
    exe = _write_binary(tmp_path, blob)
    calls: list = []
    monkeypatch.setattr(FIX.subprocess, "run", _fake_verified_run(calls))

    assert FIX.main(["--python", str(exe)]) == 0
    assert len(calls) == 1, "the healer must verify the patched interpreter exactly once"
    assert _runpath_of(exe.read_bytes()) == "$ORIGIN/../lib"


def test_idempotent_second_run_is_a_noop(tmp_path, monkeypatch):
    blob = _build_elf64(
        runpath="/nonexistent-hostedtoolcache/Python/3.12.16/x64/lib",
        needed="libpython3.12.so.1.0",
    )
    exe = _write_binary(tmp_path, blob)
    calls: list = []
    monkeypatch.setattr(FIX.subprocess, "run", _fake_verified_run(calls))

    assert FIX.main(["--python", str(exe)]) == 0
    first = exe.read_bytes()
    assert len(calls) == 1

    assert FIX.main(["--python", str(exe)]) == 0
    assert exe.read_bytes() == first, "a second run must not rewrite the interpreter"
    assert len(calls) == 1, "a NO-OP run must not re-run the verification spawn"


def test_existing_dir_runpath_is_left_untouched(tmp_path):
    existing = tmp_path / "existing-lib"
    existing.mkdir()
    blob = _build_elf64(runpath=str(existing), needed="libpython3.12.so.1.0")
    # `with_libpython=True` (the default) on purpose: with no libpython the
    # `no libpython*.so*` NO-OP would also fire if the existing-dir branch were
    # removed, so the arm would pass without isolating the branch it names.
    exe = _write_binary(tmp_path, blob, with_libpython=True)
    before = exe.read_bytes()

    assert FIX.main(["--python", str(exe)]) == 0
    assert exe.read_bytes() == before, "an existing RUNPATH target must not be patched"


def test_fail_closed_when_the_runpath_slot_is_too_short(tmp_path):
    # "/nul" does not exist and is 4 bytes — shorter than the 13-byte $ORIGIN/../lib.
    blob = _build_elf64(runpath="/nul")
    exe = _write_binary(tmp_path, blob)

    assert FIX.main(["--python", str(exe)]) == 1
    assert _runpath_of(exe.read_bytes()) == "/nul", "a refused patch must not write bytes"


def test_fail_closed_when_a_dynamic_string_tag_overlaps(tmp_path):
    # DT_NEEDED whose value reuses bytes INSIDE the RUNPATH string (a suffix share).
    blob = _build_elf64(
        runpath="/nonexistent-hostedtoolcache/Python/3.12.16/x64/lib",
        extra_dyn_entries=((FIX.DT_NEEDED, RUNPATH_OFFSET + 5),),
    )
    exe = _write_binary(tmp_path, blob)

    assert FIX.main(["--python", str(exe)]) == 1


def test_fail_closed_when_a_dynsym_name_overlaps(tmp_path):
    blob = _build_elf64(
        runpath="/nonexistent-hostedtoolcache/Python/3.12.16/x64/lib",
        dynsym_st_names=(RUNPATH_OFFSET + 3,),
    )
    exe = _write_binary(tmp_path, blob)

    assert FIX.main(["--python", str(exe)]) == 1


def test_fail_closed_when_a_dynsym_name_is_the_runpath_offset(tmp_path):
    # A symbol NAMED by the RUNPATH string (st_name == the RUNPATH offset) would
    # have its name silently rewritten — the .dynsym check must include the
    # offset itself, unlike the .dynamic check which excludes the tag it rewrites.
    blob = _build_elf64(
        runpath="/nonexistent-hostedtoolcache/Python/3.12.16/x64/lib",
        dynsym_st_names=(RUNPATH_OFFSET,),
    )
    exe = _write_binary(tmp_path, blob)

    assert FIX.main(["--python", str(exe)]) == 1


def test_fail_closed_when_a_needed_tag_is_the_runpath_offset(tmp_path):
    # DT_NEEDED referencing the RUNPATH offset itself must be refused — only the
    # DT_RUNPATH/DT_RPATH tag being rewritten may reference that offset.
    blob = _build_elf64(
        runpath="/nonexistent-hostedtoolcache/Python/3.12.16/x64/lib",
        extra_dyn_entries=((FIX.DT_NEEDED, RUNPATH_OFFSET),),
    )
    exe = _write_binary(tmp_path, blob)

    assert FIX.main(["--python", str(exe)]) == 1


def test_fail_closed_when_an_svr4_string_tag_overlaps(tmp_path):
    # DT_FILTER (an SVR4 string tag) reusing bytes INSIDE the RUNPATH slot must
    # be refused like DT_NEEDED — the flat string-tag class is covered as a set.
    blob = _build_elf64(
        runpath="/nonexistent-hostedtoolcache/Python/3.12.16/x64/lib",
        extra_dyn_entries=((FIX.DT_FILTER, RUNPATH_OFFSET + 5),),
    )
    exe = _write_binary(tmp_path, blob)

    assert FIX.main(["--python", str(exe)]) == 1


def test_all_nine_pip_wedge_sites_chain_the_healer():
    lines = WORKFLOW_PATH.read_text(encoding="utf-8").splitlines()
    sites = [ln for ln in lines if "pip-wedge.sh clear tortoise-graph" in ln]
    assert len(sites) == 9, (
        f"expected exactly 9 `pip-wedge.sh clear tortoise-graph` sites in "
        f"python-ci.yml, found {len(sites)}"
    )
    chain = "pip-wedge.sh clear tortoise-graph && python3 .github/scripts/fix-python-runpath.py"
    for ln in sites:
        assert chain in ln, (
            f"a pip-wedge site does not chain the healer on the SAME line: {ln.strip()!r}"
        )

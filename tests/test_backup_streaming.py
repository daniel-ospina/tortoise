"""Tests for the #16225 chunked streaming backup encryption (v2 TB2 format)."""
from __future__ import annotations

import hashlib
import io
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from tortoise import hosted_backup as hb

_KEY = bytes(range(32))
_OTHER_KEY = bytes(reversed(range(32)))


def _roundtrip(data: bytes, *, chunk_size: int, key: bytes = _KEY) -> bytes:
    out = io.BytesIO()
    facts = hb.encrypt_backup_stream(io.BytesIO(data), out, key=key, chunk_size=chunk_size)
    blob = out.getvalue()
    assert facts["bytes"] == len(blob)
    assert facts["sha256"] == hashlib.sha256(blob).hexdigest()
    dec = io.BytesIO()
    hb.decrypt_backup_stream(io.BytesIO(blob), dec, key=key)
    return dec.getvalue()


@pytest.mark.parametrize("size", [0, 1, 7, 8, 9, 16, 17, 24, 64, 129])
def test_v2_stream_roundtrips_at_chunk_boundaries(size):
    data = bytes(i % 251 for i in range(size))
    assert _roundtrip(data, chunk_size=8) == data


def test_v2_stream_never_encrypts_more_than_one_chunk_per_call(monkeypatch):
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    seen: list[int] = []
    real_encrypt = AESGCM.encrypt

    def spy(self, nonce, data, aad):
        seen.append(len(data))
        return real_encrypt(self, nonce, data, aad)

    monkeypatch.setattr(AESGCM, "encrypt", spy)
    data = b"x" * 100_000
    assert _roundtrip(data, chunk_size=1024) == data
    assert max(seen) <= 1024
    assert len(seen) > 1


def test_v2_dispatch_from_decrypt_backup_and_rotation():
    data = b"payload across the stream format"
    out = io.BytesIO()
    hb.encrypt_backup_stream(io.BytesIO(data), out, key=_KEY, chunk_size=8)
    blob = out.getvalue()
    assert blob.startswith(b"TB2")
    assert hb.decrypt_backup(blob, key=_KEY) == data
    with pytest.raises(ValueError, match="tampered or wrong"):
        hb.decrypt_backup(blob, key=_OTHER_KEY)


def test_v2_tamper_and_truncation_fail_closed():
    out = io.BytesIO()
    hb.encrypt_backup_stream(io.BytesIO(b"0123456789abcdef" * 10), out, key=_KEY, chunk_size=16)
    blob = out.getvalue()
    # Any flipped ciphertext byte fails authentication; a header tamper fails
    # closed with a format error.
    for pos in (19, len(blob) - 1, len(blob) // 2):
        mutated = bytearray(blob)
        mutated[pos] ^= 0x40
        with pytest.raises(ValueError, match="tampered or wrong"):
            hb.decrypt_backup(bytes(mutated), key=_KEY)
    header_bad = bytearray(blob)
    header_bad[3] ^= 0x40
    with pytest.raises(ValueError):
        hb.decrypt_backup(bytes(header_bad), key=_KEY)
    # Truncation anywhere after the header must not yield a partial plaintext.
    for cut in (1, 18, 19, len(blob) - 1):
        with pytest.raises(ValueError):
            hb.decrypt_backup(blob[:cut], key=_KEY)
    with pytest.raises(ValueError, match="bad magic"):
        hb.decrypt_backup(b"TB9" + b"\x00" * 20, key=_KEY)
    with pytest.raises(ValueError, match="bad magic or truncated"):
        hb.decrypt_backup(b"TB2" + b"\x00" * 5, key=_KEY)


def test_v2_file_roundtrip_and_rotation_chain(tmp_path, monkeypatch):
    src = tmp_path / "dump.bin"
    src.write_bytes(b"abc123" * 50_000)
    enc = tmp_path / "dump.enc"
    facts = hb.encrypt_backup_file(src, enc, key=_KEY, chunk_size=4096)
    assert facts["bytes"] == enc.stat().st_size

    out = tmp_path / "out.bin"
    # Wrong candidate first, then the right one — the chain retries without
    # leaving a partial plaintext at the destination.
    monkeypatch.setattr(hb, "_decrypt_candidate_keys", lambda explicit=None: (_OTHER_KEY, _KEY))
    hb.decrypt_backup_stream_with_rotation(enc, out, key=_OTHER_KEY)
    assert out.read_bytes() == src.read_bytes()
    assert out.stat().st_mode & 0o777 == 0o600

    monkeypatch.setattr(hb, "_decrypt_candidate_keys", lambda explicit=None: (_OTHER_KEY,))
    dest = tmp_path / "never.bin"
    with pytest.raises(ValueError, match="tampered or wrong"):
        hb.decrypt_backup_stream_with_rotation(enc, dest, key=_OTHER_KEY)
    assert not dest.exists()


def test_v1_single_buffer_backup_still_reads():
    payload = b"legacy artifact payload" * 1000
    legacy = hb.encrypt_backup(payload, key=_KEY)
    assert legacy.startswith(b"TB1")
    assert hb.decrypt_backup(legacy, key=_KEY) == payload
    assert hb.decrypt_backup_with_rotation(legacy, key=_KEY) == payload
    with pytest.raises(ValueError, match="tampered or wrong"):
        hb.decrypt_backup(legacy, key=_OTHER_KEY)


def test_storage_path_helpers_use_streaming_methods_when_present(tmp_path):
    class StreamingStorage:
        def __init__(self) -> None:
            self.files: dict[str, Path] = {}

        def upload_file(self, key, path, content_type=None):
            target = tmp_path / f"stored-{key.replace('/', '_')}"
            target.write_bytes(Path(path).read_bytes())
            self.files[key] = target

        def download_to_file(self, key, path):
            Path(path).write_bytes(self.files[key].read_bytes())

        def upload(self, *args, **kwargs):  # pragma: no cover - must not be called
            raise AssertionError("non-streaming upload used when upload_file exists")

        def download(self, *args, **kwargs):  # pragma: no cover
            raise AssertionError("non-streaming download used when download_to_file exists")

    src = tmp_path / "src.bin"
    src.write_bytes(b"hello streaming storage")
    storage = StreamingStorage()
    hb.storage_upload_from_path(storage, "a/b", src, "application/octet-stream")
    dst = tmp_path / "dst.bin"
    hb.storage_download_to_path(storage, "a/b", dst)
    assert dst.read_bytes() == src.read_bytes()


def test_memory_storage_streaming_helpers_roundtrip(tmp_path):
    storage = hb.MemoryStorage()
    src = tmp_path / "src.bin"
    src.write_bytes(b"memory stream")
    hb.storage_upload_from_path(storage, "k", src, "application/octet-stream")
    dst = tmp_path / "dst.bin"
    hb.storage_download_to_path(storage, "k", dst)
    assert dst.read_bytes() == b"memory stream"


@pytest.mark.skipif(
    os.environ.get("TORTOISE_RUN_2GIB_BACKUP_TEST") != "1",
    reason="set TORTOISE_RUN_2GIB_BACKUP_TEST=1 to run the real >2 GiB round-trip",
)
def test_2gib_roundtrip_across_the_aesgcm_limit(tmp_path):
    """#16225's headline: a logical dump past 2**31-1 bytes round-trips."""
    import tracemalloc

    src = tmp_path / "big.dump"
    size = 2**31 + 4096
    with open(src, "wb") as fh:
        fh.truncate(size)  # sparse synthetic input (zeros)
    enc = tmp_path / "big.enc"
    out = tmp_path / "big.out"
    tracemalloc.start()
    facts = hb.encrypt_backup_file(src, enc, key=_KEY)
    hb.decrypt_backup_stream_with_rotation(enc, out, key=_KEY)
    _, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    assert facts["bytes"] > 2**31
    assert peak < 64 * 1024 * 1024, f"peak Python allocation {peak} exceeds 64 MiB"
    h_in = hashlib.sha256()
    h_out = hashlib.sha256()
    with open(src, "rb") as fh:
        for chunk in iter(lambda: fh.read(4 * 1024 * 1024), b""):
            h_in.update(chunk)
    with open(out, "rb") as fh:
        for chunk in iter(lambda: fh.read(4 * 1024 * 1024), b""):
            h_out.update(chunk)
    assert out.stat().st_size == size
    assert h_in.hexdigest() == h_out.hexdigest()


def test_v2_chunk_nonces_are_unique_per_chunk_index(monkeypatch):
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    nonces: list[bytes] = []
    real_encrypt = AESGCM.encrypt

    def spy(self, nonce, data, aad):
        nonces.append(bytes(nonce))
        return real_encrypt(self, nonce, data, aad)

    monkeypatch.setattr(AESGCM, "encrypt", spy)
    out = io.BytesIO()
    hb.encrypt_backup_stream(io.BytesIO(b"x" * 40), out, key=_KEY, chunk_size=8)
    assert len(nonces) == 5
    assert len(set(nonces)) == 5


class _GeneratedGraph:
    def __init__(self, count):
        self.count = count
        self.edges = count // 10
        self.pages = []

        class Property(str):
            live = 0

            def __new__(cls, value):
                cls.live += 1
                return super().__new__(cls, value)

            def __del__(self):
                type(self).live -= 1

        self.property = Property

    def query(self, query, params=None):
        if query == hb._COUNT_DATA_NODES_QUERY:
            rows = [[self.count]]
        elif query == hb._COUNT_ALL_EDGES_QUERY:
            rows = [[self.edges]]
        elif query == hb._NODE_EXISTS_QUERY:
            rows = [[0]]
        elif query in (hb._DUMP_NODE_PAGE_QUERY, hb._DUMP_EDGE_PAGE_QUERY):
            start, batch = params["cursor"], params["batch"]
            assert 0 < batch <= 1000
            nodes = query == hb._DUMP_NODE_PAGE_QUERY
            self.pages.append((nodes, start))
            ids = range(start, min(start + batch, self.count if nodes else self.edges))
            if nodes:
                rows = [[i, ["Point"], {"id": self.property(i)}] for i in ids]
            else:
                rows = [
                    [
                        i,
                        i + 1,
                        "IMPL",
                        {"value": self.property(i)},
                        i,
                        ["Point"],
                        {"id": self.property(i)},
                        ["Point"],
                        {"id": self.property(i + 1)},
                    ]
                    for i in ids
                ]
        elif "id(n) IN $ids" in query:
            assert len(params["ids"]) <= hb._EMBED_BATCH
            rows = [[i, ["Point"], {"id": str(i)}] for i in params["ids"]]
        elif "GraphEventMeta" in query:
            rows = []
        else:
            raise AssertionError(query)
        return SimpleNamespace(result_set=rows)


def test_large_graph_streams_through_verified_storage(tmp_path, monkeypatch):
    import gzip
    import shutil

    class DiskStore(hb.MemoryStorage):
        def upload_file(self, key, path, content_type=None):
            shutil.copyfile(path, tmp_path / "dump.enc")
            self._objects[key] = b""

        def download_to_file(self, key, path):
            shutil.copyfile(tmp_path / "dump.enc", path)

        def download(self, key):
            assert not key.endswith("dump.enc")
            return super().download(key)

        def upload(self, key, data, content_type=None):
            assert not key.endswith("dump.enc")
            super().upload(key, data, content_type)

    class StreamingGraph(_GeneratedGraph):
        def query(self, query, params=None):
            # The streaming sink must release each page before fetching the next.
            if query in (hb._DUMP_NODE_PAGE_QUERY, hb._DUMP_EDGE_PAGE_QUERY):
                assert self.property.live <= 2
            return super().query(query, params)

    graph = StreamingGraph(250_001)
    monkeypatch.setattr(hb, "_stamp_backup_latest", lambda *args: None)
    monkeypatch.setattr(hb, "_BACKUP_CHUNK_SIZE", 65536)
    store = DiskStore()
    result = hb.create_backup(SimpleNamespace(g=graph), None, store, org_id="large", key=_KEY)
    assert result["node_count"] == graph.count
    assert result["edge_count"] == graph.edges
    assert (True, 250_000) in graph.pages
    assert (False, 24_000) in graph.pages
    assert result["coverage"]["state"] == "verified"
    hb.decrypt_backup_stream_with_rotation(tmp_path / "dump.enc", tmp_path / "dump.gz", key=_KEY)

    with (tmp_path / "dump.gz").open("rb") as stream:
        assert stream.read(len(hb._GRAPH_GZIP)) == hb._GRAPH_GZIP
        with gzip.GzipFile(fileobj=stream) as restored:
            # Count every record without decoding a graph-sized JSON array in CI.
            nodes = edges = 0
            node_tail = edge_tail = b""
            while chunk := restored.read(65536):
                node_data, edge_data = node_tail + chunk, edge_tail + chunk
                nodes += node_data.count(b'"dump_id":')
                edges += edge_data.count(b'"src":')
                node_tail, edge_tail = node_data[-9:], edge_data[-5:]
            assert (nodes, edges) == (graph.count, graph.edges)


def test_graph_staging_refuses_exhaustion_before_upload(monkeypatch):
    graph = _GeneratedGraph(20)
    store = hb.MemoryStorage()
    proj = SimpleNamespace(g=graph)
    with pytest.raises(hb.BackupSizeExceeded, match="byte budget"):
        hb.create_backup(proj, None, store, org_id="small", key=_KEY, max_bytes=500)
    assert graph.pages and store.list("") == []
    free = iter([1 << 30, 0])
    monkeypatch.setattr(hb.shutil, "disk_usage", lambda path: SimpleNamespace(free=next(free)))
    with pytest.raises(hb.BackupSizeExceeded, match="disk space"):
        hb.create_backup(proj, None, store, org_id="small", key=_KEY)
    assert store.list("") == []


@pytest.mark.parametrize("page", [hb._DUMP_NODE_PAGE_QUERY, hb._DUMP_EDGE_PAGE_QUERY])
@pytest.mark.parametrize("second", [1, 0], ids=["duplicate", "regression"])
def test_unordered_graph_page_refuses_publication(page, second):
    class Unordered(_GeneratedGraph):
        def query(self, query, params=None):
            result = super().query(query, params)
            if query == page:
                column = 0 if page == hb._DUMP_NODE_PAGE_QUERY else 4
                result.result_set[0][column] = 1
                result.result_set[1][column] = second
            return result

    store = hb.MemoryStorage()
    with pytest.raises(ValueError, match="ID order"):
        hb.create_backup(SimpleNamespace(g=Unordered(20)), None, store, org_id="order", key=_KEY)
    assert not store.list("")


@pytest.mark.parametrize("field", ["id", "eventId", "url", "name"])
def test_reused_endpoint_refuses_publication(field):
    class Reused(_GeneratedGraph):
        def query(self, query, params=None):
            result = super().query(query, params)
            if query == hb._DUMP_NODE_PAGE_QUERY:
                result.result_set[0][2] = {field: "A"}
            elif query == hb._DUMP_EDGE_PAGE_QUERY:
                result.result_set[0][6] = {field: "A"}
            elif "id(n) IN $ids" in query:
                # A was replaced after the edge page.
                assert params["ids"] == [0, 1]
                result.result_set[0][2] = {field: "C"}
            return result

    store = hb.MemoryStorage()
    with pytest.raises(hb.BackupIncompleteError, match="concurrent node ID reuse"):
        hb.create_backup(SimpleNamespace(g=Reused(10)), None, store, org_id="reuse", key=_KEY)
    assert not store.list("")


@pytest.mark.parametrize("recreated", [False, True], ids=["deleted", "original-restored"])
@pytest.mark.parametrize("endpoint", [0, 1], ids=["source", "destination"])
def test_transient_endpoint_reuse_refuses_publication(endpoint, recreated):
    class Transient(_GeneratedGraph):
        def query(self, query, params=None):
            if "id(n) = $id" in query:
                return SimpleNamespace(result_set=[[0]])
            result = super().query(query, params)
            if query == hb._DUMP_EDGE_PAGE_QUERY:
                # C owns the ID only during the edge read. By the next query
                # C and its edge are gone, possibly replaced by the original node.
                result.result_set[0][6 + 2 * endpoint] = {"id": "C"}
                self.edges = 0
            elif query == hb._ENDPOINT_QUERY and not recreated:
                result.result_set.pop(endpoint)
            return result

    store = hb.MemoryStorage()
    with pytest.raises(
        hb.BackupIncompleteError, match="concurrent node ID reuse detected during edge read"
    ):
        hb.create_backup(SimpleNamespace(g=Transient(10)), None, store, org_id="race", key=_KEY)
    assert not store.list("")


@pytest.mark.parametrize("short", [False, True], ids=["skipped-marker-reused", "missing-columns"])
def test_invalid_edge_identity_refuses_publication(short):
    class Invalid(_GeneratedGraph):
        def query(self, query, params=None):
            result = super().query(query, params)
            if query == hb._DUMP_NODE_PAGE_QUERY and not short:
                result.result_set[0][1] = ["EpMeta"]
            elif query == hb._DUMP_EDGE_PAGE_QUERY and short:
                del result.result_set[0][5:]
            return result

    store = hb.MemoryStorage()
    with pytest.raises(hb.BackupIncompleteError, match="during edge read"):
        hb.create_backup(SimpleNamespace(g=Invalid(10)), None, store, org_id="invalid", key=_KEY)
    assert not store.list("")


def test_ambiguous_dump_upload_rolls_back():
    class TimeoutStore(hb.MemoryStorage):
        def upload_file(self, key, path, content_type=None):
            super().upload_file(key, path, content_type)
            assert self.download(key)
            raise TimeoutError("lost acknowledgement")

    store = TimeoutStore()
    with pytest.raises(TimeoutError, match="lost acknowledgement"):
        hb.create_backup(
            SimpleNamespace(g=_GeneratedGraph(10)), None, store, org_id="late", key=_KEY
        )
    assert not store.list("")


def test_endpoint_check_tolerates_telemetry_but_refuses_a_truncated_read():
    class Changing(_GeneratedGraph):
        truncated = False

        def query(self, query, params=None):
            if "id(n) = $id" in query:
                return SimpleNamespace(result_set=[[1]])
            result = super().query(query, params)
            if query == hb._DUMP_NODE_PAGE_QUERY:
                result.result_set[0][2] = {"name": "A", "accessCount": 1}
            elif query == hb._DUMP_EDGE_PAGE_QUERY:
                result.result_set[0][6] = {"name": "A", "accessCount": 2}
            elif "id(n) IN $ids" in query:
                result.result_set[0][2] = {"name": "A", "accessCount": 2, "embedding": [0.5]}
                result.result_set[1][2]["content"] = "revised"
                if self.truncated:
                    result.result_set.pop()
            return result

    graph = Changing(10)
    assert hb.dump_graph(graph)["edge_count"] == 1
    graph.truncated = True
    with pytest.raises(hb.BackupIncompleteError, match="incomplete endpoint"):
        hb.dump_graph(graph)

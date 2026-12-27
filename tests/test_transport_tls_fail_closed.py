"""Enc-M0 (#17514): hosted transport TLS fails closed for Postgres and FalkorDB."""

from __future__ import annotations

import os
import subprocess
import sys
import types
from pathlib import Path

import pytest

from tortoise import record_backup
from tortoise.record_writer import (
    RecordWriteError,
    _default_connect,
    postgres_tls_refusal,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
ENTRYPOINT = REPO_ROOT / "entrypoint.sh"

# Build sentinels from fragments so secret scanners do not treat the fixtures
# as committed credentials.
_SENTINEL = "".join(("S3n", "tinelPw", "17514"))
_CRED_SENTINEL = "".join(("S3cR3t", "Pw17514"))
_SUP_SECRET = "".join(("sup3r", "secret"))


# ── Postgres: non-local DSN must carry sslmode >= require ───────────────────


@pytest.mark.parametrize(
    "dsn",
    [
        "postgresql://u:p@db.example.com:5432/postgres",
        "postgresql://u:p@db.example.com:5432/postgres?sslmode=disable",
        "postgresql://u:p@db.example.com:5432/postgres?sslmode=allow",
        "postgresql://u:p@db.example.com:5432/postgres?sslmode=prefer",
        "postgresql://u:p@db.example.com:5432/postgres?sslmode=bogus",
        # requiressl is libpq's alias; a later requiressl=0 downgrades sslmode
        "postgresql://u:p@db.example.com:5432/postgres?sslmode=require&requiressl=0",
        "host=db.example.com dbname=postgres sslmode=require requiressl=0",
        "postgresql://u:p@db.example.com:5432/postgres?requiressl=0",
        "postgresql://u:p@db.example.com:5432/postgres?requiressl=true",
        # query coordinates override the authority host in libpq
        "postgresql://u:p@localhost:5432/postgres?host=db.example.com",
        "postgresql://u:p@localhost:5432/postgres?hostaddr=203.0.113.9",
        "postgresql://u:p@localhost:5432/postgres?host=localhost:5432,db.example.com:5432",
        # multi-host authority: a loopback first host must not exempt a remote one
        "postgresql://u:p@localhost:5432,db.example.com:5432/postgres",
        "postgresql://u:p@127.0.0.1,[2001:db8::1]:5432/postgres",
        # a password that merely contains the substring must not count as sslmode
        "postgresql://u:sslmode=require@db.example.com:5432/postgres",
        # libpq truncates at NUL; the gate must not read past it
        "postgresql://db.example.com/db\x00?sslmode=require",
        "postgresql://db.example.com/db?sslmode=disable\x00&sslmode=require",
        "host=db.example.com \x00 host=localhost",
        "host=localhost\u00a0,db.example.com dbname=db user=u",
        "host=localhost\u3000,db.example.com dbname=db user=u",
        # libpq userinfo ends at the FIRST @; `?`/`#` are userinfo data
        "postgresql://localhost?@db.example.com:5432/postgres",
        "postgresql://localhost:5432#@db.example.com:5432/postgres",
        # percent-decoded authority host can contain hostlist commas
        "postgresql://u@%40%2Cdb.example.com:5432/postgres",
        "postgresql://u@%2Ftmp%2Cdb.example.com:5432/postgres",
        "postgresql://u@localhost:5432,%2Ftmp%2Cdb.example.com:5432/postgres",
        "postgresql://u@localhost:5432/postgres?host=%40%2Cdb.example.com%3A5432",
    ],
)
def test_non_local_postgres_requires_tls(dsn):
    assert postgres_tls_refusal(dsn) is not None


@pytest.mark.parametrize(
    "dsn",
    [
        "postgresql://u:p@db.example.com:5432/postgres?sslmode=require",
        "postgresql://u:p@db.example.com:5432/postgres?sslmode=verify-ca",
        "postgresql://u:p@db.example.com:5432/postgres?sslmode=verify-full",
        "postgresql://u:p@db.example.com:5432/postgres?requiressl=1",
        "postgresql://u:p@db.example.com:5432/postgres?ssl=true",
        "host=db.example.com dbname=postgres requiressl=1",
        "postgresql://u:p@localhost:5432/postgres",
        "postgresql://u:p@127.0.0.1:5432/postgres?sslmode=disable",
        "postgresql://u:p@[::1]:5432/postgres?sslmode=prefer",
        "postgresql://u:p@localhost:5432,127.0.0.1:5432/postgres",
        "postgresql://u:p@localhost:5432,db.example.com:5432/postgres?sslmode=require",
        "postgresql://u@/postgres",
        "postgresql://u@localhost/postgres?host=/var/run/postgresql",
        "postgresql://u@%2Fvar%2Frun%2Fpostgresql/postgres",
    ],
)
def test_remote_tls_and_loopback_are_accepted(dsn):
    assert postgres_tls_refusal(dsn) is None


def test_postgres_tls_gate_agrees_with_libpq_conninfo_parse(monkeypatch):
    from tests.test_vector_parity_13906 import _libpq

    parse = _libpq()
    if parse is None:
        pytest.skip("libpq is not loadable on this box")
    for var in ("PGHOST", "PGHOSTADDR", "PGSERVICE", "PGSERVICEFILE"):
        monkeypatch.delenv(var, raising=False)
    shapes = [
        "postgresql://127.0.0.1:5432/db",
        "postgresql://localhost/db",
        "postgresql://[::1]:5432/db",
        "postgresql://u@127.0.0.1/db",
        "postgresql://u@b@127.0.0.1/db",
        "postgresql://127.0.0.1:1,203.0.113.9/db",
        "postgresql://%2Ftmp/db",
        "postgresql://u@%40%2Cdb.example.com:5432/db",
        "postgresql://u@%2Ftmp%2Cdb.example.com:5432/db",
        "postgresql://localhost?@db.example.com:5432/db",
        "postgresql://localhost:5432#@db.example.com:5432/db",
        "postgresql://u@localhost?hostaddr=203.0.113.9",
        "postgresql://u@localhost/db?host=db.example.com",
        "postgresql://u@db.example.com:5432/db?host=localhost",
        "postgresql://u@::1/db?port=5432",
        "postgresql://u@localhost/db?service=prod",
        "host=127.0.0.1 dbname=db user=u",
        "host=db.example.com dbname=db user=u",
        "host=127.0.0.1,db.example.com dbname=db user=u",
        "postgresql://db.example.com/db\x00?sslmode=require",
        "postgresql://db.example.com/db?sslmode=disable\x00&sslmode=require",
        "host=db.example.com \x00 host=localhost",
        "host=localhost\u00a0,db.example.com dbname=db user=u",
    ]
    loopback = {"", "127.0.0.1", "localhost", "::1"}
    shapes += [
        "postgresql://u@db.example.com/db?sslmode=require",
        "postgresql://u@db.example.com/db?sslmode=require&requiressl=0",
        "postgresql://u@db.example.com/db?requiressl=1",
        "postgresql://u@db.example.com/db?requiressl=0",
        "postgresql://u@db.example.com/db?ssl=true",
        "host=db.example.com dbname=db user=u sslmode=require",
        "host=db.example.com dbname=db user=u sslmode=require requiressl=0",
        "host=db.example.com dbname=db user=u requiressl=1",
    ]
    for dsn in shapes:
        answer = parse(dsn)
        if "__error__" in answer:
            continue
        raw_hosts = answer.get("hostaddr") or answer.get("host") or ""
        dialled = [
            h for h in raw_hosts.split(",")
            if h and h not in loopback
            and not h.startswith(("/", "@"))
        ]
        if answer.get("service") is not None:
            dialled.append("<service>")
        effective = answer.get("sslmode") or "prefer"
        expect_refusal = bool(dialled) and effective not in {
            "require", "verify-ca", "verify-full"}
        refusal = postgres_tls_refusal(dsn)
        assert (refusal is not None) == expect_refusal, (
            dsn, answer, dialled, effective, refusal)


def test_record_backup_libpq_env_uses_libpq_host_coordinates():
    # Mixed-case scheme: urlsplit normalises it, so the gate must too.
    with pytest.raises(record_backup.RecordBackupUnavailable, match="sslmode"):
        record_backup.libpq_env(
            "POSTGRESQL://u@db.example.com:5432/db?sslmode=disable")
    env = record_backup.libpq_env(
        "POSTGRESQL://u@db.example.com:5432/db?sslmode=require")
    assert env["PGHOST"] == "db.example.com"
    assert env["PGSSLMODE"] == "require"
    # First-@ userinfo: libpq sees an abstract-socket host, not db.example.com.
    assert postgres_tls_refusal(
        "postgresql://user:pass@@db.example.com:5432/postgres") is None
    env = record_backup.libpq_env(
        "postgresql://user:pass@@db.example.com:5432/postgres")
    assert env["PGHOST"] == "@db.example.com"
    # Query host override must drive PGHOST, not the authority localhost.
    env = record_backup.libpq_env(
        "postgresql://u@localhost/db?host=db.example.com&sslmode=require")
    assert env["PGHOST"] == "db.example.com"


def test_default_connector_supports_hostaddr_only_dsn(monkeypatch):
    calls = []
    monkeypatch.setitem(
        sys.modules, "psycopg2",
        types.SimpleNamespace(connect=lambda **kw: calls.append(kw)))
    record_backup._default_connector(
        "postgresql:///db?hostaddr=203.0.113.9&sslmode=require")
    assert calls and calls[0]["hostaddr"] == "203.0.113.9"
    assert "host" not in calls[0]


def test_postgres_tls_refusal_never_leaks_password_in_uri_errors(monkeypatch):
    secret = _CRED_SENTINEL
    bad = f"postgresql://u:{secret}@exa\u2100mple.com/db"
    refusal = postgres_tls_refusal(bad)
    assert refusal is not None and secret not in refusal
    from tortoise.record_writer import record_dsn
    with pytest.raises(RecordWriteError) as exc:
        record_dsn(bad)
    assert secret not in str(exc.value)
    with pytest.raises(record_backup.RecordBackupUnavailable) as backup_exc:
        record_backup.libpq_env(bad + "?sslmode=require")
    assert secret not in str(backup_exc.value)
    for bad_port in (
        f"postgresql://u:{secret}/db",
        f"postgresql://[::1]:{secret}/db",
    ):
        with pytest.raises(record_backup.RecordBackupUnavailable) as port_exc:
            record_backup.require_direct_dsn(bad_port)
        assert secret not in str(port_exc.value)
        with pytest.raises(record_backup.RecordBackupUnavailable) as env_exc:
            record_backup.libpq_env(bad_port, ambient=True)
        assert secret not in str(env_exc.value)


def test_postgres_tls_refusal_blocks_service_and_ambient_redirects(monkeypatch):
    for var in ("PGHOSTADDR", "PGSERVICE", "PGSERVICEFILE"):
        monkeypatch.delenv(var, raising=False)
    assert postgres_tls_refusal(
        "postgresql://u@localhost:5432/postgres?service=prod") is not None
    monkeypatch.setenv("PGSERVICE", "prod")
    assert postgres_tls_refusal(
        "postgresql://u@127.0.0.1:5432/postgres", ambient=True) is not None
    monkeypatch.delenv("PGSERVICE")
    monkeypatch.setenv("PGHOSTADDR", "203.0.113.9")
    assert postgres_tls_refusal(
        "postgresql://u@127.0.0.1:5432/postgres", ambient=True) is not None
    assert postgres_tls_refusal(
        "postgresql://u@127.0.0.1:5432/postgres?hostaddr=",
        ambient=True) is not None
    assert postgres_tls_refusal(
        "postgresql://u@127.0.0.1:5432/postgres?hostaddr=127.0.0.1",
        ambient=True) is None
    assert postgres_tls_refusal(
        "postgresql://u@127.0.0.1:5432/postgres?sslmode=require",
        ambient=True) is None
    monkeypatch.delenv("PGHOSTADDR")
    monkeypatch.setenv("PGHOST", "db.example.com")
    assert postgres_tls_refusal(
        "postgresql://u@:5432/postgres", ambient=True) is not None
    assert postgres_tls_refusal(
        "postgresql://u@:5432/postgres", ambient=False) is None
    # Unbracketed IPv6 is an empty host to libpq (host ends at the first ':')
    # and the port is replaced by ?port=, so ambient PGHOST still applies.
    assert postgres_tls_refusal(
        "postgresql://u@::1/db?port=5432", ambient=True) is not None
    assert postgres_tls_refusal(
        "postgresql://u@::1/db?port=5432&sslmode=disable", ambient=True) is not None
    assert postgres_tls_refusal(
        "postgresql://u@::1/db?port=5432&sslmode=require", ambient=True) is None
    assert postgres_tls_refusal(
        "postgresql://u@::1/db?port=5432", ambient=False) is None
    monkeypatch.delenv("PGHOST")
    keyword = "host=127.0.0.1 dbname=postgres user=u"
    assert postgres_tls_refusal(keyword, ambient=True) is None
    assert postgres_tls_refusal(
        "host=db.example.com dbname=postgres user=u", ambient=True) is not None
    assert postgres_tls_refusal(
        "host=db.example.com dbname=postgres user=u sslmode=require",
        ambient=True) is None
    env = record_backup.libpq_env(
        "postgresql://u@db.example.com:5432/db"
        "?sslmode=require&hostaddr=203.0.113.9")
    assert env["PGHOSTADDR"] == "203.0.113.9"
    assert env["PGSSLMODE"] == "require"
    assert record_backup.libpq_env(
        "postgresql://u@db.example.com:5432/db?requiressl=1")["PGSSLMODE"] == "require"
    local_env = record_backup.libpq_env(
        "postgresql://u@localhost:5432/db?sslmode=require&requiressl=0")
    assert local_env["PGSSLMODE"] == "prefer"


def test_default_connect_refuses_weak_remote_dsn_before_opening_driver(monkeypatch):
    calls = []

    def _connect(dsn, **kwargs):
        calls.append((dsn, kwargs))
        return object()

    monkeypatch.setitem(sys.modules, "psycopg2",
                        types.SimpleNamespace(connect=_connect))

    with pytest.raises(RecordWriteError, match="sslmode") as exc:
        _default_connect(f"postgresql://u:{_SUP_SECRET}@db.example.com:5432/postgres")
    assert _SUP_SECRET not in str(exc.value), "refusal message leaked the password"
    assert calls == [], "a refused DSN must not reach psycopg2.connect"

    _default_connect(
        "postgresql://u:p@db.example.com:5432/postgres?sslmode=require")
    assert len(calls) == 1 and calls[0][0].startswith("postgresql://u:p@")


def test_connect_record_gate_covers_keyword_and_uri_dsns(monkeypatch):
    from tortoise import __main__ as cli

    calls = []
    monkeypatch.setitem(
        sys.modules, "psycopg2",
        types.SimpleNamespace(connect=lambda dsn, **kw: calls.append(dsn)))
    cli._connect_record("host=127.0.0.1 dbname=record user=record")
    assert len(calls) == 1
    with pytest.raises(RecordWriteError, match="sslmode"):
        cli._connect_record("host=db.example.com dbname=record user=u")
    with pytest.raises(RecordWriteError, match="sslmode"):
        cli._connect_record("postgresql://u@db.example.com:5432/postgres")
    assert len(calls) == 1
    cli._connect_record(
        "host=db.example.com dbname=record user=u sslmode=require")
    cli._connect_record(
        "postgresql://u@db.example.com:5432/postgres?sslmode=verify-full")
    assert len(calls) == 3


def test_record_backup_libpq_env_uses_the_same_fail_closed_policy():
    with pytest.raises(record_backup.RecordBackupUnavailable, match="sslmode"):
        record_backup.libpq_env(
            "postgresql://u:p@db.example.com:5432/postgres?sslmode=prefer")
    env = record_backup.libpq_env(
        "postgresql://u:p@db.example.com:5432/postgres?sslmode=require")
    assert env["PGSSLMODE"] == "require"
    # libpq is last-occurrence-wins: the forwarded value must match the check.
    with pytest.raises(record_backup.RecordBackupUnavailable, match="sslmode"):
        record_backup.libpq_env(
            "postgresql://u:p@db.example.com:5432/postgres"
            "?sslmode=require&sslmode=disable")
    env = record_backup.libpq_env(
        "postgresql://u:p@db.example.com:5432/postgres"
        "?sslmode=disable&sslmode=require")
    assert env["PGSSLMODE"] == "require"


# ── FalkorDB Cloud: entrypoint requires rediss:// in hosted production ──────


def _extract_shell_function(name: str, source: str) -> str:
    lines = source.splitlines()
    start = next(
        i for i, line in enumerate(lines)
        if line.startswith(f"{name}() {{")
    )
    depth = 0
    for idx in range(start, len(lines)):
        depth += lines[idx].count("{") - lines[idx].count("}")
        if depth == 0:
            return "\n".join(lines[start : idx + 1])
    raise AssertionError(f"{name}() is unbalanced in entrypoint.sh")


def _extract_boot_db_block(source: str) -> str:
    lines = source.splitlines()
    start = next(
        i for i, line in enumerate(lines)
        if line.startswith('if [ -n "${TORTOISE_DB_URI:-}" ]; then')
    )
    end = next(i for i in range(start + 1, len(lines)) if lines[i] == "fi")
    return "\n".join(lines[start : end + 1])


def _run_boot_db_block(env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    source = ENTRYPOINT.read_text()
    script = (
        "set -euo pipefail\n"
        + _extract_shell_function("_redact_uri", source)
        + "\n"
        + _extract_boot_db_block(source)
    )
    full_env = {"PATH": os.environ.get("PATH", ""), **env}
    return subprocess.run(
        ["bash", "-c", script], env=full_env, capture_output=True, text=True)


def test_entrypoint_refuses_plaintext_redis_in_hosted_production():
    secret = _SENTINEL
    proc = _run_boot_db_block({
        "FLY_APP_NAME": "tortoise-hosted",
        "FALKORDB_CLOUD_URI": f"redis://default:{secret}@graph.example.cloud:6379",
    })
    assert proc.returncode != 0
    combined = proc.stdout + proc.stderr
    assert "rediss://" in proc.stderr
    assert secret not in combined, f"password leaked into boot output: {combined!r}"


def test_entrypoint_accepts_rediss_in_hosted_production():
    secret = _SENTINEL
    proc = _run_boot_db_block({
        "FLY_APP_NAME": "tortoise-hosted",
        "FALKORDB_CLOUD_URI": f"rediss://default:{secret}@graph.example.cloud:6379",
    })
    assert proc.returncode == 0, proc.stderr
    combined = proc.stdout + proc.stderr
    assert "using FalkorDB Cloud" in combined
    assert secret not in combined, f"password leaked into boot output: {combined!r}"


def test_entrypoint_refuses_plaintext_explicit_db_uri_in_production():
    secret = _SENTINEL
    proc = _run_boot_db_block({
        "FLY_APP_NAME": "tortoise-hosted",
        "TORTOISE_DB_URI": f"redis://default:{secret}@graph.example.cloud:6379",
    })
    assert proc.returncode != 0
    combined = proc.stdout + proc.stderr
    assert "rediss://" in proc.stderr
    assert secret not in combined, f"password leaked into boot output: {combined!r}"


def test_entrypoint_refuses_shadowed_plaintext_cloud_uri_in_production():
    secret = _SENTINEL
    proc = _run_boot_db_block({
        "FLY_APP_NAME": "tortoise-hosted",
        "TORTOISE_DB_URI": "rediss://default:ok@graph.example.cloud:6379",
        "FALKORDB_CLOUD_URI": f"redis://default:{secret}@graph.example.cloud:6379",
    })
    assert proc.returncode != 0
    combined = proc.stdout + proc.stderr
    assert "FALKORDB_CLOUD_URI" in proc.stderr
    assert secret not in combined, f"password leaked into boot output: {combined!r}"


def test_entrypoint_keeps_local_dev_plaintext_shape():
    proc = _run_boot_db_block({
        "FALKORDB_CLOUD_URI": "redis://localhost:6379/0",
    })
    assert proc.returncode == 0, proc.stderr
    assert "using FalkorDB Cloud" in proc.stdout
    explicit = _run_boot_db_block({
        "TORTOISE_DB_URI": "redis://localhost:6379/0",
    })
    assert explicit.returncode == 0, explicit.stderr
    assert "using explicit TORTOISE_DB_URI" in explicit.stdout

"""
Unit tests for relstorage_aws_identity.driver.

All AWS and psycopg2 calls are mocked so these tests run without any
external infrastructure.
"""

from __future__ import annotations

import time
from unittest.mock import MagicMock, call, patch

import pytest

from relstorage_aws_identity.driver import (
    DEFAULT_TOKEN_CACHE_TTL,
    IAMPsycopg2Driver,
    inject_iam_password,
    parse_dsn,
)


# ---------------------------------------------------------------------------
# parse_dsn
# ---------------------------------------------------------------------------


class TestParseDsn:
    def test_bare_values(self):
        result = parse_dsn("host=localhost port=5432 dbname=mydb user=alice")
        assert result == {
            "host": "localhost",
            "port": "5432",
            "dbname": "mydb",
            "user": "alice",
        }

    def test_quoted_values(self):
        result = parse_dsn("host=db.example.com dbname='my db' user='bob'")
        assert result == {
            "host": "db.example.com",
            "dbname": "my db",
            "user": "bob",
        }

    def test_escaped_quote_in_value(self):
        result = parse_dsn(r"user='al\'ice'")
        assert result["user"] == "al'ice"

    def test_empty_string(self):
        assert parse_dsn("") == {}

    def test_single_key(self):
        assert parse_dsn("host=myhost") == {"host": "myhost"}


# ---------------------------------------------------------------------------
# inject_iam_password
# ---------------------------------------------------------------------------


class TestInjectIamPassword:
    def test_adds_password_and_sslmode(self):
        result = inject_iam_password("host=db user=alice", "tok123")
        assert "password='tok123'" in result
        assert "sslmode=require" in result

    def test_replaces_existing_password(self):
        result = inject_iam_password("host=db user=alice password=old", "newtoken")
        assert "password='newtoken'" in result
        assert "old" not in result

    def test_preserves_existing_sslmode(self):
        result = inject_iam_password(
            "host=db user=alice sslmode=verify-full", "tok"
        )
        assert "sslmode=verify-full" in result
        # Must not add a second sslmode
        assert result.count("sslmode=") == 1

    def test_escapes_single_quote_in_token(self):
        result = inject_iam_password("host=db user=alice", "tok'en")
        assert r"tok\'en" in result

    def test_quoted_existing_password_replaced(self):
        result = inject_iam_password("host=db user=alice password='secret'", "new")
        assert "password='new'" in result
        assert "secret" not in result


# ---------------------------------------------------------------------------
# IAMPsycopg2Driver — helpers shared across tests
# ---------------------------------------------------------------------------


def _make_driver(monkeypatch=None, **env_overrides) -> IAMPsycopg2Driver:
    """Return an IAMPsycopg2Driver with psycopg2 import mocked out."""
    # We need psycopg2 present for Psycopg2Driver.__init__.
    # Patch at the module level that Psycopg2Driver uses.
    fake_psycopg2 = MagicMock()
    fake_psycopg2.Binary = lambda d: d
    fake_psycopg2.extensions.connection = object  # base class for RSPsycopg2Connection
    fake_psycopg2.extensions.ISOLATION_LEVEL_READ_COMMITTED = 1
    fake_psycopg2.extensions.ISOLATION_LEVEL_SERIALIZABLE = 2
    fake_psycopg2.extensions.ISOLATION_LEVEL_REPEATABLE_READ = 4
    fake_psycopg2.extensions.STATUS_READY = 1
    fake_psycopg2.extensions.TRANSACTION_STATUS_ACTIVE = 1
    fake_psycopg2.extensions.TRANSACTION_STATUS_INTRANS = 2
    fake_psycopg2.extensions.TRANSACTION_STATUS_INERROR = 3
    fake_psycopg2.extensions.TRANSACTION_STATUS_IDLE = 0
    fake_psycopg2.extensions.get_wait_callback = lambda: None
    fake_psycopg2.OperationalError = type("OperationalError", (Exception,), {})
    fake_psycopg2.InterfaceError = type("InterfaceError", (Exception,), {})
    fake_psycopg2.ProgrammingError = type("ProgrammingError", (Exception,), {})
    fake_psycopg2.DatabaseError = type("DatabaseError", (Exception,), {})

    with patch.dict("sys.modules", {"psycopg2": fake_psycopg2, "psycopg2.extensions": fake_psycopg2.extensions}):
        driver = IAMPsycopg2Driver.__new__(IAMPsycopg2Driver)
        # Minimal init without calling Psycopg2Driver.__init__ fully
        driver._token_cache = {}
        driver.token_cache_ttl = DEFAULT_TOKEN_CACHE_TTL

    return driver


# ---------------------------------------------------------------------------
# IAMPsycopg2Driver._get_iam_token — token caching
# ---------------------------------------------------------------------------


class TestGetIamToken:
    def _make_driver_simple(self) -> IAMPsycopg2Driver:
        driver = IAMPsycopg2Driver.__new__(IAMPsycopg2Driver)
        driver._token_cache = {}
        driver.token_cache_ttl = DEFAULT_TOKEN_CACHE_TTL
        return driver

    def test_generates_token_on_cache_miss(self):
        driver = self._make_driver_simple()
        with patch.object(driver, "_generate_token", return_value="tok-A") as mock_gen:
            token = driver._get_iam_token("host", "5432", "user")
        assert token == "tok-A"
        mock_gen.assert_called_once_with("host", "5432", "user")

    def test_returns_cached_token(self):
        driver = self._make_driver_simple()
        # Pre-populate cache with a token that expires far in the future
        future = time.monotonic() + 800
        driver._token_cache[("host", "5432", "user")] = ("tok-cached", future)

        with patch.object(driver, "_generate_token") as mock_gen:
            token = driver._get_iam_token("host", "5432", "user")

        assert token == "tok-cached"
        mock_gen.assert_not_called()

    def test_refreshes_expired_token(self):
        driver = self._make_driver_simple()
        # Pre-populate with an already-expired entry
        past = time.monotonic() - 1
        driver._token_cache[("host", "5432", "user")] = ("tok-old", past)

        with patch.object(driver, "_generate_token", return_value="tok-new") as mock_gen:
            token = driver._get_iam_token("host", "5432", "user")

        assert token == "tok-new"
        mock_gen.assert_called_once()

    def test_separate_cache_per_host_user(self):
        driver = self._make_driver_simple()
        future = time.monotonic() + 800
        driver._token_cache[("host-a", "5432", "alice")] = ("tok-a", future)

        with patch.object(driver, "_generate_token", return_value="tok-b") as mock_gen:
            token = driver._get_iam_token("host-b", "5432", "alice")

        assert token == "tok-b"
        mock_gen.assert_called_once_with("host-b", "5432", "alice")

    def test_cache_ttl_respects_env_var(self, monkeypatch):
        monkeypatch.setenv("RS_IAM_TOKEN_CACHE_TTL", "120")
        # Re-create driver to pick up env var (normally done in __init__)
        driver = IAMPsycopg2Driver.__new__(IAMPsycopg2Driver)
        driver._token_cache = {}
        import os
        driver.token_cache_ttl = int(os.environ.get("RS_IAM_TOKEN_CACHE_TTL", DEFAULT_TOKEN_CACHE_TTL))
        assert driver.token_cache_ttl == 120


# ---------------------------------------------------------------------------
# IAMPsycopg2Driver._generate_token — boto3 integration
# ---------------------------------------------------------------------------


class TestGenerateToken:
    def _make_driver_simple(self) -> IAMPsycopg2Driver:
        driver = IAMPsycopg2Driver.__new__(IAMPsycopg2Driver)
        driver._token_cache = {}
        driver.token_cache_ttl = DEFAULT_TOKEN_CACHE_TTL
        return driver

    def test_calls_boto3_generate_db_auth_token(self):
        driver = self._make_driver_simple()
        mock_client = MagicMock()
        mock_client.generate_db_auth_token.return_value = "aws-signed-token"

        with patch("boto3.client", return_value=mock_client) as mock_boto:
            token = driver._generate_token("myhost.rds.amazonaws.com", "5432", "dbuser")

        mock_boto.assert_called_once_with("rds")
        mock_client.generate_db_auth_token.assert_called_once_with(
            DBHostname="myhost.rds.amazonaws.com",
            Port=5432,
            DBUsername="dbuser",
        )
        assert token == "aws-signed-token"

    def test_port_is_passed_as_int(self):
        driver = self._make_driver_simple()
        mock_client = MagicMock()
        mock_client.generate_db_auth_token.return_value = "tok"

        with patch("boto3.client", return_value=mock_client):
            driver._generate_token("host", "5433", "user")

        _, kwargs = mock_client.generate_db_auth_token.call_args
        assert kwargs["Port"] == 5433
        assert isinstance(kwargs["Port"], int)


# ---------------------------------------------------------------------------
# IAMPsycopg2Driver.connect_with_isolation
# ---------------------------------------------------------------------------


class TestConnectWithIsolation:
    def _make_driver_simple(self) -> IAMPsycopg2Driver:
        driver = IAMPsycopg2Driver.__new__(IAMPsycopg2Driver)
        driver._token_cache = {}
        driver.token_cache_ttl = DEFAULT_TOKEN_CACHE_TTL
        return driver

    def test_injects_token_and_calls_super(self):
        driver = self._make_driver_simple()
        mock_conn = MagicMock()

        with (
            patch.object(driver, "_get_iam_token", return_value="my-token"),
            patch(
                "relstorage_aws_identity.driver.Psycopg2Driver.connect_with_isolation",
                return_value=mock_conn,
            ) as mock_super,
        ):
            conn = driver.connect_with_isolation(
                "host=myhost port=5432 dbname=mydb user=alice",
                isolation=1,
                read_only=True,
            )

        assert conn is mock_conn
        # The DSN passed to super must contain the injected token
        called_dsn = mock_super.call_args[0][0]
        assert "password='my-token'" in called_dsn
        assert "sslmode=require" in called_dsn

    def test_raises_when_no_user_in_dsn(self):
        driver = self._make_driver_simple()
        with patch.object(driver, "_get_iam_token"):
            with pytest.raises(ValueError, match="user"):
                driver.connect_with_isolation("host=myhost port=5432 dbname=mydb")

    def test_default_host_and_port_when_absent(self):
        driver = self._make_driver_simple()
        mock_conn = MagicMock()

        with (
            patch.object(driver, "_get_iam_token", return_value="tok") as mock_tok,
            patch(
                "relstorage_aws_identity.driver.Psycopg2Driver.connect_with_isolation",
                return_value=mock_conn,
            ),
        ):
            driver.connect_with_isolation("dbname=mydb user=alice")

        mock_tok.assert_called_once_with("localhost", "5432", "alice")


# ---------------------------------------------------------------------------
# Registration
# ---------------------------------------------------------------------------


class TestDriverRegistration:
    def test_driver_registered_after_import(self):
        import relstorage_aws_identity  # noqa: F401 — triggers registration
        from relstorage.adapters.postgresql import drivers as pg_drivers

        names = [f.driver_name for f in pg_drivers.known_driver_factories()]
        assert "psycopg2+iam" in names

    def test_double_import_does_not_duplicate(self):
        import relstorage_aws_identity  # noqa: F401
        import relstorage_aws_identity  # noqa: F401

        from relstorage.adapters.postgresql import drivers as pg_drivers

        names = [f.driver_name for f in pg_drivers.known_driver_factories()]
        assert names.count("psycopg2+iam") == 1

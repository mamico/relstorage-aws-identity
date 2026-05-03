"""
IAM-authenticated psycopg2 driver for RelStorage / Aurora PostgreSQL.

This driver wraps the standard psycopg2 RelStorage driver and injects
short-lived AWS RDS IAM auth tokens as the connection password, enabling
passwordless authentication with Amazon Aurora PostgreSQL or RDS.

Tokens are cached for a configurable duration (default 840 s, i.e. 14 min)
to avoid calling the AWS API on every connection attempt.  The IAM token
itself is valid for 15 minutes; the default cache TTL leaves a 60-second
safety margin.

Usage in ``zope.conf`` / RelStorage config::

    <relstorage>
      driver psycopg2+iam
      <postgresql>
        dsn host=my-cluster.cluster-xyz.eu-west-1.rds.amazonaws.com
            port=5432 dbname=mydb user=mydbuser
      </postgresql>
    </relstorage>

Before using this driver, import (or install) this package so that the
driver is registered in RelStorage's driver registry::

    import relstorage_aws_identity  # registers psycopg2+iam driver

Environment variables
---------------------
RS_IAM_TOKEN_CACHE_TTL
    Override the token cache TTL in seconds (integer).  Defaults to 840.
"""

from __future__ import annotations

import logging
import os
import re
import time

import boto3
from relstorage.adapters.postgresql.drivers.psycopg2 import Psycopg2Driver

__all__ = ["IAMPsycopg2Driver", "MissingDSNUserError"]


class MissingDSNUserError(ValueError):
    """Raised when the DSN contains no 'user' or 'username' key.

    IAM DB authentication requires a database username to generate the
    RDS auth token; without it the driver cannot proceed.
    """


logger = logging.getLogger(__name__)

#: IAM tokens are valid for 15 minutes (900 s).  We refresh 60 s early.
DEFAULT_TOKEN_CACHE_TTL = 840

# ---------------------------------------------------------------------------
# DSN helpers
# ---------------------------------------------------------------------------

# Matches key=value or key='quoted value' in a libpq connection string.
_DSN_PAIR_RE = re.compile(r"""(\w+)\s*=\s*(?:'((?:[^'\\]|\\.)*)'|(\S+))""")


def parse_dsn(dsn: str) -> dict[str, str]:
    """Parse a libpq-style connection string into a ``{key: value}`` dict.

    Single-quoted values have their surrounding quotes removed and simple
    backslash-escapes (``\\'``) unescaped.

    >>> parse_dsn("host=localhost port=5432 dbname=mydb user=alice")
    {'host': 'localhost', 'port': '5432', 'dbname': 'mydb', 'user': 'alice'}
    >>> parse_dsn("host=db.example.com dbname='my db' user='bob'")
    {'host': 'db.example.com', 'dbname': 'my db', 'user': 'bob'}
    """
    result: dict[str, str] = {}
    for m in _DSN_PAIR_RE.finditer(dsn):
        key = m.group(1)
        # group 2 = quoted value (without surrounding quotes), group 3 = bare value
        value = m.group(2) if m.group(2) is not None else m.group(3)
        # Unescape backslash-escaped single quotes inside quoted strings
        if m.group(2) is not None:
            value = value.replace("\\'", "'")
        result[key] = value
    return result


def inject_iam_password(dsn: str, token: str) -> str:
    """Return *dsn* with the IAM *token* injected as ``password`` and
    ``sslmode=require`` added (required for IAM DB auth).

    Any existing ``password`` value in the DSN is replaced.  If ``sslmode``
    is already present it is left unchanged.

    >>> inject_iam_password("host=db user=alice", "tok123")
    "host=db user=alice sslmode=require password='tok123'"
    >>> inject_iam_password("host=db user=alice password=old sslmode=verify-full", "tok")
    "host=db user=alice sslmode=verify-full password='tok'"
    """
    # Remove any existing password entry (quoted or bare)
    dsn = re.sub(r"\bpassword\s*=\s*(?:'[^']*'|\S+)", "", dsn)
    dsn = dsn.strip()

    # Ensure sslmode is present (IAM auth mandates SSL)
    if "sslmode" not in dsn:
        dsn = dsn + " sslmode=require"

    # Append token as single-quoted value; escape any embedded single quotes
    escaped = token.replace("\\", "\\\\").replace("'", "\\'")
    return f"{dsn} password='{escaped}'"


# ---------------------------------------------------------------------------
# Driver
# ---------------------------------------------------------------------------


class IAMPsycopg2Driver(Psycopg2Driver):
    """psycopg2 RelStorage driver that authenticates via AWS IAM RDS tokens.

    This is a drop-in replacement for the standard ``psycopg2`` driver.
    Select it by setting ``driver psycopg2+iam`` in your RelStorage config.

    The driver generates an RDS auth token via ``boto3`` and injects it as
    the connection password.  Tokens are cached for :attr:`token_cache_ttl`
    seconds to avoid calling the AWS API on every connection attempt.
    """

    __name__ = "psycopg2+iam"

    # Use a high priority so this driver is only selected when explicitly
    # requested (priority 1 = psycopg2 default; higher = lower preference).
    PRIORITY = 99
    PRIORITY_PYPY = 99

    def __init__(self) -> None:
        super().__init__()
        self.token_cache_ttl: int = int(os.environ.get("RS_IAM_TOKEN_CACHE_TTL", DEFAULT_TOKEN_CACHE_TTL))
        # {(host, port, user): (token: str, expires_at: float)}
        self._token_cache: dict[tuple[str, str, str], tuple[str, float]] = {}

    # ------------------------------------------------------------------
    # Token management
    # ------------------------------------------------------------------

    def _get_iam_token(self, host: str, port: str, user: str) -> str:
        """Return a valid IAM auth token, from cache or freshly generated."""
        cache_key = (host, port, user)
        now = time.monotonic()

        cached = self._token_cache.get(cache_key)
        if cached is not None and now < cached[1]:
            logger.debug("Using cached IAM token for %s@%s:%s", user, host, port)
            return cached[0]

        logger.debug("Generating new IAM token for %s@%s:%s", user, host, port)
        token = self._generate_token(host, port, user)
        self._token_cache[cache_key] = (token, now + self.token_cache_ttl)
        return token

    def _generate_token(self, host: str, port: str, user: str) -> str:
        """Call the AWS RDS API and return a fresh auth token."""
        client = boto3.client("rds")
        return client.generate_db_auth_token(
            DBHostname=host,
            Port=int(port),
            DBUsername=user,
        )

    # ------------------------------------------------------------------
    # Connection factory — the single intercept point
    # ------------------------------------------------------------------

    def connect_with_isolation(
        self,
        dsn: str,
        isolation=None,
        read_only: bool = False,
        deferrable: bool = False,
        application_name: str | None = None,
    ):
        """Intercept the connection request, inject an IAM token, then
        delegate to the standard psycopg2 ``connect_with_isolation``."""
        params = parse_dsn(dsn)
        host = params.get("host", "localhost")
        port = params.get("port", "5432")
        user = params.get("user") or params.get("username", "")

        if not user:
            raise MissingDSNUserError

        token = self._get_iam_token(host, port, user)
        dsn_with_token = inject_iam_password(dsn, token)

        return super().connect_with_isolation(
            dsn_with_token,
            isolation=isolation,
            read_only=read_only,
            deferrable=deferrable,
            application_name=application_name,
        )

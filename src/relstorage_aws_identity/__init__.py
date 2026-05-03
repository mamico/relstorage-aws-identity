"""
relstorage_aws_identity — IAM-based authentication for RelStorage / Aurora PG.

Importing this package automatically registers the ``psycopg2+iam`` driver
into RelStorage's PostgreSQL driver registry so it can be selected via::

    driver psycopg2+iam

in ``zope.conf`` / RelStorage configuration.
"""

from __future__ import annotations


def _register_driver() -> None:
    """Add :class:`IAMPsycopg2Driver` to RelStorage's driver registry.

    Safe to call multiple times — duplicate registrations are ignored.
    """
    try:
        from relstorage._compat import PYPY
        from relstorage.adapters.drivers import _ClassDriverFactory
        from relstorage.adapters.postgresql import drivers as pg_drivers
    except ImportError:
        # RelStorage is not installed; skip silently.
        return

    from .driver import IAMPsycopg2Driver

    new_factory = _ClassDriverFactory(IAMPsycopg2Driver)
    existing = list(pg_drivers.known_driver_factories())  # ty: ignore[unresolved-attribute]

    if new_factory in existing:
        return  # already registered

    existing.append(new_factory)

    pg_drivers.known_driver_factories = lambda: sorted(  # ty: ignore[unresolved-attribute]
        existing,
        key=lambda f: f.PRIORITY if not PYPY else f.PRIORITY_PYPY,
    )


_register_driver()

from __future__ import annotations

import psycopg
from psycopg.rows import dict_row


def connect(dsn: str, timeout: int = 3) -> psycopg.Connection:
    """Autocommit connection; multi-statement writes use explicit conn.transaction() blocks."""
    return psycopg.connect(dsn, connect_timeout=timeout, row_factory=dict_row, autocommit=True)

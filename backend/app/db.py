"""Database connection helpers for the central cluster and the per-factory edge nodes.

Each database is a separate PostgreSQL instance (separate containers), so the edge and the
centre only exchange data through the sync worker, as in the design.
"""
import os
import threading
from contextlib import contextmanager

import psycopg
from psycopg.rows import dict_row

CENTRAL_DSN = os.environ.get("CENTRAL_DSN", "postgresql://factory:factory@localhost:5440/central")

# Factory id -> edge DSN. In production each edge node is a separate site; here they are two containers.
EDGE_DSNS = {
    "F-A": os.environ.get("EDGE_A_DSN", "postgresql://factory:factory@localhost:5441/edge_a"),
    "F-B": os.environ.get("EDGE_B_DSN", "postgresql://factory:factory@localhost:5442/edge_b"),
}
# Factory id -> edge node id used in sync_state.
EDGE_IDS = {"F-A": "edge-a", "F-B": "edge-b"}

# One lock per edge: serialises the write transactions so outbox commit order matches seq order.
# Without it, a later seq could commit before an earlier one and the sync could skip it.
EDGE_WRITE_LOCKS = {fid: threading.Lock() for fid in EDGE_DSNS}


@contextmanager
def central():
    """Open a transaction on the central database; commits on success, rolls back on error."""
    with psycopg.connect(CENTRAL_DSN, row_factory=dict_row) as conn:
        yield conn


@contextmanager
def edge(factory_id: str):
    """Open a transaction on the edge database of a factory."""
    dsn = EDGE_DSNS.get(factory_id)
    if dsn is None:
        raise KeyError(factory_id)
    with psycopg.connect(dsn, row_factory=dict_row) as conn:
        yield conn

"""Fork sidecar: what each client idempotency key was answered (``restx_api/idempotency_key.py``).

One row per (owner and operation, key), in ``openalgo.db`` so it outlives a restart. The primary key is
the lock: of two concurrent requests only one insert wins, on any worker class. A row without a status
is a request still running, or one whose outcome was never written; it is never run again.
"""

import os
import time

from sqlalchemy import Float, String, Text, delete
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, sessionmaker

from database.engine_factory import create_db_engine

#: How long a key is remembered. Past it the same key counts as new.
TTL_SECONDS = 24 * 60 * 60

engine = create_db_engine(os.getenv("DATABASE_URL"))
Session = sessionmaker(bind=engine)


class Base(DeclarativeBase):
    pass


class IdempotencyRecord(Base):
    __tablename__ = "order_idempotency_keys"

    scope: Mapped[str] = mapped_column(String(300), primary_key=True)
    key: Mapped[str] = mapped_column(String(128), primary_key=True)
    fingerprint: Mapped[str] = mapped_column(String(64))
    status_code: Mapped[int | None]  # NULL until the request has been answered
    response: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[float] = mapped_column(Float, index=True)


def init_db() -> None:
    Base.metadata.create_all(engine)


def claim(scope: str, key: str, fingerprint: str) -> IdempotencyRecord | None:
    """Take the key, or return the record of the request that already holds it.

    Args:
        scope: Owner and operation.
        key: The client's key.
        fingerprint: Hash of the request the key is sent with.

    Returns:
        None when this request now owns the key and must run; otherwise the holder's record.
    """
    now = time.time()
    with Session() as session:
        session.execute(
            delete(IdempotencyRecord).where(IdempotencyRecord.created_at < now - TTL_SECONDS)
        )
        session.commit()
        while True:
            session.add(
                IdempotencyRecord(scope=scope, key=key, fingerprint=fingerprint, created_at=now)
            )
            try:
                session.commit()
                return None
            except IntegrityError:
                session.rollback()
            held = session.get(IdempotencyRecord, (scope, key))
            if held is not None:  # else its owner released it in between: take it
                session.expunge(held)
                return held


def finish(scope: str, key: str, status_code: int, response: str) -> None:
    """Store what the key's request was answered."""
    with Session() as session:
        held = session.get(IdempotencyRecord, (scope, key))
        if held is not None:
            held.status_code, held.response = status_code, response
            session.commit()


def forget(scope: str, key: str, response: str | None = None) -> None:
    """Drop a key whose request definitely did nothing, so it may be sent again.

    Args:
        scope: Owner and operation.
        key: The client's key.
        response: When given, drop the key only while it still holds this stored reply.
    """
    statement = delete(IdempotencyRecord).where(
        IdempotencyRecord.scope == scope, IdempotencyRecord.key == key
    )
    if response is not None:
        statement = statement.where(IdempotencyRecord.response == response)
    with Session() as session:
        session.execute(statement)
        session.commit()

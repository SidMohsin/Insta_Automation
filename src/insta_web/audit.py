"""Audit log: record security/workflow events with redacted metadata; scoped reads."""
import re

from sqlalchemy import select
from sqlalchemy.orm import Session

from . import models as m
from .security import redact

# Keys that must never be stored, whatever their value.
_DENY_KEY = re.compile(r"(token|secret|password|ciphertext|authorization|signed_request|nonce|"
                       r"^state$|^code$|^id_token$|cookie|key$)", re.I)
MAX_STR = 500


def safe_details(details: dict | None) -> dict:
    out = {}
    for k, v in (details or {}).items():
        if _DENY_KEY.search(str(k)):
            continue
        if isinstance(v, str):
            out[k] = redact(v)[:MAX_STR]
        elif isinstance(v, (int, float, bool)) or v is None:
            out[k] = v
        elif isinstance(v, (list, tuple)):
            out[k] = [redact(str(x))[:MAX_STR] for x in v][:50]
        else:
            out[k] = redact(str(v))[:MAX_STR]
    return out


def record(db: Session, action: str, *, actor: m.User | None = None, actor_label: str | None = None,
           entity_type: str | None = None, entity_id: int | None = None, client_id: int | None = None,
           outcome: str = "ok", details: dict | None = None, commit: bool = True) -> m.AuditLog:
    entry = m.AuditLog(actor_user_id=actor.id if actor else None,
                       actor_label=actor_label or ("user" if actor else "system"),
                       action=action, entity_type=entity_type, entity_id=entity_id, client_id=client_id,
                       outcome=outcome, details=safe_details(details))
    db.add(entry)
    if commit:
        db.commit()
    return entry


def visible_entries(db: Session, user: m.User, client_ids: set[int] | None, limit: int = 200):
    """ADMIN (client_ids None) sees everything; others only entries for their clients."""
    q = select(m.AuditLog).order_by(m.AuditLog.id.desc()).limit(limit)
    if client_ids is not None:
        q = q.where(m.AuditLog.client_id.in_(client_ids or {-1}))
    return list(db.scalars(q))

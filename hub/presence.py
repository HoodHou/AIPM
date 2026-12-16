"""Which Agents each member has reached the platform with, from which machine, and when.

The platform only sees an Agent when it talks to it, so "connected" here means "has made an MCP request":
an Agent that was installed and never started does not show.
"""

import os
import threading
import time
from collections import defaultdict
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from hub.db import session
from hub.models import AgentConnection, MemberToken
from hub.people import Actor, iso

# An Agent at work calls many times a minute; one write a minute is enough to say it is there.
SEEN_EVERY = 60
LIMIT = 200
_seen: dict[tuple[str, str, str, str], tuple[float, str, str]] = {}
_lock = threading.Lock()


def split(agent: str) -> tuple[str, str]:
    """`name/version` as the Agent states it, apart."""
    name, _, version = agent.partition("/")
    return name.strip()[:LIMIT], version.strip()[:LIMIT]


def note(who: Actor, agent: str, machine: str = "", client: str = "") -> None:
    """Remember that this person's Agent just talked to the platform. Never gets in the way of the request."""
    name, version = split(agent)
    if not name:
        return
    machine = machine.strip()[:LIMIT]
    client = client.strip()[:LIMIT] if client.startswith("aipm/") else ""
    key = (os.environ.get("AIPM_DATABASE_URL", ""), who.id, name, machine)
    moment = time.monotonic()
    with _lock:
        last = _seen.get(key)
        if last and moment - last[0] < SEEN_EVERY and last[1:] == (version, client):
            return
        _seen[key] = (moment, version, client)
    try:
        with session() as db:
            row = insert(AgentConnection).values(member_id=who.id, agent=name, version=version, machine=machine, client=client)
            db.execute(row.on_conflict_do_update(
                constraint="agent_connections_one",
                set_={
                    "version": row.excluded.version, "last_seen": func.now(),
                    # A direct connection says nothing about the client; keep what the bridge last said.
                    "client": func.coalesce(func.nullif(row.excluded.client, ""), AgentConnection.client),
                },
            ))
    except (SQLAlchemyError, KeyError):
        # No database, or the operator before their first write made them a member: try again next time.
        with _lock:
            _seen.pop(key, None)


def connections(db: Session, latest_client: str = "") -> dict[str, list[dict[str, Any]]]:
    """Every member's Agents, the most recently seen first."""
    found = defaultdict(list)
    for row in db.scalars(select(AgentConnection).order_by(AgentConnection.last_seen.desc(), AgentConnection.id)):
        found[row.member_id].append({
            "agent": "/".join(part for part in (row.agent, row.version) if part), "machine": row.machine,
            "client": row.client, "outdated": bool(row.client and latest_client and row.client != "aipm/" + latest_client),
            "first_seen": iso(row.first_seen), "last_seen": iso(row.last_seen),
        })
    return found


def tokens(db: Session) -> dict[str, int]:
    """How many tokens each member can use right now."""
    return dict(db.execute(
        select(MemberToken.member_id, func.count()).where(MemberToken.revoked_at.is_(None)).group_by(MemberToken.member_id)
    ).all())

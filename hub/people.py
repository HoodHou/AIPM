"""Who is acting: members, their personal tokens, and the trail of what each person did."""

import hashlib
import re
import secrets
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, datetime, timezone
from typing import Any

from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from hub.db import database_engine, session
from hub.models import MEMBER_ROLES, Event, Member, MemberToken

ROLE_LABELS = {"admin": "管理员", "manager": "管理者", "member": "执行者", "viewer": "只读"}
READ_ONLY = "这个身份是只读的，不能改动平台上的内容"
MEMBER_ID = re.compile(r"[^\s/?#%\\]{1,64}")


class Refused(Exception):
    """The rules do not allow this request. The message is shown to the person or their Agent."""

    def __init__(self, message: str, status: int = 409):
        super().__init__(message)
        self.status = status


@dataclass(frozen=True)
class Actor:
    """The person behind a request and the entrance it came through."""

    id: str
    name: str
    role: str
    via: str = "web"
    agent: str = ""
    operator: bool = False

    @property
    def manages(self) -> bool:
        return self.role in ("admin", "manager")

    @property
    def admin(self) -> bool:
        return self.role == "admin"


Identify = Callable[[str | None], Actor | None]


def token_digest(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def gate(operator_token: str, operator: str) -> Identify:
    """Build the check that turns an Authorization header into the person it belongs to.

    The operator's token is configured where the service starts and needs no database.
    Everyone else's token is found by its digest.
    """
    expected = operator_token.encode()

    def identify(authorization: str | None) -> Actor | None:
        scheme, _, token = (authorization or "").partition(" ")
        if scheme.lower() != "bearer" or not token:
            return None
        if expected and secrets.compare_digest(token.encode(), expected):
            return Actor(operator, operator, "admin", operator=True)
        try:
            engine = database_engine()
        except KeyError:
            return None  # No database is configured, so the operator is the only person.
        with Session(engine) as db:
            member = db.scalar(
                select(Member)
                .join(MemberToken, MemberToken.member_id == Member.id)
                .where(MemberToken.digest == token_digest(token), MemberToken.revoked_at.is_(None), Member.active)
            )
            return Actor(member.id, member.name, member.role) if member else None

    return identify


@contextmanager
def acting(who: Actor) -> Iterator[Session]:
    """One unit of work on a person's behalf. The operator becomes a member on first use."""
    try:
        with session() as db:
            if who.role == "viewer":
                # The database itself refuses a viewer's writes, whichever tool or route they came through.
                db.execute(text("SET TRANSACTION READ ONLY"))
            if who.operator:
                created = db.scalar(
                    insert(Member).values(id=who.id, name=who.name, role="admin")
                    .on_conflict_do_nothing().returning(Member.id)
                )
                if created is not None:
                    record(db, who, "member.added", body=who.id, data={"role": "admin"})
            yield db
    except DBAPIError as problem:
        if who.role == "viewer" and getattr(problem.orig, "sqlstate", "") == "25006":  # read_only_sql_transaction
            raise Refused(READ_ONLY, 403) from None
        raise


def writable(who: Actor) -> None:
    """For what touches files before it touches the database."""
    if who.role == "viewer":
        raise Refused(READ_ONLY, 403)


def record(
    db: Session, who: Actor, kind: str, *,
    item: str | None = None, version: str | None = None, body: str = "", data: dict[str, Any] | None = None,
) -> None:
    db.add(Event(
        actor=who.id, via=who.via, agent=who.agent, kind=kind,
        item_id=item, version_id=version, body=body, data=data or {},
    ))


def iso(moment: date | None) -> str | None:
    return moment.isoformat() if moment else None


def now() -> datetime:
    return datetime.now(timezone.utc)


def today() -> date:
    """The calendar day on the machine the platform runs on. Start dates are compared with it."""
    return date.today()


def names(db: Session) -> dict[str, str]:
    return dict(db.execute(select(Member.id, Member.name)).all())


def active_members(db: Session) -> Sequence[Member]:
    return db.scalars(select(Member).where(Member.active).order_by(Member.id)).all()


def resolve_member(
    db: Session, reference: str, *, label: str = "成员", roster: Sequence[Member] | None = None,
    historical: bool = False,
) -> str:
    """Resolve an id or a name to a member id.

    Someone active always comes first: by id, then by a name only one of them has. With `historical`, the id of
    a member who has left is accepted after that, so their past work can still be found.
    """
    value = reference.strip()
    candidates = roster
    if candidates is None:
        candidates = db.scalars(
            select(Member).where((Member.id == value) | (Member.name == value)).order_by(Member.id)
        ).all()
    active = [member for member in candidates if member.active]
    if not historical:  # Every such lookup is to give someone work or a review, which a read-only identity cannot do.
        for member in active:
            if member.role == "viewer" and value in (member.id, member.name):
                raise Refused(f"{member.name} 是只读身份，不能做{label if label != '成员' else '执行者'}", 422)
    if any(member.id == value for member in active):
        return value
    matches = [member.id for member in active if member.name == value]
    if len(matches) == 1:
        return matches[0]
    if matches:
        raise Refused(f"{label}「{value}」有重名，请填成员编号：{'、'.join(matches)}", 422)
    if historical and any(member.id == value for member in candidates):
        return value
    message = f"找不到{label}「{value}」，在职成员里没有这个编号或姓名，可用 find_members 查看"
    if historical:
        message += "。已停用的成员请填成员编号"
    options = "、".join(f"{member.id}（{member.name}）" for member in roster or ())
    raise Refused(message + (f"。可选：{options}" if options else ""), 422)


def _view(member: Member) -> dict[str, Any]:
    return {
        "id": member.id, "name": member.name, "role": member.role,
        "role_label": ROLE_LABELS[member.role], "active": member.active, "created_at": iso(member.created_at),
    }


def me(db: Session, who: Actor) -> dict[str, Any]:
    member = db.get(Member, who.id)
    name = member.name if member else who.name
    return {"id": who.id, "name": name, "role": who.role, "role_label": ROLE_LABELS[who.role],
            "operator": who.operator, "appearance": member.appearance if member else {}}


def set_appearance(db: Session, who: Actor, changes: dict[str, str]) -> dict[str, str]:
    member = db.scalars(select(Member).where(Member.id == who.id).with_for_update()).one()
    member.appearance = {**member.appearance, **changes}
    return member.appearance


def members(db: Session, latest_client: str = "") -> list[dict[str, Any]]:
    """Everyone, with the Agents each has reached the platform with and how many tokens they hold."""
    from hub import presence  # It builds on this module.

    rows = db.scalars(select(Member).order_by(Member.active.desc(), Member.created_at, Member.id))
    agents, tokens = presence.connections(db, latest_client), presence.tokens(db)
    return [{**_view(member), "agents": agents.get(member.id, []), "tokens": tokens.get(member.id, 0)} for member in rows]


def _admin(who: Actor) -> None:
    if not who.admin:
        raise Refused("成员和令牌由管理员维护", 403)


def _existing(db: Session, member_id: str) -> Member:
    member = db.get(Member, member_id)
    if member is None:
        raise Refused(f"没有成员 {member_id}", 404)
    return member


def _role(role: str) -> str:
    if role not in MEMBER_ROLES:
        raise Refused(f"角色只能是 {'、'.join(MEMBER_ROLES)}", 422)
    return role


def add_member(db: Session, who: Actor, *, id: str, name: str = "", role: str = "member") -> dict[str, Any]:
    _admin(who)
    id = id.strip()
    if not MEMBER_ID.fullmatch(id):
        raise Refused("成员编号用 1 到 64 个字符，不含空白和 / ? # % \\", 422)
    member = db.scalar(
        insert(Member).values(id=id, name=name.strip() or id, role=_role(role), active=True)
        .on_conflict_do_nothing(index_elements=[Member.id]).returning(Member)
    )
    if member is None:
        raise Refused(f"成员 {id} 已存在", 409)
    record(db, who, "member.added", body=id, data={"role": member.role})
    return _view(member)


def change_member(db: Session, who: Actor, member_id: str, changes: dict[str, Any]) -> dict[str, Any]:
    _admin(who)
    member = _existing(db, member_id)
    if changes.get("name") is not None:
        member.name = changes["name"].strip() or member.id
    if changes.get("role") is not None:
        member.role = _role(changes["role"])
    if changes.get("active") is not None:
        member.active = bool(changes["active"])
    db.flush()
    record(db, who, "member.changed", body=member.id, data={key: value for key, value in changes.items() if value is not None})
    return _view(member)


def _own_or_admin(who: Actor, member_id: str) -> None:
    if who.id != member_id and not who.admin:
        raise Refused("只能管理自己的令牌；别人的令牌由管理员处理", 403)


def _token_view(token: MemberToken) -> dict[str, Any]:
    return {
        "id": token.digest, "label": token.label,
        "created_at": iso(token.created_at), "revoked_at": iso(token.revoked_at),
    }


def tokens(db: Session, who: Actor, member_id: str) -> list[dict[str, Any]]:
    _own_or_admin(who, member_id)
    _existing(db, member_id)
    rows = db.scalars(select(MemberToken).where(MemberToken.member_id == member_id).order_by(MemberToken.created_at))
    return [_token_view(token) for token in rows]


def issue_token(db: Session, who: Actor, member_id: str, *, label: str = "") -> dict[str, Any]:
    """The token itself is returned once here and never stored."""
    _own_or_admin(who, member_id)
    member = _existing(db, member_id)
    if not member.active:
        raise Refused(f"{member.name} 已停用，先恢复再发令牌", 409)
    token = "aipm_" + secrets.token_urlsafe(32)
    row = MemberToken(digest=token_digest(token), member_id=member.id, label=label.strip())
    db.add(row)
    db.flush()
    record(db, who, "token.issued", body=member.id, data={"label": row.label})
    return {**_token_view(row), "token": token, "member": member.id}


def revoke_token(db: Session, who: Actor, member_id: str, digest: str) -> dict[str, Any]:
    _own_or_admin(who, member_id)
    token = db.get(MemberToken, digest)
    if token is None or token.member_id != member_id:
        raise Refused("没有这个令牌", 404)
    if token.revoked_at is None:
        token.revoked_at = now()
        record(db, who, "token.revoked", body=member_id, data={"label": token.label})
    return _token_view(token)

# pyright: reportArgumentType=false, reportAttributeAccessIssue=false
"""Team member endpoints check key scope as well as team scope.

Removing, re-allocating, or transferring a member key, and deleting a team,
all change the keys themselves, so they need the caller to own each key or
hold it in manage_api_keys. The activity feed follows the same key and team
scope.
"""

import uuid
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from sqlalchemy.dialects import postgresql

from app.api.admin.endpoints import audit, teams
from app.models.user import UserRole

ME = uuid.uuid4()
OTHER_USER = uuid.uuid4()
TEAM = str(uuid.uuid4())
MY_TOKEN = uuid.uuid4()
FOREIGN_TOKEN = uuid.uuid4()


def _team_admin(key_scope=None):
    perms = {"manage_teams": [TEAM]}
    if key_scope is not None:
        perms["manage_api_keys"] = key_scope
    return SimpleNamespace(id=ME, role=UserRole.ADMIN, is_admin=True, permissions=perms)


def _token(token_id, owner):
    return SimpleNamespace(
        id=token_id, user_id=owner, token_hash="h", name="n", is_deleted=False
    )


TOKENS = {
    MY_TOKEN: _token(MY_TOKEN, ME),
    FOREIGN_TOKEN: _token(FOREIGN_TOKEN, OTHER_USER),
}


class _Result:
    def __init__(self, value):
        self._value = value

    def scalar_one_or_none(self):
        return self._value

    def scalars(self):
        return iter(self._value)


class _TokenDB:
    """Answers require_token_access lookups by ID."""

    async def execute(self, stmt):
        token_id = next(iter(stmt.compile().params.values()))
        return _Result(TOKENS.get(token_id))


def _boom(name):
    async def _fn(*_a, **_k):
        raise AssertionError(f"TeamService.{name} ran for a foreign key")

    return _fn


async def _forbidden(coro):
    with pytest.raises(HTTPException) as exc_info:
        await coro
    return exc_info.value.status_code


# --- denied -----------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("key_scope", [None, False, []])
async def test_remove_member_rejects_foreign_key(monkeypatch, key_scope):
    monkeypatch.setattr(teams.TeamService, "remove_member", _boom("remove_member"))
    status = await _forbidden(
        teams.remove_member(
            team_id=TEAM,
            token_id=str(FOREIGN_TOKEN),
            current_user=_team_admin(key_scope),
            db=_TokenDB(),
            audit_service=None,
        )
    )
    assert status == 404


@pytest.mark.asyncio
async def test_adjust_member_rejects_foreign_key(monkeypatch):
    monkeypatch.setattr(
        teams.TeamService, "adjust_member_allocation", _boom("adjust_member")
    )
    status = await _forbidden(
        teams.adjust_member(
            team_id=TEAM,
            token_id=str(FOREIGN_TOKEN),
            request=teams.AdjustMemberRequest(allocated_usd=100000),
            current_user=_team_admin(),
            db=_TokenDB(),
            audit_service=None,
        )
    )
    assert status == 404


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "src,dst", [(FOREIGN_TOKEN, MY_TOKEN), (MY_TOKEN, FOREIGN_TOKEN)]
)
async def test_transfer_rejects_foreign_key_either_side(monkeypatch, src, dst):
    monkeypatch.setattr(
        teams.TeamService, "transfer_allocation", _boom("transfer_allocation")
    )
    status = await _forbidden(
        teams.transfer_allocation(
            team_id=TEAM,
            request=teams.TransferAllocationRequest(
                from_token_id=str(src), to_token_id=str(dst), amount=1
            ),
            current_user=_team_admin(),
            db=_TokenDB(),
            audit_service=None,
        )
    )
    assert status == 404


class _TeamMembersDB:
    def __init__(self, members):
        self.members = members

    async def execute(self, _stmt):
        return _Result(self.members)


def _patch_team_lookup(monkeypatch):
    async def _get_team(self, team_id, user_id=None):
        return SimpleNamespace(id=team_id, name="t")

    monkeypatch.setattr(teams.TeamService, "get_team", _get_team)


@pytest.mark.asyncio
async def test_delete_team_rejects_team_holding_foreign_key(monkeypatch):
    _patch_team_lookup(monkeypatch)
    monkeypatch.setattr(teams.TeamService, "delete_team", _boom("delete_team"))
    status = await _forbidden(
        teams.delete_team(
            team_id=TEAM,
            current_user=_team_admin(),
            audit_service=None,
            db=_TeamMembersDB([TOKENS[MY_TOKEN], TOKENS[FOREIGN_TOKEN]]),
        )
    )
    assert status == 403


@pytest.mark.asyncio
async def test_team_scope_still_checked_first():
    other_team = str(uuid.uuid4())
    status = await _forbidden(
        teams.remove_member(
            team_id=other_team,
            token_id=str(MY_TOKEN),
            current_user=_team_admin("all"),
            db=_TokenDB(),
            audit_service=None,
        )
    )
    assert status == 403


# --- allowed ----------------------------------------------------------------


class _Audit:
    def __init__(self):
        self.calls = []

    async def log(self, **kwargs):
        self.calls.append(kwargs)


@pytest.mark.asyncio
async def test_remove_member_allows_own_key(monkeypatch):
    removed = []

    async def _remove(self, team_id, token_id, user_id=None):
        removed.append(token_id)

    async def _noop(_h):
        return None

    monkeypatch.setattr(teams.TeamService, "remove_member", _remove)
    monkeypatch.setattr(teams, "_invalidate_token_cache", _noop)
    audit_log = _Audit()
    await teams.remove_member(
        team_id=TEAM,
        token_id=str(MY_TOKEN),
        current_user=_team_admin(),
        db=_TokenDB(),
        audit_service=audit_log,
    )
    assert removed == [MY_TOKEN]
    assert audit_log.calls[0]["details"] == {"token_name": "n"}


@pytest.mark.asyncio
async def test_remove_member_allows_key_in_scope(monkeypatch):
    removed = []

    async def _remove(self, team_id, token_id, user_id=None):
        removed.append(token_id)

    async def _noop(_h):
        return None

    monkeypatch.setattr(teams.TeamService, "remove_member", _remove)
    monkeypatch.setattr(teams, "_invalidate_token_cache", _noop)
    await teams.remove_member(
        team_id=TEAM,
        token_id=str(FOREIGN_TOKEN),
        current_user=_team_admin([str(FOREIGN_TOKEN)]),
        db=_TokenDB(),
        audit_service=_Audit(),
    )
    assert removed == [FOREIGN_TOKEN]


@pytest.mark.asyncio
async def test_delete_team_allows_when_all_keys_in_scope(monkeypatch):
    _patch_team_lookup(monkeypatch)
    deleted = []

    async def _delete(self, team_id, user_id=None):
        deleted.append(team_id)
        return []

    monkeypatch.setattr(teams.TeamService, "delete_team", _delete)
    await teams.delete_team(
        team_id=TEAM,
        current_user=_team_admin(),
        audit_service=_Audit(),
        db=_TeamMembersDB([TOKENS[MY_TOKEN]]),
    )
    assert deleted == [uuid.UUID(TEAM)]


# --- activity feed ----------------------------------------------------------


def _sql(clauses):
    return " AND ".join(
        str(
            c.compile(
                dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
            )
        )
        for c in clauses
    )


@pytest.mark.parametrize("role", [UserRole.SUPER_ADMIN, UserRole.VIEWER])
def test_activity_unfiltered_for_superadmin_and_viewer(role):
    user = SimpleNamespace(id=ME, role=role, permissions={"manage_teams": [TEAM]})
    assert audit.activity_scope_filters(user) == []


def test_activity_unfiltered_for_full_access_admin():
    user = SimpleNamespace(
        id=ME,
        role=UserRole.ADMIN,
        permissions={
            "manage_api_keys": "all",  # pragma: allowlist secret
            "manage_teams": True,
        },
    )
    assert audit.activity_scope_filters(user) == []


def test_activity_hides_out_of_scope_keys_and_teams():
    sql = _sql(audit.activity_scope_filters(_team_admin([str(MY_TOKEN)])))
    # Key entries: only in-scope, owned, or self-performed.
    assert "audit_logs.resource_type != 'api_token'" in sql
    assert f"audit_logs.resource_id IN ('{MY_TOKEN}')" in sql
    assert f"api_tokens.user_id = '{ME}'" in sql
    # Team entries: only in-scope teams or self-performed.
    assert "audit_logs.resource_type != 'team'" in sql
    assert f"audit_logs.resource_id IN ('{TEAM}')" in sql
    assert f"audit_logs.user_id = '{ME}'" in sql
    assert str(FOREIGN_TOKEN) not in sql


def test_activity_no_key_permission_shows_only_owned_keys():
    sql = _sql(audit.activity_scope_filters(_team_admin()))
    assert "audit_logs.resource_type != 'api_token'" in sql
    assert f"api_tokens.user_id = '{ME}'" in sql


def test_redact_key_ids_in_model_and_transfer_details():
    import json

    visible = {str(MY_TOKEN)}
    model_entry = json.dumps(
        {"op": "added", "token_id": str(FOREIGN_TOKEN), "model": "m"}
    )
    out = json.loads(audit.redact_key_ids(model_entry, visible))
    assert out == {"op": "added", "token_id": None, "model": "m"}

    transfer = json.dumps(
        {"from_token_id": str(MY_TOKEN), "to_token_id": str(FOREIGN_TOKEN)}
    )
    out = json.loads(audit.redact_key_ids(transfer, visible))
    assert out == {"from_token_id": str(MY_TOKEN), "to_token_id": None}


def test_redact_key_ids_keeps_visible_and_unscoped():
    import json

    entry = json.dumps({"token_id": str(MY_TOKEN)})
    assert audit.redact_key_ids(entry, {str(MY_TOKEN)}) == entry
    foreign = json.dumps({"token_id": str(FOREIGN_TOKEN)})
    assert audit.redact_key_ids(foreign, None) == foreign
    assert audit.redact_key_ids("not json", set()) == "not json"
    assert audit.redact_key_ids(None, set()) is None

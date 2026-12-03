# Copyright 2026 © Amazon.com and Affiliates: This deliverable is considered Developed Content as defined in the AWS Service Terms.
"""Cognito Pre Token Generation — Entra groups → Claude_* + default team.

Entra ID (OIDC) federation can supply group membership via `groups` or, when
"emit groups as role claims" is on, via `roles` (Object ID and/or
sAMAccountName). Cognito stores the mapped claim on `custom:entra_groups`.
This trigger:

1. Maps Entra group values → Cognito `Claude_*` groups (DynamoDB table
   ``ENTRA_GROUP_MAP_TABLE``; keys matched case-insensitively)
2. Unknown Entra IDs are auto-provisioned as ``Claude_unknown_teamN`` only when
   *no* Entra ID in the token already has a DynamoDB mapping. If any ID maps to
   a named team (not ``Claude_unknown_team*``), that mapping wins and unmapped /
   auto-unknown IDs are ignored.
3. If mapped teams exist, replaces existing Cognito team groups with them
   (keeps non-team groups like ClaudeAdmin / *_EntraID)
4. Best-effort CreateGroup + AdminAddUserToGroup / AdminRemoveUserFromGroup
5. If no Entra groups (and still no parseable team group), injects DEFAULT_TEAM_GROUP

ClaudeAdmin alone does not count as a team group.
"""
from __future__ import annotations

import json
import logging
import os
import re
import time
from typing import Any

import boto3
from boto3.dynamodb.conditions import Attr
from botocore.exceptions import ClientError

logger = logging.getLogger()
logger.setLevel(logging.INFO)


def _log_event(label: str, event: dict[str, Any]) -> None:
    """Emit full Cognito Pre Token event JSON for CloudWatch inspection."""
    try:
        payload = json.dumps(event, ensure_ascii=False, default=str, separators=(",", ":"))
    except (TypeError, ValueError) as e:
        logger.warning("pre_token.%s_serialize_failed error=%s event_repr=%r", label, e, event)
        return
    # CloudWatch single-event limit is ~256KB; Cognito trigger payloads are small.
    logger.info("pre_token.%s %s", label, payload)


GROUP_PREFIX = os.environ.get("OIDC_GROUP_PREFIX", "Claude_")
DEFAULT_TEAM_GROUP = os.environ.get("OIDC_DEFAULT_TEAM_GROUP", "Claude_AWS_Users")
ADMIN_GROUP = os.environ.get("ADMIN_GROUP", "ClaudeAdmin")
ENTRA_GROUPS_ATTR = os.environ.get("ENTRA_GROUPS_ATTR", "custom:entra_groups")
ENTRA_GROUP_MAP_TABLE = os.environ.get("ENTRA_GROUP_MAP_TABLE", "") or ""
# Auto-provisioned teams: Claude_unknown_team1, Claude_unknown_team2, ...
UNKNOWN_TEAM_PREFIX = os.environ.get("OIDC_UNKNOWN_TEAM_PREFIX", "Claude_unknown_team")
# Reserved DynamoDB key for atomic counter (skipped when building the map).
_META_COUNTER_KEY = "__meta__/unknown_team_counter"
# Warm Lambda 재사용 시 Scan 비용을 줄이기 위한 짧은 TTL 캐시 (초).
_MAP_CACHE_TTL_SEC = float(os.environ.get("ENTRA_GROUP_MAP_CACHE_TTL", "60") or "60")

_idp = boto3.client("cognito-idp")
_ddb = boto3.resource("dynamodb")

_map_cache: dict[str, str] | None = None
_map_cache_ts: float = 0.0


def _is_meta_key(key: str) -> bool:
    return key.startswith("__meta__/")


def _table():
    name = ENTRA_GROUP_MAP_TABLE.strip()
    if not name:
        return None
    return _ddb.Table(name)


def _load_entra_group_map() -> dict[str, str]:
    """Load Entra→Claude_* map from DynamoDB. Keys are matched case-insensitively.

    Scans the whole table (expected to stay small) and caches in-memory for
    ``ENTRA_GROUP_MAP_CACHE_TTL`` seconds across warm invocations.
    """
    global _map_cache, _map_cache_ts

    now = time.time()
    if _map_cache is not None and (now - _map_cache_ts) < _MAP_CACHE_TTL_SEC:
        return _map_cache

    table = _table()
    if table is None:
        logger.warning("pre_token.entra_group_map_table_missing")
        return _map_cache or {}

    out: dict[str, str] = {}
    try:
        exclusive_start_key: dict[str, Any] | None = None
        while True:
            kwargs: dict[str, Any] = {
                "ProjectionExpression": "entra_group_id, cognito_group",
            }
            if exclusive_start_key:
                kwargs["ExclusiveStartKey"] = exclusive_start_key
            response = table.scan(**kwargs)
            for item in response.get("Items") or []:
                key = str(item.get("entra_group_id", "")).strip()
                val = str(item.get("cognito_group", "")).strip()
                if key and val and not _is_meta_key(key):
                    out[key.lower()] = val
            exclusive_start_key = response.get("LastEvaluatedKey")
            if not exclusive_start_key:
                break
    except ClientError as e:
        logger.warning("pre_token.entra_group_map_scan_failed error=%s", e)
        return _map_cache or {}
    except Exception as e:  # noqa: BLE001 — never fail token issuance on map load
        logger.warning("pre_token.entra_group_map_load_failed error=%s", e)
        return _map_cache or {}

    _map_cache = out
    _map_cache_ts = now
    logger.info("pre_token.entra_group_map_loaded entries=%s", len(out))
    return out


def _cache_put(entra_id: str, cognito_group: str) -> None:
    """Update in-memory map cache after an auto-provision write."""
    global _map_cache, _map_cache_ts
    if _map_cache is None:
        _map_cache = {}
    _map_cache[entra_id.lower()] = cognito_group
    _map_cache_ts = time.time()


def _used_unknown_team_numbers(table: Any) -> set[int]:
    """Collect N from existing cognito_group values Claude_unknown_teamN."""
    used: set[int] = set()
    exclusive_start_key: dict[str, Any] | None = None
    prefix = UNKNOWN_TEAM_PREFIX
    while True:
        kwargs: dict[str, Any] = {"ProjectionExpression": "entra_group_id, cognito_group"}
        if exclusive_start_key:
            kwargs["ExclusiveStartKey"] = exclusive_start_key
        response = table.scan(**kwargs)
        for item in response.get("Items") or []:
            key = str(item.get("entra_group_id", "")).strip()
            if _is_meta_key(key):
                continue
            val = str(item.get("cognito_group", "")).strip()
            if not val.startswith(prefix):
                continue
            tail = val[len(prefix) :]
            if tail.isdigit():
                used.add(int(tail))
        exclusive_start_key = response.get("LastEvaluatedKey")
        if not exclusive_start_key:
            break
    return used


def _next_unknown_team_name(table: Any) -> str:
    """Allocate Claude_unknown_teamN using the lowest free N (restarts at 1 when free).

    Scans current map values for Claude_unknown_team*, picks the smallest unused
    positive integer, then stores that N on the meta counter for observability.
    """
    used = _used_unknown_team_numbers(table)
    n = 1
    while n in used:
        n += 1
    try:
        table.update_item(
            Key={"entra_group_id": _META_COUNTER_KEY},
            UpdateExpression="SET #seq = :n, cognito_group = if_not_exists(cognito_group, :label)",
            ExpressionAttributeNames={"#seq": "seq"},
            ExpressionAttributeValues={":n": n, ":label": "counter"},
        )
    except ClientError as e:
        logger.warning("pre_token.unknown_team_counter_update_failed n=%s error=%s", n, e)
    return f"{UNKNOWN_TEAM_PREFIX}{n}"


def _get_mapped_group(table: Any, entra_id: str) -> str | None:
    try:
        item = table.get_item(Key={"entra_group_id": entra_id}).get("Item") or {}
    except ClientError as e:
        logger.warning("pre_token.entra_group_map_get_failed entra=%s error=%s", entra_id, e)
        return None
    val = str(item.get("cognito_group", "")).strip()
    return val or None


def _auto_map_unknown(table: Any, entra_id: str) -> str | None:
    """Persist entra_id → Claude_unknown_teamN. Same ID always gets the same team.

    Uses conditional PutItem so concurrent requests for the same Entra ID converge
    on one mapping. Sequence gaps from lost races are acceptable.
    """
    for attempt in range(3):
        existing = _get_mapped_group(table, entra_id)
        if existing:
            _cache_put(entra_id, existing)
            return existing

        team = _next_unknown_team_name(table)
        try:
            table.put_item(
                Item={"entra_group_id": entra_id, "cognito_group": team},
                ConditionExpression=Attr("entra_group_id").not_exists(),
            )
            _cache_put(entra_id, team)
            logger.info(
                "pre_token.auto_mapped entra=%s cognito=%s attempt=%s",
                entra_id,
                team,
                attempt + 1,
            )
            return team
        except ClientError as e:
            code = (e.response.get("Error") or {}).get("Code", "")
            if code == "ConditionalCheckFailedException":
                # Another invoker won the race for this entra_id — re-read.
                continue
            logger.warning(
                "pre_token.auto_map_put_failed entra=%s team=%s error=%s",
                entra_id,
                team,
                e,
            )
            return None
    # Final re-read after retries
    existing = _get_mapped_group(table, entra_id)
    if existing:
        _cache_put(entra_id, existing)
    return existing


def _is_auto_unknown_team(cognito_group: str) -> bool:
    """True for Claude_unknown_teamN (auto-provisioned placeholder teams)."""
    return bool(cognito_group) and cognito_group.startswith(UNKNOWN_TEAM_PREFIX)


def _dedupe_groups(groups: list[str]) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for g in groups:
        if g and g not in seen:
            seen.add(g)
            out.append(g)
    return out


def _resolve_entra_to_cognito(entra_groups: list[str], group_map: dict[str, str]) -> list[str]:
    """Map Entra IDs to Cognito teams.

    Preference when multiple Entra IDs are present:
    1. If any ID already maps to a *named* team (not Claude_unknown_team*), use
       only those — do not auto-provision, and ignore auto-unknown mappings.
    2. Else if any ID already maps (including unknown_team*), use those hits only
       — do not create additional unknown teams for the rest.
    3. Else (nothing in DynamoDB) auto-provision Claude_unknown_teamN for each ID.
    """
    if not entra_groups:
        return []

    table = _table()
    named: list[str] = []
    known_any: list[str] = []
    unmapped: list[str] = []

    for raw in entra_groups:
        key = str(raw).strip().lower()
        if not key or _is_meta_key(key):
            continue

        cognito_group = group_map.get(key)
        if cognito_group:
            known_any.append(cognito_group)
            if not _is_auto_unknown_team(cognito_group):
                named.append(cognito_group)
        else:
            unmapped.append(key)

    if named:
        chosen = _dedupe_groups(named)
        logger.info(
            "pre_token.prefer_named_mapping named=%s ignored_unknown_or_unmapped=%s",
            chosen,
            _dedupe_groups([g for g in known_any if _is_auto_unknown_team(g)] + unmapped),
        )
        return chosen

    if known_any:
        chosen = _dedupe_groups(known_any)
        logger.info(
            "pre_token.prefer_existing_mapping mapped=%s skipped_unmapped=%s",
            chosen,
            unmapped,
        )
        return chosen

    # Nothing known — auto-provision each Entra ID.
    mapped: list[str] = []
    for key in unmapped:
        cognito_group = None
        if table is not None:
            cognito_group = _auto_map_unknown(table, key)
            if cognito_group:
                group_map[key] = cognito_group
        if cognito_group:
            mapped.append(cognito_group)
    return _dedupe_groups(mapped)


def _is_team_group(name: str) -> bool:
    """Match admin-api OIDCService._parse_group team rules (prefix + 1 or 2 segments)."""
    if not name.startswith(GROUP_PREFIX):
        return False
    tail = name[len(GROUP_PREFIX) :]
    if not tail:
        return False
    parts = tail.split("_")
    if len(parts) == 1:
        return bool(parts[0])
    if len(parts) == 2:
        return bool(parts[0] and parts[1])
    return False


def _current_groups(event: dict[str, Any]) -> list[str]:
    cfg = (event.get("request") or {}).get("groupConfiguration") or {}
    groups = cfg.get("groupsToOverride")
    if isinstance(groups, list) and groups:
        return [str(g) for g in groups]
    # Fallback: some event shapes put groups under claims
    claims = (event.get("request") or {}).get("claims") or {}
    raw = claims.get("cognito:groups") or []
    if isinstance(raw, str):
        return [raw] if raw else []
    if isinstance(raw, list):
        return [str(g) for g in raw]
    return []


def _parse_entra_groups(raw: Any) -> list[str]:
    """Normalize Cognito-stored Entra groups claim into a flat string list.

    Cognito custom attributes are strings; IdP arrays may arrive as JSON lists,
    comma/space-separated values, or a single token.
    """
    if raw is None:
        return []
    if isinstance(raw, list):
        return [str(x).strip() for x in raw if str(x).strip()]
    text = str(raw).strip()
    if not text:
        return []
    if text[0] in "[{":
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError:
            parsed = None
        if isinstance(parsed, list):
            return [str(x).strip() for x in parsed if str(x).strip()]
        if isinstance(parsed, dict):
            # unexpected object — keep keys+values as candidates
            vals = [str(k).strip() for k in parsed.keys()] + [
                str(v).strip() for v in parsed.values()
            ]
            return [v for v in vals if v]
    # Split on comma / semicolon / whitespace
    parts = re.split(r"[,;\s]+", text)
    return [p.strip() for p in parts if p.strip()]


def _entra_groups_from_event(event: dict[str, Any]) -> list[str]:
    attrs = (event.get("request") or {}).get("userAttributes") or {}
    return _parse_entra_groups(attrs.get(ENTRA_GROUPS_ATTR))


def _ensure_cognito_group(user_pool_id: str, group: str) -> None:
    """Create Cognito group if missing (best-effort)."""
    try:
        _idp.create_group(
            UserPoolId=user_pool_id,
            GroupName=group,
            Description="LLM Gateway team mapping group (auto)",
        )
        logger.info("pre_token.created_group group=%s", group)
    except ClientError as e:
        code = (e.response.get("Error") or {}).get("Code", "")
        if code in ("GroupExistsException", "AliasExistsException"):
            return
        logger.warning(
            "pre_token.create_group_failed group=%s error=%s",
            group,
            e,
        )


def _ensure_cognito_membership(user_pool_id: str, username: str, group: str) -> None:
    _ensure_cognito_group(user_pool_id, group)
    try:
        _idp.admin_add_user_to_group(
            UserPoolId=user_pool_id,
            Username=username,
            GroupName=group,
        )
        logger.info("pre_token.added_to_group group=%s username=%s", group, username)
    except ClientError as e:
        # Group missing or race — token override still applies this request.
        logger.warning(
            "pre_token.admin_add_user_to_group_failed group=%s username=%s error=%s",
            group,
            username,
            e,
        )


def _remove_cognito_membership(user_pool_id: str, username: str, group: str) -> None:
    try:
        _idp.admin_remove_user_from_group(
            UserPoolId=user_pool_id,
            Username=username,
            GroupName=group,
        )
        logger.info("pre_token.removed_from_group group=%s username=%s", group, username)
    except ClientError as e:
        # Token override still drops the group for this request.
        logger.warning(
            "pre_token.admin_remove_user_from_group_failed group=%s username=%s error=%s",
            group,
            username,
            e,
        )


def _reconcile_groups(
    cognito_in: list[str], mapped: list[str]
) -> tuple[list[str], list[str], list[str]]:
    """Build final groups when Entra mapping is present.

    Returns (out, to_add, to_remove). Non-team groups are preserved; existing
    team groups not in ``mapped`` are replaced (removed from membership + token).
    """
    if not mapped:
        return list(cognito_in), [], []

    mapped_set = set(mapped)
    non_team = [g for g in cognito_in if not _is_team_group(g)]
    old_team = [g for g in cognito_in if _is_team_group(g)]
    to_remove = [g for g in old_team if g not in mapped_set]
    to_add = [g for g in mapped if g not in cognito_in]
    out = _merge_unique(non_team, mapped)
    return out, to_add, to_remove


def _ensure_dict(parent: dict[str, Any], key: str) -> dict[str, Any]:
    """Return parent[key] as a dict. Cognito often sends null for empty response nodes;
    dict.setdefault does not replace None, which caused AttributeError on .setdefault.
    """
    val = parent.get(key)
    if not isinstance(val, dict):
        val = {}
        parent[key] = val
    return val


def _set_groups_override(event: dict[str, Any], groups: list[str]) -> dict[str, Any]:
    """Write groupsToOverride for both V1 and V2_0 Pre Token Generation shapes."""
    version = str(event.get("version") or "1")
    response = _ensure_dict(event, "response")
    if version.startswith("2") or version.startswith("3") or version == "V2_0":
        details = _ensure_dict(response, "claimsAndScopeOverrideDetails")
        group_details = _ensure_dict(details, "groupOverrideDetails")
        group_details["groupsToOverride"] = groups
        # Keep IAM roles empty unless Cognito already supplied them.
        if not isinstance(group_details.get("iamRolesToOverride"), list):
            group_details["iamRolesToOverride"] = []
        group_details.setdefault("preferredRole", None)
    else:
        group_details = _ensure_dict(response, "groupOverrideDetails")
        group_details["groupsToOverride"] = groups
    return event


def _merge_unique(*lists: list[str]) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for lst in lists:
        for item in lst:
            if item and item not in seen:
                seen.add(item)
                out.append(item)
    return out


def handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    _log_event("event_in", event)

    groups = _current_groups(event)
    entra_raw = _entra_groups_from_event(event)
    group_map = _load_entra_group_map()
    mapped = _resolve_entra_to_cognito(entra_raw, group_map)

    logger.info(
        "pre_token.entra_groups raw=%s mapped=%s cognito_in=%s",
        entra_raw,
        mapped,
        groups,
    )

    user_pool_id = event.get("userPoolId") or ""
    username = event.get("userName") or ""

    if mapped:
        out, to_add, to_remove = _reconcile_groups(groups, mapped)
        if user_pool_id and username:
            for g in to_add:
                _ensure_cognito_membership(user_pool_id, username, g)
            for g in to_remove:
                _remove_cognito_membership(user_pool_id, username, g)
        if to_remove or to_add:
            logger.info(
                "pre_token.entra_team_replaced from=%s to=%s added=%s removed=%s",
                groups,
                out,
                to_add,
                to_remove,
            )
        else:
            logger.info("pre_token.entra_team_mapped groups=%s", out)
    else:
        # Entra 그룹 claim 이 없거나 자동 매핑 실패 시에만 default 팀 사용.
        out = list(groups)
        has_team = any(_is_team_group(g) for g in out)
        if not has_team:
            if DEFAULT_TEAM_GROUP not in out:
                out.append(DEFAULT_TEAM_GROUP)
            if user_pool_id and username and DEFAULT_TEAM_GROUP:
                _ensure_cognito_membership(user_pool_id, username, DEFAULT_TEAM_GROUP)
            logger.info("pre_token.injected_default_team from=%s to=%s", groups, out)
        else:
            logger.info("pre_token.team_group_present groups=%s", out)

    if out != groups:
        result = _set_groups_override(event, out)
    else:
        result = event

    _log_event("event_out", result)
    return result

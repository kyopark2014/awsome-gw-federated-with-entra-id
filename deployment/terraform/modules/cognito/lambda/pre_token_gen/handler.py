# Copyright 2026 © Amazon.com and Affiliates: This deliverable is considered Developed Content as defined in the AWS Service Terms.
"""Cognito Pre Token Generation — Entra groups → Claude_* + default team.

Entra ID (OIDC) federation can supply group membership via `groups` or, when
"emit groups as role claims" is on, via `roles` (Object ID and/or
sAMAccountName). Cognito stores the mapped claim on `custom:entra_groups`.
This trigger:

1. Loads Entra→Claude_* map from S3 (cached)
2. Maps Entra group values → Cognito `Claude_*` groups
3. Merges with existing Cognito membership in groupsToOverride
4. Best-effort CreateGroup + AdminAddUserToGroup for newly mapped groups
5. If still no parseable team group, injects DEFAULT_TEAM_GROUP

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
ENTRA_GROUP_MAP_S3_BUCKET = os.environ.get("ENTRA_GROUP_MAP_S3_BUCKET", "").strip()
ENTRA_GROUP_MAP_S3_KEY = os.environ.get("ENTRA_GROUP_MAP_S3_KEY", "entra_group_map.json").strip()
try:
    ENTRA_GROUP_MAP_CACHE_TTL_SECONDS = max(
        0, int(os.environ.get("ENTRA_GROUP_MAP_CACHE_TTL_SECONDS", "60") or "60")
    )
except ValueError:
    ENTRA_GROUP_MAP_CACHE_TTL_SECONDS = 60

_idp = boto3.client("cognito-idp")
_s3 = boto3.client("s3")

# In-memory cache for S3 map (per warm container).
_map_cache: dict[str, str] = {}
_map_cache_etag: str | None = None
_map_cache_loaded_at: float = 0.0


def _normalize_group_map(data: Any) -> dict[str, str]:
    if not isinstance(data, dict):
        logger.warning("pre_token.entra_group_map_not_object type=%s", type(data).__name__)
        return {}
    out: dict[str, str] = {}
    for k, v in data.items():
        key = str(k).strip()
        val = str(v).strip()
        if key and val:
            out[key.lower()] = val
    return out


def _fetch_entra_group_map_from_s3() -> tuple[dict[str, str], str | None]:
    """Return (map, etag). Uses If-None-Match when a cached etag exists."""
    if not ENTRA_GROUP_MAP_S3_BUCKET:
        logger.warning("pre_token.entra_group_map_s3_bucket_unset")
        return {}, None

    kwargs: dict[str, Any] = {
        "Bucket": ENTRA_GROUP_MAP_S3_BUCKET,
        "Key": ENTRA_GROUP_MAP_S3_KEY,
    }
    if _map_cache_etag:
        kwargs["IfNoneMatch"] = _map_cache_etag

    try:
        resp = _s3.get_object(**kwargs)
    except ClientError as e:
        code = (e.response.get("Error") or {}).get("Code", "")
        # 304 Not Modified — keep existing cache
        if code in ("304", "NotModified", "PreconditionFailed") and _map_cache:
            return _map_cache, _map_cache_etag
        logger.warning(
            "pre_token.entra_group_map_s3_get_failed bucket=%s key=%s error=%s",
            ENTRA_GROUP_MAP_S3_BUCKET,
            ENTRA_GROUP_MAP_S3_KEY,
            e,
        )
        return {}, None

    body = resp["Body"].read()
    etag = (resp.get("ETag") or "").strip('"') or None
    try:
        data = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as e:
        logger.warning("pre_token.entra_group_map_s3_invalid_json error=%s", e)
        return {}, etag
    return _normalize_group_map(data), etag


def _load_entra_group_map() -> dict[str, str]:
    """Load Entra→Claude_* map from S3 with TTL cache; fall back to last good cache."""
    global _map_cache, _map_cache_etag, _map_cache_loaded_at

    now = time.monotonic()
    if _map_cache and (now - _map_cache_loaded_at) < ENTRA_GROUP_MAP_CACHE_TTL_SECONDS:
        return _map_cache

    fresh, etag = _fetch_entra_group_map_from_s3()
    if fresh:
        _map_cache = fresh
        _map_cache_etag = etag or _map_cache_etag
        _map_cache_loaded_at = now
        logger.info(
            "pre_token.entra_group_map_loaded entries=%s etag=%s",
            len(_map_cache),
            _map_cache_etag,
        )
        return _map_cache

    # S3 miss/error: keep last successful cache if any.
    if _map_cache:
        _map_cache_loaded_at = now
        logger.warning(
            "pre_token.entra_group_map_using_stale_cache entries=%s",
            len(_map_cache),
        )
        return _map_cache

    _map_cache_loaded_at = now
    return {}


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


def _map_entra_to_cognito(entra_groups: list[str], group_map: dict[str, str]) -> list[str]:
    if not group_map or not entra_groups:
        return []
    mapped: list[str] = []
    seen: set[str] = set()
    for g in entra_groups:
        cognito_group = group_map.get(g.lower())
        if cognito_group and cognito_group not in seen:
            seen.add(cognito_group)
            mapped.append(cognito_group)
    return mapped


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
    mapped = _map_entra_to_cognito(entra_raw, group_map)

    logger.info(
        "pre_token.entra_groups raw=%s mapped=%s cognito_in=%s",
        entra_raw,
        mapped,
        groups,
    )

    out = _merge_unique(groups, mapped)

    user_pool_id = event.get("userPoolId") or ""
    username = event.get("userName") or ""
    newly_mapped = [g for g in mapped if g not in groups]
    if user_pool_id and username:
        for g in newly_mapped:
            _ensure_cognito_membership(user_pool_id, username, g)

    has_team = any(_is_team_group(g) for g in out)
    if not has_team:
        if DEFAULT_TEAM_GROUP not in out:
            out.append(DEFAULT_TEAM_GROUP)
        if user_pool_id and username and DEFAULT_TEAM_GROUP:
            _ensure_cognito_membership(user_pool_id, username, DEFAULT_TEAM_GROUP)
        logger.info("pre_token.injected_default_team from=%s to=%s", groups, out)
    elif mapped:
        logger.info("pre_token.entra_team_mapped groups=%s", out)
    else:
        logger.info("pre_token.team_group_present groups=%s", out)

    if out != groups:
        result = _set_groups_override(event, out)
    else:
        result = event

    _log_event("event_out", result)
    return result

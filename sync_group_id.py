#!/usr/bin/env python3
"""DynamoDB Entra 맵에 Graph displayName 을 display_name 으로 동기화합니다.

매핑 키(entra_group_id → cognito_group)는 바꾸지 않는 것이 기본입니다.
cognito_group 이 비어 있거나 Claude_unknown* 이면 팀 이름을 필수 입력받습니다(Claude_ 접두어).
이미 display_name 이 있는데 Graph 값과 다르면, 현재 cognito_group 을 보여줄 뒤
팀 이름을 바꿀지 묻고 입력을 받아 업데이트합니다.

사용:
  python3 sync_group_id.py
  python3 sync_group_id.py --dry-run
  python3 sync_group_id.py --table llm-gateway-prod-entra-group-map

Graph 토큰 (우선순위) — 기본은 브라우저 로그인 없음:
  1. GRAPH_ACCESS_TOKEN / MICROSOFT_GRAPH_TOKEN env
  2. az account get-access-token --resource https://graph.microsoft.com
  3. Cognito IdP ``EntraID`` client_id/secret (Application Group.Read.All + admin consent)
  4. ``--device-code`` 일 때만 브라우저 device code (선택)

설정: config.json (또는 GATEWAY_CONFIG)
  - aws_region / user_pool_id / entra_group_map_table / oidc_group_prefix
  - (선택) entra_tenant_id — 없으면 Cognito describe-identity-provider 로 채움
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent
TAG = "sync_group_id"
META_PREFIX = "__meta__/"
GRAPH_BASE = "https://graph.microsoft.com/v1.0"
# Azure CLI public client — device code 로 Graph delegated 권한 취득 (az 미설치 시).
AZURE_CLI_CLIENT_ID = "04b07795-8ddb-461a-bbee-02f9e1bf7b46"
GRAPH_DELEGATED_SCOPE = (
    "openid offline_access profile "
    "https://graph.microsoft.com/Group.Read.All"
)
GUID_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$",
    re.IGNORECASE,
)


def log(msg: str) -> None:
    print(f"\033[1;36m[{TAG}]\033[0m {msg}")


def ok(msg: str) -> None:
    print(f"\033[1;32m[{TAG}]\033[0m {msg}")


def warn(msg: str) -> None:
    print(f"\033[1;33m[{TAG}:warn]\033[0m {msg}", file=sys.stderr)


def err(msg: str) -> None:
    print(f"\033[1;31m[{TAG}:err]\033[0m {msg}", file=sys.stderr)


def die(msg: str, code: int = 1) -> None:
    err(msg)
    raise SystemExit(code)


def load_config() -> dict[str, str]:
    path = Path(os.environ.get("GATEWAY_CONFIG") or ROOT / "config.json").expanduser()
    if not path.is_file():
        die(f"config 파일이 없습니다: {path}")
    cfg = json.loads(path.read_text())

    def get(*keys: str, default: str = "") -> str:
        for k in keys:
            v = cfg.get(k)
            if v not in (None, ""):
                return str(v)
        return default

    region = os.environ.get("AWS_REGION") or os.environ.get("AWS_DEFAULT_REGION") or get(
        "aws_region", "region", default="ap-northeast-2"
    )
    table = (
        os.environ.get("ENTRA_GROUP_MAP_TABLE")
        or get("entra_group_map_table", "entra_group_map_table_name")
        or "llm-gateway-prod-entra-group-map"
    )
    prefix = os.environ.get("OIDC_GROUP_PREFIX") or get("oidc_group_prefix", default="Claude_")
    pool = os.environ.get("COGNITO_USER_POOL_ID") or get("user_pool_id", "cognito_user_pool_id")
    tenant = (
        os.environ.get("ENTRA_TENANT_ID")
        or os.environ.get("AZURE_TENANT_ID")
        or get("entra_tenant_id", "azure_tenant_id", "tenant_id")
    )
    client_id = (
        os.environ.get("ENTRA_GRAPH_CLIENT_ID")
        or os.environ.get("AZURE_CLIENT_ID")
        or get("entra_graph_client_id", "azure_client_id", "entra_client_id")
    )
    client_secret = (
        os.environ.get("ENTRA_GRAPH_CLIENT_SECRET")
        or os.environ.get("AZURE_CLIENT_SECRET")
        or get("entra_graph_client_secret", "azure_client_secret", "entra_client_secret")
    )
    provider = (
        os.environ.get("ENTRA_IDP_NAME")
        or get("entra_idp_name", default="EntraID")
    )

    return {
        "config_path": str(path),
        "region": region,
        "entra_group_map_table": table,
        "oidc_group_prefix": prefix,
        "user_pool_id": pool,
        "entra_idp_name": provider,
        "entra_tenant_id": tenant,
        "entra_graph_client_id": client_id,
        "entra_graph_client_secret": client_secret,
    }


def tenant_from_issuer(issuer: str) -> str:
    """https://login.microsoftonline.com/{tenant}/v2.0 → tenant."""
    issuer = (issuer or "").strip().rstrip("/")
    if not issuer:
        return ""
    parts = issuer.split("/")
    # …/login.microsoftonline.com/{tenant}/v2.0
    for i, p in enumerate(parts):
        if p in ("login.microsoftonline.com", "sts.windows.net") and i + 1 < len(parts):
            tid = parts[i + 1]
            return tid if tid != "v2.0" else ""
    return ""


def enrich_from_cognito_idp(cfg: dict[str, str]) -> dict[str, str]:
    """Cognito IdP EntraID 의 client_id/secret/oidc_issuer 로 Graph 인증 설정을 채운다."""
    pool = (cfg.get("user_pool_id") or "").strip()
    provider = (cfg.get("entra_idp_name") or "EntraID").strip() or "EntraID"
    region = cfg["region"]
    if not pool:
        return cfg
    try:
        data = aws_json(
            [
                "cognito-idp",
                "describe-identity-provider",
                "--user-pool-id",
                pool,
                "--provider-name",
                provider,
            ],
            region,
        )
    except RuntimeError as e:
        warn(f"Cognito IdP 조회 실패 ({provider}): {e}")
        return cfg

    details = (data.get("IdentityProvider") or {}).get("ProviderDetails") or {}
    client_id = str(details.get("client_id") or "").strip()
    client_secret = str(details.get("client_secret") or "").strip()
    issuer = str(details.get("oidc_issuer") or "").strip()
    tenant = tenant_from_issuer(issuer)

    out = dict(cfg)
    if tenant and not out.get("entra_tenant_id"):
        out["entra_tenant_id"] = tenant
        log(f"Cognito IdP → tenant={tenant}")
    if client_id and not out.get("entra_graph_client_id"):
        out["entra_graph_client_id"] = client_id
        log(f"Cognito IdP → client_id={client_id}")
    if client_secret and not out.get("entra_graph_client_secret"):
        out["entra_graph_client_secret"] = client_secret
        log("Cognito IdP → client_secret=****")
    if not tenant and not out.get("entra_tenant_id"):
        warn(f"oidc_issuer 에서 tenant 를 못 읽었습니다: {issuer!r}")
    return out


def aws_json(args: list[str], region: str) -> dict:
    cmd = ["aws", *args, "--region", region, "--output", "json"]
    try:
        proc = subprocess.run(cmd, check=True, capture_output=True, text=True)
    except FileNotFoundError:
        die("aws CLI 가 없습니다. PATH 에 aws 를 설치하세요.")
    except subprocess.CalledProcessError as e:
        detail = (e.stderr or e.stdout or "").strip()
        raise RuntimeError(detail or str(e)) from e
    text = (proc.stdout or "").strip()
    if not text:
        return {}
    return json.loads(text)


def resolve_table(cfg: dict[str, str], cli_table: str | None) -> str:
    table = (cli_table or cfg.get("entra_group_map_table") or "").strip()
    if table:
        return table
    die(
        "DynamoDB 테이블명이 없습니다.\n"
        "  config.json 에 entra_group_map_table 을 넣거나 --table 을 지정하세요."
    )
    raise AssertionError("unreachable")


def parse_cognito_group(name: str, prefix: str) -> str:
    name = name.strip()
    if not name:
        raise ValueError("cognito_group 이 비어 있습니다")
    if not name.startswith(prefix):
        raise ValueError(f"cognito_group 은 '{prefix}' 로 시작해야 합니다: {name}")
    tail = name[len(prefix) :]
    if not tail:
        raise ValueError(f"팀 이름이 비어 있습니다: {name}")
    parts = tail.split("_")
    if len(parts) == 1 and parts[0]:
        return name
    if len(parts) == 2 and parts[0] and parts[1]:
        return name
    raise ValueError(
        f"팀 그룹 형식이 아닙니다 (Claude_<team> 또는 Claude_<dept>_<team>): {name}\n"
        f"  예: Claude_Development / Claude_AI_dev1"
    )


def validate_cognito_group(name: str, prefix: str) -> str:
    try:
        return parse_cognito_group(name, prefix)
    except ValueError as e:
        die(str(e))
    raise AssertionError("unreachable")


def list_map_items(table: str, region: str) -> list[dict[str, str]]:
    rows: list[dict[str, str]] = []
    start_key: dict | None = None
    while True:
        args = [
            "dynamodb",
            "scan",
            "--table-name",
            table,
            "--projection-expression",
            "entra_group_id,cognito_group,display_name",
        ]
        if start_key:
            args.extend(["--exclusive-start-key", json.dumps(start_key)])
        try:
            data = aws_json(args, region)
        except RuntimeError as e:
            die(f"DynamoDB Scan 실패\n{e}")
        for item in data.get("Items") or []:
            eid = ((item.get("entra_group_id") or {}).get("S") or "").strip()
            cg = ((item.get("cognito_group") or {}).get("S") or "").strip()
            dn = ((item.get("display_name") or {}).get("S") or "").strip()
            if eid and cg and not eid.startswith(META_PREFIX):
                rows.append(
                    {
                        "entra_group_id": eid,
                        "cognito_group": cg,
                        "display_name": dn,
                    }
                )
        start_key = data.get("LastEvaluatedKey")
        if not start_key:
            break
    rows.sort(key=lambda r: (r["cognito_group"], r["entra_group_id"]))
    return rows


def update_item(
    table: str,
    entra_id: str,
    *,
    display_name: str,
    cognito_group: str | None,
    region: str,
) -> None:
    names = {"#dn": "display_name"}
    values: dict[str, Any] = {":dn": {"S": display_name}}
    expr = "SET #dn = :dn"
    if cognito_group is not None:
        names["#cg"] = "cognito_group"
        values[":cg"] = {"S": cognito_group}
        expr += ", #cg = :cg"
    try:
        aws_json(
            [
                "dynamodb",
                "update-item",
                "--table-name",
                table,
                "--key",
                json.dumps({"entra_group_id": {"S": entra_id}}),
                "--update-expression",
                expr,
                "--expression-attribute-names",
                json.dumps(names),
                "--expression-attribute-values",
                json.dumps(values),
            ],
            region,
        )
    except RuntimeError as e:
        die(f"DynamoDB UpdateItem 실패 ({entra_id})\n{e}")


def _http_json(
    method: str,
    url: str,
    *,
    headers: dict[str, str] | None = None,
    form: dict[str, str] | None = None,
    timeout: float = 30.0,
) -> tuple[int, dict]:
    data = None
    req_headers = dict(headers or {})
    if form is not None:
        data = urllib.parse.urlencode(form).encode("utf-8")
        req_headers["Content-Type"] = "application/x-www-form-urlencoded"
    req = urllib.request.Request(url, data=data, headers=req_headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8")
            return resp.status, (json.loads(raw) if raw else {})
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", errors="replace")
        try:
            payload = json.loads(raw) if raw else {}
        except json.JSONDecodeError:
            payload = {"error": {"message": raw or str(e)}}
        return e.code, payload


def token_from_env() -> str | None:
    for key in ("GRAPH_ACCESS_TOKEN", "MICROSOFT_GRAPH_TOKEN"):
        val = (os.environ.get(key) or "").strip()
        if val:
            return val
    return None


def token_from_az() -> str | None:
    try:
        proc = subprocess.run(
            [
                "az",
                "account",
                "get-access-token",
                "--resource",
                "https://graph.microsoft.com",
                "--output",
                "json",
            ],
            check=True,
            capture_output=True,
            text=True,
        )
    except FileNotFoundError:
        return None
    except subprocess.CalledProcessError as e:
        detail = (e.stderr or e.stdout or "").strip()
        warn(f"az get-access-token 실패: {detail}")
        return None
    try:
        data = json.loads(proc.stdout or "{}")
    except json.JSONDecodeError:
        return None
    token = (data.get("accessToken") or "").strip()
    return token or None


def token_from_client_credentials(cfg: dict[str, str]) -> str | None:
    tenant = (cfg.get("entra_tenant_id") or "").strip()
    client_id = (cfg.get("entra_graph_client_id") or "").strip()
    client_secret = (cfg.get("entra_graph_client_secret") or "").strip()
    if not (tenant and client_id and client_secret):
        return None
    url = f"https://login.microsoftonline.com/{tenant}/oauth2/v2.0/token"
    status, data = _http_json(
        "POST",
        url,
        form={
            "client_id": client_id,
            "client_secret": client_secret,
            "scope": "https://graph.microsoft.com/.default",
            "grant_type": "client_credentials",
        },
    )
    if status >= 400:
        msg = ((data.get("error_description") or data.get("error") or data) if data else status)
        warn(f"client credentials 토큰 실패 HTTP {status}: {msg}")
        return None
    token = (data.get("access_token") or "").strip()
    return token or None


def token_from_device_code(cfg: dict[str, str]) -> str | None:
    """Browser device-code login (Azure CLI public client + Group.Read.All)."""
    tenant = (cfg.get("entra_tenant_id") or "").strip() or "organizations"
    dc_url = f"https://login.microsoftonline.com/{tenant}/oauth2/v2.0/devicecode"
    status, data = _http_json(
        "POST",
        dc_url,
        form={
            "client_id": AZURE_CLI_CLIENT_ID,
            "scope": GRAPH_DELEGATED_SCOPE,
        },
    )
    if status >= 400:
        msg = data.get("error_description") or data.get("error") or data
        warn(f"device code 시작 실패 HTTP {status}: {msg}")
        return None

    device_code = str(data.get("device_code") or "")
    user_code = str(data.get("user_code") or "")
    verify_url = str(
        data.get("verification_uri")
        or data.get("verification_uri_complete")
        or "https://microsoft.com/devicelogin"
    )
    interval = int(data.get("interval") or 5)
    expires = int(data.get("expires_in") or 900)
    if not device_code or not user_code:
        warn(f"device code 응답 이상: {data}")
        return None

    print()
    ok("Microsoft Graph 로그인 (device code)")
    print(f"  1) 브라우저에서 열기: {verify_url}")
    print(f"  2) 코드 입력:        {user_code}")
    print(f"  3) Entra 관리자/그룹 조회 가능 계정으로 로그인")
    print(f"  (tenant={tenant}, 대기 최대 {expires}s)")
    print()

    token_url = f"https://login.microsoftonline.com/{tenant}/oauth2/v2.0/token"
    deadline = time.time() + expires
    while time.time() < deadline:
        time.sleep(max(interval, 1))
        st, tok = _http_json(
            "POST",
            token_url,
            form={
                "grant_type": "urn:ietf:params:oauth:grant-type:device_code",
                "client_id": AZURE_CLI_CLIENT_ID,
                "device_code": device_code,
            },
        )
        if st < 400 and tok.get("access_token"):
            return str(tok["access_token"]).strip()
        err_code = str(tok.get("error") or "")
        if err_code in ("authorization_pending", "slow_down"):
            if err_code == "slow_down":
                interval += 2
            continue
        msg = tok.get("error_description") or err_code or tok
        warn(f"device code 실패: {msg}")
        return None
    warn("device code 시간 초과")
    return None


def _jwt_payload(token: str) -> dict[str, Any]:
    try:
        part = token.split(".")[1]
        part += "=" * (-len(part) % 4)
        return json.loads(base64.urlsafe_b64decode(part))
    except Exception:  # noqa: BLE001
        return {}


def resolve_graph_token(cfg: dict[str, str], *, allow_device_code: bool) -> str:
    token = token_from_env()
    if token:
        log("Graph 토큰: env")
        return token
    token = token_from_az()
    if token:
        log("Graph 토큰: az account get-access-token")
        return token

    # 기본: Cognito IdP client credentials (Application Group.Read.All).
    # device code 는 테넌트 동의 정책에 막히는 경우가 많아 opt-in.
    token = token_from_client_credentials(cfg)
    if token:
        log("Graph 토큰: client credentials (Cognito IdP / config)")
        roles = _jwt_payload(token).get("roles") or []
        if "Group.Read.All" not in roles and "Directory.Read.All" not in roles:
            warn(
                "토큰에 Group.Read.All 이 없습니다. Entra 앱 API permissions 에서 "
                "Application Group.Read.All 추가 후 「관리자 동의 허용」을 하세요."
            )
        return token

    if allow_device_code:
        token = token_from_device_code(cfg)
        if token:
            log("Graph 토큰: device code")
            return token

    die(
        "Microsoft Graph 토큰을 얻을 수 없습니다.\n"
        "  - Cognito IdP 앱에 Application Group.Read.All + 관리자 동의, 또는\n"
        "  - az login 후 재실행, 또는\n"
        "  - GRAPH_ACCESS_TOKEN=…, 또는\n"
        "  - python3 sync_group_id.py --device-code  (브라우저, 테넌트 정책에 막힐 수 있음)"
    )
    raise AssertionError("unreachable")


def graph_group_display_name(token: str, group_id: str) -> tuple[str | None, str | None]:
    """Return (displayName, error_message). displayName None on miss/error."""
    url = f"{GRAPH_BASE}/groups/{urllib.parse.quote(group_id)}?$select=id,displayName"
    status, data = _http_json(
        "GET",
        url,
        headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
    )
    if status == 404:
        return None, "not_found"
    if status >= 400:
        msg = ""
        err_obj = data.get("error") if isinstance(data, dict) else None
        if isinstance(err_obj, dict):
            msg = str(err_obj.get("message") or err_obj.get("code") or "")
        return None, f"HTTP {status}: {msg or data}"
    name = str(data.get("displayName") or "").strip()
    if not name:
        return None, "empty_displayName"
    return name, None


def ask_yes_no(prompt: str) -> bool:
    while True:
        try:
            ans = input(f"{prompt} [y/N]: ").strip().lower()
        except EOFError:
            print()
            return False
        if ans in ("", "n", "no"):
            return False
        if ans in ("y", "yes"):
            return True
        print("  y 또는 n 으로 답하세요.")


def needs_cognito_name(cognito_group: str) -> bool:
    """True when cognito_group is missing or still an auto unknown placeholder."""
    cg = (cognito_group or "").strip()
    if not cg:
        return True
    return cg.startswith("Claude_unknown")


def normalize_cognito_input(raw: str, prefix: str) -> str:
    """Ensure Claude_ prefix; bare team tails are prefixed automatically."""
    name = raw.strip()
    if name and not name.startswith(prefix):
        name = f"{prefix}{name}"
    return parse_cognito_group(name, prefix)


def ask_cognito_group(
    current: str,
    prefix: str,
    *,
    required: bool = False,
    display_name: str = "",
) -> str | None:
    hint = f"{prefix}<team>"
    if display_name:
        print(f"  Entra display_name: {display_name}")
    print(f"  현재 cognito_group: {current or '(비어 있음)'}")
    while True:
        if required:
            prompt = f"  새 Cognito 팀 이름 ({hint}, 필수): "
        else:
            prompt = f"  새 Cognito 팀 이름 ({hint} 또는 Enter=유지): "
        try:
            raw = input(prompt).strip()
        except EOFError:
            print()
            if required:
                die("입력이 종료되어 cognito_group 을 설정할 수 없습니다")
            return None
        if not raw:
            if required:
                print(f"  이름이 필요합니다. '{prefix}' 로 시작하는 팀 이름을 입력하세요.")
                continue
            return None
        try:
            name = normalize_cognito_input(raw, prefix)
        except ValueError as e:
            print(f"  {e}")
            continue
        if name.startswith("Claude_unknown"):
            print("  Claude_unknown* 는 placeholder 입니다. 다른 팀 이름을 입력하세요.")
            continue
        if not required and name == current:
            return None
        return name


def sync_one(
    row: dict[str, str],
    *,
    token: str,
    table: str,
    region: str,
    prefix: str,
    dry_run: bool,
) -> str:
    """Returns status label: filled|updated|renamed|unchanged|skipped|error."""
    eid = row["entra_group_id"]
    cg = row["cognito_group"]
    old_dn = row["display_name"]

    if not GUID_RE.fullmatch(eid):
        warn(f"GUID 아님 — Graph 조회 생략: {eid} ({cg})")
        return "skipped"

    graph_dn, gerr = graph_group_display_name(token, eid)
    if graph_dn is None:
        warn(f"Graph 조회 실패 entra={eid} cognito={cg}: {gerr}")
        return "error"

    new_cg: str | None = None
    if needs_cognito_name(cg):
        print()
        warn(f"cognito_group 이름 필요: {eid}")
        print(f"  Graph displayName:  {graph_dn}")
        if dry_run:
            ok(f"dry-run: cognito_group 입력 생략 (현재={cg or '(비어 있음)'})")
        else:
            new_cg = ask_cognito_group(
                cg,
                prefix,
                required=True,
                display_name=graph_dn,
            )

    dn_changed = (not old_dn) or (old_dn != graph_dn)

    if not dn_changed and not new_cg:
        if needs_cognito_name(cg) and dry_run:
            return "renamed"
        log(f"{eid}: display_name 일치 ({old_dn or graph_dn}) — 유지")
        return "unchanged"

    if dn_changed and old_dn and old_dn != graph_dn and not needs_cognito_name(cg):
        print()
        warn(f"display_name 변경 감지: {eid}")
        print(f"  DynamoDB display_name: {old_dn}")
        print(f"  Graph displayName:     {graph_dn}")
        print(f"  현재 cognito_group:    {cg}")
        print()
        if ask_yes_no("cognito_group 이름을 바꾸시겠습니까?"):
            asked = ask_cognito_group(cg, prefix, display_name=graph_dn)
            if asked and asked != cg:
                new_cg = asked

    if not old_dn:
        log(f"{eid}: display_name 비어 있음 → {graph_dn!r} (cognito={cg})")
    elif old_dn != graph_dn:
        log(f"{eid}: display_name {old_dn!r} → {graph_dn!r}")

    if dry_run:
        if new_cg:
            ok(f"dry-run: display_name→{graph_dn!r}, cognito_group {cg or '(비어 있음)'}→{new_cg}")
            return "renamed"
        ok(f"dry-run: display_name→{graph_dn!r} (cognito_group 유지={cg})")
        return "filled" if not old_dn else "updated"

    update_item(
        table,
        eid,
        display_name=graph_dn,
        cognito_group=new_cg,
        region=region,
    )
    if new_cg:
        ok(f"갱신: display_name={graph_dn!r}, cognito_group {cg or '(비어 있음)'} → {new_cg}")
        return "renamed"
    if not old_dn:
        ok(f"display_name 설정: {graph_dn}")
        return "filled"
    ok(f"갱신: display_name {old_dn!r} → {graph_dn!r} (cognito_group={cg})")
    return "updated"


def main() -> None:
    parser = argparse.ArgumentParser(
        description="DynamoDB Entra 맵 display_name 을 Microsoft Graph 로 동기화",
    )
    parser.add_argument(
        "--table",
        default="",
        help="DynamoDB 테이블명 (기본: config / llm-gateway-prod-entra-group-map)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="조회·안내용, DynamoDB UpdateItem 하지 않음",
    )
    parser.add_argument(
        "--entra-id",
        action="append",
        default=[],
        help="특정 entra_group_id 만 동기화 (여러 번 지정 가능)",
    )
    parser.add_argument(
        "--device-code",
        action="store_true",
        help="브라우저 device code 로그인 허용 (기본은 Cognito IdP client credentials 만)",
    )
    parser.add_argument(
        "--no-device-code",
        action="store_true",
        help=argparse.SUPPRESS,  # 하위 호환(기본 동작과 동일)
    )
    args = parser.parse_args()

    cfg = load_config()
    cfg = enrich_from_cognito_idp(cfg)
    region = cfg["region"]
    prefix = cfg["oidc_group_prefix"]
    table = resolve_table(cfg, args.table or None)

    os.environ.setdefault("AWS_REGION", region)
    os.environ.setdefault("AWS_DEFAULT_REGION", region)

    log(f"config={cfg['config_path']}")
    log(f"region={region} table={table}")
    if args.dry_run:
        warn("dry-run 모드 — DynamoDB 쓰기를 하지 않습니다")

    rows = list_map_items(table, region)
    if args.entra_id:
        wanted = {normalize.lower() for normalize in (x.strip() for x in args.entra_id) if x.strip()}
        rows = [r for r in rows if r["entra_group_id"].lower() in wanted]
        missing = wanted - {r["entra_group_id"].lower() for r in rows}
        for m in sorted(missing):
            warn(f"맵에 없는 entra_group_id: {m}")

    if not rows:
        warn("동기화할 맵 항목이 없습니다")
        return

    ok(f"{len(rows)} 개 항목 동기화 시작")
    token = resolve_graph_token(cfg, allow_device_code=bool(args.device_code))

    counts = {
        "filled": 0,
        "updated": 0,
        "renamed": 0,
        "unchanged": 0,
        "skipped": 0,
        "error": 0,
    }
    for row in rows:
        status = sync_one(
            row,
            token=token,
            table=table,
            region=region,
            prefix=prefix,
            dry_run=args.dry_run,
        )
        counts[status] = counts.get(status, 0) + 1

    print()
    ok(
        "완료 — "
        f"filled={counts['filled']} updated={counts['updated']} renamed={counts['renamed']} "
        f"unchanged={counts['unchanged']} skipped={counts['skipped']} error={counts['error']}"
    )
    if counts["renamed"] and not args.dry_run:
        print("  # cognito_group 을 바꾼 항목은 다음 Entra 로그인(캐시 TTL≤60s)부터 reconcile 됩니다.")
        print("  python3 update_group_id.py --list")
    print()


if __name__ == "__main__":
    main()

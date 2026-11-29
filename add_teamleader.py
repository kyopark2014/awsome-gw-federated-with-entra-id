#!/usr/bin/env python3
"""이메일로 사용자를 해당 팀의 팀 리더(TEAM_LEADER)로 지정합니다.

사용 (add_agent.sh 와 같이 토큰을 넘기지 않습니다):
  ./add_teamleader.py user@company.com
  ./add_teamleader.py user@company.com --dry-run

인증:
  ~/.gateway-cli/oidc-tokens.json (gateway-cli login) 을 자동 사용합니다.
  id_token 이 만료되면 refresh_token 으로 갱신합니다.
  Admin(ClaudeAdmin) 으로 로그인해 둔 상태여야 합니다.

Admin API:
  GET  /admin/users?email=<email>
  PUT  /admin/teams/{team_id}/leader  {"user_id": "..."}

설정: 같은 폴더의 config.json (또는 GATEWAY_CONFIG)
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent
TAG = "add_teamleader"


def log(msg: str) -> None:
    print(f"\033[1;36m[{TAG}]\033[0m {msg}")


def ok(msg: str) -> None:
    print(f"\033[1;32m[{TAG}]\033[0m {msg}")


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
    pool = os.environ.get("USER_POOL_ID") or get("user_pool_id")
    client = os.environ.get("OIDC_CLIENT_ID") or get("oidc_client_id", "client_id")
    issuer = os.environ.get("OIDC_ISSUER_URL") or get("oidc_issuer_url", "issuer_url")
    admin_api = os.environ.get("ADMIN_API_URL") or get("admin_api_url")
    tokens = os.environ.get("GATEWAY_CLI_TOKENS") or get(
        "gateway_cli_tokens", default=str(Path.home() / ".gateway-cli" / "oidc-tokens.json")
    )

    if not issuer and pool:
        issuer = f"https://cognito-idp.{region}.amazonaws.com/{pool}"

    missing = [n for n, v in (("OIDC_CLIENT_ID", client), ("ADMIN_API_URL", admin_api)) if not v]
    if missing:
        die(f"{', '.join(missing)} 가 비어 있습니다. config.json 을 확인하세요: {path}")

    return {
        "config_path": str(path),
        "region": region,
        "user_pool_id": pool or "",
        "oidc_client_id": client,
        "oidc_issuer_url": issuer.rstrip("/"),
        "admin_api_url": admin_api.rstrip("/"),
        "gateway_cli_tokens": str(Path(tokens).expanduser()),
    }


def decode_jwt_payload(token: str) -> dict:
    try:
        payload = token.split(".")[1]
        payload += "=" * ((4 - len(payload) % 4) % 4)
        return json.loads(base64.urlsafe_b64decode(payload))
    except Exception:
        return {}


def jwt_exp(token: str) -> int:
    return int(decode_jwt_payload(token).get("exp") or 0)


def discover_token_endpoint(issuer: str) -> str:
    url = f"{issuer.rstrip('/')}/.well-known/openid-configuration"
    req = urllib.request.Request(url, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            data = json.loads(resp.read())
    except Exception as e:
        die(f"OIDC discovery 실패: {url}\n{e}")
    endpoint = data.get("token_endpoint") or ""
    if not endpoint:
        die(f"token_endpoint 가 없습니다: {url}")
    return endpoint


def save_token_file(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2) + "\n")
    try:
        path.chmod(0o600)
    except OSError:
        pass


def refresh_gateway_tokens(path: Path, data: dict, cfg: dict[str, str]) -> dict:
    refresh = data.get("refresh_token") or ""
    if not refresh:
        die(
            "id_token 이 만료됐고 refresh_token 이 없습니다.\n"
            "  gateway-cli login 후 다시 실행하세요."
        )

    client_id = data.get("client_id") or cfg["oidc_client_id"]
    issuer = data.get("issuer_url") or cfg["oidc_issuer_url"]
    if not issuer:
        die("issuer_url 이 없습니다. config.json 의 oidc_issuer_url 을 확인하세요.")

    log("gateway-cli 토큰 갱신 (refresh_token)...")
    endpoint = discover_token_endpoint(str(issuer))
    body = urllib.parse.urlencode(
        {
            "grant_type": "refresh_token",
            "refresh_token": refresh,
            "client_id": client_id,
        }
    ).encode()
    req = urllib.request.Request(
        endpoint,
        data=body,
        method="POST",
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            tok = json.loads(resp.read())
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", errors="replace")
        if e.code == 400 and "invalid_grant" in detail:
            die("세션이 만료됐습니다. gateway-cli login 후 다시 실행하세요.")
        die(f"토큰 갱신 실패 HTTP {e.code}\n{detail}")
    except urllib.error.URLError as e:
        die(f"토큰 갱신 요청 실패: {e}")

    data = {
        **data,
        "access_token": tok.get("access_token") or data.get("access_token"),
        "id_token": tok.get("id_token") or data.get("id_token"),
        "refresh_token": tok.get("refresh_token") or refresh,
        "expires_at": time.time() + int(tok.get("expires_in") or 3600),
        "issuer_url": issuer,
        "client_id": client_id,
    }
    if not data.get("id_token"):
        die("갱신 응답에 id_token 이 없습니다. gateway-cli login 을 다시 하세요.")
    save_token_file(path, data)
    ok("토큰 갱신 완료")
    return data


def resolve_bearer(cfg: dict[str, str]) -> str:
    """add_agent.sh 처럼 인자 없이 gateway-cli 캐시(및 필요 시 refresh)만 사용."""
    path = Path(cfg["gateway_cli_tokens"])
    if not path.is_file():
        die(
            f"gateway-cli 토큰이 없습니다: {path}\n"
            "  Admin(ClaudeAdmin) 계정으로 gateway-cli login 후 다시 실행하세요.\n"
            "  예: gateway-cli login"
        )

    data = json.loads(path.read_text())
    id_token = data.get("id_token") or data.get("IdToken") or ""
    if not id_token:
        die(f"id_token 이 없습니다: {path}\n  gateway-cli login 후 다시 실행하세요.")

    exp = jwt_exp(id_token)
    expires_at = float(data.get("expires_at") or exp or 0)
    if time.time() + 60 >= expires_at or (exp and time.time() + 60 >= exp):
        data = refresh_gateway_tokens(path, data, cfg)
        id_token = data.get("id_token") or ""

    claims = decode_jwt_payload(id_token)
    email = claims.get("email") or "(unknown)"
    groups = claims.get("cognito:groups") or []
    log(f"admin session={email} groups={groups}")
    return id_token


def http_json(method: str, url: str, bearer: str, body: dict | None = None) -> tuple[int, dict | list | str]:
    data = None
    headers = {
        "Authorization": f"Bearer {bearer}",
        "Accept": "application/json",
    }
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            code = resp.getcode()
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", errors="replace")
        code = e.code
    except urllib.error.URLError as e:
        die(f"요청 실패: {e}")

    if not raw.strip():
        return code, {}
    try:
        return code, json.loads(raw)
    except json.JSONDecodeError:
        return code, raw


def find_user(admin_api: str, bearer: str, email: str) -> dict:
    q = urllib.parse.urlencode({"email": email, "limit": 1})
    url = f"{admin_api}/admin/users?{q}"
    log(f"GET {url}")
    code, body = http_json("GET", url, bearer)
    if code == 401:
        die("인증 실패 (401). gateway-cli login 을 다시 하세요.")
    if code == 403:
        die(
            "권한 없음 (403). ClaudeAdmin / ADMIN 역할로 gateway-cli login 해야 합니다.\n"
            f"  현재 세션으로는 /admin/teams/.../leader 를 호출할 수 없습니다."
        )
    if code != 200:
        die(f"사용자 조회 실패 HTTP {code}\n{body}")

    items = (body or {}).get("items") if isinstance(body, dict) else None
    if not items:
        die(
            f"DB에 사용자가 없습니다: {email}\n"
            "  먼저 gateway-cli login / Cognito 동기화로 프로비저닝하세요."
        )
    user = items[0]
    if str(user.get("email") or "").lower() != email.lower():
        die(f"예상과 다른 사용자: {user.get('email')!r}")
    return user


def set_leader(admin_api: str, bearer: str, team_id: str, user_id: str) -> dict:
    url = f"{admin_api}/admin/teams/{team_id}/leader"
    log(f"PUT {url}")
    code, body = http_json("PUT", url, bearer, {"user_id": user_id})
    if code in (200, 201):
        return body if isinstance(body, dict) else {}
    if code == 404:
        die(f"팀 또는 사용자를 찾을 수 없습니다 HTTP {code}\n{body}")
    if code in (400, 422):
        die(f"지정 거부 HTTP {code} (팀 멤버·활성 여부 확인)\n{body}")
    if code == 403:
        die(f"권한 없음 (403)\n{body}")
    die(f"팀 리더 설정 실패 HTTP {code}\n{body}")


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description="이메일로 팀 리더(TEAM_LEADER) 지정",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    p.add_argument("email", help="팀장으로 지정할 사용자 이메일")
    p.add_argument(
        "--dry-run",
        action="store_true",
        help="조회만 하고 PUT /leader 는 호출하지 않음",
    )
    return p.parse_args()


def main() -> None:
    args = parse_args()
    email = args.email.strip()
    if "@" not in email:
        die(f"이메일 형식이 아닙니다: {email}")

    cfg = load_config()
    os.environ.setdefault("AWS_REGION", cfg["region"])
    os.environ.setdefault("AWS_DEFAULT_REGION", cfg["region"])

    log(f"config={cfg['config_path']}")
    log(f"admin_api={cfg['admin_api_url']}")
    log(f"target={email}")

    bearer = resolve_bearer(cfg)
    user = find_user(cfg["admin_api_url"], bearer, email)

    user_id = str(user.get("id") or "")
    team_id = user.get("team_id")
    role = user.get("role")
    active = user.get("is_active")
    team_name = user.get("team_name") or "(unknown)"

    log(f"user_id={user_id} role={role} team={team_name} ({team_id}) active={active}")

    if not user_id:
        die("응답에 user id 가 없습니다")
    if not team_id:
        die(
            f"{email} 은(는) 소속 팀이 없습니다.\n"
            "  Cognito 팀 그룹 배정 후 로그인·동기화하세요."
        )
    if active is False:
        die(f"{email} 은(는) 비활성 사용자입니다. 팀 리더로 지정할 수 없습니다.")

    if role == "TEAM_LEADER":
        ok(f"이미 TEAM_LEADER 입니다: {email} / team={team_name}")
    if role == "ADMIN":
        log("대상이 ADMIN 입니다 — 리더 지정 후에도 ADMIN 역할은 유지됩니다")

    if args.dry_run:
        ok(f"dry-run: PUT /admin/teams/{team_id}/leader {{user_id: {user_id}}}")
        return

    result = set_leader(cfg["admin_api_url"], bearer, str(team_id), user_id)
    ok("팀 리더 지정 완료")
    print()
    print(f"  email:           {email}")
    print(f"  user_id:         {user_id}")
    print(f"  team_id:         {team_id}")
    print(f"  team_name:       {team_name}")
    print(f"  leader_user_id:  {result.get('leader_user_id') or user_id}")
    print()


if __name__ == "__main__":
    main()

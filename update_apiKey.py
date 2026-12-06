#!/usr/bin/env python3
"""Agent Virtual Key(VK) 재발급.

Entra-ID 없는 Agent(`{name}@agents.local`)의 Cognito 비밀번호로 id_token을 받은 뒤
POST /v1/auth/exchange 로 Virtual Key를 발급합니다.
신규 Agent 등록은 add_agent.py 를 사용하세요.

사용:
  python3 update_apiKey.py <agent-name>
  python3 update_apiKey.py hr-bot
  python3 update_apiKey.py hr-bot@agents.local --password 'Ag_…!'
  python3 update_apiKey.py hr-bot --set-password 'Ag_NewPass1!'
  python3 update_apiKey.py hr-bot --out /tmp/vk.txt

인증:
  1) --password / COGNITO_PASSWORD → 기존 비밀번호로 USER_PASSWORD_AUTH
  2) --set-password → Admin이 영구 비번 설정 후 발급
  3) 둘 다 없으면 임시 영구 비번을 생성·설정한 뒤 발급

설정: 같은 폴더의 config.json (또는 GATEWAY_CONFIG)
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import secrets
import string
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent
TAG = "update_apiKey"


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
    base_url = os.environ.get("ANTHROPIC_BASE_URL") or get("anthropic_base_url", "gateway_url")
    prefix = os.environ.get("OIDC_GROUP_PREFIX") or get("oidc_group_prefix", default="Claude_")

    if not issuer and pool:
        issuer = f"https://cognito-idp.{region}.amazonaws.com/{pool}"

    missing = [n for n, v in (("USER_POOL_ID", pool), ("OIDC_CLIENT_ID", client), ("ADMIN_API_URL", admin_api)) if not v]
    if missing:
        die(f"{', '.join(missing)} 가 비어 있습니다. config.json 을 확인하세요: {path}")

    return {
        "config_path": str(path),
        "region": region,
        "user_pool_id": pool,
        "oidc_client_id": client,
        "oidc_issuer_url": issuer,
        "admin_api_url": admin_api.rstrip("/"),
        "anthropic_base_url": base_url.rstrip("/") if base_url else "",
        "oidc_group_prefix": prefix,
    }


def normalize_agent(name: str) -> tuple[str, str]:
    name = name.strip()
    if not name:
        die("agent 이름이 비어 있습니다")
    if "@" in name:
        email = name
        local = name.split("@", 1)[0]
    else:
        local = name
        email = f"{name}@agents.local"
    if not local:
        die("agent 이름이 비어 있습니다")
    return email, local


def gen_password() -> str:
    """Cognito 정책 충족: 대/소문자·숫자 필수 (최소 12자). 심볼은 선택."""
    # 랜덤만으로는 숫자가 빠질 수 있어(약 6%) 필수 문자 클래스를 강제한다.
    lower = secrets.choice(string.ascii_lowercase)
    upper = secrets.choice(string.ascii_uppercase)
    digit = secrets.choice(string.digits)
    alphabet = string.ascii_letters + string.digits
    rest = "".join(secrets.choice(alphabet) for _ in range(13))
    chars = list(lower + upper + digit + rest)
    secrets.SystemRandom().shuffle(chars)
    return f"Ag_{''.join(chars)}!"


def aws_json(args: list[str], region: str) -> dict:
    cmd = ["aws", "cognito-idp", *args, "--region", region, "--output", "json"]
    try:
        out = subprocess.check_output(cmd, text=True, stderr=subprocess.STDOUT)
    except FileNotFoundError:
        die("aws CLI 가 필요합니다")
    except subprocess.CalledProcessError as e:
        raise RuntimeError(e.output.strip() or str(e)) from e
    return json.loads(out) if out.strip() else {}


def aws_ok(args: list[str], region: str) -> bool:
    cmd = ["aws", "cognito-idp", *args, "--region", region, "--output", "json"]
    try:
        subprocess.check_output(cmd, text=True, stderr=subprocess.DEVNULL)
        return True
    except (FileNotFoundError, subprocess.CalledProcessError):
        return False


def get_user_status(pool: str, email: str, region: str) -> str:
    data = aws_json(
        ["admin-get-user", "--user-pool-id", pool, "--username", email],
        region,
    )
    return str(data.get("UserStatus") or "")


def list_groups(pool: str, email: str, region: str) -> list[str]:
    data = aws_json(
        ["admin-list-groups-for-user", "--user-pool-id", pool, "--username", email],
        region,
    )
    return [g["GroupName"] for g in data.get("Groups") or [] if g.get("GroupName")]


def set_permanent_password(pool: str, email: str, password: str, region: str) -> None:
    aws_json(
        [
            "admin-set-user-password",
            "--user-pool-id", pool,
            "--username", email,
            "--password", password,
            "--permanent",
        ],
        region,
    )


def obtain_id_token(client_id: str, email: str, password: str, region: str) -> str:
    data = aws_json(
        [
            "initiate-auth",
            "--auth-flow", "USER_PASSWORD_AUTH",
            "--client-id", client_id,
            "--auth-parameters", f"USERNAME={email},PASSWORD={password}",
        ],
        region,
    )
    if data.get("ChallengeName"):
        die(f"추가 챌린지가 필요합니다: ChallengeName={data.get('ChallengeName')}")
    token = (data.get("AuthenticationResult") or {}).get("IdToken")
    if not token:
        die("AuthenticationResult.IdToken 이 없습니다")
    return token


def exchange_vk(admin_api: str, id_token: str) -> str:
    url = f"{admin_api}/v1/auth/exchange"
    req = urllib.request.Request(
        url,
        data=b"{}",
        method="POST",
        headers={
            "Authorization": f"Bearer {id_token}",
            "Content-Type": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            body = json.loads(resp.read())
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", errors="replace")
        die(f"exchange 실패 HTTP {e.code}\n{detail}")
    except urllib.error.URLError as e:
        die(f"exchange 요청 실패: {e}")

    vk = body.get("virtual_key") or ""
    if not vk:
        die(f"응답에 virtual_key 가 없습니다: {body}")
    return vk


def token_email_hint(id_token: str) -> str:
    try:
        payload = id_token.split(".")[1]
        payload += "=" * ((4 - len(payload) % 4) % 4)
        claims = json.loads(base64.urlsafe_b64decode(payload))
        return str(claims.get("email") or "")
    except Exception:
        return ""


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description="Agent Virtual Key(VK) 재발급 (Cognito agent → /v1/auth/exchange)",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    p.add_argument("agent", help="agent 이름 또는 email (예: hr-bot, hr-bot@agents.local)")
    p.add_argument("--password", default=os.environ.get("COGNITO_PASSWORD") or "", help="기존 Cognito 비밀번호")
    p.add_argument(
        "--set-password",
        default="",
        help="Admin이 영구 비밀번호를 설정한 뒤 그 비번으로 VK 발급",
    )
    p.add_argument("--out", default="", help="발급된 VK를 저장할 파일 경로 (mode 0600)")
    return p.parse_args()


def main() -> None:
    args = parse_args()
    cfg = load_config()
    os.environ.setdefault("AWS_REGION", cfg["region"])
    os.environ.setdefault("AWS_DEFAULT_REGION", cfg["region"])

    agent_email, agent_local = normalize_agent(args.agent)
    pool = cfg["user_pool_id"]
    region = cfg["region"]
    prefix = cfg["oidc_group_prefix"]

    log(f"config={cfg['config_path']}")
    log(f"region={region} pool={pool}")
    log(f"agent={agent_email} admin_api={cfg['admin_api_url']}")

    if not aws_ok(["admin-get-user", "--user-pool-id", pool, "--username", agent_email], region):
        die(
            f"Cognito에 agent가 없습니다: {agent_email}\n"
            f"  먼저: python3 add_agent.py {agent_local} --group <dept> --team <team>"
        )

    try:
        status = get_user_status(pool, agent_email, region)
        groups = list_groups(pool, agent_email, region)
    except RuntimeError as e:
        die(str(e))

    groups_s = " ".join(groups) if groups else "(none)"
    log(f"UserStatus={status} cognito_groups={groups_s}")

    if not any(g.startswith(prefix) for g in groups):
        die(
            f"{prefix}* 팀 그룹이 없습니다. VK 발급이 403 no_matching_team_group 됩니다.\n"
            f"  예: python3 add_agent.py {agent_email} --group AWS --team Agents"
        )

    password = args.password
    if args.set_password:
        log("Admin이 영구 비밀번호를 설정합니다 (--set-password)")
        try:
            set_permanent_password(pool, agent_email, args.set_password, region)
        except RuntimeError as e:
            die(f"비밀번호 설정 실패: {e}")
        password = args.set_password
        status = get_user_status(pool, agent_email, region)
        ok(f"비밀번호 설정 완료 UserStatus={status}")
    elif not password:
        password = gen_password()
        log("VK 발급용 영구 비밀번호를 재설정합니다")
        try:
            set_permanent_password(pool, agent_email, password, region)
        except RuntimeError as e:
            die(f"비밀번호 설정 실패: {e}")

    log("USER_PASSWORD_AUTH 로 id_token 요청...")
    try:
        id_token = obtain_id_token(cfg["oidc_client_id"], agent_email, password, region)
    except RuntimeError as e:
        die(f"initiate-auth 실패\n{e}")

    hint = token_email_hint(id_token)
    if hint and hint != agent_email:
        err(f"경고: id_token email={hint!r} (요청 agent={agent_email!r})")

    log(f"POST {cfg['admin_api_url']}/v1/auth/exchange")
    vk = exchange_vk(cfg["admin_api_url"], id_token)

    ok("Virtual Key 발급 완료 (1인 1키 — 이전 ACTIVE 키는 만료될 수 있음)")
    print()
    print(f"  agent:         {agent_email}")
    print(f"  groups:        {groups_s}")
    print(f"  password:      {password}")
    print(f"  virtual_key:   {vk}")
    print()
    print("  # Agent 설정 예")
    if cfg["anthropic_base_url"]:
        print(f'  export ANTHROPIC_BASE_URL="{cfg["anthropic_base_url"]}"')
    print(f"  export VIRTUAL_KEY='{vk}'")
    print()
    print("  # 재발급")
    print(f"  python3 update_apiKey.py {agent_email} --password '{password}'")
    print()

    if args.out:
        out = Path(args.out).expanduser()
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(vk + "\n")
        out.chmod(0o600)
        ok(f"키를 저장했습니다: {out} (mode 0600)")


if __name__ == "__main__":
    main()

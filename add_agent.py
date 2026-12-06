#!/usr/bin/env python3
"""Entra-ID 없는 Agent를 Cognito에 수동 등록하고 Virtual Key(VK)를 발급합니다.

사용:
  python3 add_agent.py <agent-name> --group <dept> --team <team>
  python3 add_agent.py my-bot@agents.local --group AWS --team Agents
  python3 add_agent.py --list-groups

동작:
  - --group(부서)과 --team 은 항상 필수. Cognito 그룹 = Claude_<group>_<team>
  - 신규: Cognito 사용자 생성 → 그룹 배정 → 영구 비밀번호 설정 → VK 발급
  - 기존 + 같은 그룹: VK만 재발급
  - 기존 + 다른 그룹: 기존 Claude_* 팀 그룹 제거 후 새 그룹으로 갱신 → VK 발급

이름에 @ 가 없으면 {name}@agents.local 이메일을 씁니다.
설정: 같은 폴더의 config.json (또는 GATEWAY_CONFIG)
"""

from __future__ import annotations

import argparse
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
TAG = "add_agent"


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
    admin_group = os.environ.get("ADMIN_GROUP") or get("admin_group", default="ClaudeAdmin")

    if not issuer and pool:
        issuer = f"https://cognito-idp.{region}.amazonaws.com/{pool}"

    missing = [
        n
        for n, v in (
            ("USER_POOL_ID", pool),
            ("OIDC_CLIENT_ID", client),
            ("ADMIN_API_URL", admin_api),
        )
        if not v
    ]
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
        "admin_group": admin_group,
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


def normalize_segment(value: str, label: str) -> str:
    """부서/팀 세그먼트 정규화. underscore 금지(하이픈 사용)."""
    name = value.strip()
    if not name:
        die(f"{label} 이(가) 비어 있습니다")
    if "_" in name:
        die(
            f"{label} 에 underscore(_) 를 쓸 수 없습니다. 하이픈(-)을 쓰세요.\n"
            f"  예: --group AI-Center --team Backend  → Claude_AI-Center_Backend"
        )
    return name


def build_team_group(group: str, team: str, prefix: str, admin_group: str) -> str:
    """Claude_<group>_<team> Cognito 팀 그룹명 생성."""
    dept = normalize_segment(group, "--group(부서)")
    team_name = normalize_segment(team, "--team")
    cognito_group = f"{prefix}{dept}_{team_name}"
    if cognito_group == admin_group:
        die(f"{admin_group} 은 팀 그룹이 아닙니다")
    return cognito_group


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
    except FileNotFoundError:
        die("aws CLI 가 필요합니다")
    except subprocess.CalledProcessError:
        return False


def list_pool_groups(pool: str, region: str) -> list[str]:
    data = aws_json(["list-groups", "--user-pool-id", pool], region)
    return [g["GroupName"] for g in data.get("Groups") or [] if g.get("GroupName")]


def ensure_group(pool: str, group: str, agent_local: str, region: str) -> None:
    if aws_ok(["get-group", "--user-pool-id", pool, "--group-name", group], region):
        log(f"팀 그룹 존재: {group}")
        return
    log(f"팀 그룹 생성: {group}")
    aws_json(
        [
            "create-group",
            "--user-pool-id", pool,
            "--group-name", group,
            "--description", f"LLM Gateway agent team ({agent_local})",
        ],
        region,
    )
    ok(f"그룹 생성 완료: {group}")


def user_groups(pool: str, email: str, region: str) -> list[str]:
    data = aws_json(
        ["admin-list-groups-for-user", "--user-pool-id", pool, "--username", email],
        region,
    )
    return [g["GroupName"] for g in data.get("Groups") or [] if g.get("GroupName")]


def create_user(pool: str, email: str, local: str, password: str, region: str) -> None:
    log("Cognito agent 사용자 생성 중...")
    aws_json(
        [
            "admin-create-user",
            "--user-pool-id", pool,
            "--username", email,
            "--user-attributes",
            f"Name=email,Value={email}",
            "Name=email_verified,Value=true",
            f"Name=name,Value={local}",
            "--temporary-password", password,
            "--message-action", "SUPPRESS",
        ],
        region,
    )
    log("영구 비밀번호 설정...")
    set_permanent_password(pool, email, password, region)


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


def add_to_group(pool: str, email: str, group: str, region: str) -> None:
    aws_json(
        [
            "admin-add-user-to-group",
            "--user-pool-id", pool,
            "--username", email,
            "--group-name", group,
        ],
        region,
    )


def remove_from_group(pool: str, email: str, group: str, region: str) -> None:
    aws_json(
        [
            "admin-remove-user-from-group",
            "--user-pool-id", pool,
            "--username", email,
            "--group-name", group,
        ],
        region,
    )


def get_user_status(pool: str, email: str, region: str) -> str:
    data = aws_json(
        ["admin-get-user", "--user-pool-id", pool, "--username", email],
        region,
    )
    return str(data.get("UserStatus") or "")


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


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description="Entra-ID 없는 Agent를 Cognito에 등록하고 Virtual Key를 발급합니다.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    p.add_argument(
        "agent",
        nargs="?",
        default="",
        help="agent 이름 또는 email (예: hr-bot, hr-bot@agents.local)",
    )
    p.add_argument(
        "--group",
        default="",
        help="부서명 (필수). Cognito 그룹 = Claude_<group>_<team>",
    )
    p.add_argument(
        "--team",
        default="",
        help="팀명 (필수). Cognito 그룹 = Claude_<group>_<team>",
    )
    p.add_argument("--password", default="", help="사용할 Cognito 영구 비밀번호")
    p.add_argument("--out", default="", help="발급된 VK를 저장할 파일 경로 (mode 0600)")
    p.add_argument(
        "--list-groups",
        action="store_true",
        help="User Pool의 Cognito 그룹 목록 출력",
    )
    return p.parse_args()


def main() -> None:
    args = parse_args()
    cfg = load_config()
    os.environ.setdefault("AWS_REGION", cfg["region"])
    os.environ.setdefault("AWS_DEFAULT_REGION", cfg["region"])

    pool = cfg["user_pool_id"]
    region = cfg["region"]
    prefix = cfg["oidc_group_prefix"]
    admin_group = cfg["admin_group"]

    if args.list_groups:
        log(f"User Pool: {pool} ({region})")
        try:
            groups = list_pool_groups(pool, region)
        except RuntimeError as e:
            die(str(e))
        print("GroupName")
        print("---------")
        for g in groups:
            print(g)
        return

    if not args.agent:
        die("agent 이름이 필요합니다")
    if not args.group or not args.team:
        die(
            "--group 과 --team 은 항상 필요합니다.\n"
            "  예: python3 add_agent.py agentic-work --group AWS --team Agents\n"
            "  → Cognito 그룹 Claude_AWS_Agents"
        )

    agent_email, agent_local = normalize_agent(args.agent)
    team_group = build_team_group(args.group, args.team, prefix, admin_group)

    log(f"config={cfg['config_path']}")
    log(f"region={region} pool={pool}")
    log(f"agent={agent_email} group={args.group} team={args.team} cognito_group={team_group}")

    try:
        ensure_group(pool, team_group, agent_local, region)
    except RuntimeError as e:
        die(str(e))

    user_exists = aws_ok(
        ["admin-get-user", "--user-pool-id", pool, "--username", agent_email],
        region,
    )

    action = "create"
    current_groups: list[str] = []
    if user_exists:
        try:
            current_groups = user_groups(pool, agent_email, region)
        except RuntimeError as e:
            die(str(e))
        if team_group in current_groups:
            action = "token_only"
            log("기존 agent + 동일 그룹 — VK만 발급합니다")
        else:
            action = "update_group"
            log("기존 agent + 다른 그룹 — 그룹 갱신 후 VK 발급합니다")
            log(f"현재 그룹: {' '.join(current_groups) if current_groups else '(none)'}")

    password = args.password

    try:
        if action == "create":
            if not password:
                password = gen_password()
            create_user(pool, agent_email, agent_local, password, region)
            log(f"팀 그룹 배정: {team_group}")
            add_to_group(pool, agent_email, team_group, region)
            ok("agent 생성 완료")
        elif action == "update_group":
            for g in current_groups:
                if g == admin_group:
                    continue
                if g.startswith(prefix) and g != team_group:
                    log(f"기존 팀 그룹 제거: {g}")
                    remove_from_group(pool, agent_email, g, region)
            log(f"팀 그룹 배정: {team_group}")
            add_to_group(pool, agent_email, team_group, region)
            ok("그룹 갱신 완료")

        if not password:
            password = gen_password()
            log("VK 발급용 영구 비밀번호를 재설정합니다")
            set_permanent_password(pool, agent_email, password, region)

        status = get_user_status(pool, agent_email, region)
        groups = user_groups(pool, agent_email, region)
    except RuntimeError as e:
        die(str(e))

    groups_s = " ".join(groups) if groups else "(none)"
    log(f"UserStatus={status} cognito_groups={groups_s}")

    log("USER_PASSWORD_AUTH 로 id_token 요청...")
    try:
        id_token = obtain_id_token(cfg["oidc_client_id"], agent_email, password, region)
    except RuntimeError as e:
        die(f"initiate-auth 실패 (비밀번호/클라이언트 설정 확인)\n{e}")

    log(f"POST {cfg['admin_api_url']}/v1/auth/exchange")
    vk = exchange_vk(cfg["admin_api_url"], id_token)

    ok("Virtual Key 발급 완료 (1인 1키 — 이전 ACTIVE 키는 만료될 수 있음)")
    print()
    print(f"  action:        {action}")
    print(f"  agent:         {agent_email}")
    print(f"  group:         {args.group}")
    print(f"  team:          {args.team}")
    print(f"  cognito_group: {team_group}")
    print(f"  password:      {password}")
    print(f"  virtual_key:   {vk}")
    print()
    print("  # Agent 설정 예")
    if cfg["anthropic_base_url"]:
        print(f'  export ANTHROPIC_BASE_URL="{cfg["anthropic_base_url"]}"')
    print(f"  export VIRTUAL_KEY='{vk}'")
    print()
    print("  # 재발급 (VK만)")
    print(f"  python3 update_apiKey.py {agent_email} --password '{password}'")
    print("  # 그룹까지 다시 맞추려면")
    print(
        f"  python3 add_agent.py {agent_email} --group {args.group} --team {args.team}"
    )
    print()
    print("  DB 반영: exchange 시 자동. 팀 예산 미설정이면 API 429 — Admin UI Budgets 에서 활성화")
    print()

    if args.out:
        out = Path(args.out).expanduser()
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(vk + "\n")
        out.chmod(0o600)
        ok(f"키를 저장했습니다: {out}")


if __name__ == "__main__":
    main()

#!/usr/bin/env python3
"""Admin API로 모델 alias 를 등록·조회·활성/비활성합니다.

Admin UI Models → Create Model 과 동일한 POST /admin/models 입니다.

사용:
  python3 add_model.py --list
  python3 add_model.py --list --email admin@example.com --password '…'
  python3 add_model.py claude-sonnet-4-6 \\
    --preset bedrock \\
    --provider-model-id global.anthropic.claude-sonnet-4-6 \\
    --input-price 0.003 --output-price 0.015 \\
    --email admin@example.com --password '…'
  python3 add_model.py gpt-6-astra \\
    --preset bedrock-runtime-openai \\
    --provider-model-id us.openai.gpt-6-astra \\
    --endpoint-url https://bedrock-runtime.us-east-2.amazonaws.com/openai \\
    --input-price 0.002 --output-price 0.008 \\
    --email admin@example.com --token-file ~/.gateway-cli/oidc-tokens.json
  python3 add_model.py claude-sonnet-4-6 --activate --email … --password …
  python3 add_model.py claude-sonnet-4-6 --deactivate --email … --password …

--preset (provider + api_format 기본값):
  bedrock                 → BEDROCK + BEDROCK_NATIVE
  bedrock-runtime-openai  → BEDROCK_RUNTIME_OPENAI + OPENAI_RESPONSES
  mantle-openai           → BEDROCK_MANTLE_OPENAI + OPENAI_RESPONSES
  mantle-anthropic        → BEDROCK_MANTLE + ANTHROPIC_MESSAGES
  openmodel               → OPENMODEL + OPENAI_COMPATIBLE

인증: ClaudeAdmin 역할 사용자의 Cognito id_token (Admin UI와 동일).
  1) --password / COGNITO_PASSWORD → USER_PASSWORD_AUTH
  2) --token-file 또는 config gateway_cli_tokens / ~/.gateway-cli/oidc-tokens.json

설정: 같은 폴더의 config.json (또는 GATEWAY_CONFIG)
Bedrock 신모델은 IAM bedrock_allowed_model_arns 도 필요할 수 있습니다 (README 참고).
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent
TAG = "add_model"

PRESETS: dict[str, tuple[str, str]] = {
    "bedrock": ("BEDROCK", "BEDROCK_NATIVE"),
    "bedrock-runtime-openai": ("BEDROCK_RUNTIME_OPENAI", "OPENAI_RESPONSES"),
    "runtime-openai": ("BEDROCK_RUNTIME_OPENAI", "OPENAI_RESPONSES"),
    "gpt-runtime": ("BEDROCK_RUNTIME_OPENAI", "OPENAI_RESPONSES"),
    "mantle-openai": ("BEDROCK_MANTLE_OPENAI", "OPENAI_RESPONSES"),
    "codex": ("BEDROCK_MANTLE_OPENAI", "OPENAI_RESPONSES"),
    "mantle-anthropic": ("BEDROCK_MANTLE", "ANTHROPIC_MESSAGES"),
    "mantle": ("BEDROCK_MANTLE", "ANTHROPIC_MESSAGES"),
    "openmodel": ("OPENMODEL", "OPENAI_COMPATIBLE"),
}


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
    client = os.environ.get("OIDC_CLIENT_ID") or get("oidc_client_id", "client_id")
    admin_api = os.environ.get("ADMIN_API_URL") or get("admin_api_url")
    base_url = os.environ.get("ANTHROPIC_BASE_URL") or get("anthropic_base_url", "gateway_url")
    tokens = os.environ.get("GATEWAY_CLI_TOKENS") or get(
        "gateway_cli_tokens", default="~/.gateway-cli/oidc-tokens.json"
    )

    if not client or not admin_api:
        die(f"oidc_client_id / admin_api_url 이 비어 있습니다. config.json 을 확인하세요: {path}")

    return {
        "config_path": str(path),
        "region": region,
        "oidc_client_id": client,
        "admin_api_url": admin_api.rstrip("/"),
        "anthropic_base_url": base_url.rstrip("/") if base_url else "",
        "gateway_cli_tokens": str(Path(tokens).expanduser()),
    }


def aws_json(args: list[str], region: str) -> dict:
    cmd = ["aws", "cognito-idp", *args, "--region", region, "--output", "json"]
    try:
        out = subprocess.check_output(cmd, text=True, stderr=subprocess.STDOUT)
    except FileNotFoundError:
        die("aws CLI 가 필요합니다")
    except subprocess.CalledProcessError as e:
        raise RuntimeError(e.output.strip() or str(e)) from e
    return json.loads(out) if out.strip() else {}


def obtain_id_token_password(client_id: str, email: str, password: str, region: str) -> str:
    log(f"USER_PASSWORD_AUTH 로 id_token 요청 ({email})...")
    try:
        data = aws_json(
            [
                "initiate-auth",
                "--auth-flow",
                "USER_PASSWORD_AUTH",
                "--client-id",
                client_id,
                "--auth-parameters",
                f"USERNAME={email},PASSWORD={password}",
            ],
            region,
        )
    except RuntimeError as e:
        die(f"initiate-auth 실패\n{e}")
    if data.get("ChallengeName"):
        die(
            f"추가 챌린지가 필요합니다: ChallengeName={data.get('ChallengeName')}\n"
            "  gateway-cli login 또는 Admin UI 로그인으로 비밀번호를 확정하세요."
        )
    token = (data.get("AuthenticationResult") or {}).get("IdToken")
    if not token:
        die("AuthenticationResult.IdToken 이 없습니다")
    return str(token)


def decode_jwt_claims(token: str) -> dict:
    payload = token.split(".")[1]
    payload += "=" * ((4 - len(payload) % 4) % 4)
    return json.loads(base64.urlsafe_b64decode(payload))


def obtain_id_token_file(path: Path, email: str | None = None) -> str:
    if not path.is_file():
        raise FileNotFoundError(str(path))
    log(f"토큰 파일에서 id_token 확인: {path}")
    data = json.loads(path.read_text())
    tok = data.get("id_token") or data.get("IdToken")
    if not tok:
        raise ValueError("id_token 없음")
    claims = decode_jwt_claims(str(tok))
    if email and claims.get("email") != email:
        raise ValueError(f"email mismatch: token={claims.get('email')!r} want={email!r}")
    exp = int(claims.get("exp") or 0)
    if exp < int(time.time()) + 30:
        raise ValueError("id_token expired")
    return str(tok)


def resolve_id_token(cfg: dict[str, str], args: argparse.Namespace) -> str:
    email = (args.email or os.environ.get("ADMIN_EMAIL") or "").strip()
    password = (args.password or os.environ.get("COGNITO_PASSWORD") or "").strip()
    token_file = (args.token_file or "").strip()

    if password:
        if not email:
            die("비밀번호 인증에는 --email 이 필요합니다")
        return obtain_id_token_password(cfg["oidc_client_id"], email, password, cfg["region"])

    candidates: list[Path] = []
    if token_file:
        candidates.append(Path(token_file).expanduser())
    if cfg.get("gateway_cli_tokens"):
        candidates.append(Path(cfg["gateway_cli_tokens"]))

    last_err = ""
    for path in candidates:
        try:
            tok = obtain_id_token_file(path, email or None)
            ok(f"캐시된 id_token 사용 ({path})")
            return tok
        except FileNotFoundError:
            continue
        except Exception as e:  # noqa: BLE001
            last_err = str(e)
            continue

    die(
        "비밀번호·유효한 id_token 이 없습니다.\n"
        f"  python3 add_model.py … --email admin@… --password '…'\n"
        f"  gateway-cli login 후 python3 add_model.py … --email admin@…\n"
        + (f"  ({last_err})" if last_err else "")
    )
    raise AssertionError("unreachable")


def http_json(
    method: str,
    url: str,
    bearer: str,
    body: dict | None = None,
) -> tuple[int, dict | list | str]:
    data = None if body is None else json.dumps(body, ensure_ascii=False).encode()
    req = urllib.request.Request(
        url,
        data=data,
        method=method,
        headers={
            "Authorization": f"Bearer {bearer}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            code = resp.getcode() or 200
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


def apply_preset(name: str, provider: str, api_format: str) -> tuple[str, str]:
    key = name.strip().lower()
    if key not in PRESETS:
        die(
            f"알 수 없는 --preset: {name}\n"
            "허용: bedrock | bedrock-runtime-openai | mantle-openai | mantle-anthropic | openmodel"
        )
    p, f = PRESETS[key]
    return provider or p, api_format or f


def cmd_list(admin_api: str, bearer: str) -> None:
    url = f"{admin_api}/admin/models"
    log(f"GET {url}")
    code, data = http_json("GET", url, bearer)
    if code != 200:
        die(f"목록 조회 실패 HTTP {code}\n{data}")
    items = (data or {}).get("items") if isinstance(data, dict) else []
    items = items or []
    print(f"{'ALIAS':<36} {'STATUS':<10} {'PROVIDER':<24} PROVIDER_MODEL_ID")
    print("-" * 110)
    for m in sorted(items, key=lambda x: x.get("alias") or ""):
        print(
            f"{(m.get('alias') or ''):<36} "
            f"{(m.get('status') or ''):<10} "
            f"{(m.get('provider') or ''):<24} "
            f"{m.get('provider_model_id') or ''}"
        )
    print(f"\n총 {len(items)}개")


def cmd_status(admin_api: str, bearer: str, alias: str, active: bool) -> None:
    url = f"{admin_api}/admin/models/{alias}/status"
    log(f"PATCH {url} active={active}")
    code, data = http_json("PATCH", url, bearer, {"active": active})
    if code != 200:
        die(f"상태 변경 실패 HTTP {code}\n{data}")
    ok(f"alias={alias} status 업데이트 완료")
    if isinstance(data, dict):
        print(f"  status:   {data.get('status')}")
        print(f"  provider: {data.get('provider')}")


def cmd_create(admin_api: str, bearer: str, args: argparse.Namespace, cfg: dict[str, str]) -> None:
    provider = (args.provider or "").strip()
    api_format = (args.api_format or "").strip()
    if args.preset:
        provider, api_format = apply_preset(args.preset, provider, api_format)

    provider_model_id = (args.provider_model_id or "").strip()
    if not provider or not api_format or not provider_model_id:
        die(
            "생성 시 --provider, --api-format, --provider-model-id 가 필요합니다 "
            "(--preset 으로 provider/api_format 생략 가능)"
        )
    if args.input_price is None or args.output_price is None:
        die("생성 시 --input-price, --output-price 가 필요합니다 (USD / 1K tokens)")
    endpoint = (args.endpoint_url or "").strip()
    if provider == "BEDROCK_RUNTIME_OPENAI" and not endpoint:
        die(
            "BEDROCK_RUNTIME_OPENAI 는 --endpoint-url 이 필요합니다 "
            "(예: https://bedrock-runtime.us-east-2.amazonaws.com)"
        )

    body: dict = {
        "alias": args.alias.strip(),
        "provider": provider,
        "provider_model_id": provider_model_id,
        "api_format": api_format,
        "input_price_per_1k_tokens": str(args.input_price),
        "output_price_per_1k_tokens": str(args.output_price),
        "cache_creation_5m_price_per_1k_tokens": str(args.cache_5m_price),
        "cache_creation_1h_price_per_1k_tokens": str(args.cache_1h_price),
        "cache_read_price_per_1k_tokens": str(args.cache_read_price),
        "apply_to_siblings": bool(args.apply_to_siblings),
    }
    for key, val in (
        ("endpoint_url", endpoint),
        ("display_name", (args.display_name or "").strip()),
        ("description", (args.description or "").strip()),
        ("account_name", (args.account_name or "").strip()),
    ):
        if val:
            body[key] = val

    url = f"{admin_api}/admin/models"
    log(f"POST {url}")
    log(f"alias={body['alias']} provider={provider} api_format={api_format}")
    code, data = http_json("POST", url, bearer, body)
    if code not in (200, 201):
        die(f"모델 생성 실패 HTTP {code}\n{data}")

    ok(f"모델 등록 완료 (HTTP {code})")
    if isinstance(data, dict):
        print(f"  alias:             {data.get('alias')}")
        print(f"  status:            {data.get('status')}")
        print(f"  provider:          {data.get('provider')}")
        print(f"  provider_model_id: {data.get('provider_model_id')}")
        print(f"  api_format:        {data.get('api_format')}")
        print(f"  display_name:      {data.get('display_name')}")
        pricing = data.get("pricing") or data.get("current_pricing") or {}
        if isinstance(pricing, dict) and pricing:
            print(f"  input/1k:          {pricing.get('input_price_per_1k_tokens')}")
            print(f"  output/1k:         {pricing.get('output_price_per_1k_tokens')}")

    print()
    print("  # 확인")
    base = cfg.get("anthropic_base_url") or "$ANTHROPIC_BASE_URL"
    print(f'  curl -sS "{base}/v1/models" -H "Authorization: Bearer $VIRTUAL_KEY" | head')
    email = (args.email or "").strip()
    list_cmd = "python3 add_model.py --list"
    if email:
        list_cmd += f" --email {email}"
    print(f"  {list_cmd}")
    print()
    print("  # 팀 whitelist를 쓰는 경우 Admin UI → Models → Team Model Permission 에도 alias를 추가하세요.")
    print("  # Bedrock 신모델이면 Terraform bedrock_allowed_model_arns 도 확인하세요.")


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Admin API 모델 alias 등록·조회·활성/비활성",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    parser.add_argument("alias", nargs="?", help="모델 alias (생성/활성/비활성 시)")
    parser.add_argument("--list", action="store_true", help="등록된 모델 목록")
    parser.add_argument("--activate", action="store_true", help="alias 활성화")
    parser.add_argument("--deactivate", action="store_true", help="alias 비활성화")
    parser.add_argument("--preset", default="", help="provider/api_format 프리셋")
    parser.add_argument("--provider", default="", help="예: BEDROCK")
    parser.add_argument("--provider-model-id", "--model-id", dest="provider_model_id", default="")
    parser.add_argument("--api-format", default="")
    parser.add_argument("--endpoint-url", "--endpoint", dest="endpoint_url", default="")
    parser.add_argument("--display-name", default="")
    parser.add_argument("--description", "--desc", dest="description", default="")
    parser.add_argument("--input-price", type=str, default=None)
    parser.add_argument("--output-price", type=str, default=None)
    parser.add_argument("--cache-5m-price", default="0")
    parser.add_argument("--cache-1h-price", default="0")
    parser.add_argument("--cache-read-price", default="0")
    parser.add_argument("--account-name", default="")
    parser.add_argument("--apply-to-siblings", action="store_true")
    parser.add_argument("--email", default=os.environ.get("ADMIN_EMAIL", ""))
    parser.add_argument("--password", default=os.environ.get("COGNITO_PASSWORD", ""))
    parser.add_argument("--token-file", default="")
    args = parser.parse_args()

    if args.activate and args.deactivate:
        die("--activate 와 --deactivate 는 함께 쓸 수 없습니다")

    cfg = load_config()
    os.environ.setdefault("AWS_REGION", cfg["region"])
    os.environ.setdefault("AWS_DEFAULT_REGION", cfg["region"])

    email = (args.email or "").strip()
    if email and "@" not in email:
        die(f"이메일 형식이 아닙니다: {email}")

    log(f"config={cfg['config_path']}")
    log(f"admin_api={cfg['admin_api_url']}")
    if email:
        log(f"admin_email={email}")

    bearer = resolve_id_token(cfg, args)
    admin_api = cfg["admin_api_url"]

    if args.list:
        cmd_list(admin_api, bearer)
        return

    if not args.alias:
        die("alias 가 필요합니다 (또는 --list)")

    if args.activate or args.deactivate:
        cmd_status(admin_api, bearer, args.alias.strip(), active=bool(args.activate))
        return

    cmd_create(admin_api, bearer, args, cfg)


if __name__ == "__main__":
    main()

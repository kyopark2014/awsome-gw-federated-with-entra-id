#!/usr/bin/env python3
"""이메일로 사용자를 해당 팀의 팀 리더(TEAM_LEADER)로 지정합니다.

사용:
  python3 add_teamleader.py user@company.com
  python3 add_teamleader.py user@company.com --dry-run
  python3 add_teamleader.py user@company.com --token-file /path/to/id_token.txt
  python3 add_teamleader.py user@company.com --use-chrome-cookie   # macOS + Chrome admin UI 세션

인증 (admin-api 는 admin-ui app client 토큰만 받습니다):
  1) --token / --token-file / ADMIN_BEARER
  2) --use-chrome-cookie  → Chrome 의 admin.my-agentic-ai.click admin_jwt
     (macOS: Keychain + openssl, pip 패키지 불필요)
  3) gateway-cli oidc-tokens.json (만료 시 refresh)
     ※ gateway-cli client 토큰이면 admin-ui client 가 아니므로 Chrome admin_jwt 로
        자동 fallback 합니다. Admin UI 에 로그인해 두세요.

Admin API:
  GET  /admin/me
  GET  /admin/users?email=<email>
  PUT  /admin/teams/{team_id}/leader  {"user_id": "..."}

설정: 같은 폴더의 config.json (또는 GATEWAY_CONFIG)
  - admin_api_url, oidc_issuer_url
  - admin_ui_client_id  (필수에 가깝음 — admin-api OIDC_ADMIN_UI_CLIENT_ID 와 동일)
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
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
    pool = os.environ.get("USER_POOL_ID") or get("user_pool_id")
    client = os.environ.get("OIDC_CLIENT_ID") or get("oidc_client_id", "client_id")
    admin_ui_client = (
        os.environ.get("OIDC_ADMIN_UI_CLIENT_ID")
        or os.environ.get("ADMIN_UI_CLIENT_ID")
        or get("admin_ui_client_id", "oidc_admin_ui_client_id")
    )
    issuer = os.environ.get("OIDC_ISSUER_URL") or get("oidc_issuer_url", "issuer_url")
    admin_api = os.environ.get("ADMIN_API_URL") or get("admin_api_url")
    tokens = os.environ.get("GATEWAY_CLI_TOKENS") or get("gateway_cli_tokens", default="")

    if not issuer and pool:
        issuer = f"https://cognito-idp.{region}.amazonaws.com/{pool}"

    missing = [n for n, v in (("ADMIN_API_URL", admin_api),) if not v]
    if missing:
        die(f"{', '.join(missing)} 가 비어 있습니다. config.json 을 확인하세요: {path}")

    return {
        "config_path": str(path),
        "region": region,
        "user_pool_id": pool or "",
        "oidc_client_id": client or "",
        "admin_ui_client_id": admin_ui_client or "",
        "oidc_issuer_url": issuer.rstrip("/") if issuer else "",
        "admin_api_url": admin_api.rstrip("/"),
        "gateway_cli_tokens": str(Path(tokens).expanduser()) if tokens else "",
    }


def decode_jwt_payload(token: str) -> dict:
    try:
        # Strip accidental binary prefix before JWT
        idx = token.find("eyJ")
        if idx > 0:
            token = token[idx:]
        payload = token.split(".")[1]
        payload += "=" * ((4 - len(payload) % 4) % 4)
        return json.loads(base64.urlsafe_b64decode(payload))
    except Exception:
        return {}


def jwt_exp(token: str) -> int:
    return int(decode_jwt_payload(token).get("exp") or 0)


def token_client_id(claims: dict) -> str:
    """id_token 은 aud, Cognito access_token 은 client_id."""
    aud = claims.get("aud")
    if isinstance(aud, list):
        for a in aud:
            if a:
                return str(a)
        return ""
    if isinstance(aud, str) and aud:
        return aud
    return str(claims.get("client_id") or "")


def normalize_jwt(raw: str) -> str:
    tok = (raw or "").strip().strip('"').strip("'")
    idx = tok.find("eyJ")
    if idx > 0:
        tok = tok[idx:]
    if tok.count(".") != 2:
        die("JWT 형식이 아닙니다 (header.payload.signature 이어야 함)")
    return tok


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


def gateway_cli_token_candidates(cfg: dict[str, str]) -> list[Path]:
    """gateway-cli v2 실제 경로 → legacy ~/.gateway-cli → config 순."""
    home = Path.home()
    out: list[Path] = []
    seen: set[str] = set()

    def add(p: Path | str | None) -> None:
        if not p:
            return
        path = Path(p).expanduser()
        key = str(path)
        if key in seen:
            return
        seen.add(key)
        out.append(path)

    add(os.environ.get("GATEWAY_CLI_OIDC_CACHE"))
    add(cfg.get("gateway_cli_tokens"))
    # platform-native (gateway-cli-v2)
    add(home / "Library/Application Support/gateway-cli/oidc-tokens.json")  # macOS
    xdg = os.environ.get("XDG_DATA_HOME")
    if xdg:
        add(Path(xdg) / "gateway-cli" / "oidc-tokens.json")
    add(home / ".local/share/gateway-cli/oidc-tokens.json")  # Linux
    local_app = os.environ.get("LOCALAPPDATA")
    if local_app:
        add(Path(local_app) / "gateway-cli" / "oidc-tokens.json")  # Windows
    add(home / ".gateway-cli" / "oidc-tokens.json")  # legacy
    return out


def refresh_gateway_tokens(path: Path, data: dict, cfg: dict[str, str]) -> dict:
    refresh = data.get("refresh_token") or ""
    if not refresh:
        die(
            "id_token 이 만료됐고 refresh_token 이 없습니다.\n"
            "  Admin UI 로그인 후 --use-chrome-cookie 를 쓰거나, gateway-cli login 후 다시 시도하세요."
        )

    client_id = data.get("client_id") or cfg.get("oidc_client_id") or ""
    issuer = data.get("issuer_url") or cfg.get("oidc_issuer_url") or ""
    if not issuer:
        die("issuer_url 이 없습니다. config.json 의 oidc_issuer_url 을 확인하세요.")
    if not client_id:
        die("client_id 가 없습니다. 토큰 파일 또는 config.json 을 확인하세요.")

    log("토큰 갱신 (refresh_token)...")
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
            die("세션이 만료됐습니다. Admin UI 또는 gateway-cli 로 다시 로그인하세요.")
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
        die("갱신 응답에 id_token 이 없습니다. 다시 로그인하세요.")
    save_token_file(path, data)
    ok("토큰 갱신 완료")
    return data


def load_token_from_file(path: Path, cfg: dict[str, str]) -> str:
    if not path.is_file():
        die(f"토큰 파일이 없습니다: {path}")

    text = path.read_text().strip()
    # raw JWT file
    if text.startswith("eyJ") or "eyJ" in text[:20]:
        return normalize_jwt(text)

    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        return normalize_jwt(text)

    id_token = data.get("id_token") or data.get("IdToken") or ""
    if not id_token:
        die(f"id_token 이 없습니다: {path}")

    exp = jwt_exp(id_token)
    expires_at = float(data.get("expires_at") or exp or 0)
    if time.time() + 60 >= expires_at or (exp and time.time() + 60 >= exp):
        if data.get("refresh_token"):
            data = refresh_gateway_tokens(path, data, cfg)
            id_token = data.get("id_token") or ""
        else:
            die(f"토큰이 만료됐습니다: {path}")

    return normalize_jwt(id_token)


def _aes128_cbc_decrypt(key: bytes, ciphertext: bytes) -> bytes:
    """AES-128-CBC decrypt. Prefer cryptography, else macOS/openssl (no pip deps)."""
    iv = b" " * 16
    try:
        from cryptography.hazmat.backends import default_backend
        from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

        cipher = Cipher(algorithms.AES(key), modes.CBC(iv), backend=default_backend())
        decryptor = cipher.decryptor()
        data = decryptor.update(ciphertext) + decryptor.finalize()
        pad = data[-1]
        if isinstance(pad, int) and 1 <= pad <= 16:
            data = data[:-pad]
        return data
    except ImportError:
        pass

    # stdlib + openssl (preinstalled on macOS/Linux)
    proc = subprocess.run(
        [
            "openssl",
            "enc",
            "-aes-128-cbc",
            "-d",
            "-K",
            key.hex(),
            "-iv",
            iv.hex(),
        ],
        input=ciphertext,
        capture_output=True,
        check=False,
    )
    if proc.returncode != 0:
        detail = (proc.stderr or b"").decode("utf-8", errors="replace").strip()
        raise RuntimeError(detail or f"openssl exit {proc.returncode}")
    return proc.stdout


def read_chrome_admin_jwt(host_substr: str = "admin.my-agentic-ai.click") -> str:
    """macOS Chrome 쿠키 DB에서 admin_jwt 를 읽는다 (Safe Storage + AES-CBC).

    외부 pip 패키지 없이 동작한다 (hashlib + security + openssl).
    """
    if sys.platform != "darwin":
        die("--use-chrome-cookie 는 현재 macOS 만 지원합니다.")

    try:
        password = subprocess.check_output(
            [
                "security",
                "find-generic-password",
                "-w",
                "-s",
                "Chrome Safe Storage",
                "-a",
                "Chrome",
            ],
            stderr=subprocess.DEVNULL,
        ).strip()
    except subprocess.CalledProcessError as e:
        die(f"Chrome Safe Storage 키를 읽지 못했습니다: {e}")

    key = hashlib.pbkdf2_hmac("sha1", password, b"saltysalt", 1003, dklen=16)

    def decrypt(enc: bytes) -> str:
        if enc[:3] in (b"v10", b"v11"):
            enc = enc[3:]
        data = _aes128_cbc_decrypt(key, enc)
        return data.decode("utf-8", errors="replace")

    profiles = [
        Path.home() / "Library/Application Support/Google/Chrome/Default/Cookies",
        Path.home() / "Library/Application Support/Google/Chrome/Profile 1/Cookies",
    ]
    found: list[str] = []
    for db in profiles:
        if not db.is_file():
            continue
        tmp = tempfile.mktemp(suffix=".db")
        try:
            shutil.copy2(db, tmp)
            con = sqlite3.connect(tmp)
            cur = con.cursor()
            cur.execute(
                """
                SELECT host_key, name, value, encrypted_value
                FROM cookies
                WHERE name = 'admin_jwt' AND host_key LIKE ?
                """,
                (f"%{host_substr}%",),
            )
            for _host, _name, value, enc in cur.fetchall():
                val = value or ""
                if not val and enc:
                    try:
                        val = decrypt(enc)
                    except Exception as e:
                        warn(f"cookie decrypt 실패: {e}")
                        continue
                if val:
                    try:
                        found.append(normalize_jwt(val))
                    except SystemExit:
                        warn("cookie 값이 JWT 가 아닙니다 — skip")
            con.close()
        finally:
            try:
                os.unlink(tmp)
            except OSError:
                pass

    if not found:
        die(
            f"Chrome 에서 {host_substr} admin_jwt 를 찾지 못했습니다.\n"
            "  https://admin.my-agentic-ai.click 에 Admin 으로 로그인한 뒤 다시 실행하세요.\n"
            "  또는 ADMIN_BEARER / --token-file 로 admin-ui id_token 을 넘기세요."
        )

    # Prefer non-expired
    now = time.time()
    for tok in found:
        if jwt_exp(tok) > now + 30:
            return tok
    return found[0]


def describe_session(token: str, cfg: dict[str, str]) -> dict:
    claims = decode_jwt_payload(token)
    email = claims.get("email") or "(unknown)"
    groups = claims.get("cognito:groups") or []
    client = token_client_id(claims)
    exp_left = jwt_exp(token) - int(time.time())
    log(f"admin session={email} groups={groups} client={client or '?'} exp_in={exp_left}s")

    expected = cfg.get("admin_ui_client_id") or ""
    if expected and client and client != expected:
        warn(
            f"토큰 client={client} ≠ admin_ui_client_id={expected}\n"
            "  admin-api 는 Admin UI 클라이언트 토큰만 받습니다. 401 이 나면 "
            "--use-chrome-cookie 또는 --token-file 을 쓰세요."
        )
    return claims


def auth_hint(cfg: dict[str, str]) -> str:
    admin_ui = cfg.get("admin_ui_client_id") or "<admin_ui_client_id>"
    return (
        "해결 방법:\n"
        "  1) https://admin.my-agentic-ai.click 에 ClaudeAdmin 으로 로그인\n"
        "  2) python3 add_teamleader.py <email> --use-chrome-cookie\n"
        "  또는 Admin UI id_token 을 넘겨서:\n"
        "     ADMIN_BEARER=<id_token> python3 add_teamleader.py <email>\n"
        f"  (필요 client_id={admin_ui})"
    )


def resolve_bearer(cfg: dict[str, str], args: argparse.Namespace) -> str:
    # 1) explicit bearer
    raw = args.token or os.environ.get("ADMIN_BEARER") or os.environ.get("ID_TOKEN") or ""
    if raw:
        tok = normalize_jwt(raw)
        describe_session(tok, cfg)
        return tok

    # 2) explicit token file
    if args.token_file:
        tok = load_token_from_file(Path(args.token_file).expanduser(), cfg)
        describe_session(tok, cfg)
        return tok

    # 3) Chrome admin_jwt
    if args.use_chrome_cookie:
        log("Chrome admin_jwt 쿠키에서 토큰 로드...")
        tok = read_chrome_admin_jwt()
        describe_session(tok, cfg)
        return tok

    # 4) gateway-cli token cache(s)
    candidates = gateway_cli_token_candidates(cfg)
    path = next((p for p in candidates if p.is_file()), None)
    if path is None:
        die(
            "사용할 토큰이 없습니다.\n"
            + "\n".join(f"  탐색: {p}" for p in candidates[:5])
            + "\n"
            + auth_hint(cfg)
        )

    log(f"token_file={path}")
    tok = load_token_from_file(path, cfg)
    claims = describe_session(tok, cfg)
    expected = cfg.get("admin_ui_client_id") or ""
    client = token_client_id(claims)
    if expected and client and client != expected:
        # Auto-fallback to Chrome when available
        if sys.platform == "darwin" and not args.no_chrome_fallback:
            warn("gateway-cli 토큰은 admin-api 용 client 가 아닙니다. Chrome admin_jwt 로 재시도...")
            try:
                tok = read_chrome_admin_jwt()
                describe_session(tok, cfg)
                return tok
            except SystemExit:
                raise
            except Exception as e:
                warn(f"Chrome fallback 실패: {e}")
        die(
            "gateway-cli 토큰으로는 Admin API 를 호출할 수 없습니다 "
            f"(token client={client}, required={expected}).\n"
            + auth_hint(cfg)
        )
    return tok


def http_json(
    method: str, url: str, bearer: str, body: dict | None = None
) -> tuple[int, dict | list | str]:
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


def verify_admin_session(admin_api: str, bearer: str, cfg: dict[str, str]) -> dict:
    url = f"{admin_api}/admin/me"
    log(f"GET {url}")
    code, body = http_json("GET", url, bearer)
    if code == 401:
        die("인증 실패 (401). Invalid or expired / wrong client token.\n" + auth_hint(cfg))
    if code == 403:
        die(
            "권한 없음 (403). ClaudeAdmin / ADMIN 세션이 필요합니다.\n"
            f"  응답: {body}"
        )
    if code != 200 or not isinstance(body, dict):
        die(f"/admin/me 실패 HTTP {code}\n{body}")
    role = body.get("role")
    email = body.get("email")
    log(f"admin/me ok email={email} role={role}")
    if role not in ("ADMIN", "TEAM_LEADER"):
        # TEAM_LEADER 는 자기 팀만 가능 — API 가 거절할 수 있음. 경고만.
        warn(f"세션 role={role} — 팀 리더 지정은 보통 ADMIN 이 필요합니다.")
    return body


def find_user(admin_api: str, bearer: str, email: str, cfg: dict[str, str]) -> dict:
    q = urllib.parse.urlencode({"email": email, "limit": 1})
    url = f"{admin_api}/admin/users?{q}"
    log(f"GET {url}")
    code, body = http_json("GET", url, bearer)
    if code == 401:
        die("인증 실패 (401).\n" + auth_hint(cfg))
    if code == 403:
        die(
            "권한 없음 (403). ClaudeAdmin / ADMIN 역할로 Admin UI 로그인해야 합니다.\n"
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
    if code == 401:
        die(f"인증 실패 (401)\n{body}")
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
    p.add_argument(
        "--token",
        default="",
        help="Admin UI id_token (또는 ADMIN_BEARER / ID_TOKEN env)",
    )
    p.add_argument(
        "--token-file",
        default="",
        help="id_token 원문 또는 gateway-cli oidc-tokens.json 경로",
    )
    p.add_argument(
        "--use-chrome-cookie",
        action="store_true",
        help="macOS Chrome 의 admin.my-agentic-ai.click admin_jwt 사용",
    )
    p.add_argument(
        "--no-chrome-fallback",
        action="store_true",
        help="gateway-cli 토큰 client 불일치 시 Chrome 자동 재시도 끄기",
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

    if not cfg.get("admin_ui_client_id"):
        warn(
            "config 에 admin_ui_client_id 가 없습니다. "
            "토큰 client 검증을 건너뜁니다 (admin-api OIDC_ADMIN_UI_CLIENT_ID 와 맞추세요)."
        )

    log(f"config={cfg['config_path']}")
    log(f"admin_api={cfg['admin_api_url']}")
    if cfg.get("admin_ui_client_id"):
        log(f"admin_ui_client_id={cfg['admin_ui_client_id']}")
    log(f"target={email}")

    bearer = resolve_bearer(cfg, args)
    verify_admin_session(cfg["admin_api_url"], bearer, cfg)
    user = find_user(cfg["admin_api_url"], bearer, email, cfg)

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
        return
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

#!/usr/bin/env python3
"""Entra group ID → Cognito Claude_* 팀 맵(DynamoDB) 이름을 변경합니다.

Pre Token Lambda 가 읽는 테이블의 cognito_group 을 덮어씁니다.
같은 entra_group_id 는 다음 로그인(캐시 TTL 이후)부터 새 팀으로 reconcile 됩니다.

사용:
  python3 update_group_id.py --list
  python3 update_group_id.py <entra-group-id> <Claude_...>
  python3 update_group_id.py eab8edd1-4406-4647-b0a1-716ebc0623a3 Claude_AI_dev1
  python3 update_group_id.py eab8edd1-… Claude_AI_dev1 --dry-run
  python3 update_group_id.py --table llm-gateway-prod-entra-group-map --list

설정: 같은 폴더의 config.json (또는 GATEWAY_CONFIG)
  - aws_region / region
  - entra_group_map_table  (없으면 ENTRA_GROUP_MAP_TABLE env 또는 --table)
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
TAG = "update_group_id"
META_PREFIX = "__meta__/"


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
    )
    prefix = os.environ.get("OIDC_GROUP_PREFIX") or get("oidc_group_prefix", default="Claude_")

    return {
        "config_path": str(path),
        "region": region,
        "entra_group_map_table": table,
        "oidc_group_prefix": prefix,
    }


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


def normalize_entra_id(raw: str) -> str:
    key = raw.strip().lower()
    if not key:
        die("entra_group_id 가 비어 있습니다")
    if key.startswith(META_PREFIX):
        die(f"예약 키는 수정할 수 없습니다: {key}")
    return key


def validate_cognito_group(name: str, prefix: str) -> str:
    name = name.strip()
    if not name:
        die("cognito_group 이 비어 있습니다")
    if not name.startswith(prefix):
        die(f"cognito_group 은 '{prefix}' 로 시작해야 합니다: {name}")
    tail = name[len(prefix) :]
    if not tail:
        die(f"팀 이름이 비어 있습니다: {name}")
    parts = tail.split("_")
    if len(parts) == 1 and parts[0]:
        return name
    if len(parts) == 2 and parts[0] and parts[1]:
        return name
    die(
        f"팀 그룹 형식이 아닙니다 (Claude_<team> 또는 Claude_<dept>_<team>): {name}\n"
        f"  예: Claude_Development / Claude_AI_dev1 / Claude_unknown_team1"
    )
    raise AssertionError("unreachable")


def get_item(table: str, entra_id: str, region: str) -> str | None:
    try:
        data = aws_json(
            [
                "dynamodb",
                "get-item",
                "--table-name",
                table,
                "--key",
                json.dumps({"entra_group_id": {"S": entra_id}}),
            ],
            region,
        )
    except RuntimeError as e:
        die(f"DynamoDB GetItem 실패\n{e}")
    item = data.get("Item") or {}
    val = ((item.get("cognito_group") or {}).get("S") or "").strip()
    return val or None


def put_item(table: str, entra_id: str, cognito_group: str, region: str) -> None:
    try:
        aws_json(
            [
                "dynamodb",
                "put-item",
                "--table-name",
                table,
                "--item",
                json.dumps(
                    {
                        "entra_group_id": {"S": entra_id},
                        "cognito_group": {"S": cognito_group},
                    }
                ),
            ],
            region,
        )
    except RuntimeError as e:
        die(f"DynamoDB PutItem 실패\n{e}")


def list_items(table: str, region: str) -> list[tuple[str, str]]:
    rows: list[tuple[str, str]] = []
    start_key: dict | None = None
    while True:
        args = [
            "dynamodb",
            "scan",
            "--table-name",
            table,
            "--projection-expression",
            "entra_group_id,cognito_group",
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
            if eid and cg and not eid.startswith(META_PREFIX):
                rows.append((eid, cg))
        start_key = data.get("LastEvaluatedKey")
        if not start_key:
            break
    rows.sort(key=lambda x: (x[1], x[0]))
    return rows


def resolve_table(cfg: dict[str, str], cli_table: str | None) -> str:
    table = (cli_table or cfg.get("entra_group_map_table") or "").strip()
    if table:
        return table
    die(
        "DynamoDB 테이블명이 없습니다.\n"
        "  config.json 에 entra_group_map_table 을 넣거나,\n"
        "  ENTRA_GROUP_MAP_TABLE=… 또는 --table … 을 지정하세요.\n"
        "  예: terraform output -raw cognito_entra_group_map_table_name"
    )
    raise AssertionError("unreachable")


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Entra group ID → Cognito Claude_* DynamoDB 맵 이름 변경",
    )
    parser.add_argument(
        "entra_group_id",
        nargs="?",
        help="Entra 그룹 Object ID (또는 sAMAccountName)",
    )
    parser.add_argument(
        "cognito_group",
        nargs="?",
        help="새 Cognito 팀 그룹명 (Claude_<team> 또는 Claude_<dept>_<team>)",
    )
    parser.add_argument(
        "--list",
        action="store_true",
        help="현재 DynamoDB 맵을 나열하고 종료",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="조회만 하고 PutItem 은 호출하지 않음",
    )
    parser.add_argument(
        "--table",
        default="",
        help="DynamoDB 테이블명 (기본: config / ENTRA_GROUP_MAP_TABLE)",
    )
    parser.add_argument(
        "--create",
        action="store_true",
        help="항목이 없어도 새로 생성 (기본: 기존 항목만 이름 변경)",
    )
    args = parser.parse_args()

    cfg = load_config()
    region = cfg["region"]
    prefix = cfg["oidc_group_prefix"]
    table = resolve_table(cfg, args.table or None)

    os.environ.setdefault("AWS_REGION", region)
    os.environ.setdefault("AWS_DEFAULT_REGION", region)

    log(f"config={cfg['config_path']}")
    log(f"region={region} table={table}")

    if args.list:
        rows = list_items(table, region)
        if not rows:
            warn("맵 항목이 없습니다 (메타 카운터 제외)")
            return
        ok(f"{len(rows)} 개 매핑")
        print()
        width = max(len(e) for e, _ in rows)
        for eid, cg in rows:
            print(f"  {eid.ljust(width)}  →  {cg}")
        print()
        return

    if not args.entra_group_id or not args.cognito_group:
        parser.error("entra_group_id 와 cognito_group 이 필요합니다 (--list 제외)")

    entra_id = normalize_entra_id(args.entra_group_id)
    new_group = validate_cognito_group(args.cognito_group, prefix)

    # GUID 형태면 안내만 (강제하지 않음 — sAMAccountName 도 허용)
    if not re.fullmatch(
        r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}",
        entra_id,
    ):
        warn(f"GUID 형식이 아닙니다 (sAMAccountName 일 수 있음): {entra_id}")

    old = get_item(table, entra_id, region)
    if old is None:
        if not args.create:
            die(
                f"맵에 없는 entra_group_id 입니다: {entra_id}\n"
                f"  신규 생성은 --create 를 붙이세요.\n"
                f"  목록: python3 update_group_id.py --list"
            )
        log(f"신규 생성: {entra_id} → {new_group}")
    else:
        log(f"현재: {entra_id} → {old}")
        if old == new_group:
            ok("이미 동일한 cognito_group 입니다 — 변경 없음")
            return
        log(f"변경: {old} → {new_group}")

    if args.dry_run:
        ok(f"dry-run: PutItem 생략 ({entra_id} → {new_group})")
        return

    put_item(table, entra_id, new_group, region)
    verify = get_item(table, entra_id, region)
    if verify != new_group:
        die(f"PutItem 후 검증 실패: expected={new_group!r} got={verify!r}")

    ok("맵 갱신 완료")
    print()
    print(f"  entra_group_id:  {entra_id}")
    print(f"  cognito_group:   {verify}")
    if old:
        print(f"  previous:        {old}")
    print()
    print("  # 다음 Entra 로그인(캐시 TTL≤60s 후)부터 새 팀으로 reconcile 됩니다.")
    print(f"  python3 update_group_id.py --list")
    print()


if __name__ == "__main__":
    main()

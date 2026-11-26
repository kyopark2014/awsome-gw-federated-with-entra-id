#!/usr/bin/env bash
# Entra-ID 없는 Agent를 Cognito에 수동 등록하고 Virtual Key(VK)를 발급합니다.
#
# 사용:
#   ./add_agent.sh <agent-name>
#   ./add_agent.sh <agent-name> <group>
#   ./add_agent.sh <agent-name> --group <group>
#   ./add_agent.sh my-bot@agents.local --group Claude_AWS_Users
#   ./add_agent.sh --list-groups
#
# 동작:
#   - 그룹 미입력 시 에이전트 이름(로컬파트)으로 Claude_<name> 그룹 생성/배정
#   - 신규: Cognito 사용자 생성 → 그룹 배정 → 영구 비밀번호 설정 → VK 발급
#   - 기존 + 같은 그룹: VK만 재발급
#   - 기존 + 다른 그룹: 기존 Claude_* 팀 그룹 제거 후 새 그룹으로 갱신 → VK 발급
#
# 이름에 @ 가 없으면 {name}@agents.local 이메일을 씁니다.
# 설정: 같은 폴더의 config.json (또는 GATEWAY_CONFIG)
set -euo pipefail

_ROOT="$(cd "$(dirname "$0")" && pwd)"
# shellcheck source=load_config.sh
source "$_ROOT/load_config.sh"

AGENT_INPUT=""
GROUP_INPUT=""
LIST_GROUPS=0
OUT_FILE=""
PASSWORD=""

log()  { printf "\033[1;36m[add_agent]\033[0m %s\n" "$*"; }
err()  { printf "\033[1;31m[add_agent:err]\033[0m %s\n" "$*" >&2; }
ok()   { printf "\033[1;32m[add_agent]\033[0m %s\n" "$*"; }
warn() { printf "\033[1;33m[add_agent]\033[0m %s\n" "$*"; }

usage() {
  awk 'NR==1{next} /^[^#]/{exit} {sub(/^# ?/,""); print}' "$0"
  exit "${1:-0}"
}

gen_password() {
  local raw
  raw="$(openssl rand -base64 18 | tr -d '/+=' | head -c 16)"
  printf 'Ag_%s!\n' "$raw"
}

normalize_group() {
  local input="$1"
  local prefix="${OIDC_GROUP_PREFIX}"
  if [ -z "$input" ]; then
    err "그룹명이 비어 있습니다"
    return 1
  fi
  if [ "$input" = "$ADMIN_GROUP" ]; then
    err "$ADMIN_GROUP 은 팀 그룹이 아닙니다"
    return 1
  fi
  case "$input" in
    "${prefix}"*) printf '%s\n' "$input" ;;
    *)
      case "$input" in
        *_*)
          err "팀명에 underscore(_) 가 있으면 Claude_dept_team 형식으로 해석됩니다."
          err "  한 팀: 하이픈 사용 → Claude_My-Agent"
          err "  부서+팀: Claude_AWS_Users 처럼 접두사 포함 전체 이름을 주세요"
          return 1
          ;;
      esac
      printf '%s%s\n' "$prefix" "$input"
      ;;
  esac
}

while [ $# -gt 0 ]; do
  case "$1" in
    -h|--help) usage 0 ;;
    --list-groups) LIST_GROUPS=1; shift ;;
    --group|--team)
      [ $# -ge 2 ] || { err "--group 뒤에 그룹명이 필요합니다"; usage 1; }
      GROUP_INPUT="$2"; shift 2
      ;;
    --password)
      [ $# -ge 2 ] || { err "--password 뒤에 값이 필요합니다"; usage 1; }
      PASSWORD="$2"; shift 2
      ;;
    --out)
      [ $# -ge 2 ] || { err "--out 뒤에 경로가 필요합니다"; usage 1; }
      OUT_FILE="$2"; shift 2
      ;;
    -*)
      err "알 수 없는 옵션: $1"; usage 1
      ;;
    *)
      if [ -z "$AGENT_INPUT" ]; then
        AGENT_INPUT="$1"; shift
      elif [ -z "$GROUP_INPUT" ]; then
        GROUP_INPUT="$1"; shift
      else
        err "인자가 너무 많습니다: $1"; usage 1
      fi
      ;;
  esac
done

for cmd in aws python3 curl openssl; do
  if ! command -v "$cmd" >/dev/null 2>&1; then
    err "$cmd 가 필요합니다"
    exit 1
  fi
done

if [ "$LIST_GROUPS" = "1" ]; then
  log "User Pool: $USER_POOL_ID ($REGION)"
  aws cognito-idp list-groups \
    --user-pool-id "$USER_POOL_ID" \
    --query 'Groups[].GroupName' --output table
  exit 0
fi

if [ -z "$AGENT_INPUT" ]; then
  err "agent 이름이 필요합니다"
  usage 1
fi

# 이메일이 아니면 {name}@agents.local
case "$AGENT_INPUT" in
  *@*)
    AGENT_EMAIL="$AGENT_INPUT"
    AGENT_LOCAL="${AGENT_INPUT%%@*}"
    ;;
  *)
    AGENT_LOCAL="$AGENT_INPUT"
    AGENT_EMAIL="${AGENT_INPUT}@agents.local"
    ;;
esac

if [ -z "$AGENT_LOCAL" ]; then
  err "agent 이름이 비어 있습니다"
  exit 1
fi

# 그룹 미입력 → 자기 이름(로컬파트)
if [ -z "$GROUP_INPUT" ]; then
  GROUP_INPUT="$AGENT_LOCAL"
fi

TEAM_GROUP="$(normalize_group "$GROUP_INPUT")" || exit 1

log "config=$GATEWAY_CONFIG"
log "region=$REGION pool=$USER_POOL_ID"
log "agent=$AGENT_EMAIL group=$TEAM_GROUP"

# 그룹 없으면 생성
if aws cognito-idp get-group \
  --user-pool-id "$USER_POOL_ID" \
  --group-name "$TEAM_GROUP" >/dev/null 2>&1; then
  log "팀 그룹 존재: $TEAM_GROUP"
else
  log "팀 그룹 생성: $TEAM_GROUP"
  aws cognito-idp create-group \
    --user-pool-id "$USER_POOL_ID" \
    --group-name "$TEAM_GROUP" \
    --description "LLM Gateway agent team ($AGENT_LOCAL)" \
    --query 'Group.{Name:GroupName,Desc:Description}' --output table
  ok "그룹 생성 완료: $TEAM_GROUP"
fi

user_exists=0
if aws cognito-idp admin-get-user \
  --user-pool-id "$USER_POOL_ID" \
  --username "$AGENT_EMAIL" >/dev/null 2>&1; then
  user_exists=1
fi

ACTION="create"
if [ "$user_exists" = "1" ]; then
  CURRENT_GROUPS="$(aws cognito-idp admin-list-groups-for-user \
    --user-pool-id "$USER_POOL_ID" \
    --username "$AGENT_EMAIL" \
    --query 'Groups[].GroupName' --output text | tr '\t' '\n' | sed '/^$/d' || true)"

  in_target=0
  while IFS= read -r g; do
    [ -z "$g" ] && continue
    if [ "$g" = "$TEAM_GROUP" ]; then
      in_target=1
    fi
  done <<< "$CURRENT_GROUPS"

  if [ "$in_target" = "1" ]; then
    ACTION="token_only"
    log "기존 agent + 동일 그룹 — VK만 발급합니다"
  else
    ACTION="update_group"
    log "기존 agent + 다른 그룹 — 그룹 갱신 후 VK 발급합니다"
    log "현재 그룹: ${CURRENT_GROUPS:-"(none)"}"
  fi
fi

if [ "$ACTION" = "create" ]; then
  if [ -z "$PASSWORD" ]; then
    PASSWORD="$(gen_password)"
  fi
  log "Cognito agent 사용자 생성 중..."
  aws cognito-idp admin-create-user \
    --user-pool-id "$USER_POOL_ID" \
    --username "$AGENT_EMAIL" \
    --user-attributes \
      Name=email,Value="$AGENT_EMAIL" \
      Name=email_verified,Value=true \
      Name=name,Value="$AGENT_LOCAL" \
    --temporary-password "$PASSWORD" \
    --message-action SUPPRESS \
    --query 'User.{Username:Username,Status:UserStatus}' --output table >/dev/null

  log "영구 비밀번호 설정..."
  aws cognito-idp admin-set-user-password \
    --user-pool-id "$USER_POOL_ID" \
    --username "$AGENT_EMAIL" \
    --password "$PASSWORD" \
    --permanent

  log "팀 그룹 배정: $TEAM_GROUP"
  aws cognito-idp admin-add-user-to-group \
    --user-pool-id "$USER_POOL_ID" \
    --username "$AGENT_EMAIL" \
    --group-name "$TEAM_GROUP"
  ok "agent 생성 완료"
elif [ "$ACTION" = "update_group" ]; then
  # 기존 Claude_* 팀 그룹 제거 (Admin 제외), 대상 그룹 추가
  while IFS= read -r g; do
    [ -z "$g" ] && continue
    case "$g" in
      "$ADMIN_GROUP") continue ;;
      "${OIDC_GROUP_PREFIX}"*)
        if [ "$g" != "$TEAM_GROUP" ]; then
          log "기존 팀 그룹 제거: $g"
          aws cognito-idp admin-remove-user-from-group \
            --user-pool-id "$USER_POOL_ID" \
            --username "$AGENT_EMAIL" \
            --group-name "$g"
        fi
        ;;
    esac
  done <<< "$CURRENT_GROUPS"

  log "팀 그룹 배정: $TEAM_GROUP"
  aws cognito-idp admin-add-user-to-group \
    --user-pool-id "$USER_POOL_ID" \
    --username "$AGENT_EMAIL" \
    --group-name "$TEAM_GROUP"
  ok "그룹 갱신 완료"
fi

# 기존 사용자 VK 재발급용 비밀번호: 없으면 새로 설정
if [ -z "$PASSWORD" ]; then
  PASSWORD="$(gen_password)"
  log "VK 발급용 영구 비밀번호를 재설정합니다"
  aws cognito-idp admin-set-user-password \
    --user-pool-id "$USER_POOL_ID" \
    --username "$AGENT_EMAIL" \
    --password "$PASSWORD" \
    --permanent
fi

STATUS="$(aws cognito-idp admin-get-user \
  --user-pool-id "$USER_POOL_ID" \
  --username "$AGENT_EMAIL" \
  --query 'UserStatus' --output text)"
COGNITO_GROUPS="$(aws cognito-idp admin-list-groups-for-user \
  --user-pool-id "$USER_POOL_ID" \
  --username "$AGENT_EMAIL" \
  --query 'Groups[].GroupName' --output text | tr '\t' ' ')"
log "UserStatus=$STATUS cognito_groups=${COGNITO_GROUPS:-(none)}"

log "USER_PASSWORD_AUTH 로 id_token 요청..."
AUTH_RESP="$(aws cognito-idp initiate-auth \
  --auth-flow USER_PASSWORD_AUTH \
  --client-id "$OIDC_CLIENT_ID" \
  --auth-parameters USERNAME="$AGENT_EMAIL",PASSWORD="$PASSWORD" \
  --output json)" || {
  err "initiate-auth 실패 (비밀번호/클라이언트 설정 확인)"
  exit 1
}

if printf '%s' "$AUTH_RESP" | grep -q ChallengeName; then
  err "추가 챌린지가 필요합니다. 영구 비밀번호 설정을 확인하세요."
  printf '%s\n' "$AUTH_RESP" | python3 -c 'import sys,json; d=json.load(sys.stdin); print("ChallengeName=", d.get("ChallengeName"))' 2>/dev/null || true
  exit 1
fi

ID_TOKEN="$(printf '%s' "$AUTH_RESP" | python3 -c 'import sys,json; print(json.load(sys.stdin)["AuthenticationResult"]["IdToken"])')"

EXCHANGE_URL="${ADMIN_API_URL%/}/v1/auth/exchange"
log "POST $EXCHANGE_URL"

HTTP_BODY="$(mktemp)"
HTTP_CODE="$(curl -sS -o "$HTTP_BODY" -w '%{http_code}' \
  -X POST "$EXCHANGE_URL" \
  -H "Authorization: Bearer ${ID_TOKEN}" \
  -H "Content-Type: application/json" \
  -d '{}')" || true

if [ "$HTTP_CODE" != "200" ]; then
  err "exchange 실패 HTTP $HTTP_CODE"
  cat "$HTTP_BODY" >&2 || true
  echo >&2
  rm -f "$HTTP_BODY"
  exit 1
fi

VK="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1])).get("virtual_key") or "")' "$HTTP_BODY")"
rm -f "$HTTP_BODY"

if [ -z "$VK" ]; then
  err "응답에 virtual_key 가 없습니다"
  exit 1
fi

ok "Virtual Key 발급 완료 (1인 1키 — 이전 ACTIVE 키는 만료될 수 있음)"
echo
cat <<EOF
  action:        $ACTION
  agent:         $AGENT_EMAIL
  group:         $TEAM_GROUP
  password:      $PASSWORD
  virtual_key:   $VK

  # Agent 설정 예
  export ANTHROPIC_BASE_URL="$ANTHROPIC_BASE_URL"
  export VIRTUAL_KEY='$VK'

  # 재발급 (VK만)
  ./update_apiKey.py $AGENT_EMAIL --password '$PASSWORD'
  # 그룹까지 다시 맞추려면
  ./add_agent.sh $AGENT_EMAIL --group $TEAM_GROUP

  DB 반영: exchange 시 자동. 팀 예산 미설정이면 API 429 — Admin UI Budgets 에서 활성화

EOF

if [ -n "$OUT_FILE" ]; then
  umask 077
  printf '%s\n' "$VK" >"$OUT_FILE"
  ok "키를 저장했습니다: $OUT_FILE"
fi

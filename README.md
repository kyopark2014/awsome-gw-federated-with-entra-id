# AWSome AI Gateway Federated with Entra-ID

이 repo는 [awsome-ai-gateway](https://github.com/aws-samples/sample-agentic-ai-acceleration-kr/tree/main/projects/awsome-ai-gateway)로 부터 가져와서 Entra-ID로 Federation하는것을 구현하고 설명합니다.

## 목차

- [설치전 설정](#설치전-설정)
  - [본문 확인을 위한 로깅 설정](#본문-확인을-위한-로깅-설정)
  - [API Key(Virtual Key)의 유효기간 설정](#api-keyvirtual-key의-유효기간-설정)
  - [Web Search](#web-search)
  - [Cowork Runtime](#cowork-runtime)
  - [Codex Runtime OpenAI](#codex-runtime-openai)
  - [Entra-Id Federation](#entra-id-federation)
- [설치](#설치)
- [Entra-ID Federation](#entra-id-federation-1)
  - [1) Azure App Registration → Cognito IdP](#1-azure-app-registration--cognito-idp)
  - [2) Admin UI HTTPS + SSO (도메인)](#2-admin-ui-https--sso-도메인)
  - [3) 최초 사용자 프로비저닝](#3-최초-사용자-프로비저닝-admin-ui-user_not_provisioned)
  - [4) admin-api named fallback](#4-admin-api-named-fallback)
  - [5) 검증](#5-검증)
  - [6) 트러블슈팅](#6-트러블슈팅)
- [사용자 설정](#사용자-설정)
  - [gateway-cli v2의 설치](#gateway-cli-v2의-설치)
- [정리](#정리)
  - [Agent의 등록 및 활용](#agent의-등록-및-활용)
    - [A) 스크립트 (`add_agent.py`) — 권장](#a-스크립트-add_agentpy--권장)
    - [B) aws CLI + curl (수동)](#b-aws-cli--curl-수동)
    - [C) gateway-cli (VK만 — Cognito Agent가 이미 있을 때)](#c-gateway-cli-vk만--cognito-agent가-이미-있을-때)
  - [Agent Key(VK) 업데이트](#agent-keyvk-업데이트)
  - [Bedrock 모델 허용 (Claude 5 / GPT-6 등)](#bedrock-모델-허용-claude-5--gpt-6-등--iam이-두-번째-게이트)
  - [참고 자료](#참고-자료)
- [Quick Guide](#quick-guide)
  - [공통: gateway-cli 설치 · 로그인](#공통-gateway-cli-설치--로그인)
  - [Claude Code](#claude-code)
  - [Cowork](#cowork)
  - [Codex](#codex)
  - [API Key 확인](#api-key-확인)
  - [팀장 지정](#팀장-지정)

## 설치전 설정

### 본문 확인을 위한 로깅 설정

1. deployment/terraform/environments/llm-gateway-prod에서 body logging을 enable합니다.

```bash
enable_body_logging = true
# (선택) body_log_retention_days = 90   # 기본 90일, 0이면 무기한
```

2. gateway-proxy env 주입

deployment/charts/llm-gateway/values-eks-fargate-prod.yaml → gatewayProxy.env:

```bash
FIREHOSE_STREAM_NAME: "llm-gateway-prod-body-logs"
BODY_LOG_S3_BUCKET: "llm-gateway-prod-gateway-body-logs-<ACCOUNT_ID>"
```

3. Admin UI — 런타임 토글 ON

Body logging (Invocation Body Logging) 스위치를 ON하거나 아래와 같이 API로 켭니다.

```java
PUT /admin/settings/body-logging { "enabled": true }
```

### API Key(Virtual Key)의 유효기간 설정

일반 사용자의 편의성과 Agent의 access token 업데이트의 편의를 위하여 Virtual Key(VK) 유지기간을 60일(1440시간)로 설정합니다. 

이를 위해 deployment/charts/llm-gateway/values-eks-fargate-prod.yaml를 아래와 같이 설정합니다.

```bash
adminApi:
  oidc:
    # OIDC Virtual Key TTL (hours). 180일 = 4320.
    # 이미 발급된 VK는 발급 시점 TTL 유지.
    vkTtlHours: 4320
```

### Web Search

서버사이드 웹서치를 켭니다. `gateway-proxy`가 모델의 `web_search` tool_use를 가로채 AgentCore Gateway 관리형 WebSearch(MCP · SigV4/IRSA)로 검색한 뒤 결과를 재투입합니다. 클라이언트(Claude Code / Codex / Cowork) 쪽 설정은 필요 없습니다.

**이중 스위치** — 둘 다 true여야 툴이 주입됩니다.

| 스위치 | 위치 | 역할 |
|--------|------|------|
| `WEB_SEARCH_ENABLED` + `AGENTCORE_GATEWAY_URL` | gateway-proxy Helm env | 글로벌 kill-switch + MCP 연결 |
| `routing_profiles.web_search_enabled` | Admin UI / API | 클라이언트별 토글 (`claude-code` / `codex` / `cowork`) |

1. AgentCore Gateway + WebSearch target 프로비저닝

```bash
REGION=us-east-1 \
GW_NAME=awsome-ai-gw-websearch \
ROLE_NAME=llm-gateway-prod-agentcore-websearch-gw \
TARGET_NAME=web-search-tool \
CALLER_ROLE_ARN=arn:aws:iam::<ACCOUNT_ID>:role/llm-gateway-prod-gateway-proxy-bedrock \
python3 deployment/scripts/provision_agentcore_websearch.py deploy
```

출력의 `AGENTCORE_GATEWAY_URL` / `AGENTCORE_TARGET_ID` / `AGENTCORE_REGION`을 다음 단계 values에 넣습니다.  
이미 같은 이름으로 만들어 둔 게이트웨이가 있으면 `GW_NAME`을 그대로 재사용하세요(이름을 바꾸면 중복 생성됩니다).

상태 확인:

```bash
REGION=us-east-1 GW_NAME=awsome-ai-gw-websearch \
  python3 deployment/scripts/provision_agentcore_websearch.py status
```

2. gateway-proxy env 주입

deployment/charts/llm-gateway/values-eks-fargate-prod.yaml → gatewayProxy.env:

```bash
AGENTCORE_GATEWAY_URL: "https://<gw-id>.gateway.bedrock-agentcore.us-east-1.amazonaws.com/mcp"
AGENTCORE_REGION: "us-east-1"
AGENTCORE_TARGET_ID: "web-search-tool"
WEB_SEARCH_ENABLED: "true"
```

`AGENTCORE_GATEWAY_URL`이 비어 있으면 MCP 클라이언트가 구성되지 않아 웹서치 분기를 건너뜁니다(무회귀).  
IRSA(`llm-gateway-prod-gateway-proxy-bedrock`)에 `bedrock-agentcore:InvokeGateway`(us-east-1 gateway/*)가 포함되어 있어야 합니다(Terraform `deployment/terraform/modules/irsa`).

3. Admin UI — 클라이언트별 토글 ON

Admin UI → Routing / Web search 에서 사용할 앱을 ON 하거나 API로 켭니다.

```java
PATCH /admin/routing-profiles/{client}   # client: claude-code | codex | cowork
{ "web_search_enabled": true }
```

변경 시 Redis 캐시가 무효화되어 재배포 없이 반영됩니다.

4. 배포 후 검증

```bash
kubectl -n llm-gateway exec deploy/llm-gateway-gateway-proxy -- \
  env | grep -E 'AGENTCORE_|WEB_SEARCH_'
```

기동 로그에 `agentcore_mcp_client_configured`가 보이면 MCP가 연결된 상태입니다. E2E로는 최신 사실 질문을 던져 출처 URL이 나오고 `usage_logs.web_search_count`가 증가하는지 확인합니다.

### Cowork Runtime

기본 Repo에서 Cowork은 **Tokyo Mantle + placeholder `222233334444`**로 연결되고 있으므로 수정이 필요합니다. 이때,
Seoul(`ap-northeast-2`) Mantle은 **region-only** 모델인 Claude Opus 5 / Sonnet 5만 제공하므로(`opus-4-8` 등은 404), 따라서 Cowork를 Mantle에 고정(Rule A: `backend=mantle` + `default_model=cowork-opus`)하지 말고, **Claude Code와 같이 `bedrock-runtime`(gateway `backend=invoke`)** 으로 맞춥니다. 클라이언트가 요청한 모델이 Bedrock native로 통과하고, Seoul in-region의 `anthropic.claude-opus-5` / `anthropic.claude-sonnet-5`도 Runtime으로 호출합니다.

migration `0009` 구시드는 Cowork를 **Tokyo Mantle + placeholder `222233334444`** 로 넣습니다. 설치 전에 아래처럼 Claude Code 프로필과 동일 패턴으로 고칩니다.

| 항목 | 잘못된 시드(Mantle 강제) | 권장(설치전 · Runtime) |
|------|--------------------------|-------------------------|
| backend | `mantle` | `invoke` (Bedrock Runtime / native) |
| default_model | `cowork-opus` (Rule A 강제) | `NULL` (요청 모델 pass-through) |
| region | `ap-northeast-1` (Tokyo) | `ap-northeast-2` (Seoul) |
| account_role_arn | `arn:aws:iam::222233334444:role/…` | `NULL` (gateway IRSA, Claude Code와 동일) |

1. DB — migration `0047` 적용 (또는 아래 SQL)

```sql
UPDATE model.routing_profiles
   SET backend = 'invoke',
       region = 'ap-northeast-2',
       account_role_arn = NULL,
       external_id = NULL,
       default_model = NULL
 WHERE client = 'cowork';
```

`cowork-opus` Mantle alias는 남겨 두어도 됩니다. Rule A가 꺼지면 Cowork 기본 경로에서는 쓰지 않고, Claude Code처럼 alias를 Mantle로 명시 요청할 때만 Rule B가 탑니다.

2. Redis 캐시 무효화 (선택 — TTL 대기 가능)

```bash
kubectl -n llm-gateway exec deploy/llm-gateway-gateway-proxy -- \
  sh -c 'python3 -c "import redis,os; r=redis.from_url(os.environ[\"REDIS_URL\"]); print(r.delete(\"routing_profile:cowork\"))"'
```

확인:

```sql
SELECT client, backend, region, account_role_arn, default_model
  FROM model.routing_profiles WHERE client = 'cowork';
-- 기대: invoke | ap-northeast-2 | NULL | NULL
```

### Codex Runtime OpenAI

**이유.** Codex 기본 경로의 `BEDROCK_MANTLE_OPENAI`(`codex-gpt` / `codex-gpt-5.6-*`)는 Ohio Mantle에서 **GPT-5.5·5.6 네 개**로 모델 수가 제한적입니다. 같은 `us-east-2`의 **`BEDROCK_RUNTIME_OPENAI`**(`gpt-5.6-*`, `gpt-6*`, `gpt-6.1-sol` 등)는 CRIS id로 더 많은 OpenAI 모델을 Responses/Chat에 쓸 수 있습니다. plane은 alias의 `provider`가 결정하고, 프로필은 `/v1/responses` 자격과 `default_model` 폴백만 담당하므로, 설치 전에 기본값을 Runtime으로 바꿉니다.

| 항목 | 잘못된 시드(Mantle OpenAI) | 권장(설치전 · Runtime OpenAI) |
|------|----------------------------|-------------------------------|
| backend | `mantle` | `bedrock_openai` |
| default_model | `codex-gpt-5.6-terra` (`openai.gpt-5.6-terra`) | `gpt-6.1-sol` (`us.openai.gpt-6.1-sol`) |
| region | `us-east-2` | 동일 |
| account_role_arn | `NULL` (in-account) | 동일 |

1. DB — migration `0048` + `0049` 적용 (또는 아래 SQL)

```sql
UPDATE model.routing_profiles
   SET backend = 'bedrock_openai',
       region = 'us-east-2',
       account_role_arn = NULL,
       external_id = NULL,
       default_model = 'gpt-6.1-sol'
 WHERE client = 'codex';
```

`codex-gpt*` Mantle alias는 남겨 두어도 됩니다. 클라이언트가 해당 alias를 명시하면 Mantle plane으로 가고, 그 외(예: Codex 기본 `gpt-5.5`)는 Runtime 기본값으로 폴백합니다.

2. Redis 캐시 무효화 (선택)

```bash
kubectl -n llm-gateway exec deploy/llm-gateway-gateway-proxy -- \
  sh -c 'python3 -c "import redis,os; r=redis.from_url(os.environ[\"REDIS_URL\"]); print(r.delete(\"routing_profile:codex\"))"'
```

확인:

```sql
SELECT client, backend, region, default_model
  FROM model.routing_profiles WHERE client = 'codex';
-- 기대: bedrock_openai | us-east-2 | gpt-6.1-sol
```

IRSA에 `us.openai.gpt-5.6-*` / `us.openai.gpt-6*` inference-profile 및 underlying foundation-model ARN이 있어야 합니다(README [Bedrock 모델 허용](#bedrock-모델-허용-claude-5--gpt-6-등--iam이-두-번째-게이트)).

### Entra-Id Federation

**Microsoft Entra ID → Cognito OIDC IdP → Pre Token Generation → admin-api** 경로를 사용합니다. 최종 사용자에게 발급·교환되는 토큰은 여전히 **Cognito** `id_token` 입니다.

#### 흐름

1. gateway-cli / Admin UI가 Cognito Hosted UI로 authorize
2. Hosted UI에서 **EntraID** IdP 선택 → Azure AD 로그인
3. Cognito가 federated 사용자를 생성(또는 연결)하고 Pre Token Generation Lambda 호출
4. Lambda가 Entra 그룹 Object ID(`custom:entra_groups`)를 **DynamoDB** 맵으로 `Claude_*` Cognito 그룹에 변환
5. 맵에 없는 새 Entra ID는 `Claude_unknown_team1`, `team2`, … 로 자동 할당·저장 (같은 ID는 항상 같은 팀)
6. Entra 그룹 claim이 아예 없고 팀 그룹도 없으면 `Claude_AWS_Users` 주입
7. `POST /v1/auth/exchange` → `cognito:groups`로 팀 매핑 후 Virtual Key 발급

#### Entra 그룹 → Cognito 팀 맵 (DynamoDB)

맵 SoT는 JSON/Lambda env가 아니라 **DynamoDB** 테이블 `{project}-{env}-entra-group-map` 입니다.

| 항목 | 내용 |
|------|------|
| 테이블 | PK `entra_group_id` (소문자 GUID/이름), attr `cognito_group` (`Claude_*`), 선택 `display_name` (Entra 표시명) |
| 조회 | Pre Token Lambda가 Scan(+60초 캐시) 후 Entra ID별 매핑 (`display_name`은 로그인 매핑에 미사용) |
| 신규 ID | 카운터 `__meta__/unknown_team_counter`로 `Claude_unknown_teamN` 원자 할당 → PutItem |
| 수동 변경 | `update_group_id.py` / `aws dynamodb put-item`으로 `cognito_group` 덮어쓰기 (terraform apply 불필요) |
| 표시명 sync | `sync_group_id.py` — Graph로 `display_name` 채움. 기존 값과 다르면 `cognito_group` 변경 여부 확인 |
| 이름 변경 후 | 다음 로그인 시 옛 팀 멤버십 제거 + 새 팀 추가 (`_reconcile_groups`) |
| output | `terraform output -raw cognito_entra_group_map_table_name` |

```bash
# 스크립트 (권장) — config.json 의 entra_group_map_table 사용
python3 update_group_id.py --list
python3 update_group_id.py <entra-object-id> Claude_AI_dev1
python3 update_group_id.py <entra-object-id> Claude_AI_dev1 --dry-run

# Graph displayName → DynamoDB display_name (수동)
# Cognito IdP client credentials (앱에 Application Group.Read.All + 관리자 동의)
python3 sync_group_id.py --dry-run
python3 sync_group_id.py

# 또는 aws CLI
TABLE=$(terraform output -raw cognito_entra_group_map_table_name)
aws dynamodb put-item --table-name "$TABLE" --item \
  '{"entra_group_id":{"S":"<entra-object-id>"},"cognito_group":{"S":"Claude_AI_dev1"}}'
```

상세 flow·이벤트 예시: [entra-id-federation.md § Pre Token Generation Lambda](./entra-id-federation.md#pre-token-generation-lambda).

#### Terraform (Cognito 모듈)

| 항목 | 내용 |
|------|------|
| IdP | `aws_cognito_identity_provider` type `OIDC`, name `EntraID` |
| App client | `supported_identity_providers = ["COGNITO", "EntraID"]` (native break-glass 유지) |
| 기본 그룹 | `Claude_AWS_Users` (모듈이 `default_team_group`으로 groups에 합침) |
| 맵 테이블 | DynamoDB `{project}-{env}-entra-group-map` (Pre Token Lambda SoT) |
| Lambda | Pre Token Generation V2_0 — DynamoDB 맵 + unknown 자동 할당 + default 주입 + Cognito 멤버십 reconcile |
| Redirect URI | `terraform output -raw cognito_oauth_idpresponse_uri` → Azure App Registration에 등록 |

```hcl
enable_cognito_pre_token_generation = true
cognito_default_team_group          = "Claude_AWS_Users"

enable_cognito_entra_federation = true
cognito_entra_client_id         = "<AZURE_APP_CLIENT_ID>"
cognito_entra_client_secret     = "<AZURE_APP_CLIENT_SECRET>"
cognito_entra_oidc_issuer       = "https://login.microsoftonline.com/<TENANT_ID>/v2.0"
```

Azure App Registration: Web Redirect URI에 Cognito `.../oauth2/idpresponse`를 넣고, scopes는 `openid email profile`을 사용합니다. 그룹 클레임(+ **그룹을 역할 클레임으로 내보내기**)을 켜야 `custom:entra_groups`에 Object ID가 실립니다.

#### admin-api / Helm (Lambda 누락 대비)

- env `OIDC_DEFAULT_TEAM_GROUP=Claude_AWS_Users` (`adminApi.oidc.defaultTeamGroup`)
- unmatched 시 named group으로 팀 get_or_create 후, 그래도 실패하면 `rejectUnmatchedGroups`에 따름
- `rejectUnmatchedGroups: true` 유지 권장 — Lambda가 본체, admin-api는 방어선

#### 문서·로그

- **Entra 앱 등록 + Pre Token/DynamoDB 맵 상세:** [entra-id-federation.md](./entra-id-federation.md) — vault [Azure Entra-ID](https://vault.my-agentic-ai.click/?note=Project%2FAWSome+AI+Gateway%2FEntra+ID%2FAzure+Entra-ID.md) 기준
- 상세 설계: [deployment/docs/eks-fargate/10-entra-cognito-federation.md](./deployment/docs/eks-fargate/10-entra-cognito-federation.md)
- Admin UI SSO(HTTPS): [07-cognito-onboarding.md](./deployment/docs/eks-fargate/07-cognito-onboarding.md) §7
- 적용 절차·트러블슈팅: 아래 [Entra-ID Federation](#entra-id-federation) (§1–§6)
- 적용 기록: [installation-log.md](./installation-log.md) § 8

Entra client secret이 아직 없으면 `enable_cognito_entra_federation=false`로 두고 Pre Token Lambda·DynamoDB 맵 테이블·`Claude_AWS_Users` 그룹만 먼저 apply할 수 있습니다. Admin UI 브라우저 SSO는 Entra IdP와 별도로 HTTPS 도메인 + admin-ui Cognito client가 필요합니다.

## 설치

[deployer-guide.md](./guides/deployer-guide.md)을 참조하여 설치합니다. 상세 기록은 [installation-log.md](./installation-log.md)을 참조합니다.

주요 항목 (계정 `<ACCOUNT_ID>` / 리전 `ap-northeast-2` / **prod**):

1. **설치전 설정** — body logging Terraform/Helm, VK TTL `4320`, AgentCore WebSearch 프로비저닝·env
2. **tfstate 부트스트랩** — S3 `llm-gateway-vanilla-tfstate-<ACCOUNT_ID>` + DynamoDB `llm-gateway-vanilla-tflock`
3. **Terraform apply** — VPC/EKS/Aurora/ElastiCache/Cognito/IRSA/body-logging (155 resources)
4. **Secrets** — `/llm-gateway/prod/app`·`redis` 수동, `db`·`gateway-user` Terraform 자동
5. **ECR + Helm** — 이미지 빌드/푸시 후 `install-eks.sh prod` (전 Pod Ready, observability 포함)
6. **Cognito 관리자** — `kyopark2014@gmail.com` (`ClaudeAdmin` + `Claude_AWS-AI-Specialist`)
7. **Smoke test** — PASS 18 / FAIL 0 (`--with-bedrock`)
8. **런타임 토글** — Body logging ON, `claude-code`/`codex`/`cowork` web search ON, `agentcore_mcp_client_configured` 확인
9. **Entra + Admin UI HTTPS** — 아래 [Entra-ID Federation](#entra-id-federation) (§1–§6). URL: https://admin.my-agentic-ai.click

## Entra-ID Federation

설계 요지는 위 [Entra-Id Federation](#entra-id-federation) 절과 [10-entra-cognito-federation.md](./deployment/docs/eks-fargate/10-entra-cognito-federation.md)를 참고합니다. 아래는 **prod 적용 절차와 완료 상태**입니다. 상세 기록은 [installation-log.md](./installation-log.md) § 8.

### 1) Azure App Registration → Cognito IdP

Azure Web Redirect URI:

```text
https://llm-gateway-prod-vanilla-auth-<ACCOUNT_ID>.auth.ap-northeast-2.amazoncognito.com/oauth2/idpresponse
```

`deployment/terraform/environments/llm-gateway-prod/terraform.tfvars` (gitignore):

```hcl
enable_cognito_pre_token_generation = true
cognito_default_team_group          = "Claude_AWS_Users"

enable_cognito_entra_federation = true
cognito_entra_client_id         = "<AZURE_APP_CLIENT_ID>"
cognito_entra_client_secret     = "<AZURE_APP_CLIENT_SECRET>"   # 문서·git에 넣지 말 것
cognito_entra_oidc_issuer       = "https://login.microsoftonline.com/<TENANT_ID>/v2.0"
```

```bash
cd deployment/terraform/environments/llm-gateway-prod
terraform plan
terraform apply
```

적용 결과: Cognito IdP `EntraID`, CLI client `supported_identity_providers = ["COGNITO","EntraID"]`, Pre Token Lambda `llm-gateway-prod-cognito-pre-token`, DynamoDB 맵 `llm-gateway-prod-entra-group-map`, 그룹 `Claude_AWS_Users`.

### 2) Admin UI HTTPS + SSO (도메인)

Admin UI 브라우저 로그인은 Entra client id와 별개입니다. Cognito **admin-ui app client** + HTTPS 콜백이 필요합니다 (`07-cognito-onboarding.md` §7).

Cognito는 **localhost가 아니면 HTTPS 콜백만** 등록합니다. 설치 직후 Admin UI가 HTTP ALB DNS만 노출된 상태에서는 `cognito_admin_ui_callback_urls`에 `http://k8s-…elb.amazonaws.com/…`를 넣어도 Terraform 검증에서 막힙니다. 따라서 Admin UI(및 Admin API·Gateway)에 **HTTPS 도메인을 먼저 할당**한 뒤 콜백 URL을 등록합니다.

이 배포에서는 `my-agentic-ai.click` 하위 도메인을 사용합니다.

| 서비스 | URL |
|--------|-----|
| Admin UI | https://admin.my-agentic-ai.click |
| Admin API | https://admin-api.my-agentic-ai.click |
| Gateway | https://llm.my-agentic-ai.click |

`terraform.tfvars`:

```hcl
cognito_admin_ui_callback_urls = ["https://admin.my-agentic-ai.click/api/auth/callback"]
cognito_admin_ui_logout_urls   = ["https://admin.my-agentic-ai.click/"]
```

`terraform apply` 후 `cognito_admin_ui_client_id`를 Helm에 넣습니다 (`values-eks-fargate-prod.yaml`):

- ingress host + ACM ARN (`admin`/`admin-api`/`llm`) + ssl-redirect 443
- `adminUi.nextauthUrl` = `https://admin.my-agentic-ai.click`
- `adminUi.env.OIDC_CLIENT_ID` / `OIDC_AUTHORIZE_URL` / `OIDC_TOKEN_URL` / logout URL
- `adminApi.oidc.adminUiClientId` = 동일 client id

```bash
helm upgrade llm-gateway deployment/charts/llm-gateway \
  -n llm-gateway -f deployment/charts/llm-gateway/values-eks-fargate-prod.yaml \
  --reuse-values --no-hooks
```

DNS: stock 계정 Route53 `my-agentic-ai.click` (`Z04327013V8HP1JSXPGNM`) A/AAAA alias → 현재 클러스터 ALB.  
ACM은 gateway 계정(`262976740991`)에서 발급하고, 검증 CNAME은 stock Route53에 둡니다.

### 3) 최초 사용자 프로비저닝 (Admin UI `user_not_provisioned`)

Admin UI SSO는 Cognito/Entra 로그인만으로 **gateway DB에 사용자를 만들지 않습니다.**  
Admin UI는 `GET /admin/me`에서 `auth.users.sso_subject`를 id_token `sub`**로만** 조회합니다(email 아님).

브라우저에서 바로 Admin UI에 들어가면:

> **This account is not registered in the gateway**  
> 게이트웨이에 아직 이 사용자가 없습니다. gateway-cli login 으로 로그인해 키를 한 번 발급받은 뒤 다시 로그인하세요.

**권장 순서 (Entra로 Admin UI를 쓸 경우):** Hosted UI에서 **EntraID**로 `gateway-cli login` → VK 발급 → Admin UI도 **EntraID**로 로그인.  
(native Cognito로 CLI만 하고 Admin UI는 Entra로 하면 `sub`가 달라 다시 403이 납니다.)

```bash
# CLI client (admin-ui client 아님)
#   terraform output -raw cognito_client_id
#   terraform output -raw cognito_issuer_url
export OIDC_ISSUER_URL="https://cognito-idp.ap-northeast-2.amazonaws.com/<USER_POOL_ID>"
export OIDC_CLIENT_ID="<cognito_client_id>"
export OIDC_REDIRECT_PORT=8090
export ADMIN_API_URL="https://admin-api.my-agentic-ai.click"

gateway-cli login    # Hosted UI → EntraID 선택
api-key-helper       # VK 발급 = DB auth.users INSERT/UPDATE (sso_subject=sub UUID)
```

터미널 예시:

```text
$ gateway-cli login
Opening browser for Cognito Hosted UI login...
Listening on http://localhost:8090/callback
Login successful
Tokens saved to ~/.gateway-cli/oidc-tokens.json

$ api-key-helper
vk-xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx

$ ls -la ~/.gateway-cli/oidc-tokens.json
-rw-------  1 user  staff  ...  oidc-tokens.json
```

`ClaudeAdmin` 그룹 또는 `adminBootstrap.emails`면 Admin 역할입니다. Entra federated 사용자도 Cognito 콘솔에서 `ClaudeAdmin`에 넣어 둡니다.

**Username ≠ sub:** federated 사용자는 Cognito Username이 `EntraID_…`이고 id_token `sub`는 **별도 UUID**입니다.  
DB `sso_subject`에는 Username이 아니라 `sub` UUID가 들어가야 합니다. `gateway-cli login`(exchange)이 email로 기존 row를 찾아 `sso_subject`를 올바른 `sub`로 갱신합니다.

```bash
# sub 확인 (Username 과 다를 수 있음)
aws cognito-idp admin-get-user \
  --user-pool-id <USER_POOL_ID> \
  --username 'EntraID_...' \
  --query 'UserAttributes[?Name==`sub` || Name==`email`]'
```

### 4) admin-api named fallback

이미지 `1.0.69-entra-default-team` + `OIDC_DEFAULT_TEAM_GROUP=Claude_AWS_Users` (Helm `defaultTeamGroup`). Lambda 누락 시에도 기본 팀(부서 `AWS` / 팀 `Users`)으로 매핑합니다.

### 5) 검증

```bash
curl -sS https://admin.my-agentic-ai.click/api/health
# {"status":"ok","service":"admin-ui"}

curl -sS https://admin-api.my-agentic-ai.click/health
# {"status":"alive"}

# SSO 미설정 페이지가 아니라 Cognito Hosted UI 로 302
curl -sS -o /dev/null -w '%{http_code} %{redirect_url}\n' \
  https://admin.my-agentic-ai.click/api/auth/login
# 302 https://llm-gateway-prod-vanilla-auth-<ACCOUNT_ID>.auth.ap-northeast-2.amazoncognito.com/oauth2/authorize?...
```

브라우저 진입은 **login부터** (callback URL을 북마크/새로고침하지 말 것):

```text
https://admin.my-agentic-ai.click/api/auth/login
```

Hosted UI에서 **EntraID** 선택 → §3 프로비저닝이 끝난 계정이면 대시보드.

### 6) 트러블슈팅

| 증상 | 원인 | 조치 |
|------|------|------|
| SSO is not configured (`OIDC_CLIENT_ID` 등) | admin-ui용 Cognito client/HTTPS 미설정 | §2 — `cognito_admin_ui_callback_urls` + Helm `OIDC_*` |
| This account is not registered | DB에 없거나 `sso_subject` ≠ 토큰 `sub` | §3 — **같은 IdP(Entra)** 로 `gateway-cli login` |
| Invalid sign-in state | 콜백 URL 새로고침/뒤로가기 → `oidc_state` 쿠키 없음 | 시크릿 창에서 `/api/auth/login`만 다시 열기 |
| native vs Entra 혼용 403 | native `sub`와 Entra `sub`가 다름 | Entra로 CLI 재로그인(exchange가 `sso_subject` 갱신) |
| Entra secret 만료 | Azure client secret 최대 24개월 | Entra에서 재발급 → tfvars 갱신 → `terraform apply` |

admin-api 로그로 `sub` 확인:

```bash
kubectl -n llm-gateway logs -l app.kubernetes.io/component=admin-api --tail=100 \
  | grep idp_user_not_provisioned
# subject=<토큰 sub UUID>  email=...
```

## 사용자 설정

### gateway-cli v2의 설치

**gateway-cli v2**는 `login` 직후 id_token으로 `/v1/auth/exchange`까지 수행합니다. 즉 §3의 “CLI로 한 번 프로비저닝”이 `gateway-cli login` 한 번에 끝납니다. Entra federation을 쓰는 Admin UI / Claude Code 온보딩에는 v2가 필요합니다.

**설치 (macOS / 이 워크스테이션).** Python 3.11+, [`uv`](https://github.com/astral-sh/uv) 권장.

```bash
# repo 루트 기준
CLI_SRC=installer/packaging/entrypoints/gateway-cli-v2

# prod Entra Cognito 엔드포인트를 bake (gitignore — 빌드/로컬 설치용)
# terraform output: cognito_issuer_url, cognito_client_id
cat > "$CLI_SRC/src/cli/_site_config.py" <<'EOF'
GATEWAY_URL = "https://llm.my-agentic-ai.click"
ADMIN_API_URL = "https://admin-api.my-agentic-ai.click"
OIDC_ISSUER_URL = "https://cognito-idp.ap-northeast-2.amazonaws.com/<USER_POOL_ID>"
OIDC_CLIENT_ID = "<cognito_cli_client_id>"
CA_BUNDLE = ""
EOF

# 구버전 제거 후 v2 설치 (명령 이름은 그대로 gateway-cli)
uv tool uninstall gateway-cli 2>/dev/null || true
uv tool install --force --from "$CLI_SRC" gateway-cli-v2

gateway-cli version
gateway-cli login --help
# help 본문에 "exchanges the id_token for a Virtual Key" 가 있으면 v2
```

bake 값이 비어 있으면 설치 후 env로 넘겨도 됩니다.

```bash
export GATEWAY_CLI_OIDC_ISSUER_URL="https://cognito-idp.ap-northeast-2.amazonaws.com/<USER_POOL_ID>"
export GATEWAY_CLI_OIDC_CLIENT_ID="<cognito_cli_client_id>"
export GATEWAY_CLI_GATEWAY_URL="https://admin-api.my-agentic-ai.click"
# 또는 ADMIN_API_URL
```

**사용.**

```bash
gateway-cli login    # Hosted UI → EntraID → 토큰 저장 + exchange(DB 프로비저닝 + VK)
```

성공 후 Admin UI는 callback URL이 아니라 login부터 다시 엽니다.

```text
https://admin.my-agentic-ai.click/api/auth/login
```

> wheel/PyInstaller 배포 빌드는 `installer/packaging/entrypoints/gateway-cli-v2/README.md` 와 `installer/packaging/` 문서를 참고합니다. 로컬 개발·운영자 워크스테이션은 위 `uv tool install`이면 충분합니다.

## 정리

### Agent의 등록 및 활용

Agent(예: hr-bot)는 Entra-ID 계정이 없으므로 Hosted UI federation 대신 Cognito에 **수동 사용자**로 등록하고 Virtual Key(VK)를 발급합니다.

흐름은 두 단계입니다.

1. **Cognito 등록** — 사용자 생성 · 영구 비밀번호 · `Claude_*` 팀 그룹 배정 (`aws cognito-idp` Admin API, IAM 권한 필요)
2. **VK 발급** — `USER_PASSWORD_AUTH`로 `id_token` → `POST /v1/auth/exchange`

| 방법 | Cognito 등록 | VK 발급 |
|------|:---:|:---:|
| A) [`add_agent.py`](add_agent.py) | ✅ | ✅ |
| B) aws CLI + curl | ✅ (수동) | ✅ |
| C) [`gateway-cli`](#c-gateway-cli-vk만--cognito-agent가-이미-있을-때) | ❌ (이미 있을 때만) | ✅ |

`config.json`(또는 `GATEWAY_CONFIG`)의 `user_pool_id` / `oidc_client_id` / `admin_api_url`을 씁니다. CLI app client에 `ALLOW_USER_PASSWORD_AUTH`가 켜져 있어야 합니다(이 배포 Terraform 기본값).

#### A) 스크립트 (`add_agent.py`) — 권장

등록·그룹·VK를 한 번에 처리합니다.

```bash
python3 add_agent.py <agent-name>                         # 그룹 생략 → Claude_<name> 생성·배정 + VK
python3 add_agent.py <agent-name> --group Claude_<Dept>_<Team>
python3 add_agent.py <agent-name> --group <Team>          # → Claude_<Team> (이름에 _ 금지)
python3 add_agent.py --list-groups
```

- 이름에 `@`가 없으면 `{name}@agents.local`로 Cognito 사용자를 만듭니다.
- 그룹명에 `_`가 있으면 **접두사 포함 전체 이름**(`Claude_AWS_Agents`)을 주세요. `AWS_Agents`처럼 쓰면 부서/팀 해석이 모호해 거부됩니다.
- 기존 agent + 같은 그룹 → VK만 재발급. 그룹이 다르면 기존 `Claude_*` 팀 그룹을 갈아끼운 뒤 VK 발급.

**잘못된 예 (underscore만 있는 그룹명)**

```bash
python3 add_agent.py hr-bot --group AWS_Agents
# [add_agent:err] 팀명에 underscore(_) 가 있으면 Claude_dept_team 형식으로 해석됩니다.
#   부서+팀: Claude_AWS_Users 처럼 접두사 포함 전체 이름을 주세요
```

**정상 예 (부서 AWS / 팀 Agents)**

```bash
python3 add_agent.py hr-bot --group Claude_AWS_Agents
```

실행 결과 예:

```text
[add_agent] agent=hr-bot@agents.local group=Claude_AWS_Agents
[add_agent] 팀 그룹 생성: Claude_AWS_Agents
[add_agent] Cognito agent 사용자 생성 중...
[add_agent] 영구 비밀번호 설정...
[add_agent] 팀 그룹 배정: Claude_AWS_Agents
[add_agent] agent 생성 완료
[add_agent] UserStatus=CONFIRMED cognito_groups=Claude_AWS_Agents
[add_agent] USER_PASSWORD_AUTH 로 id_token 요청...
[add_agent] POST https://admin-api.my-agentic-ai.click/v1/auth/exchange
[add_agent] Virtual Key 발급 완료 (1인 1키 — 이전 ACTIVE 키는 만료될 수 있음)

  action:        create
  agent:         hr-bot@agents.local
  group:         Claude_AWS_Agents
  password:      Ag_…!          # 스크립트가 출력한 영구 비밀번호
  virtual_key:   vk-…           # Agent에 넣을 Key
```

#### B) aws CLI + curl (수동)

`add_agent.py`가 하는 일을 풀어서 실행합니다. `USER_POOL_ID` / `OIDC_CLIENT_ID` / `ADMIN_API_URL`은 `config.json` 또는 `source ./load_config.sh`로 채웁니다.

```bash
# 저장소 루트에서
source ./load_config.sh

AGENT_EMAIL="hr-bot@agents.local"
TEAM_GROUP="Claude_AWS_Agents"
PASSWORD='Ag_ChangeMe1!'   # Cognito 정책에 맞는 영구 비밀번호

# 1) 팀 그룹 (없으면 생성)
aws cognito-idp create-group \
  --user-pool-id "$USER_POOL_ID" \
  --group-name "$TEAM_GROUP" \
  --description "LLM Gateway agent team" 2>/dev/null || true

# 2) Cognito 사용자 생성 + 영구 비밀번호 + 그룹
aws cognito-idp admin-create-user \
  --user-pool-id "$USER_POOL_ID" \
  --username "$AGENT_EMAIL" \
  --user-attributes \
    Name=email,Value="$AGENT_EMAIL" \
    Name=email_verified,Value=true \
    Name=name,Value=hr-bot \
  --temporary-password "$PASSWORD" \
  --message-action SUPPRESS

aws cognito-idp admin-set-user-password \
  --user-pool-id "$USER_POOL_ID" \
  --username "$AGENT_EMAIL" \
  --password "$PASSWORD" \
  --permanent

aws cognito-idp admin-add-user-to-group \
  --user-pool-id "$USER_POOL_ID" \
  --username "$AGENT_EMAIL" \
  --group-name "$TEAM_GROUP"

# 3) id_token (USER_PASSWORD_AUTH)
ID_TOKEN="$(
  aws cognito-idp initiate-auth \
    --auth-flow USER_PASSWORD_AUTH \
    --client-id "$OIDC_CLIENT_ID" \
    --auth-parameters USERNAME="$AGENT_EMAIL",PASSWORD="$PASSWORD" \
    --query 'AuthenticationResult.IdToken' --output text
)"

# 4) VK 발급
VIRTUAL_KEY="$(
  curl -sS -X POST "${ADMIN_API_URL%/}/v1/auth/exchange" \
    -H "Authorization: Bearer ${ID_TOKEN}" \
    -H "Content-Type: application/json" \
    -d '{}' | python3 -c 'import json,sys; print(json.load(sys.stdin)["virtual_key"])'
)"
echo "virtual_key=$VIRTUAL_KEY"
```

추론 호출 예:

```bash
curl -sS https://llm.my-agentic-ai.click/v1/messages \
  -H "Authorization: Bearer $VIRTUAL_KEY" \
  -H "Content-Type: application/json" \
  -H "anthropic-version: 2023-06-01" \
  -d '{"model":"claude-sonnet-5","max_tokens":16,"messages":[{"role":"user","content":"ping"}]}'
```

#### C) gateway-cli (VK만 — Cognito Agent가 이미 있을 때)

`gateway-cli`는 Cognito Agent **사용자를 만들지 않습니다**. A/B로 사용자가 있는 뒤, 브라우저 없이 비밀번호로 로그인하면 exchange까지 합니다.

```bash
# Agent 계정으로 headless 로그인 → oidc-tokens.json + VK 캐시
printf '%s\n' 'Ag_ChangeMe1!' | gateway-cli login \
  --no-browser \
  --email hr-bot@agents.local \
  --password-stdin

# 발급된 VK
python3 -c 'import json; from pathlib import Path; print(json.load(open(Path.home()/".gateway-cli"/"vk-cache.json"))["virtual_key"])'
```

> Entra federation 사용자는 Hosted UI(`gateway-cli login`)를 쓰고, `@agents.local` Agent만 `--no-browser` + 비밀번호 경로를 씁니다.

**Agent(hr-bot 등)에 넣을 값**

| 필드 | 값 |
|------|-----|
| URL | `https://llm.my-agentic-ai.click` (`ANTHROPIC_BASE_URL`, admin-api 아님) |
| Key | 출력된 `virtual_key` (`vk-…`) |

```bash
export ANTHROPIC_BASE_URL="https://llm.my-agentic-ai.click"
export VIRTUAL_KEY='vk-…'
```

> exchange 시 DB 사용자/팀이 자동 반영됩니다. 팀 예산이 꺼져 있으면 추론이 **429**이므로 Admin UI → Budgets에서 `AWS` / `Agents` 팀을 활성화하세요. VK TTL은 Helm `vkTtlHours`(현재 4320h)를 따릅니다.

### Agent Key(VK) 업데이트

이미 등록된 Agent의 Virtual Key만 갱신합니다. Cognito Agent 계정으로 `USER_PASSWORD_AUTH` → `POST /v1/auth/exchange` 하며, **1인 1키**라서 새 키 발급 시 이전 ACTIVE 키는 만료될 수 있습니다. 신규 생성·그룹 변경은 A/B를 쓰세요.

**사전 조건**

- Cognito에 Agent 존재 (`hr-bot@agents.local` 등) + `Claude_*` 팀 그룹 소속
- 영구 비밀번호(또는 Admin이 재설정 가능)

**1) 스크립트 — [`update_apiKey.py`](update_apiKey.py)**

```bash
python3 update_apiKey.py hr-bot --password 'Ag_…!'          # 저장해 둔 비번
python3 update_apiKey.py hr-bot                             # 비번 모름 → 영구 비번 재설정 후 발급
python3 update_apiKey.py hr-bot --set-password 'Ag_NewPass1!'
python3 update_apiKey.py hr-bot --out /tmp/hr-bot.vk        # mode 0600
```

이름에 `@`가 없으면 `{name}@agents.local`로 해석합니다.

**2) gateway-cli**

```bash
printf '%s\n' 'Ag_…!' | gateway-cli login \
  --no-browser --email hr-bot@agents.local --password-stdin
```

**3) curl**

```bash
source ./load_config.sh
AGENT_EMAIL="hr-bot@agents.local"
PASSWORD='Ag_…!'

ID_TOKEN="$(
  aws cognito-idp initiate-auth \
    --auth-flow USER_PASSWORD_AUTH \
    --client-id "$OIDC_CLIENT_ID" \
    --auth-parameters USERNAME="$AGENT_EMAIL",PASSWORD="$PASSWORD" \
    --query 'AuthenticationResult.IdToken' --output text
)"

curl -sS -X POST "${ADMIN_API_URL%/}/v1/auth/exchange" \
  -H "Authorization: Bearer ${ID_TOKEN}" \
  -H "Content-Type: application/json" \
  -d '{}' | python3 -m json.tool
# → virtual_key
```

발급된 `virtual_key`를 Agent 설정의 Key / `VIRTUAL_KEY` / Secrets Manager 등에 **교체**하세요. 옛 키를 캐시에 남겨 두면 401이 납니다.

| 목적 | 명령 |
|------|------|
| VK만 재발급 | `python3 update_apiKey.py hr-bot` / `gateway-cli login --no-browser …` / curl exchange |
| 그룹까지 다시 맞춤 | `python3 add_agent.py hr-bot --group Claude_AWS_Agents` |

### Bedrock 모델 허용 (Claude 5 / GPT-6 등) — IAM이 두 번째 게이트

모델 alias는 DB(`model.model_aliases`)에 이미 있을 수 있습니다. Admin UI / 마이그레이션 / [`add_model.py`](add_model.py)로 등록해도, **gateway-proxy IRSA**의 `bedrock:InvokeModel*` 리소스 목록에 foundation-model ARN이 없으면 호출이 조용히 실패합니다.

**증상**

- VK·`/v1/models`는 정상(200)
- `claude-sonnet-4-6` 등은 200
- `claude-sonnet-5` / `claude-opus-5-5` 등은 **403**  
  `AccessDeniedException: … bedrock:InvokeModel … foundation-model/anthropic.claude-…`
- agentic-work UI: 다시 `"답변을 찾지 못하였습니다."` (예외를 일반 문구로 숨김)

**원인 (이 배포에서 확인한 것)**

구 `terraform.tfvars`는 Claude **4.x** regional ARN과 리전 공란 ARN만 허용했습니다.

```text
arn:aws:bedrock:ap-northeast-2::foundation-model/anthropic.claude-*-4-*
arn:aws:bedrock:::foundation-model/anthropic.*          # 리전 칸이 비어 있음
```

`global.anthropic.claude-sonnet-5` 같은 CRIS 호출은 실제 추론 리전(예: `us-east-1`)의  
`arn:aws:bedrock:us-east-1::foundation-model/anthropic.claude-sonnet-5` 를 검사합니다.  
리전 공란(`:::`) 패턴은 이와 **매칭되지 않아** Claude 5/5.5/Fable이 AccessDenied가 됩니다.  
(프로파일 줄 `global.anthropic.claude-*`만으로는 부족 — foundation 쪽도 열려야 함.)

**수정 (awsome-ai-gateway와 동일 계열)**

`deployment/terraform/environments/llm-gateway-prod/terraform.tfvars` 의 `bedrock_allowed_model_arns`:

```hcl
bedrock_allowed_model_arns = [
  # Claude — 리전 `*` (global CRIS 실행 리전 매칭). 세대(4/5/5.5/Fable)를 ARN에 박지 않음
  "arn:aws:bedrock:*::foundation-model/anthropic.claude-*",
  "arn:aws:bedrock:*::inference-profile/global.anthropic.claude-*",
  "arn:aws:bedrock:*:*:inference-profile/global.anthropic.claude-*",
  "arn:aws:bedrock:ap-northeast-2::inference-profile/apac.anthropic.claude-*",
  # GPT-5.6 / GPT-6 bedrock-runtime (+ OpenAI 호환 project/default)
  "arn:aws:bedrock:*::foundation-model/openai.gpt-5.6-*",
  "arn:aws:bedrock:*:*:inference-profile/us.openai.gpt-5.6-*",
  "arn:aws:bedrock:*:*:inference-profile/global.openai.gpt-5.6-*",
  "arn:aws:bedrock:*::foundation-model/openai.gpt-6-*",
  "arn:aws:bedrock:*::foundation-model/openai.gpt-6.1-*",
  "arn:aws:bedrock:*::foundation-model/openai.gpt-6.2-*",
  "arn:aws:bedrock:*::foundation-model/openai.gpt-6.3-*",
  "arn:aws:bedrock:*:*:inference-profile/us.openai.gpt-6-*",
  "arn:aws:bedrock:*:*:inference-profile/us.openai.gpt-6.1-*",
  "arn:aws:bedrock:*:*:inference-profile/us.openai.gpt-6.2-*",
  "arn:aws:bedrock:*:*:inference-profile/us.openai.gpt-6.3-*",
  "arn:aws:bedrock:*:*:inference-profile/global.openai.gpt-6-*",
  "arn:aws:bedrock:*:*:inference-profile/global.openai.gpt-6.1-*",
  "arn:aws:bedrock:*:*:inference-profile/global.openai.gpt-6.2-*",
  "arn:aws:bedrock:*:*:inference-profile/global.openai.gpt-6.3-*",
  "arn:aws:bedrock:*:*:project/default",
]
```

적용:

```bash
cd deployment/terraform/environments/llm-gateway-prod
terraform plan -target=module.irsa
terraform apply -target=module.irsa
```

정책 `llm-gateway-prod-gateway-proxy-bedrock`이 갱신되면 파드 재시작 없이도 보통 즉시 반영됩니다.

**검증 예**

```bash
# VK = add_agent.py 가 준 virtual_key
curl -sS https://llm.my-agentic-ai.click/v1/messages \
  -H "Authorization: Bearer $VIRTUAL_KEY" \
  -H "Content-Type: application/json" \
  -H "anthropic-version: 2023-06-01" \
  -d '{"model":"claude-sonnet-5","max_tokens":16,"messages":[{"role":"user","content":"ping"}]}'
# → HTTP 200
```

| alias | IAM 수정 후 |
|-------|-------------|
| `claude-sonnet-5`, `claude-opus-5-5`, `claude-sonnet-5-5`, `claude-haiku-5-5` | 200 |
| `claude-sonnet-4-6` | 200 (기존에도 가능) |
| `claude-fable-5` | IAM OK여도 계정의 Bedrock data retention이 `aws_review`가 아니면 400 |

DB에 alias가 없을 때만 [`add_model.py`](add_model.py)로 등록합니다. **alias만 추가하고 IAM을 안 바꾸면 Claude 5는 계속 403**입니다.  
`add_model.py`는 ClaudeAdmin id_token이 필요합니다 (`--email` + `--password` 또는 `gateway-cli login` 후 `--token-file`).

### 참고 자료

- Cognito ↔ Entra federation: [deployment/docs/eks-fargate/10-entra-cognito-federation.md](deployment/docs/eks-fargate/10-entra-cognito-federation.md)
- 설치 기록: [installation-log.md](installation-log.md)
- Agent: [`add_agent.py`](add_agent.py), Agent VK 재발급: [`update_apiKey.py`](update_apiKey.py), Entra 팀맵 변경: [`update_group_id.py`](update_group_id.py), Graph display_name sync: [`sync_group_id.py`](sync_group_id.py), 모델 alias: [`add_model.py`](add_model.py), 팀장 지정: [`add_teamleader.py`](add_teamleader.py)
- IRSA 모델 ARN: `deployment/terraform/environments/llm-gateway-prod/terraform.tfvars` → `bedrock_allowed_model_arns`

## Quick Guide

Claude Code · Codex · Cowork를 **이 prod 게이트웨이**에 붙이는 최소 절차입니다.  
상세·트러블슈팅: [guides/user-guide.md](./guides/user-guide.md), [guides/QUICKSTART.md](./guides/QUICKSTART.md).

| 값 | prod |
|----|------|
| Gateway | `https://llm.my-agentic-ai.click` |
| Admin API | `https://admin-api.my-agentic-ai.click` |
| 로그인 | Hosted UI → **EntraID** (`gateway-cli login`) |

### 공통: gateway-cli 설치 · 로그인

세 클라이언트 모두 **같은** `gateway-cli` 로그인(OIDC → VK)을 씁니다. **v2**가 필요합니다 ([gateway-cli v2의 설치](#gateway-cli-v2의-설치)).

```bash
# 이미 v2면 생략
gateway-cli login --help   # "exchanges the id_token for a Virtual Key" 확인

gateway-cli login          # 브라우저 → EntraID
gateway-cli status
```

토큰·VK: `~/.gateway-cli/oidc-tokens.json`, `vk-cache.json` (mode 0600).

### Claude Code

```bash
# (없으면) npm install -g @anthropic-ai/claude-code

sudo gateway-cli setup \
  --gateway-url https://llm.my-agentic-ai.click \
  --admin-api-url https://admin-api.my-agentic-ai.click

claude
```

- macOS는 시스템 managed settings 쓰기에 `sudo`가 필요합니다 (본인 Mac 로그인 비밀번호).
- 원복: `gateway-cli disable`
- 확인: `gateway-cli status` → Gateway **[ON]** 후 Claude Code 재시작

### Cowork

`gateway-cli login`(또는 Claude Code 사용) 후 Virtual Key는 로컬 캐시에 저장됩니다. 다음 명령어로 조회합니다.

```bash
# VK 문자열 출력
python3 -c 'import json; from pathlib import Path; print(json.load(open(Path.home()/".gateway-cli"/"vk-cache.json"))["virtual_key"])'
```

python이 설치되어 있지 않다면, 아래의 파일을 직접 열어서 확인합니다.

| 항목 | 위치 |
|------|------|
| Virtual Key | `~/.gateway-cli/vk-cache.json` → `virtual_key` |
| OIDC 토큰 | `~/.gateway-cli/oidc-tokens.json` |

파일이 없거나 키가 만료되면 `gateway-cli login`을 다시 실행하세요. (mode 0600 — 타인과 공유하지 마세요.)



### Codex

`gateway-cli login`으로 VK를 확보한 뒤 `~/.codex/config.toml`에 provider를 넣고, 환경변수 **`AWSOME_API_KEY`** 에 VK를 등록한 다음 `codex`를 실행합니다.

1. `~/.codex/config.toml`에 gateway provider 추가

```toml
model = "gpt-6.1-sol"
model_provider = "gateway"

[model_providers.gateway]
name = "LLM Gateway"
base_url = "https://llm.my-agentic-ai.click/v1"
wire_api = "responses"
env_key = "AWSOME_API_KEY"
```

2. macOS — `AWSOME_API_KEY` 등록 (셸 + GUI/Codex 앱)

Codex GUI·새 터미널 모두에서 쓰려면 `~/.zshrc`와 LaunchAgent(`launchctl setenv`)에 같이 넣습니다.

```bash
# 현재 VK
VK="$(python3 -c 'import json; from pathlib import Path; print(json.load(open(Path.home()/".gateway-cli"/"vk-cache.json"))["virtual_key"])')"

# 셸 로그인용
grep -q '^export AWSOME_API_KEY=' ~/.zshrc \
  && sed -i '' "s|^export AWSOME_API_KEY=.*|export AWSOME_API_KEY=\"$VK\"|" ~/.zshrc \
  || echo "export AWSOME_API_KEY=\"$VK\"" >> ~/.zshrc
export AWSOME_API_KEY="$VK"

# GUI 세션용 (로그인 시 자동) — ~/Library/LaunchAgents/com.user.awsome-api-key.plist
cat > ~/Library/LaunchAgents/com.user.awsome-api-key.plist <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>com.user.awsome-api-key</string>
  <key>ProgramArguments</key>
  <array>
    <string>/bin/launchctl</string>
    <string>setenv</string>
    <string>AWSOME_API_KEY</string>
    <string>${VK}</string>
  </array>
  <key>RunAtLoad</key><true/>
</dict>
</plist>
EOF
launchctl bootout "gui/$(id -u)/com.user.awsome-api-key" 2>/dev/null || true
launchctl bootstrap "gui/$(id -u)" ~/Library/LaunchAgents/com.user.awsome-api-key.plist
launchctl setenv AWSOME_API_KEY "$VK"

# 확인
echo "${AWSOME_API_KEY:0:12}…"
launchctl getenv AWSOME_API_KEY | cut -c1-12

codex
```

`vk-cache.json`이 없거나 만료되면 `gateway-cli login` 후 위 등록을 다시 실행하세요. VK 파일 위치는 [API Key 확인](#api-key-확인)을 참고합니다.

> `name`·`model`을 빠뜨리면 Codex가 기동 실패하거나 메타데이터가 어긋납니다. 자세한 주의는 [QUICKSTART §2-B](./guides/QUICKSTART.md)를 보세요.
> Codex를 이미 켠 상태면 **앱을 완전히 종료 후 재시작**해야 `launchctl setenv` 값이 보입니다.

### API Key 확인

`gateway-cli login`(또는 Claude Code / Cowork 사용) 후 Virtual Key는 로컬 캐시에 저장됩니다.

```bash
# VK 문자열 출력
python3 -c 'import json; from pathlib import Path; print(json.load(open(Path.home()/".gateway-cli"/"vk-cache.json"))["virtual_key"])'
```

| 항목 | 위치 |
|------|------|
| Virtual Key | `~/.gateway-cli/vk-cache.json` → `virtual_key` |
| OIDC 토큰 | `~/.gateway-cli/oidc-tokens.json` |

파일이 없거나 키가 만료되면 `gateway-cli login`을 다시 실행하세요. (mode 0600 — 타인과 공유하지 마세요.)

### 팀장 지정

Admin UI에는 팀장 지정 화면이 없습니다. **Admin(`ClaudeAdmin`)** 으로 `gateway-cli login`한 뒤, 스크립트 또는 Admin API로 지정합니다.  
대상은 이미 해당 팀의 **활성 멤버**여야 합니다. 상세 권한: [guides/admin-guide.md §1.3](./guides/admin-guide.md).

#### A) 스크립트 (`add_teamleader.py`)

토큰을 넘기지 않습니다. `~/.gateway-cli/oidc-tokens.json`을 쓰고, 만료 시 `refresh_token`으로 갱신합니다.

```bash
# Admin으로 로그인 (한 번)
gateway-cli login

# 팀장 지정
python3 add_teamleader.py user@company.com

# 조회만 (PUT 안 함)
python3 add_teamleader.py user@company.com --dry-run
```

#### B) curl (Admin API)

```bash
ADMIN_API_URL="https://admin-api.my-agentic-ai.click"
EMAIL="user@company.com"

# gateway-cli 로그인 캐시의 id_token
ID_TOKEN="$(python3 -c 'import json; from pathlib import Path; print(json.load(open(Path.home()/".gateway-cli"/"oidc-tokens.json"))["id_token"])')"

# 1) 이메일로 user_id / team_id 조회
eval "$(
  EMAIL="$EMAIL" ID_TOKEN="$ID_TOKEN" ADMIN_API_URL="$ADMIN_API_URL" python3 - <<'PY'
import json, os, urllib.parse, urllib.request
email = os.environ["EMAIL"]
url = f'{os.environ["ADMIN_API_URL"].rstrip("/")}/admin/users?{urllib.parse.urlencode({"email": email, "limit": 1})}'
req = urllib.request.Request(url, headers={"Authorization": f"Bearer {os.environ['ID_TOKEN']}"})
items = json.load(urllib.request.urlopen(req))["items"]
if not items:
    raise SystemExit(f"user not found: {email}")
u = items[0]
print(f'USER_ID={u["id"]}')
print(f'TEAM_ID={u["team_id"]}')
print(f'TEAM_NAME={u.get("team_name") or ""}')
PY
)"
echo "USER_ID=$USER_ID TEAM_ID=$TEAM_ID TEAM_NAME=$TEAM_NAME"

# 2) 팀 리더 지정
curl -sS -X PUT "$ADMIN_API_URL/admin/teams/$TEAM_ID/leader" \
  -H "Authorization: Bearer $ID_TOKEN" \
  -H "Content-Type: application/json" \
  -d "{\"user_id\": \"$USER_ID\"}" | python3 -m json.tool
```

| 제약 | 내용 |
|------|------|
| 권한 | 호출자는 Admin (`ClaudeAdmin` / `ADMIN`) |
| 대상 | 그 팀 소속 + `is_active=true` |
| Admin을 리더로 | 지정 가능 — `ADMIN` 역할은 유지 |
| 교체 | 새 리더를 지정하면 이전 리더는 `DEVELOPER`로 복귀 |


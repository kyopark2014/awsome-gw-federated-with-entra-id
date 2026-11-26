# AWSome AI Gateway Federated with Entra-ID

이 repo는 [awsome-ai-gateway](https://github.com/aws-samples/sample-agentic-ai-acceleration-kr/tree/main/projects/awsome-ai-gateway)로 부터 가져와서 Entra-ID로 Federation하는것을 구현하고 설명합니다.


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

### Entra-Id Federation

**Microsoft Entra ID → Cognito OIDC IdP → Pre Token Generation → admin-api** 경로를 사용합니다. 최종 사용자에게 발급·교환되는 토큰은 여전히 **Cognito `id_token`** 입니다.

#### 흐름

1. gateway-cli / Admin UI가 Cognito Hosted UI로 authorize
2. Hosted UI에서 **EntraID** IdP 선택 → Azure AD 로그인
3. Cognito가 federated 사용자를 생성(또는 연결)하고 Pre Token Generation Lambda 호출
4. 토큰에 `Claude_*` 팀 그룹이 없으면 **`Claude_AWS_Users`** 주입 (부서 `AWS` / 팀 `Users`)
5. `POST /v1/auth/exchange` → `cognito:groups`로 팀 매핑 후 Virtual Key 발급

#### Terraform (Cognito 모듈)

| 항목 | 내용 |
|------|------|
| IdP | `aws_cognito_identity_provider` type `OIDC`, name `EntraID` |
| App client | `supported_identity_providers = ["COGNITO", "EntraID"]` (native break-glass 유지) |
| 기본 그룹 | `Claude_AWS_Users` (모듈이 `default_team_group`으로 groups에 합침) |
| Lambda | Pre Token Generation V2_0 — 팀 그룹 없으면 default 주입 + `AdminAddUserToGroup` |
| Redirect URI | `terraform output -raw cognito_oauth_idpresponse_uri` → Azure App Registration에 등록 |

```hcl
enable_cognito_pre_token_generation = true
cognito_default_team_group          = "Claude_AWS_Users"

enable_cognito_entra_federation = true
cognito_entra_client_id         = "<AZURE_APP_CLIENT_ID>"
cognito_entra_client_secret     = "<AZURE_APP_CLIENT_SECRET>"
cognito_entra_oidc_issuer       = "https://login.microsoftonline.com/<TENANT_ID>/v2.0"
```

Azure App Registration: Web Redirect URI에 Cognito `.../oauth2/idpresponse`를 넣고, scopes는 `openid email profile`을 사용합니다.

#### admin-api / Helm (Lambda 누락 대비)

- env `OIDC_DEFAULT_TEAM_GROUP=Claude_AWS_Users` (`adminApi.oidc.defaultTeamGroup`)
- unmatched 시 named group으로 팀 get_or_create 후, 그래도 실패하면 `rejectUnmatchedGroups`에 따름
- `rejectUnmatchedGroups: true` 유지 권장 — Lambda가 본체, admin-api는 방어선

#### 문서·로그

- 상세 설계: [deployment/docs/eks-fargate/10-entra-cognito-federation.md](./deployment/docs/eks-fargate/10-entra-cognito-federation.md)
- Admin UI SSO(HTTPS): [07-cognito-onboarding.md](./deployment/docs/eks-fargate/07-cognito-onboarding.md) §7
- 적용 절차·트러블슈팅: 아래 [Entra-ID Federation](#entra-id-federation) (§1–§6)
- 적용 기록: [installation-log.md](./installation-log.md) § 8

Entra client secret이 아직 없으면 `enable_cognito_entra_federation=false`로 두고 Pre Token Lambda·`Claude_AWS_Users` 그룹만 먼저 apply할 수 있습니다. Admin UI 브라우저 SSO는 Entra IdP와 별도로 HTTPS 도메인 + admin-ui Cognito client가 필요합니다.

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

적용 결과: Cognito IdP `EntraID`, CLI client `supported_identity_providers = ["COGNITO","EntraID"]`, Pre Token Lambda `llm-gateway-prod-cognito-pre-token`, 그룹 `Claude_AWS_Users`.

### 2) Admin UI HTTPS + SSO (도메인)

Admin UI 브라우저 로그인은 Entra client id와 별개입니다. Cognito **admin-ui app client** + HTTPS 콜백이 필요합니다 (`07-cognito-onboarding.md` §7).

Cognito는 **localhost가 아니면 HTTPS 콜백만** 등록합니다. 설치 직후 Admin UI가 HTTP ALB DNS만 노출된 상태에서는 `cognito_admin_ui_callback_urls`에 `http://k8s-…elb.amazonaws.com/…`를 넣어도 Terraform 검증에서 막힙니다. 따라서 Admin UI(및 Admin API·Gateway)에 **HTTPS 도메인을 먼저 할당**한 뒤 콜백 URL을 등록합니다.

이 배포에서는 **`my-agentic-ai.click`** 하위 도메인을 사용합니다.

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
Admin UI는 `GET /admin/me`에서 `auth.users.sso_subject`를 id_token **`sub`로만** 조회합니다(email 아님).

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

## 정리



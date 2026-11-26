# Installation Log — awsome-gw-federated-with-entra-id

기록 일시: **2026-11-26 21:15 KST**  
대상 계정: `<ACCOUNT_ID>` (`arn:aws:iam::<ACCOUNT_ID>:user/<OPERATOR>`)  
기준 문서: `README.md` → **설치전 설정**

> 보안: 이 문서의 계정 ID·이메일·비밀번호·클라이언트 ID·호스트명·시크릿 이름은  
> 플레이스홀더(`<...>`)로 치환했습니다. 실제 값은 Terraform output / Secrets Manager / kubectl 로 조회하세요.

이 로그는 README 설치전 설정을 파일/AWS에 반영한 결과입니다.

---

## 0. 작업 전 상태 스냅샷

| 항목 | 작업 전 |
|------|---------|
| `terraform.tfvars` | 없음 (`.example`만 존재) |
| `enable_body_logging` | 변수 기본값 `false` (variables.tf) |
| `gatewayProxy.env` Firehose/S3 | 미설정 (values.yaml 기본 `""`) |
| `adminApi.oidc.vkTtlHours` | `1` |
| AgentCore Gateway `awsome-ai-gw-websearch` (us-east-1) | 없음 |
| Firehose `llm-gateway-prod-body-logs` | 없음 (terraform apply 후 생성 예정) |
| S3 `llm-gateway-prod-gateway-body-logs-<ACCOUNT_ID>` | 없음 |
| IAM `llm-gateway-prod-gateway-proxy-bedrock` | 없음 |

---

## 1. 본문 확인을 위한 로깅 설정

### 1.1 Terraform — `enable_body_logging = true`

**파일:** `deployment/terraform/environments/llm-gateway-prod/terraform.tfvars`  
(새로 생성: `terraform.tfvars.example` 복사 후 수정)

```hcl
enable_body_logging     = true
# body_log_retention_days = 90
```

| 키 | 변경 |
|----|------|
| `cognito_domain_suffix` | `vanilla-auth-CHANGE_ACCOUNT_ID` → `vanilla-auth-<ACCOUNT_ID>` |
| `eks_access_entries.developer.principal_arn` | placeholder → `arn:aws:iam::<ACCOUNT_ID>:user/<OPERATOR>` |

apply 후 예상 이름:

- Firehose: `llm-gateway-prod-body-logs`
- S3: `llm-gateway-prod-gateway-body-logs-<ACCOUNT_ID>`

### 1.2 Helm — gateway-proxy env (Firehose / S3)

```yaml
FIREHOSE_STREAM_NAME: "llm-gateway-prod-body-logs"
BODY_LOG_S3_BUCKET: "llm-gateway-prod-gateway-body-logs-<ACCOUNT_ID>"
```

이중 잠금: (1) env 비어 있지 않음 (2) Admin UI `/monitoring` 토글 ON

### 1.3 Admin UI — Body logging 런타임 토글

배포 후: Admin UI 스위치 또는 `PUT /admin/settings/body-logging` `{ "enabled": true }`

---

## 2. API Key(Virtual Key) 유효기간

| 항목 | Before | After |
|------|--------|-------|
| `vkTtlHours` | `1` | `4320` (180일) |

---

## 3. Web Search

### 3.1 AgentCore Gateway + WebSearch target 프로비저닝

```bash
REGION=us-east-1 \
GW_NAME=awsome-ai-gw-websearch \
ROLE_NAME=llm-gateway-prod-agentcore-websearch-gw \
TARGET_NAME=web-search-tool \
CALLER_ROLE_ARN=arn:aws:iam::<ACCOUNT_ID>:role/llm-gateway-prod-gateway-proxy-bedrock \
python3 deployment/scripts/provision_agentcore_websearch.py deploy
```

| 리소스 | 값 |
|--------|-----|
| Account | `<ACCOUNT_ID>` |
| Region | `us-east-1` |
| IAM exec role | `arn:aws:iam::<ACCOUNT_ID>:role/llm-gateway-prod-agentcore-websearch-gw` |
| Gateway ID | `<AGENTCORE_GATEWAY_ID>` |
| Gateway status | `READY` (`authorizerType=AWS_IAM`) |
| Target ID | `<AGENTCORE_TARGET_INTERNAL_ID>` |
| Target name / status | `web-search-tool` / `READY` |
| MCP URL | `https://<AGENTCORE_GATEWAY_ID>.gateway.bedrock-agentcore.us-east-1.amazonaws.com/mcp` |

조회: `REGION=us-east-1 GW_NAME=awsome-ai-gw-websearch python3 deployment/scripts/provision_agentcore_websearch.py status`

### 3.2 Helm — gateway-proxy env

```yaml
AGENTCORE_GATEWAY_URL: "https://<AGENTCORE_GATEWAY_ID>.gateway.bedrock-agentcore.us-east-1.amazonaws.com/mcp"
AGENTCORE_REGION: "us-east-1"
AGENTCORE_TARGET_ID: "web-search-tool"
WEB_SEARCH_ENABLED: "true"
```

### 3.3 IRSA role ARN

placeholder `123456789012` → `<ACCOUNT_ID>` (`llm-gateway-prod-gateway-proxy-bedrock`)

### 3.4~3.5 Admin UI 토글 / 배포 후 검증

클라이언트별 `web_search_enabled` ON (`claude-code` / `codex` / `cowork`).  
기동 로그 `agentcore_mcp_client_configured` 확인.

---

## 4. 변경 파일 요약

| 파일 | 변경 요약 |
|------|-----------|
| `terraform.tfvars` | **신규** (gitignore). body logging + 계정 식별자 |
| `terraform.tfvars.example` | body logging 주석 블록 |
| `values-eks-fargate-prod.yaml` | Firehose/S3, AgentCore/WebSearch, `vkTtlHours=4320`, IRSA |
| `installation-log.md` | 본 로그 |

---

## 5. 설치전 설정 체크리스트 (갱신)

- [x] `terraform init` / `terraform apply`
- [x] Firehose/S3 이름 = Helm 값 일치
- [x] Helm install (`install-eks.sh prod`)
- [x] `AGENTCORE_*` / `WEB_SEARCH_*` / `FIREHOSE_*` / `BODY_LOG_*` env 확인
- [x] Body logging 토글 ON
- [x] `claude-code` / `codex` / `cowork` web_search_enabled ON
- [x] `agentcore_mcp_client_configured` 확인

---

## 6. 명령 기록 (복원용) — AgentCore

```bash
REGION=us-east-1 GW_NAME=awsome-ai-gw-websearch \
  python3 deployment/scripts/provision_agentcore_websearch.py status
```

---

## 7. Deployer Guide 설치 (2026-11-26 21:19~22:07 KST)

기준: `guides/deployer-guide.md` + `deployment/docs/eks-fargate/01~05,07`

### 7.1 사전 도구

| 도구 | 버전 |
|------|------|
| AWS CLI | 2.37.9 |
| Terraform | 1.11.4 |
| kubectl | 1.36.6 |
| Helm | 4.2.3 |
| Docker | 28.0.4 |
| jq | 1.7.1 |

계정: `<ACCOUNT_ID>` / 리전: `ap-northeast-2` / 환경: **prod**

### 7.2 Step 1 — tfstate 부트스트랩

| 리소스 | 값 |
|--------|-----|
| S3 | `llm-gateway-vanilla-tfstate-<ACCOUNT_ID>` |
| DynamoDB | `llm-gateway-vanilla-tflock` |

### 7.3 Step 2 — Terraform apply

Plan: 155 to add, 0 to change, 0 to destroy.  
수정: prod cluster-mode ElastiCache `elasticache_endpoint` = `coalesce(configuration, primary)`.

| key | value |
|-----|-------|
| cluster_name | `llm-gateway-prod` |
| application_db_endpoint | `<RDS_PROXY_ENDPOINT>` |
| elasticache_endpoint | `<ELASTICACHE_CONFIG_ENDPOINT>` |
| cognito_user_pool_id | `<COGNITO_USER_POOL_ID>` |
| cognito_client_id | `<COGNITO_CLIENT_ID>` (민감 — output으로만 조회) |
| cognito_hosted_ui_domain | `llm-gateway-prod-vanilla-auth-<ACCOUNT_ID>.auth.ap-northeast-2.amazoncognito.com` |
| body_log_firehose_stream | `llm-gateway-prod-body-logs` |
| body_log_bucket | `llm-gateway-prod-gateway-body-logs-<ACCOUNT_ID>` |
| gateway_proxy_role_arn | `arn:aws:iam::<ACCOUNT_ID>:role/llm-gateway-prod-gateway-proxy-bedrock` |
| aurora master secret | `rds!cluster-<UUID>` (Secrets Manager에서 조회) |

### 7.4 Step 3 — Secrets

| Secret | 처리 |
|--------|------|
| `/llm-gateway/prod/app` | 수동 생성 (VK / nextauth / jwks) — **값 비공개** |
| `/llm-gateway/prod/db` | Terraform 자동 |
| `/llm-gateway/prod/db/gateway-user` | Terraform 자동 |
| `/llm-gateway/prod/redis` | AUTH 토큰 복사 생성 — **값 비공개** |

### 7.5 Step 4 — ECR + Helm

| 이미지 | 태그 |
|--------|------|
| gateway-proxy | `1.0.55-runtimeplane` |
| admin-api / scheduler | `1.0.68-invlogaudit` |
| admin-ui | `1.0.99-modelform` |
| notification-worker | `1.0.43-rebrand` |
| cost-recorder-worker | `1.0.47-websearch` |
| migration | `1.0.52-head0033` |

`install-eks.sh prod` → Helm release `llm-gateway` rev 2, 전 Pod Ready.  
Observability: `kps` + `prometheus-adapter` + `otel-collector`.

### 7.6 ALB 엔드포인트

| 서비스 | ALB |
|--------|-----|
| Gateway | `http://<GATEWAY_ALB_DNS>` |
| Admin API | `http://<ADMIN_API_ALB_DNS>` |
| Admin UI | `http://<ADMIN_UI_ALB_DNS>` |

조회: `kubectl get ingress -n llm-gateway`

### 7.7 Cognito 관리자

| 항목 | 값 |
|------|-----|
| email | `<ADMIN_EMAIL>` |
| groups | `ClaudeAdmin`, `Claude_AWS-AI-Specialist` |
| status | `CONFIRMED` |
| 임시 비밀번호 | **[REDACTED]** — 운영자만 보관, 최초 로그인 후 변경 |

### 7.8 Smoke test

```bash
./deployment/scripts/smoke-test.sh --namespace llm-gateway --env prod --with-bedrock
# PASS: 18   FAIL: 0
```

### 7.9 gateway-proxy env

`AGENTCORE_*`, `WEB_SEARCH_*`, `FIREHOSE_*`, `BODY_LOG_*` pod 주입 확인 (값 생략).

### 7.10 런타임 토글 + MCP 확인 (2026-11-26 22:16 KST)

Cognito JWKS → `auth.admin_jwt_configs` 등록, placeholder PEM 비활성 → admin-api 롤아웃.

- `POST /v1/auth/exchange` → 200 (운영자 프로비저닝)
- `PUT /admin/settings/body-logging` `{"enabled":true}` → OK
- `PUT /admin/routing-profiles/{claude-code,codex,cowork}/web-search` `{"enabled":true}` → OK

MCP 기동 로그 (3 pods × 2 workers = 6건): `agentcore_mcp_client_configured` (`us-east-1` / `web-search-tool`)

### 7.11 남은 운영 작업

- [ ] Cognito 임시 비밀번호 변경 (**평문 비밀번호는 이 문서에 두지 않음**)
- [ ] (선택) Admin UI SSO용 `cognito_admin_ui_callback_urls` + HTTPS 도메인
- [ ] Grafana 비밀번호: `kubectl -n observability get secret kps-grafana-admin -o jsonpath='{.data.admin-password}' | base64 -d` (**출력 공유 금지**)
- [x] Entra federation enable apply (§ 8) — Redirect URI Azure 등록·로그인 스모크는 운영자 확인
- [x] Admin UI HTTPS + SSO (`admin.my-agentic-ai.click`) — ACM 재발급·Route53·Cognito admin-ui client
- [ ] (권장) 채팅에 노출된 client secret 로테이션 후 tfvars 재적용

---

## 8. Cognito ↔ Entra ID Federation 구현 (2026-11-26)

`awsome-ai-gateway` Google federation과 동일 패턴으로 Entra ID(OIDC) federation 코드를 반영했다. **IdP secret은 이 로그에 기록하지 않는다.**

### 8.1 설계 요지

- Cognito Hosted UI → **EntraID** OIDC IdP → Cognito `id_token` → admin-api exchange
- Entra는 기본적으로 Cognito `Claude_*` 그룹을 주지 않음 → Pre Token Generation Lambda가 `Claude_AWS_Users` 주입
- admin-api `OIDC_DEFAULT_TEAM_GROUP`은 Lambda 누락 시 named fallback (부서 `AWS` / 팀 `Users`)

### 8.2 Terraform (모듈)

| 파일 | 변경 |
|------|------|
| `modules/cognito/main.tf` | `aws_cognito_identity_provider.entra` (OIDC), IdP list, Pre Token Lambda + IAM, `effective_groups` |
| `modules/cognito/variables.tf` | `enable_entra_federation`, `entra_client_*`, `entra_oidc_issuer`, `default_team_group`, … |
| `modules/cognito/outputs.tf` | `entra_federation_enabled`, `oauth_idpresponse_uri`, `default_team_group`, Lambda ARN |
| `modules/cognito/lambda/pre_token_gen/handler.py` | V2_0 — 팀 그룹 없으면 default 주입 + `AdminAddUserToGroup` |
| prod/dev `main.tf` / `variables.tf` / `outputs.tf` | 모듈 배선 + `cognito_*` 변수·output |
| `terraform.tfvars(.example)` | `Claude_AWS_Users`, pre-token=true, entra enable=false (secret 대기) |

### 8.3 admin-api / Helm

| 파일 | 변경 |
|------|------|
| `admin-api/.../config.py` | `OIDC_DEFAULT_TEAM_GROUP` 기본값 `Claude_AWS_Users` |
| `oidc_service.py` / `cognito_sync_service.py` | unmatched 시 named fallback |
| `tests/unit/test_oidc_default_team_group.py` | 단위 테스트 추가 |
| chart `_helpers.tpl` | `OIDC_DEFAULT_TEAM_GROUP` env |
| `values.yaml` / `values-eks-fargate-{dev,prod,prod-loadtest}.yaml` | `defaultTeamGroup: Claude_AWS_Users` |

### 8.4 문서

- `README.md` § Entra-Id Federation
- `deployment/docs/eks-fargate/10-entra-cognito-federation.md`

### 8.5 적용 상태 (prod `262976740991`)

| 단계 | 상태 |
|------|------|
| 코드/문서 반영 | 완료 |
| Pre Token Lambda + `Claude_AWS_Users` 그룹 terraform apply | **완료** (5 add, 1 change) — Lambda `llm-gateway-prod-cognito-pre-token` |
| IdP response URI | `https://llm-gateway-prod-vanilla-auth-262976740991.auth.ap-northeast-2.amazoncognito.com/oauth2/idpresponse` |
| Entra IdP enable (`enable_cognito_entra_federation=true`) | **완료** (2026-11-26) — Cognito IdP `EntraID` 등록, CLI client `["COGNITO","EntraID"]`, `cognito_entra_federation_enabled=true` |
| Tenant / Client | tenant `<TENANT_ID>`, client id `<AZURE_APP_CLIENT_ID>` (secret은 tfvars만, **문서·git 미기록**) |
| admin-api 이미지 `1.0.69-entra-default-team` + Helm upgrade | **완료** — admin-api 3/3 Ready, scheduler Ready, `OIDC_DEFAULT_TEAM_GROUP=Claude_AWS_Users` |
| 참고 | Helm upgrade hook로 `llm-gateway-redis` ExternalSecret이 잠시 사라짐 → 수동 재생성 후 롤아웃 완료 |

### 8.7 Azure Redirect URI 확인 (운영자)

App Registration → Authentication → Web Redirect URI에 아래가 **반드시** 있어야 Hosted UI Entra 로그인이 된다.

```
https://llm-gateway-prod-vanilla-auth-262976740991.auth.ap-northeast-2.amazoncognito.com/oauth2/idpresponse
```

검증: Cognito Hosted UI에서 **EntraID** 선택 → Entra 로그인 → 그룹 없으면 `Claude_AWS_Users` → VK 발급.

### 8.8 Admin UI 도메인 + SSO (2026-11-26)

`awsome-ai-gateway`와 동일 도메인으로 전환.

| 항목 | 값 |
|------|-----|
| Admin UI | https://admin.my-agentic-ai.click |
| Admin API | https://admin-api.my-agentic-ai.click |
| Gateway | https://llm.my-agentic-ai.click |
| ACM admin/admin-api | `arn:aws:acm:ap-northeast-2:<ACCOUNT_ID>:certificate/<ADMIN_ACM_CERT_ID>` (재발급) |
| ACM llm | `arn:aws:acm:ap-northeast-2:<ACCOUNT_ID>:certificate/<LLM_ACM_CERT_ID>` (재발급) |
| Cognito admin-ui client | `<COGNITO_ADMIN_UI_CLIENT_ID>` (`terraform output cognito_admin_ui_client_id`) |
| DNS | stock Route53 `Z04327013V8HP1JSXPGNM` → federated ALB alias |

### 8.6 Entra 활성화 체크리스트

1. Azure App Registration 생성, Redirect URI = `terraform output -raw cognito_oauth_idpresponse_uri`
2. `terraform.tfvars`에 client id/secret/issuer 기입, `enable_cognito_entra_federation = true`
3. `terraform apply` (prod)
4. admin-api 재배포 (Helm values에 `defaultTeamGroup` 반영됨)
5. Hosted UI에서 EntraID 로그인 → 그룹 없을 때 `Claude_AWS_Users` → VK 발급 확인

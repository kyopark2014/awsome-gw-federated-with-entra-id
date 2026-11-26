# Installation Log — awsome-gw-federated-with-entra-id

기록 일시: **2026-11-26 21:15 KST**  
대상 계정: **262976740991** (`arn:aws:iam::262976740991:user/kyopark2014`)  
기준 문서: `README.md` → **설치전 설정**

이 로그는 README 설치전 설정을 파일/AWS에 반영한 결과입니다.  
Terraform apply / Helm install / Admin UI 런타임 토글은 아직 수행하지 않았습니다(배포 이후 단계).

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
| S3 `llm-gateway-prod-gateway-body-logs-262976740991` | 없음 (terraform apply 후 생성 예정) |
| IAM `llm-gateway-prod-gateway-proxy-bedrock` | 없음 (terraform apply 후 생성 예정) |

---

## 1. 본문 확인을 위한 로깅 설정

### 1.1 Terraform — `enable_body_logging = true`

**파일:** `deployment/terraform/environments/llm-gateway-prod/terraform.tfvars`  
(새로 생성: `terraform.tfvars.example` 복사 후 수정)

반영 내용:

```hcl
# 요청/응답 본문 로깅 sink (Firehose → S3)
enable_body_logging     = true
# body_log_retention_days = 90   # 기본 90일, 0이면 무기한
```

부가로 같은 파일에 계정 식별자를 채움:

| 키 | 변경 |
|----|------|
| `cognito_domain_suffix` | `vanilla-auth-CHANGE_ACCOUNT_ID` → `vanilla-auth-262976740991` |
| `eks_access_entries.developer.principal_arn` | `arn:aws:iam::ACCOUNT_ID:role/YOUR_ROLE` → `arn:aws:iam::262976740991:user/kyopark2014` |

**참고:** `terraform.tfvars.example`에도 body logging 주석 블록을 추가해 두었습니다(값은 주석 상태, 실제 활성은 `terraform.tfvars`).

**아직 안 된 것:** `terraform apply` 전이므로 Firehose 스트림·S3 버킷·IRSA 쓰기 권한은 AWS에 아직 없습니다. apply 후 예상 이름:

- Firehose: `llm-gateway-prod-body-logs`
- S3: `llm-gateway-prod-gateway-body-logs-262976740991`

### 1.2 Helm — gateway-proxy env (Firehose / S3)

**파일:** `deployment/charts/llm-gateway/values-eks-fargate-prod.yaml`  
위치: `gatewayProxy.env`

```yaml
FIREHOSE_STREAM_NAME: "llm-gateway-prod-body-logs"
BODY_LOG_S3_BUCKET: "llm-gateway-prod-gateway-body-logs-262976740991"
```

이중 잠금 구조:

1. 위 env가 비어 있지 않아야 로거가 활성화 가능(정적)
2. Admin UI `/monitoring` 런타임 토글이 ON이어야 실제 수집 시작(기본 OFF)

### 1.3 Admin UI — Body logging 런타임 토글

**상태: 배포 후 대기**

Helm/Terraform만으로는 수집이 시작되지 않습니다. 클러스터·Admin API 기동 후 아래 중 하나로 ON:

- Admin UI → Invocation Body Logging 스위치 ON  
- API: `PUT /admin/settings/body-logging` body `{ "enabled": true }`

---

## 2. API Key(Virtual Key) 유효기간

**파일:** `deployment/charts/llm-gateway/values-eks-fargate-prod.yaml`  
위치: `adminApi.oidc.vkTtlHours`

| 항목 | Before | After |
|------|--------|-------|
| `vkTtlHours` | `1` | `4320` (180일) |

README 본문은 “60일(1440시간)”이라고도 적혀 있으나, 같은 절의 설정 예시와 원본 `awsome-ai-gateway` prod 값은 **4320**이므로 예시를 따랐습니다.  
이미 발급된 VK는 발급 시점 TTL을 유지합니다. chart helper가 `OIDC_VK_TTL_HOURS` env로 주입하므로 `adminApi.env`에 중복 넣지 않았습니다.

---

## 3. Web Search

### 3.1 AgentCore Gateway + WebSearch target 프로비저닝

**실행 시각:** 2026-11-26 21:14~21:15 KST  
**명령:**

```bash
REGION=us-east-1 \
GW_NAME=awsome-ai-gw-websearch \
ROLE_NAME=llm-gateway-prod-agentcore-websearch-gw \
TARGET_NAME=web-search-tool \
CALLER_ROLE_ARN=arn:aws:iam::262976740991:role/llm-gateway-prod-gateway-proxy-bedrock \
python3 deployment/scripts/provision_agentcore_websearch.py deploy
```

**결과 (성공):**

| 리소스 | 값 |
|--------|-----|
| Account | `262976740991` |
| Region | `us-east-1` |
| IAM exec role | `arn:aws:iam::262976740991:role/llm-gateway-prod-agentcore-websearch-gw` (신규 생성) |
| Gateway ID | `awsome-ai-gw-websearch-l0utmaiss9` |
| Gateway status | `READY` (`authorizerType=AWS_IAM`) |
| Target ID (내부) | `44FBBFWXLQ` |
| Target name / status | `web-search-tool` / `READY` |
| MCP URL | `https://awsome-ai-gw-websearch-l0utmaiss9.gateway.bedrock-agentcore.us-east-1.amazonaws.com/mcp` |

**status 재확인:**

```text
gateway: awsome-ai-gw-websearch-l0utmaiss9 status=READY authorizerType=AWS_IAM
  url: https://awsome-ai-gw-websearch-l0utmaiss9.gateway.bedrock-agentcore.us-east-1.amazonaws.com/mcp
  target: 44FBBFWXLQ status=READY
```

참고: `CALLER_ROLE_ARN`의 `llm-gateway-prod-gateway-proxy-bedrock`은 terraform apply 전이라 아직 IAM에 없습니다. 프로비저닝 스크립트에서 정보성으로 쓰이며, 게이트웨이 생성에는 영향 없었습니다. apply 후 IRSA에 `bedrock-agentcore:InvokeGateway`가 포함되어야 런타임 호출이 됩니다.

### 3.2 Helm — gateway-proxy env (AgentCore / Web Search)

**파일:** `deployment/charts/llm-gateway/values-eks-fargate-prod.yaml`  
위치: `gatewayProxy.env`

```yaml
AGENTCORE_GATEWAY_URL: "https://awsome-ai-gw-websearch-l0utmaiss9.gateway.bedrock-agentcore.us-east-1.amazonaws.com/mcp"
AGENTCORE_REGION: "us-east-1"
AGENTCORE_TARGET_ID: "web-search-tool"
WEB_SEARCH_ENABLED: "true"
```

이중 스위치: Helm 글로벌(`WEB_SEARCH_ENABLED` + `AGENTCORE_GATEWAY_URL`)과 Admin UI 클라이언트별 `routing_profiles.web_search_enabled`가 **둘 다 true**여야 툴이 주입됩니다.

### 3.3 IRSA role ARN 계정 ID 정리 (부수)

같은 파일의 `gatewayProxy.serviceAccount.annotations`에서 placeholder 계정을 실계정으로 맞춤:

| Before | After |
|--------|-------|
| `arn:aws:iam::123456789012:role/llm-gateway-prod-gateway-proxy-bedrock` | `arn:aws:iam::262976740991:role/llm-gateway-prod-gateway-proxy-bedrock` |

역할 자체는 terraform apply 후 생성됩니다.

### 3.4 Admin UI — 클라이언트별 Web Search 토글

**상태: 배포 후 대기**

클라이언트별로 ON 필요 (`claude-code` / `codex` / `cowork`):

```http
PATCH /admin/routing-profiles/{client}
{ "web_search_enabled": true }
```

변경 시 Redis 캐시가 무효화되어 재배포 없이 반영됩니다.

### 3.5 배포 후 검증 (예정)

```bash
kubectl -n llm-gateway exec deploy/llm-gateway-gateway-proxy -- \
  env | grep -E 'AGENTCORE_|WEB_SEARCH_'
```

기동 로그에 `agentcore_mcp_client_configured`가 보이면 MCP 연결 완료.  
E2E: 최신 사실 질문 → 출처 URL + `usage_logs.web_search_count` 증가 확인.

---

## 4. 변경 파일 요약

| 파일 | 변경 요약 |
|------|-----------|
| `deployment/terraform/environments/llm-gateway-prod/terraform.tfvars` | **신규.** `enable_body_logging=true`, 계정 suffix/EKS principal 채움 |
| `deployment/terraform/environments/llm-gateway-prod/terraform.tfvars.example` | body logging 주석 블록 추가 |
| `deployment/charts/llm-gateway/values-eks-fargate-prod.yaml` | Firehose/S3 env, AgentCore/WebSearch env, `vkTtlHours=4320`, IRSA account ID |
| `installation-log.md` | 본 로그 |

---

## 5. 아직 남은 배포 후 작업 (체크리스트)

- [ ] `terraform init` / `terraform apply` (body logging sink + IRSA 역할 생성)
- [ ] apply 후 `terraform output body_log_firehose_stream` / `body_log_bucket`이 Helm 값과 일치하는지 확인
- [ ] Helm install/upgrade (`install-eks.sh` 등)
- [ ] Admin UI: Body logging 토글 ON
- [ ] Admin UI: `claude-code` / `codex` / `cowork` web_search_enabled ON
- [ ] kubectl로 `AGENTCORE_*` / `WEB_SEARCH_*` env 및 `agentcore_mcp_client_configured` 로그 확인
- [ ] (선택) `adminApi` IRSA placeholder `123456789012` → `262976740991` 정리

---

## 6. 명령 기록 (복원용)

```bash
# AgentCore status
REGION=us-east-1 GW_NAME=awsome-ai-gw-websearch \
  python3 deployment/scripts/provision_agentcore_websearch.py status

# AgentCore 재배포(멱등, 이름 유지)
REGION=us-east-1 \
GW_NAME=awsome-ai-gw-websearch \
ROLE_NAME=llm-gateway-prod-agentcore-websearch-gw \
TARGET_NAME=web-search-tool \
CALLER_ROLE_ARN=arn:aws:iam::262976740991:role/llm-gateway-prod-gateway-proxy-bedrock \
python3 deployment/scripts/provision_agentcore_websearch.py deploy
```

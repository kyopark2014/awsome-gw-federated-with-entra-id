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
BODY_LOG_S3_BUCKET: "llm-gateway-prod-gateway-body-logs-262976740991"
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





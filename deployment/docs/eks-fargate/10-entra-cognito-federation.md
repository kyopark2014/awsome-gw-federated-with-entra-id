# Entra ID Cognito Federation + 기본 그룹 Claude_AWS_Users

`awsome-ai-gateway` 의 Google Cognito federation 과 동일한 패턴을 **Microsoft Entra ID (OIDC)** 로 적용한다.

## 목표 동작

```mermaid
sequenceDiagram
  participant U as User
  participant CLI as gateway_cli_AdminUI
  participant C as Cognito
  participant E as EntraID
  participant L as PreTokenLambda
  participant A as admin_api

  U->>CLI: login
  CLI->>C: Hosted UI authorize
  C->>E: OIDC authorize
  E-->>C: Entra profile
  C->>L: Pre Token Generation
  L->>L: Claude_* 없으면 Claude_AWS_Users 주입
  L-->>C: groupsToOverride
  C-->>CLI: Cognito id_token
  CLI->>A: POST /v1/auth/exchange
  A->>A: cognito:groups → 팀 매핑 / VK
```

- **gateway-cli / Admin UI**: Cognito Hosted UI에서 **EntraID**로 로그인 → 여전히 **Cognito `id_token`** 을 exchange.
- User Pool / Issuer / Client ID는 **기존 풀 유지** (교체 없음).
- 계정 SoT: **federated Cognito 사용자**. native Cognito 계정 삭제는 매뉴얼.

## 전제 (Entra와 그룹)

Entra OIDC는 토큰 구성에서 그룹 클레임을 켜야 `groups`/`roles`가 온다. Cognito는 이를 `custom:entra_groups`에 저장하고, Pre Token Lambda가 DynamoDB 맵으로 `Claude_*`로 변환한다. 상세 flow: [entra-id-federation.md](../../../entra-id-federation.md#pre-token-generation-lambda).

1. Entra `groups`/`roles` → `custom:entra_groups` → DynamoDB 맵 → `Claude_*` (신규 ID는 `Claude_unknown_teamN` 자동 할당)
2. 매핑된 팀으로 Cognito 팀 그룹을 **교체**(non-team인 `ClaudeAdmin` / `*_EntraID`는 유지)
3. Entra claim이 없고 `Claude_*` 팀 그룹도 **없으면** `Claude_AWS_Users` 주입

`Claude_AWS_Users` 파싱 결과: 부서 `AWS` + 팀 `Users`.

**주의:** 클라우드 전용 Entra 그룹은 sAMAccountName을 선택해도 Object ID가 올 수 있다. 매핑 키에 GUID를 넣는다. `rejectUnmatchedGroups: true`일 때 named fallback(`OIDC_DEFAULT_TEAM_GROUP`)이 본체 방어선이고, **Pre Token Lambda 주입이 1차 경로**다.

## 구현 구성

### 1) Cognito: Entra OIDC IdP + 그룹 + Lambda (Terraform)

대상: `deployment/terraform/modules/cognito/`

- `aws_cognito_identity_provider` type `OIDC`, provider_name `EntraID`
- App client `supported_identity_providers` = `["COGNITO", "EntraID"]` (break-glass native 유지)
- `cognito_groups`에 **`Claude_AWS_Users` 포함**
- **Pre Token Generation Lambda** (V2_0): 팀 그룹 없으면 `Claude_AWS_Users` 토큰/멤버십 주입
- Azure App Registration Redirect URI:  
  `https://<cognito-domain>.auth.<region>.amazoncognito.com/oauth2/idpresponse`  
  (`terraform output cognito_oauth_idpresponse_uri`)

### 2) admin-api: named fallback

- `OIDC_DEFAULT_TEAM_GROUP=Claude_AWS_Users`
- `oidc_service._resolve_team` / `cognito_sync_service` 동일 경로
- Helm: `adminApi.oidc.defaultTeamGroup`

### 3) Azure 쪽 준비

1. Azure Portal → App registrations → New registration
2. Supported account types: 조직(tenant) 전용 권장
3. Redirect URI (Web): Cognito `oauth2/idpresponse`
4. Certificates & secrets → client secret 발급
5. Token configuration / API permissions: `openid`, `email`, `profile` (또는 Microsoft Graph delegated)
6. issuer: `https://login.microsoftonline.com/<TENANT_ID>/v2.0`

### 4) Terraform 변수

```hcl
enable_cognito_pre_token_generation = true
cognito_default_team_group          = "Claude_AWS_Users"

enable_cognito_entra_federation = true
cognito_entra_client_id         = "<AZURE_APP_CLIENT_ID>"
cognito_entra_client_secret     = "<AZURE_APP_CLIENT_SECRET>"
cognito_entra_oidc_issuer       = "https://login.microsoftonline.com/<TENANT_ID>/v2.0"
```

### 5) 검증

| 시나리오 | 기대 |
|----------|------|
| Entra federated, Cognito 그룹 없음 | 토큰에 `Claude_AWS_Users` → 팀 AWS/Users → VK |
| Entra + `Claude_AWS-AI-Specialist` | 해당 팀 유지, default 미주입 |
| Entra + `ClaudeAdmin`만 | `ClaudeAdmin` 유지 + `Claude_AWS_Users` 추가 |
| native Cognito 비밀번호 로그인 | COGNITO 유지로 가능 |

## 관련 파일

- Terraform cognito 모듈 / prod·dev variables·outputs
- Lambda `lambda/pre_token_gen/handler.py`
- admin-api `config.py`, `oidc_service.py`, `cognito_sync_service.py`
- Helm `defaultTeamGroup` + `_helpers.tpl`
- README § Entra-Id Federation, `installation-log.md` § 8

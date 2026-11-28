# Cognito + Microsoft Entra ID Federation

이 문서는 **AWSome AI Gateway**에서 Amazon Cognito User Pool에 Microsoft Entra ID(구 Azure AD)를 **OIDC Identity Provider**로 붙이는 방법을 설명합니다.

최종 사용자(gateway-cli / Admin UI)가 받는 토큰은 여전히 **Cognito `id_token`** 입니다. Entra는 Cognito Hosted UI 뒤의 IdP이며, admin-api는 Cognito issuer/JWKS만 검증합니다.

| 항목 | 내용 |
|------|------|
| 패턴 | Entra → Cognito Federation (OIDC) → Pre Token Lambda → `/v1/auth/exchange` |
| Terraform | `deployment/terraform/modules/cognito/` (`provider_name = EntraID`) |
| 상세 설계 | [10-entra-cognito-federation.md](./deployment/docs/eks-fargate/10-entra-cognito-federation.md) |

## 목차

- [흐름 개요](#흐름-개요)
- [Entra-ID 설정](#entra-id-설정)
- [Terraform 준비](#terraform-준비)
- [Pre Token Generation Lambda](#pre-token-generation-lambda)
- [Cognito / Terraform 연결](#cognito--terraform-연결)
- [클레임·그룹 주의사항](#클레임그룹-주의사항)
- [검증](#검증)

---

## 흐름 개요

```text
gateway-cli / Admin UI
        │  PKCE → Cognito Hosted UI
        ▼
Cognito  (IdP 선택: EntraID)
        │  OIDC authorize / token
        ▼
Microsoft Entra ID  (login.microsoftonline.com/<tenant>/v2.0)
        │  profile (email, name, sub, …)
        ▼
Cognito federated user + Pre Token Generation Lambda
        │  Claude_* 없으면 Claude_AWS_Users 주입
        ▼
Cognito id_token  (cognito:groups)
        ▼
POST /v1/auth/exchange → Virtual Key / auth.users 프로비저닝
```

- App client `supported_identity_providers = ["COGNITO", "EntraID"]` — native Cognito는 break-glass용으로 유지합니다.
- Azure **Redirect URI**에는 Cognito의 `.../oauth2/idpresponse`만 등록합니다 (admin-ui/cli localhost callback이 아님).


---

## Entra-ID 설정

### 사전 준비

AWS Console의 Cognito에서 **Domain** 정보를 확인합니다.

![Cognito domain](docs/entra-id/img_1fb1293f770140569b8904480eaed6b9.png)

Cognito에 Entra ID를 federation하려면 다음 세 값이 필요합니다.

| 값 | Azure에서 확인 |
|----|----------------|
| Application (client) ID | 앱 등록 개요 |
| Client secret | 인증서 및 비밀 |
| Directory (tenant) ID | 앱 등록 개요 |

Redirect URI에 쓸 Cognito 엔드포인트:

```text
https://<COGNITO_DOMAIN>.auth.<REGION>.amazoncognito.com/oauth2/idpresponse
```

prod 예: `terraform output -raw cognito_oauth_idpresponse_uri`

### 1) Entra 관리 센터 접속

[Microsoft Entra 관리 센터 - https://entra.microsoft.com/](https://entra.microsoft.com/)에 접속합니다.

![Entra 관리 센터](docs/entra-id/img_c4e6addff2854c4e9c69995cc03f2274.png)

### 2) 앱 등록

상단의 **앱 등록**에서 **새 등록**을 선택합니다.

![앱 등록 — 새 등록](docs/entra-id/img_dd05d167ff7a4e96a864b346f342401c.png)

애플리케이션 이름을 입력합니다(예: **A-GW**). 지원되는 계정 유형은 **단일 테넌트**를 선택합니다.

![애플리케이션 등록](docs/entra-id/img_9f35b1fa3ddf48c7badcfaa14e02956c.png)

### 3) Redirect URI

리디렉션 URI에서 **웹**을 선택하고 Cognito `idpresponse` URL을 입력합니다.

```text
https://<COGNITO_DOMAIN>.auth.<REGION>.amazoncognito.com/oauth2/idpresponse
```

![Redirect URI](docs/entra-id/img_9e89441fdbb34c24804010b66a9ada1c.png)

**등록**을 누르면 Application ID를 확인할 수 있습니다. **Directory (tenant) ID**와 **Application (client) ID**를 복사합니다.

![Overview — Client ID / Tenant ID](docs/entra-id/img_18d6eede864a4e5380bc6d110fdf8861.png)

### 4) Client secret

개요의 **인증서 또는 비밀 추가** → **새 클라이언트 암호**를 선택합니다.

![인증서 또는 비밀 추가](docs/entra-id/img_c37005e99ec54cd985d88da4e6ea4cab.png)

설명을 입력하고 추가합니다.

![새 클라이언트 암호](docs/entra-id/img_7af5726cbaf9430e82106c135809f78d.png)

발급 직후 표시되는 **암호 값**을 복사합니다(이후 다시 볼 수 없음).

![클라이언트 암호 값](docs/entra-id/img_699693fd4d73485c9c245b30f21bc59b.png)

여기까지면 Application (client) ID, Client secret, Directory (tenant) ID가 준비됩니다.

### 5) 선택적 클레임 (email · 그룹)

**토큰 구성**에서 먼저 **선택적 클레임 추가**, 이어서 **그룹 클레임 추가**를 설정합니다.

![토큰 구성 — 선택적 클레임 / 그룹 클레임](docs/entra-id/img_b09c6234e7ce4ae3b33e197794d1950d.png)

#### 5-1) 선택적 클레임 — ID · email

**선택적 클레임 추가**에서 토큰 형식으로 **ID**를 고르고, 클레임 목록에서 **email**을 선택한 뒤 **추가**를 누릅니다. Cognito User Pool은 `email`이 필수라, Entra 토큰에 `email`이 없으면 federation이 `attributes required: [email]`로 거절됩니다. (`*.onmicrosoft.com` / `#EXT#` 게스트처럼 프로필에 메일이 비는 계정은 이 클레임을 켜도 값이 없을 수 있으니, 사용자에 mail/email이 있는지 함께 확인하세요.)

![선택적 클레임 — ID + email](docs/entra-id/img_a2710ccb2b4e4392b5f0fc30a90e1f8e.png)

#### 5-2) 그룹 클레임 — sAMAccountName · 역할 클레임

다시 **그룹 클레임 추가**를 연 뒤 **애플리케이션에 할당된 그룹**을 선택합니다.

![그룹 클레임 — 애플리케이션에 할당된 그룹](docs/entra-id/img_5869f41d648f4278b7f2fc458d0910e0.png)

**유형별 토큰 속성 사용자 지정**의 **ID**에서 **sAMAccountName**을 고르고, **그룹을 역할 클레임으로 내보내기**를 켭니다. 이 옵션이 있어야 Entra가 그룹을 `roles` claim으로 내보내고, Cognito attribute mapping이 `roles` → `custom:entra_groups`로 받을 수 있습니다.

![그룹을 역할 클레임으로 내보내기](docs/entra-id/img_40b1de2e9d534e8d921822d5e8332a75.png)

설정을 마치면 **추가**를 누릅니다.

이어서 왼쪽 메뉴에서 **매니페스트**를 엽니다.

![앱 등록 — 매니페스트 메뉴](docs/entra-id/img_43264f3150494e59b87d7d7961c818ee.png)

**Microsoft Graph 앱 매니페스트(신규)** 탭에서 `groupMembershipClaims` 값을 `ApplicationGroup` → **`SecurityGroup`**으로 바꾼 뒤 **저장**합니다. `ApplicationGroup`만으로는 토큰에 보안 그룹이 충분히 실리지 않을 수 있고, `SecurityGroup`으로 바꿔야 사용자가 속한 보안 그룹이 claim으로 내려옵니다.

![groupMembershipClaims = SecurityGroup](docs/entra-id/img_873067172cf042e2af0fb11e3951a2e0.png)

> **그룹을 역할 클레임으로 내보내기**가 켜져 있으면 Entra claim 이름은 `roles`입니다 — Cognito는 `roles` → `custom:entra_groups`로 저장합니다. Pre Token Lambda가 S3 `entra_group_map.json`(Object ID / sAMAccountName → `Claude_*`)으로 변환합니다. 클라우드 전용 그룹은 sAMAccountName을 켜도 **Object ID**(GUID)가 오는 경우가 많으므로 매핑에 GUID를 넣으세요.

---

## Terraform 준비

federation과 Pre Token Generation을 위해 **Cognito 모듈**과 **환경(prod/dev) wiring**을 확장했습니다. Azure App Registration([Entra-ID 설정](#entra-id-설정))이 끝난 뒤, 아래 코드가 Cognito IdP·그룹·Lambda를 한 번에 올립니다.

### 수정·추가된 파일

| 경로 | 역할 |
|------|------|
| `deployment/terraform/modules/cognito/main.tf` | Entra OIDC IdP, config S3, Pre Token Lambda + IAM, User Pool `lambda_config` V2_0, app client IdP 목록 |
| `deployment/terraform/modules/cognito/variables.tf` | `enable_entra_federation`, `entra_*`, `enable_pre_token_generation`, `default_team_group`, … |
| `deployment/terraform/modules/cognito/outputs.tf` | `entra_federation_enabled`, `pre_token_generation_lambda_arn`, `entra_group_map_s3_*`, `oauth_idpresponse_uri` |
| `deployment/terraform/modules/cognito/lambda/pre_token_gen/handler.py` | Lambda 소스 ([아래 절](#pre-token-generation-lambda)) |
| `deployment/terraform/modules/cognito/lambda/pre_token_gen/entra_group_map.json` | Entra→Claude_* 맵 시드 (이후 갱신은 S3 `aws s3 cp`) |
| `deployment/terraform/environments/llm-gateway-{prod,dev}/variables.tf` | env 접두 `cognito_entra_*` / `cognito_default_team_group` 등 |
| `deployment/terraform/environments/llm-gateway-{prod,dev}/main.tf` | `module.cognito`에 변수 전달 |
| `deployment/terraform/environments/llm-gateway-{prod,dev}/outputs.tf` | federation / Lambda ARN / default team 출력 |
| `terraform.tfvars(.example)` | 활성화 플래그·Azure 값(secret은 example에 placeholder만) |

### 1) locals — IdP·그룹 합치기

`modules/cognito/main.tf`:

```hcl
locals {
  # secret 은 sensitive 이라 boolean 식에 넣지 않음 (output 전파 방지)
  entra_enabled = (
    var.enable_entra_federation
    && var.entra_client_id != ""
    && var.entra_oidc_issuer != ""
  )
  # default_team_group 이 groups 리소스에 반드시 존재하도록 합침
  effective_groups   = distinct(concat(var.groups, [var.default_team_group]))
  identity_providers = local.entra_enabled ? ["COGNITO", "EntraID"] : ["COGNITO"]
}
```

- `entra_enabled=true`일 때만 IdP 리소스·Hosted UI의 **EntraID** 버튼이 생깁니다.
- `Claude_AWS_Users`가 `var.groups`에 없어도 `aws_cognito_user_group`에 만들어집니다.

### 2) User Pool — Pre Token trigger (V2_0)

```hcl
dynamic "lambda_config" {
  for_each = var.enable_pre_token_generation ? [1] : []
  content {
    pre_token_generation_config {
      lambda_arn     = aws_lambda_function.pre_token_gen[0].arn
      lambda_version = "V2_0"   # claimsAndScopeOverrideDetails 형태
    }
  }
}
```

`allow_admin_create_user_only = true`여도 **Entra federated 사용자는 첫 로그인 시 Cognito가 프로필을 생성**합니다(self-signup 차단과 별개).

### 3) Entra OIDC Identity Provider

```hcl
resource "aws_cognito_identity_provider" "entra" {
  count = local.entra_enabled ? 1 : 0

  user_pool_id  = aws_cognito_user_pool.this.id
  provider_name = "EntraID"
  provider_type = "OIDC"

  provider_details = {
    client_id                 = var.entra_client_id
    client_secret             = var.entra_client_secret
    attributes_request_method = "GET"
    oidc_issuer               = var.entra_oidc_issuer
    authorize_scopes          = var.entra_authorize_scopes  # 기본 "openid email profile"
  }

  attribute_mapping = {
    email    = "email"
    username = "sub"
    name     = "name"
  }
}
```

| Cognito 속성 | Entra claim |
|--------------|-------------|
| `email` | `email` |
| `name` | `name` |
| `username` (federated) | `sub` → Username `EntraID_<sub>` |

CLI / admin-ui app client의 `supported_identity_providers`는 `local.identity_providers`를 쓰므로 federation 켜면 자동으로 `["COGNITO", "EntraID"]`가 됩니다.

### 4) Pre Token Lambda 리소스

```hcl
data "archive_file" "pre_token_gen" {
  count       = var.enable_pre_token_generation ? 1 : 0
  type        = "zip"
  source_file = "${path.module}/lambda/pre_token_gen/handler.py"
  output_path = "${path.module}/lambda/pre_token_gen/handler.zip"
}

resource "aws_lambda_function" "pre_token_gen" {
  count = var.enable_pre_token_generation ? 1 : 0

  function_name    = "${var.project}-${var.environment}-cognito-pre-token"
  handler          = "handler.handler"
  runtime          = "python3.12"
  filename         = data.archive_file.pre_token_gen[0].output_path
  source_code_hash = data.archive_file.pre_token_gen[0].output_base64sha256
  # ...
  environment {
    variables = {
      OIDC_GROUP_PREFIX       = var.oidc_group_prefix
      OIDC_DEFAULT_TEAM_GROUP = var.default_team_group
      ADMIN_GROUP             = var.admin_group
    }
  }
}
```

IAM은 `AdminAddUserToGroup` + 해당 함수 로그 그룹만 허용합니다. User Pool ARN을 Lambda policy에 직접 참조하면 **순환 의존**이 생기므로 `userpool/*`로 한정합니다.

### 5) 환경(prod/dev) wiring

env `variables.tf` → `module.cognito` (`main.tf`):

```hcl
# environments/llm-gateway-prod/main.tf (발췌)
module "cognito" {
  # ...
  enable_entra_federation     = var.enable_cognito_entra_federation
  entra_client_id             = var.cognito_entra_client_id
  entra_client_secret         = var.cognito_entra_client_secret
  entra_oidc_issuer           = var.cognito_entra_oidc_issuer
  enable_pre_token_generation = var.enable_cognito_pre_token_generation
  default_team_group          = var.cognito_default_team_group
}
```

`terraform.tfvars.example`:

```hcl
enable_cognito_pre_token_generation = true
cognito_default_team_group          = "Claude_AWS_Users"

# Azure 값 준비 후 주석 해제
# enable_cognito_entra_federation = true
# cognito_entra_client_id         = "<AZURE_APP_CLIENT_ID>"
# cognito_entra_client_secret     = "<AZURE_APP_CLIENT_SECRET>"
# cognito_entra_oidc_issuer       = "https://login.microsoftonline.com/<TENANT_ID>/v2.0"
```

유용한 output:

| output | 용도 |
|--------|------|
| `cognito_oauth_idpresponse_uri` | Azure Redirect URI에 그대로 등록 |
| `cognito_entra_federation_enabled` | IdP 생성 여부 |
| `cognito_pre_token_generation_lambda_arn` | Lambda ARN |
| `cognito_default_team_group` | Helm `OIDC_DEFAULT_TEAM_GROUP`과 맞출 이름 |

### 구현 순서 (요약)

1. Azure 앱 등록·secret·tenant issuer 확보 ([Entra-ID 설정](#entra-id-설정))
2. `terraform.tfvars`에 `enable_cognito_entra_federation=true` 및 `cognito_entra_*` 채우기
3. `enable_cognito_pre_token_generation=true`, `cognito_default_team_group="Claude_AWS_Users"`
4. `terraform apply` (prod/dev)
5. `terraform output -raw cognito_oauth_idpresponse_uri` → Azure Redirect URI와 일치하는지 확인
6. Helm: `adminApi.oidc.defaultTeamGroup=Claude_AWS_Users` (Lambda 누락 시 admin-api 방어선)

---

## Pre Token Generation Lambda

Entra federation은 신원(`email` / `name` / `sub`)과 함께, 토큰 구성에서 그룹 클레임(+ **그룹을 역할 클레임으로 내보내기**)을 켠 경우 Entra **그룹 Object ID**(또는 sAMAccountName)를 `roles` claim으로 넘깁니다. Cognito IdP attribute mapping이 이를 **`custom:entra_groups`**에 저장하고, Pre Token Generation Lambda가 event의 `request.userAttributes["custom:entra_groups"]`에서 읽어 **S3 `entra_group_map.json`**으로 Cognito `Claude_*` 그룹에 매핑합니다. 매핑 후에도 파싱 가능한 팀 그룹이 없으면 기본 팀 `Claude_AWS_Users`를 토큰(및 멤버십)에 넣습니다.

경로 요약:

```text
Entra roles (그룹 Object ID / sAMAccountName)
  → Cognito attribute mapping → custom:entra_groups
  → Pre Token Lambda
       ├─ S3 entra_group_map.json (캐시 TTL ~60s)
       └─ map → Claude_*  (groupsToOverride; 그룹 없으면 CreateGroup)
```

### 파일·배포 위치

| 구분 | 경로 / 이름 |
|------|-------------|
| 소스 | [`deployment/terraform/modules/cognito/lambda/pre_token_gen/handler.py`](./deployment/terraform/modules/cognito/lambda/pre_token_gen/handler.py) |
| 맵 시드 | [`…/pre_token_gen/entra_group_map.json`](./deployment/terraform/modules/cognito/lambda/pre_token_gen/entra_group_map.json) (최초 S3 업로드; 이후 CLI로 갱신) |
| 패키징 | 같은 디렉터리 `handler.zip` (`archive_file`이 `handler.py`만 zip) |
| Terraform | `modules/cognito/main.tf` — config S3 + `aws_lambda_function.pre_token_gen`, User Pool `lambda_config` **V2_0** |
| 함수명 (prod) | `llm-gateway-prod-cognito-pre-token` |
| 핸들러 | `handler.handler` (runtime `python3.12`) |
| 로그 | `/aws/lambda/llm-gateway-prod-cognito-pre-token` |
| S3 (prod) | `terraform output -raw cognito_entra_group_map_s3_bucket` / key `entra_group_map.json` |

환경 변수 (Terraform이 주입):

| 변수 | 기본값 | 역할 |
|------|--------|------|
| `OIDC_GROUP_PREFIX` | `Claude_` | 팀 그룹 판별 prefix |
| `OIDC_DEFAULT_TEAM_GROUP` | `Claude_AWS_Users` | 팀 그룹 없을 때 주입할 이름 |
| `ADMIN_GROUP` | `ClaudeAdmin` | 예약(팀 판별에는 미사용 — `ClaudeAdmin`만으로는 팀으로 안 침) |
| `ENTRA_GROUPS_ATTR` | `custom:entra_groups` | Entra 그룹 claim이 저장된 Cognito user attribute 이름 |
| `ENTRA_GROUP_MAP_S3_BUCKET` | (모듈 버킷) | 맵 JSON 버킷 |
| `ENTRA_GROUP_MAP_S3_KEY` | `entra_group_map.json` | 맵 객체 키 |
| `ENTRA_GROUP_MAP_CACHE_TTL_SECONDS` | `60` | 인메모리 캐시 TTL |

IAM: `s3:GetObject` + `cognito-idp:CreateGroup` + `AdminAddUserToGroup` + CloudWatch Logs.

### 팀 맵 갱신 (apply 불필요)

```bash
# 로컬에서 JSON 수정 후
BUCKET=$(terraform -chdir=deployment/terraform/environments/llm-gateway-prod output -raw cognito_entra_group_map_s3_bucket)
aws s3 cp deployment/terraform/modules/cognito/lambda/pre_token_gen/entra_group_map.json \
  "s3://${BUCKET}/entra_group_map.json" \
  --region ap-northeast-2
```

최대 약 60초(웜 컨테이너 캐시) 후 다음 로그인부터 반영됩니다. Cognito `Claude_*` 그룹이 없으면 Lambda가 `CreateGroup`으로 만듭니다.

### 처리 흐름

```text
Cognito Hosted UI / token endpoint
        │  인증 성공 (Entra federated 포함)
        │  IdP mapping: roles → custom:entra_groups
        ▼
Pre Token Generation (V2_0)  →  Lambda handler(event)
        │
        ├─ CloudWatch: pre_token.event_in  (전체 event JSON)
        ├─ cognito_in = request.groupConfiguration.groupsToOverride
        │               (없으면 request.claims["cognito:groups"])
        ├─ entra_raw  = request.userAttributes["custom:entra_groups"]
        │               (예: '["eab8edd1-4406-4647-b0a1-716ebc0623a3"]')
        ├─ group_map  = S3 entra_group_map.json (캐시)
        ├─ mapped     = group_map[entra_raw] → Claude_*
        ├─ out        = merge(cognito_in, mapped)
        ├─ 새로 매핑된 Claude_* → CreateGroup(if missing) + AdminAddUserToGroup
        │
        ├─ 팀 그룹 있음?  (Claude_<team> 또는 Claude_<dept>_<team>)
        │     YES → out 그대로 (pre_token.entra_team_mapped / team_group_present)
        │     NO  → out + DEFAULT_TEAM_GROUP + AdminAddUserToGroup
        │
        ├─ out ≠ cognito_in 이면
        │     response.claimsAndScopeOverrideDetails
        │       .groupOverrideDetails.groupsToOverride = out
        │
        └─ CloudWatch: pre_token.event_out
                ▼
Cognito가 id_token / access_token 발급  (cognito:groups = override 반영)
```

중요: 이 단계에는 **JWT 원문이 없습니다.** Cognito가 넘기는 것은 trigger **event JSON**이고, JWT는 Lambda 반환 이후에 만들어집니다. gateway DB(`auth.users`)에도 쓰지 않습니다 — 프로비저닝은 `POST /v1/auth/exchange` 책임입니다.

### Cognito가 넘기는 주요 값 (event)

실제 Entra 로그인 시 CloudWatch `pre_token.event_in`에 남는 형태(요약). **`custom:entra_groups`에 Entra 그룹 Object ID가 JSON 배열 문자열로 실립니다:**

```json
{
  "version": "2",
  "triggerSource": "TokenGeneration_HostedAuth",
  "region": "ap-northeast-2",
  "userPoolId": "ap-northeast-2_hFimiyp7i",
  "userName": "EntraID_<entra-oid>",
  "callerContext": {
    "clientId": "<cli-또는-admin-ui-app-client-id>"
  },
  "request": {
    "userAttributes": {
      "sub": "<cognito-user-uuid>",
      "email": "user@example.com",
      "name": "Display Name",
      "email_verified": "false",
      "cognito:user_status": "EXTERNAL_PROVIDER",
      "identities": "[{\"providerName\":\"EntraID\",\"providerType\":\"OIDC\",...}]",
      "custom:entra_groups": "[\"690e0d34-6390-4719-a158-cc717d990407\"]"
    },
    "groupConfiguration": {
      "groupsToOverride": [
        "ClaudeAdmin",
        "ap-northeast-2_hFimiyp7i_EntraID",
        "Claude_AWS_Users"
      ],
      "iamRolesToOverride": [],
      "preferredRole": null
    },
    "scopes": ["openid", "profile", "email"]
  },
  "response": {
    "claimsAndScopeOverrideDetails": null
  }
}
```

| 필드 | 용도 |
|------|------|
| `userPoolId` / `userName` | `AdminAddUserToGroup` 대상 |
| `request.userAttributes.email` / `name` / `sub` | 신원 |
| `request.userAttributes["custom:entra_groups"]` | **Entra 그룹 ID(Object ID) 또는 sAMAccountName** — Cognito가 `roles` claim을 저장한 값. Lambda가 파싱·매핑 |
| `request.groupConfiguration.groupsToOverride` | **현재 Cognito 멤버십** 기반 그룹 목록 (매핑 결과와 merge 후 override) |
| `callerContext.clientId` | 어느 app client로 로그인했는지 |
| `response` | V2_0에서 `claimsAndScopeOverrideDetails.groupOverrideDetails`에 override 기록 |

`custom:entra_groups`가 비어 있거나 없으면(그룹 클레임 미설정·매핑 누락) Lambda는 Cognito 멤버십만 보고, 팀 그룹이 없을 때 `Claude_AWS_Users`를 주입합니다. 클라우드 전용 그룹은 sAMAccountName을 켜도 **Object ID(GUID)** 가 오는 경우가 많으므로 S3 맵 키에 GUID를 넣으세요.






### 핵심 로직 (코드)

팀 그룹 판별 — admin-api `OIDCService._parse_group`와 동일한 규칙(`Claude_` + 세그먼트 1~2개). `ClaudeAdmin`은 prefix 불일치로 **팀이 아님**:

```python
GROUP_PREFIX = os.environ.get("OIDC_GROUP_PREFIX", "Claude_")
DEFAULT_TEAM_GROUP = os.environ.get("OIDC_DEFAULT_TEAM_GROUP", "Claude_AWS_Users")
ENTRA_GROUPS_ATTR = os.environ.get("ENTRA_GROUPS_ATTR", "custom:entra_groups")

def _is_team_group(name: str) -> bool:
    if not name.startswith(GROUP_PREFIX):
        return False
    tail = name[len(GROUP_PREFIX):]
    parts = tail.split("_")
    if len(parts) == 1:
        return bool(parts[0])               # Claude_<team>
    if len(parts) == 2:
        return bool(parts[0] and parts[1])  # Claude_<dept>_<team>
    return False
```

- `Claude_AWS_Users` → `AWS_Users` → `["AWS", "Users"]` → 팀으로 인정  
- `ClaudeAdmin` → `Claude_` prefix 아님 → 팀 아님  

handler 요약:

```python
def handler(event, context):
    _log_event("event_in", event)
    groups = _current_groups(event)                    # Cognito 멤버십
    entra_raw = _entra_groups_from_event(event)        # custom:entra_groups
    mapped = _map_entra_to_cognito(entra_raw, _load_entra_group_map())  # S3+cache
    out = _merge_unique(groups, mapped)
    # 새로 매핑된 Claude_* → CreateGroup(if needed) + AdminAddUserToGroup
    if not any(_is_team_group(g) for g in out):
        out.append(DEFAULT_TEAM_GROUP)
        _ensure_cognito_membership(...)
    if out != groups:
        result = _set_groups_override(event, out)
    else:
        result = event
    _log_event("event_out", result)
    return result
```

V2_0 override 기록 위치:

```python
event["response"]["claimsAndScopeOverrideDetails"]["groupOverrideDetails"] = {
    "groupsToOverride": ["…_EntraID", "Claude_Development", "Claude_AWS_Users"],
    "iamRolesToOverride": [],
    "preferredRole": None,
}
```

### 동작 예시

| `custom:entra_groups` | Cognito `groupsToOverride` (입력) | S3 맵 | 결과 |
|------------------------|-----------------------------------|-------|------|
| `["eab8edd1-…"]` | `["…_EntraID"]` | `{eab8edd1-…: Claude_Development}` | `["…_EntraID", "Claude_Development"]` + 멤버십 추가 |
| 없음 / 빈 값 | `["…_EntraID"]` | (무관) | `["…_EntraID", "Claude_AWS_Users"]` 주입 |
| `["eab8edd1-…"]` | `["…_EntraID", "Claude_Development"]` | 동일 매핑 | 변경 없음 (`team_group_present`) |
| 없음 | `["ClaudeAdmin", "…_EntraID"]` | (무관) | Admin만으로는 팀 아님 → `Claude_AWS_Users` 추가 |

CloudWatch에서 확인:

```bash
aws logs filter-log-events \
  --log-group-name /aws/lambda/llm-gateway-prod-cognito-pre-token \
  --filter-pattern 'pre_token' \
  --start-time $(($(date +%s)*1000 - 3600000))
```

`pre_token.event_in`의 `custom:entra_groups`에 그룹 Object ID가, `pre_token.entra_groups` 로그에 `raw=` / `mapped=` 가, `event_out` / `injected_default_team` / `entra_team_mapped`에 그룹 전후가 남습니다.

---

## Cognito / Terraform 연결

Azure에서 복사한 값을 env tfvars에 넣고 apply합니다.

```hcl
enable_cognito_entra_federation = true
cognito_entra_client_id         = "<AZURE_APP_CLIENT_ID>"
cognito_entra_client_secret     = "<AZURE_APP_CLIENT_SECRET>"
cognito_entra_oidc_issuer       = "https://login.microsoftonline.com/<TENANT_ID>/v2.0"

enable_cognito_pre_token_generation = true
cognito_default_team_group          = "Claude_AWS_Users"
```

Entra→Claude_* 맵은 tfvars가 아니라 **S3** `entra_group_map.json`입니다. Terraform apply 시 시드 파일을 한 번 올리고, 이후 팀 추가는 `aws s3 cp`만 하면 됩니다 ([팀 맵 갱신](#팀-맵-갱신-apply-불필요)).

기존 User Pool에 `custom:entra_groups` 추가(schema 블록 대신 — 풀 재생성 방지):

```bash
aws cognito-idp add-custom-attributes \
  --user-pool-id <POOL_ID> \
  --custom-attributes Name=entra_groups,AttributeDataType=String,Mutable=true,StringAttributeConstraints='{MaxLength=2048}' \
  --region ap-northeast-2
```

```bash
cd deployment/terraform/environments/llm-gateway-prod
terraform apply
terraform output -raw cognito_oauth_idpresponse_uri
terraform output -raw cognito_entra_group_map_s3_bucket
```

모듈 쪽 IdP·Lambda 구현 상세는 [Terraform 준비](#terraform-준비)를 참고합니다.

| 항목 | 값 |
|------|-----|
| provider_name | `EntraID` |
| provider_type | `OIDC` |
| attribute_mapping | `email←email`, `name←name`, `username←sub`, `custom:entra_groups←roles` (`emit_as_roles` 기준; 끄면 `groups`) |
| authorize_scopes | `openid email profile` |
| entra_group_map | S3 `entra_group_map.json` (Object ID / sAMAccountName → `Claude_*`) |
| groupMembershipClaims | Free: `SecurityGroup` 테스트 / P1: `ApplicationGroup` + Enterprise App 그룹 할당 |

---

## 클레임·그룹 주의사항

| 주제 | 동작 |
|------|------|
| Entra 조직명 / tenant display name | Cognito 매핑에 없어 토큰에 안 옴 |
| Entra directory groups | `custom:entra_groups` → S3 맵으로 `Claude_*` 변환 |
| Cognito IdP 자동 그룹 | `{userPoolId}_EntraID` |
| 팀 그룹 없을 때 | Pre Token Lambda가 `Claude_AWS_Users` 주입 |
| email 필수 | User Pool `email` required — Entra에 mail/email claim 필요 |
| Admin UI 최초 로그인 | Cognito 성공만으로는 DB 미등록 → **gateway-cli v2** `login`(exchange) 선행 |

---

## 검증

1. Cognito Hosted UI → **EntraID**로 로그인
2. Pre Token Lambda 로그에 `pre_token.event_in` / groups 확인
3. `gateway-cli login` → `/v1/auth/exchange` 200 → `auth.users`에 `sso_subject=sub` 생성
4. Admin UI: `https://admin.my-agentic-ai.click/api/auth/login` → EntraID

관련: [README — Entra-Id Federation](./README.md#entra-id-federation), [installation-log.md](./installation-log.md) §8, [gateway-cli v2 설치](./README.md#gateway-cli-v2의-설치).

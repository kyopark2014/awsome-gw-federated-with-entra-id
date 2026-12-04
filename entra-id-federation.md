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

설정을 마치면 **추가**를 누릅니다. (토큰 구성 화면에서 한 번 더 **추가**가 보이면 그것도 눌러 저장을 확정합니다.)

이어서 왼쪽 메뉴에서 **매니페스트**를 선택합니다.

![앱 등록 — 매니페스트 메뉴](docs/entra-id/img_43264f3150494e59b87d7d7961c818ee.png)

**Microsoft Graph 앱 매니페스트(신규)**에서 `groupMembershipClaims` 값을 `ApplicationGroup` → **`SecurityGroup`**으로 바꾼 뒤 **저장**합니다. `ApplicationGroup`만으로는 토큰에 보안 그룹이 충분히 실리지 않을 수 있고, `SecurityGroup`으로 바꿔야 사용자가 속한 보안 그룹이 claim으로 내려옵니다.

![groupMembershipClaims = SecurityGroup](docs/entra-id/img_873067172cf042e2af0fb11e3951a2e0.png)

> **그룹을 역할 클레임으로 내보내기**가 켜져 있으면 Entra claim 이름은 `roles`입니다 — Cognito는 `roles` → `custom:entra_groups`로 저장합니다. Pre Token Lambda가 DynamoDB `ENTRA_GROUP_MAP_TABLE`(Object ID / sAMAccountName → `Claude_*`)으로 변환합니다. 클라우드 전용 그룹은 sAMAccountName을 켜도 **Object ID**(GUID)가 오는 경우가 많으므로 매핑에 GUID를 넣으세요.

### 6) Group 권한 추가 (Microsoft Graph `Group.Read.All`)

운영 스크립트 [`sync_group_id.py`](./sync_group_id.py)가 Cognito IdP에 등록된 앱(client credentials)으로 Graph `GET /groups/{id}`를 호출해 DynamoDB `display_name`을 채웁니다. 이를 위해 앱 등록에 **Application** `Group.Read.All`과 **관리자 동의**가 필요합니다.

1. 앱 등록에서 **A-GW**(또는 federation용 앱)를 연 뒤 **API 사용 권한** → **Microsoft Graph**를 선택합니다.
2. 권한 목록에서 **`Group.Read.All`**(모든 그룹 읽기)을 선택해 추가합니다. 유형은 **애플리케이션(Application)** 이어야 합니다.

![API 사용 권한 요청 — Group.Read.All](docs/entra-id/img_eb1b505064f745caae195cf47358709a.png)

![API 사용 권한 — Group.Read.All 구성됨](docs/entra-id/img_c454896811744a789bd54937615137d1.png)

3. `Group.Read.All` 추가 후 상태열이 주황 경고이거나 **허용되지 않음**이면, 상단의 **「…에 대한 관리자 동의 허용」**을 선택합니다.

![관리자 동의 허용 — Group.Read.All](docs/entra-id/img_f9c323b1795247cd84a69bda4deb071c.png)

4. 확인 팝업에서 **예**를 누릅니다. 동의가 끝나면 `Group.Read.All` 상태가 초록 체크(**Granted**)여야 합니다.

![관리자 동의 확인](docs/entra-id/img_45b376f8c8344fb8b2d61830cee33e73.png)

> 동의는 **Global Administrator** 또는 **Privileged Role Administrator**가 수행해야 합니다. Application Admin만으로는 Graph Application 권한 동의가 거절될 수 있습니다.  
> client credentials 토큰 JWT의 `roles`에 `"Group.Read.All"`이 보이면 설정이 반영된 것입니다.

---

## Terraform 준비

federation과 Pre Token Generation을 위해 **Cognito 모듈**과 **환경(prod/dev) wiring**을 확장했습니다. Azure App Registration([Entra-ID 설정](#entra-id-설정))이 끝난 뒤, 아래 코드가 Cognito IdP·그룹·Lambda를 한 번에 올립니다.

### 수정·추가된 파일

| 경로 | 역할 |
|------|------|
| `deployment/terraform/modules/cognito/main.tf` | Entra OIDC IdP, Pre Token Lambda + IAM, User Pool `lambda_config` V2_0, app client IdP 목록 |
| `deployment/terraform/modules/cognito/variables.tf` | `enable_entra_federation`, `entra_*`, `enable_pre_token_generation`, `default_team_group`, … |
| `deployment/terraform/modules/cognito/outputs.tf` | `entra_federation_enabled`, `pre_token_generation_lambda_arn`, `entra_group_map_table_name`, `oauth_idpresponse_uri` |
| `deployment/terraform/modules/cognito/lambda/pre_token_gen/handler.py` | Lambda 소스 ([아래 절](#pre-token-generation-lambda)) |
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
      ENTRA_GROUPS_ATTR        = "custom:entra_groups"
      ENTRA_GROUP_MAP_TABLE    = aws_dynamodb_table.entra_group_map[0].name
      OIDC_UNKNOWN_TEAM_PREFIX = "Claude_unknown_team"
    }
  }
}
```

IAM은 `CreateGroup` + `AdminAddUserToGroup` / `AdminRemoveUserFromGroup` + DynamoDB `GetItem`/`Scan`/`PutItem`/`UpdateItem` + 해당 함수 로그 그룹만 허용합니다. User Pool ARN을 Lambda policy에 직접 참조하면 **순환 의존**이 생기므로 `userpool/*`로 한정합니다.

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

Entra federation은 신원(`email` / `name` / `sub`)과 함께, 토큰 구성에서 그룹 클레임(+ **그룹을 역할 클레임으로 내보내기**)을 켠 경우 Entra **그룹 Object ID**(또는 sAMAccountName)를 `roles` claim으로 넘깁니다. Cognito IdP attribute mapping이 이를 **`custom:entra_groups`**에 저장하고, Pre Token Generation Lambda가 event에서 읽어 **DynamoDB**로 Cognito `Claude_*` 그룹에 매핑합니다.

경로 요약:

```text
Entra roles (그룹 Object ID / sAMAccountName)
  → Cognito attribute mapping → custom:entra_groups
  → Pre Token Lambda
       ├─ DynamoDB ENTRA_GROUP_MAP_TABLE (런타임 SoT)
       │     ├─ 기존 키 → cognito_group
       │     └─ 신규 키 → Claude_unknown_teamN 자동 할당·저장
       └─ map → Claude_*  (groupsToOverride; reconcile 멤버십)
```

### 파일·배포 위치

| 구분 | 경로 / 이름 |
|------|-------------|
| 소스 | [`deployment/terraform/modules/cognito/lambda/pre_token_gen/handler.py`](./deployment/terraform/modules/cognito/lambda/pre_token_gen/handler.py) |
| 맵 테이블 | `{project}-{env}-entra-group-map` (PK `entra_group_id`, attr `cognito_group`) |
| 카운터 키 | `__meta__/unknown_team_counter` (`seq` Number — 맵 Scan 시 제외) |
| 패키징 | 같은 디렉터리 `handler.zip` (`archive_file`이 `handler.py`만 zip) |
| Terraform | `modules/cognito/main.tf` — DynamoDB + `aws_lambda_function.pre_token_gen`, User Pool `lambda_config` **V2_0** |
| 함수명 (prod) | `llm-gateway-prod-cognito-pre-token` |
| 핸들러 | `handler.handler` (runtime `python3.12`) |
| 로그 | `/aws/lambda/llm-gateway-prod-cognito-pre-token` |

환경 변수 (Terraform이 주입):

| 변수 | 기본값 | 역할 |
|------|--------|------|
| `OIDC_GROUP_PREFIX` | `Claude_` | 팀 그룹 판별 prefix |
| `OIDC_DEFAULT_TEAM_GROUP` | `Claude_AWS_Users` | Entra 그룹 claim이 없고 팀도 없을 때 주입 |
| `ADMIN_GROUP` | `ClaudeAdmin` | 예약(팀 판별에는 미사용 — `ClaudeAdmin`만으로는 팀으로 안 침) |
| `ENTRA_GROUPS_ATTR` | `custom:entra_groups` | Entra 그룹 claim이 저장된 Cognito user attribute 이름 |
| `ENTRA_GROUP_MAP_TABLE` | `{project}-{env}-entra-group-map` | Entra Object ID → `Claude_*` DynamoDB 테이블 |
| `OIDC_UNKNOWN_TEAM_PREFIX` | `Claude_unknown_team` | 신규 ID 자동 할당 접두사 (`…1`, `…2`, …) |
| `ENTRA_GROUP_MAP_CACHE_TTL` | `60` | warm Lambda 맵 캐시 TTL(초) |

IAM: `cognito-idp:CreateGroup` + `AdminAddUserToGroup` / `AdminRemoveUserFromGroup` + DynamoDB `GetItem`/`Scan`/`PutItem`/`UpdateItem` + CloudWatch Logs.

### Entra group ID 매핑 — 동작 flow

로그인마다 Pre Token Lambda가 아래 순서로 동작합니다.

```text
                    ┌─────────────────────────────────────┐
 custom:entra_groups│  예: ["eab8…", "690e…", "new-guid"] │
                    └─────────────────┬───────────────────┘
                                      ▼
                         DynamoDB Scan (60s 캐시)
                                      │
              ┌───────────────────────┼───────────────────────┐
              ▼                       ▼                       ▼
        맵에 있음                 맵에 없음               claim 비어 있음
   cognito_group 사용      Claude_unknown_teamN         Claude_AWS_Users
                           카운터 ADD → PutItem         (팀 그룹 없을 때만)
              │                       │                       │
              └───────────┬───────────┘                       │
                          ▼                                   │
                   mapped = [Claude_* …]                      │
                          │                                   │
                          ▼                                   ▼
              _reconcile_groups(cognito_in, mapped)     inject default
                ├─ non-team 유지 (ClaudeAdmin, *_EntraID)
                ├─ 새 팀: CreateGroup + AdminAddUserToGroup
                └─ 옛 팀(맵에 없음): AdminRemoveUserFromGroup
                          │
                          ▼
              groupsToOverride → Cognito 토큰 cognito:groups
                          │
                          ▼
              POST /v1/auth/exchange → auth.users.team_id
```

| 단계 | 함수 / 리소스 | 설명 |
|------|----------------|------|
| 1. 이벤트 파싱 | `_entra_groups_from_event` | `custom:entra_groups` JSON/CSV → ID 리스트 |
| 2. 맵 로드 | `_load_entra_group_map` | 테이블 Scan, `__meta__/*` 제외, 키 소문자 정규화, TTL 캐시 |
| 3. ID별 resolve | `_resolve_entra_to_cognito` | 캐시/맵 hit → 그대로; miss → `_auto_map_unknown` |
| 4. 자동 할당 | `_next_unknown_team_name` + conditional `PutItem` | 맵에 없는 가장 작은 N부터 `Claude_unknown_team{N}` 할당(비어 있으면 1부터). 동시 요청은 conditional로 한 매핑에 수렴 |
| 5. reconcile | `_reconcile_groups` | **매핑된 팀으로 교체**(merge가 아님). 옛 `Claude_*` 팀 멤버십 제거 |
| 6. fallback | `DEFAULT_TEAM_GROUP` | Entra ID가 **하나도 없거나** resolve 결과가 비고, Cognito에도 팀 그룹이 없을 때만 |
| 7. 토큰 | `_set_groups_override` | V2_0 `groupsToOverride` 기록 |

**동일성 보장:** 같은 `entra_group_id`는 DynamoDB에 한 번 저장된 `cognito_group`을 계속 씁니다. 관리자가 `cognito_group`만 `Claude_unknown_team1` → `Claude_AI_dev1`로 바꿔도, 다음 로그인(캐시 TTL 이후)에 reconcile이 옛 그룹을 빼고 새 그룹을 넣습니다. Cognito에 비어 남은 옛 그룹 **리소스**는 삭제하지 않습니다. unknown 카운터는 되돌리지 않습니다.

`Claude_unknown_team1`은 admin-api 파싱상 부서 `unknown` / 팀 `team1` (`Claude_<dept>_<team>`)입니다.

### 팀 맵 갱신 (운영)

| 상황 | 동작 |
|------|------|
| DynamoDB에 이미 있는 Entra ID | 저장된 `cognito_group` 사용 |
| **여러** Entra ID 중 **하나라도 named 매핑** (`Claude_unknown_team*` 아님) | **named 매핑만** 사용. 나머지 미등록/auto-unknown ID는 무시·자동 생성 안 함 |
| 매핑이 전부 없거나 auto-unknown만 | 미등록 ID에 `Claude_unknown_teamN` 자동 할당(이미 있는 unknown 매핑만 있으면 그것만 사용, 추가 생성 안 함) |
| 관리자가 `cognito_group` 이름 변경 | 다음 로그인부터 새 팀으로 reconcile |
| Entra 그룹 claim 자체가 없음 | `Claude_AWS_Users` 주입 |

수동 등록·이름 변경 (terraform apply 불필요) — 스크립트 [`update_group_id.py`](./update_group_id.py):

```bash
python3 update_group_id.py --list
python3 update_group_id.py <entra-object-id> Claude_Development
python3 update_group_id.py <entra-object-id> Claude_AI_dev1 --dry-run
# 없는 ID 를 새로 넣을 때
python3 update_group_id.py <entra-object-id> Claude_Development --create
```

**Graph `display_name` 동기화** — [`sync_group_id.py`](./sync_group_id.py) (로그인 경로 아님, 운영 수동):

DynamoDB 맵을 읽어 Microsoft Graph `GET /groups/{id}` 로 `displayName`을 가져와 `display_name` 속성에 씁니다.  
Pre Token 매핑 키는 계속 `entra_group_id` → `cognito_group` 만 사용합니다.

| 상황 | 동작 |
|------|------|
| `display_name` 없음 | Graph 값으로 채움 |
| `display_name` == Graph | 유지 |
| `display_name` ≠ Graph | 현재 `cognito_group` 을 보여 주고 **팀 이름을 바꿀지** 물은 뒤, 입력받으면 `cognito_group`+`display_name` 갱신. 거부해도 `display_name` 은 Graph 값으로 맞춤 |
| Graph 404/에러 | 경고 후 해당 행 스킵 |

```bash
# tenant/client 는 Cognito IdP(EntraID)에서 자동 조회 → client credentials (브라우저 불필요)
python3 sync_group_id.py --dry-run
python3 sync_group_id.py
python3 sync_group_id.py --entra-id eab8edd1-4406-4647-b0a1-716ebc0623a3
# 선택: python3 sync_group_id.py --device-code
```

`config.json` 의 `user_pool_id` 만 있으면 Cognito `describe-identity-provider EntraID` 로
tenant·client_id·secret 을 채웁니다. Cognito용 앱에 **Application** `Group.Read.All` +
**관리자 동의**가 있으면 기본 경로로 Graph를 조회합니다.

또는 aws CLI:

```bash
TABLE=$(terraform output -raw cognito_entra_group_map_table_name)
aws dynamodb put-item --table-name "$TABLE" --item \
  '{"entra_group_id":{"S":"<entra-object-id>"},"cognito_group":{"S":"Claude_Development"}}'
aws dynamodb scan --table-name "$TABLE"
```

키는 소문자로 저장합니다. Lambda 캐시(기본 60초) 때문에 수동 변경은 최대 TTL 후 반영됩니다.

### 처리 흐름 (시퀀스)

```text
Cognito Hosted UI / token endpoint
        │  인증 성공 (Entra federated 포함)
        │  IdP mapping: roles → custom:entra_groups
        ▼
Pre Token Generation (V2_0)  →  Lambda handler(event)
        │
        ├─ CloudWatch: pre_token.event_in  (전체 event JSON)
        ├─ cognito_in = request.groupConfiguration.groupsToOverride
        ├─ entra_raw  = request.userAttributes["custom:entra_groups"]
        ├─ group_map  = DynamoDB Scan (cached)
        ├─ mapped     = _resolve_entra_to_cognito(entra_raw)
        │                 ├─ hit  → cognito_group
        │                 └─ miss → Claude_unknown_teamN + PutItem
        │                           (log: pre_token.auto_mapped)
        │
        ├─ mapped 비어 있지 않음?
        │     YES → reconcile(cognito_in, mapped)
        │            to_add  → CreateGroup + AdminAddUserToGroup
        │            to_remove → AdminRemoveUserFromGroup
        │     NO  → 팀 그룹 없으면 DEFAULT_TEAM_GROUP 주입
        │
        ├─ out ≠ cognito_in 이면 groupsToOverride = out
        └─ CloudWatch: pre_token.event_out
                ▼
Cognito가 id_token / access_token 발급  (cognito:groups = override 반영)
                ▼
POST /v1/auth/exchange → gateway DB 팀 프로비저닝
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
| `request.groupConfiguration.groupsToOverride` | **현재 Cognito 멤버십** 기반 그룹 목록 (매핑 결과로 **교체** 후 override) |
| `callerContext.clientId` | 어느 app client로 로그인했는지 |
| `response` | V2_0에서 `claimsAndScopeOverrideDetails.groupOverrideDetails`에 override 기록 |

`custom:entra_groups`가 비어 있거나 없으면(그룹 클레임 미설정) Lambda는 Cognito 멤버십만 보고, 팀 그룹이 없을 때 `Claude_AWS_Users`를 주입합니다. **맵에 없는 Entra ID가 오면** 더 이상 default로 떨어지지 않고 `Claude_unknown_teamN`을 자동 할당합니다. 클라우드 전용 그룹은 sAMAccountName을 켜도 **Object ID(GUID)** 가 오는 경우가 많으므로 DynamoDB `entra_group_id` 키에 GUID를 넣으세요.

### 핵심 로직 (코드)

팀 그룹 판별 — admin-api `OIDCService._parse_group`와 동일한 규칙(`Claude_` + 세그먼트 1~2개). `ClaudeAdmin`은 prefix 불일치로 **팀이 아님**:

```python
GROUP_PREFIX = os.environ.get("OIDC_GROUP_PREFIX", "Claude_")
DEFAULT_TEAM_GROUP = os.environ.get("OIDC_DEFAULT_TEAM_GROUP", "Claude_AWS_Users")
UNKNOWN_TEAM_PREFIX = os.environ.get("OIDC_UNKNOWN_TEAM_PREFIX", "Claude_unknown_team")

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
- `Claude_unknown_team1` → `unknown_team1` → `["unknown", "team1"]` → 부서 `unknown` / 팀 `team1`
- `ClaudeAdmin` → `Claude_` prefix 아님 → 팀 아님

handler 요약:

```python
def handler(event, context):
    groups = _current_groups(event)                       # Cognito 멤버십
    entra_raw = _entra_groups_from_event(event)           # custom:entra_groups
    group_map = _load_entra_group_map()                   # DynamoDB Scan (cached)
    mapped = _resolve_entra_to_cognito(entra_raw, group_map)
    # miss → Claude_unknown_teamN + PutItem (같은 entra_id는 항상 동일)
    if mapped:
        out, to_add, to_remove = _reconcile_groups(groups, mapped)
        # to_add: CreateGroup + AdminAddUserToGroup
        # to_remove: AdminRemoveUserFromGroup  (옛 Claude_* 팀 교체)
    else:
        # claim 없음 → 팀 없으면 DEFAULT_TEAM_GROUP
        ...
    return _set_groups_override(event, out) if out != groups else event
```

V2_0 override 기록 위치:

```python
event["response"]["claimsAndScopeOverrideDetails"]["groupOverrideDetails"] = {
    "groupsToOverride": ["…_EntraID", "Claude_Development"],
    "iamRolesToOverride": [],
    "preferredRole": None,
}
```

### 동작 예시

| `custom:entra_groups` | Cognito 입력 | DynamoDB | 결과 |
|------------------------|--------------|----------|------|
| `["eab8edd1-…"]` | `["…_EntraID"]` | `{eab8…: Claude_Development}` | `Claude_Development` + 멤버십 추가 |
| `["brand-new-guid"]` | `["…_EntraID"]` | (없음) | `Claude_unknown_team1` 자동 생성·저장 + 멤버십 |
| `["brand-new-guid"]` (재로그인) | `["…_EntraID", "Claude_unknown_team1"]` | 위와 동일 행 | 변경 없음 (같은 팀) |
| 관리자가 `cognito_group`을 `Claude_AI_dev1`로 변경 후 로그인 | `… Claude_unknown_team1` | `{…: Claude_AI_dev1}` | `unknown_team1` 제거 + `AI_dev1` 추가 |
| 없음 / 빈 값 | `["…_EntraID"]` | (무관) | `Claude_AWS_Users` 주입 |
| 없음 | `["ClaudeAdmin", "…_EntraID"]` | (무관) | Admin만으로는 팀 아님 → `Claude_AWS_Users` 추가 |

CloudWatch에서 확인:

```bash
aws logs filter-log-events \
  --log-group-name /aws/lambda/llm-gateway-prod-cognito-pre-token \
  --filter-pattern 'pre_token' \
  --start-time $(($(date +%s)*1000 - 3600000))
```

`pre_token.event_in`의 `custom:entra_groups`에 그룹 Object ID가, `pre_token.entra_groups` 로그에 `raw=` / `mapped=` 가, `pre_token.auto_mapped`에 신규 할당이, `event_out` / `injected_default_team` / `entra_team_mapped` / `entra_team_replaced`에 그룹 전후가 남습니다.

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

Entra→Claude_* 맵은 tfvars가 아니라 **DynamoDB** 입니다. `PutItem`으로 갱신합니다 ([팀 맵 갱신](#팀-맵-갱신)).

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
terraform output -raw cognito_entra_group_map_table_name
```

모듈 쪽 IdP·Lambda 구현 상세는 [Terraform 준비](#terraform-준비)를 참고합니다.

| 항목 | 값 |
|------|-----|
| provider_name | `EntraID` |
| provider_type | `OIDC` |
| attribute_mapping | `email←email`, `name←name`, `username←sub`, `custom:entra_groups←roles` (`emit_as_roles` 기준; 끄면 `groups`) |
| authorize_scopes | `openid email profile` |
| entra_group_map | DynamoDB `{project}-{env}-entra-group-map` (Object ID / sAMAccountName → `Claude_*`, PutItem 관리) |
| groupMembershipClaims | Free: `SecurityGroup` 테스트 / P1: `ApplicationGroup` + Enterprise App 그룹 할당 |

---

## 클레임·그룹 주의사항

| 주제 | 동작 |
|------|------|
| Entra 조직명 / tenant display name | Cognito 매핑에 없어 토큰에 안 옴 |
| Entra directory groups | `custom:entra_groups` → DynamoDB 맵으로 `Claude_*` 변환 (신규 ID는 `Claude_unknown_teamN`) |
| Cognito IdP 자동 그룹 | `{userPoolId}_EntraID` |
| Entra claim 없고 팀 그룹 없을 때 | Pre Token Lambda가 `Claude_AWS_Users` 주입 |
| 맵 이름 수동 변경 | DynamoDB `cognito_group` PutItem → 다음 로그인 reconcile |
| email 필수 | User Pool `email` required — Entra에 mail/email claim 필요 |
| Admin UI 최초 로그인 | Cognito 성공만으로는 DB 미등록 → **gateway-cli v2** `login`(exchange) 선행 |

---

## 검증

1. Cognito Hosted UI → **EntraID**로 로그인
2. Pre Token Lambda 로그에 `pre_token.event_in` / groups 확인
3. `gateway-cli login` → `/v1/auth/exchange` 200 → `auth.users`에 `sso_subject=sub` 생성
4. Admin UI: `https://admin.my-agentic-ai.click/api/auth/login` → EntraID

관련: [README — Entra-Id Federation](./README.md#entra-id-federation), [installation-log.md](./installation-log.md) §8, [gateway-cli v2 설치](./README.md#gateway-cli-v2의-설치).

# Copyright 2026 © Amazon.com and Affiliates: This deliverable is considered Developed Content as defined in the AWS Service Terms.

# ==============================================================================
# Cognito User Pool — OIDC IDP for LLM Gateway
# ------------------------------------------------------------------------------
# - User Pool 1개 (env 별)
# - Public App Client (PKCE 강제, refresh token rotation)
# - Hosted UI 도메인 (`{prefix}.auth.{region}.amazoncognito.com`)
# - 선택: Microsoft Entra ID federation (OIDC IdP)
# - 선택: Pre Token Generation — Claude_* 팀 그룹 없으면 default_team_group 주입
# - 사용자 그룹:
#   - Claude_<team>             → Default Department 하위 <team> 팀 자동 매핑
#   - Claude_<department>_<team> → <department> 부서 자동 생성 + 그 아래 <team> 팀
#   - ClaudeAdmin               → admin role 부트스트랩 (팀 매핑 제외)
#   - "Claude_" prefix 없는 그룹은 OIDC 로그인 거부 (REJECT_UNMATCHED_GROUPS=true)
#   (admin 이 콘솔에서 사용자를 그룹에 직접 추가)
#
# 토큰 형식 주의:
#   - Cognito access_token: 표준 OIDC `aud` claim 없음 (대신 client_id claim).
#     admin-api 의 OIDC_AUDIENCE 는 비워두고 audience 검증 skip 사용.
#   - issuer URL: https://cognito-idp.{region}.amazonaws.com/{user_pool_id}
# ==============================================================================

data "aws_caller_identity" "current" {}

locals {
  user_pool_name = "${var.project}-${var.environment}-userpool"
  # entra_client_secret 은 sensitive 라 boolean 표현에 넣으면 output 전체가 sensitive 가 된다.
  # IdP 생성 여부만 client_id + issuer 존재로 판정하고, secret 빈 값은 resource 쪽에서 실패하게 둔다.
  entra_enabled = (
    var.enable_entra_federation
    && var.entra_client_id != ""
    && var.entra_oidc_issuer != ""
  )
  # Cognito User Group 시드. Entra 맵의 Claude_* 는 S3 맵 + Lambda AdminCreateGroup 으로 보강.
  effective_groups = distinct(concat(
    var.groups,
    [var.default_team_group],
  ))
  identity_providers         = local.entra_enabled ? ["COGNITO", "EntraID"] : ["COGNITO"]
  cognito_config_bucket_name = "${var.project}-${var.environment}-cognito-config-${data.aws_caller_identity.current.account_id}"
  entra_group_map_s3_key     = "entra_group_map.json"
  entra_group_map_seed_path  = "${path.module}/lambda/pre_token_gen/entra_group_map.json"
}

# ------------------------------------------------------------------------------
# User Pool
# ------------------------------------------------------------------------------
resource "aws_cognito_user_pool" "this" {
  name = local.user_pool_name

  username_attributes      = ["email"]
  auto_verified_attributes = ["email"]

  password_policy {
    minimum_length                   = 12
    require_lowercase                = true
    require_uppercase                = true
    require_numbers                  = true
    require_symbols                  = false
    temporary_password_validity_days = 7
  }

  # MFA off (MVP — v2 에서 검토)
  mfa_configuration = "OFF"

  # 사용자 self-signup 차단 — admin 이 콘솔에서 직접 생성
  # (Entra federation 사용자는 Cognito 가 첫 로그인 시 federated 프로필을 생성한다)
  admin_create_user_config {
    allow_admin_create_user_only = true
    invite_message_template {
      email_subject = "[LLM Gateway] 임시 자격증명"
      email_message = "안녕하세요, {username}.\n임시 패스워드: {####}\n\n첫 로그인 시 패스워드를 변경해주세요."
      sms_message   = "{username} 임시 패스워드: {####}"
    }
  }

  schema {
    name                = "email"
    attribute_data_type = "String"
    required            = true
    mutable             = true
    string_attribute_constraints {
      min_length = 1
      max_length = 320
    }
  }

  schema {
    name                = "name"
    attribute_data_type = "String"
    required            = false
    mutable             = true
    string_attribute_constraints {
      min_length = 0
      max_length = 255
    }
  }

  account_recovery_setting {
    recovery_mechanism {
      name     = "verified_email"
      priority = 1
    }
  }

  dynamic "lambda_config" {
    for_each = var.enable_pre_token_generation ? [1] : []
    content {
      pre_token_generation_config {
        lambda_arn     = aws_lambda_function.pre_token_gen[0].arn
        lambda_version = "V2_0"
      }
    }
  }

  tags = merge(var.tags, {
    Name        = local.user_pool_name
    Environment = var.environment
  })

  # custom:entra_groups 등은 add-custom-attributes 로 기존 풀에 추가한다.
  # schema 블록에 넣거나 drift 를 맞추려 하면 "cannot modify or remove schema items" /
  # 풀 재생성 위험이 있으므로 schema 는 TF 에서 무시한다.
  lifecycle {
    ignore_changes = [schema]
  }
}

# ------------------------------------------------------------------------------
# Hosted UI 도메인
# ------------------------------------------------------------------------------
resource "aws_cognito_user_pool_domain" "this" {
  domain       = "${var.project}-${var.environment}-${var.domain_suffix}"
  user_pool_id = aws_cognito_user_pool.this.id
}

# ------------------------------------------------------------------------------
# Microsoft Entra ID IdP (optional) — Cognito OIDC federation
# ------------------------------------------------------------------------------
# Azure Portal → App registrations → Redirect URI 에
#   https://{hosted_ui_domain}/oauth2/idpresponse
# 를 Web 플랫폼으로 등록한다. issuer 는 tenant 전용 v2.0 권장.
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
    authorize_scopes          = var.entra_authorize_scopes
  }

  # Entra 그룹 클레임: 토큰 구성에서 "그룹을 역할 클레임으로 내보내기"(emit_as_roles)가
  # 켜져 있으면 claim 이름이 groups 가 아니라 roles 이다.
  # custom:entra_groups 는 User Pool 에 add-custom-attributes 로 미리 있어야 한다
  # (schema 블록에 넣으면 기존 풀 재생성 위험이 있어 CLI/API 로 분리).
  # Free 플랜은 Enterprise App 에 그룹 할당 불가 → Manifest groupMembershipClaims=SecurityGroup
  # 으로 사용자가 속한 보안 그룹을 토큰에 싣는다 (ApplicationGroup 은 P1 필요).
  attribute_mapping = {
    email                 = "email"
    username              = "sub"
    name                  = "name"
    "custom:entra_groups" = "roles"
  }
}

# ------------------------------------------------------------------------------
# App Client — Public (PKCE 강제), gateway-cli 용
# ------------------------------------------------------------------------------
resource "aws_cognito_user_pool_client" "cli" {
  name         = "${var.project}-${var.environment}-cli"
  user_pool_id = aws_cognito_user_pool.this.id

  # Public client — secret 없음 (PKCE 로 보안)
  generate_secret = false

  # Authorization Code flow (PKCE 강제) + refresh
  allowed_oauth_flows                  = ["code"]
  allowed_oauth_flows_user_pool_client = true
  allowed_oauth_scopes                 = ["openid", "email", "profile"]
  supported_identity_providers         = local.identity_providers

  # Callback / logout URLs
  callback_urls = var.callback_urls
  logout_urls   = var.logout_urls

  # Token TTL — 우리 spec 의 권장값
  access_token_validity  = 1 # 1시간
  id_token_validity      = 1 # 1시간
  refresh_token_validity = 7 # 7일
  token_validity_units {
    access_token  = "hours"
    id_token      = "hours"
    refresh_token = "days"
  }

  # Refresh token rotation
  enable_token_revocation       = true
  prevent_user_existence_errors = "ENABLED"

  # API 호출용 Auth flows (테스트 ROPC 허용)
  explicit_auth_flows = [
    "ALLOW_USER_SRP_AUTH",
    "ALLOW_REFRESH_TOKEN_AUTH",
    "ALLOW_USER_PASSWORD_AUTH", # admin 이 직접 사용자 생성 후 임시 PW 사용
  ]

  read_attributes  = ["email", "email_verified", "name", "custom:entra_groups"]
  write_attributes = ["email", "name"]

  depends_on = [aws_cognito_identity_provider.entra]
}

# ------------------------------------------------------------------------------
# App Client — admin-ui (브라우저 SSO), admin_ui_callback_urls 를 채웠을 때만
# ------------------------------------------------------------------------------
# CLI client 와 따로 둔다. admin-api 는 관리 콘솔 세션 토큰이 **이 client 에게 발급됐는지**
# 대조한다(OIDC_ADMIN_UI_CLIENT_ID) — client 를 같이 쓰면 CLI 로 받은 토큰이 그대로
# 관리 콘솔 세션이 된다.
resource "aws_cognito_user_pool_client" "admin_ui" {
  count = length(var.admin_ui_callback_urls) > 0 ? 1 : 0

  name         = "${var.project}-${var.environment}-admin-ui"
  user_pool_id = aws_cognito_user_pool.this.id

  # Public client + PKCE(S256). admin-ui 가 /api/auth/login 에서 PKCE 를 붙이고
  # 서버(Next.js route)에서 code 를 교환한다. secret 을 쓰려면 Secrets Manager 로 전달해야
  # 하므로 기본은 두지 않는다.
  generate_secret = false

  allowed_oauth_flows                  = ["code"]
  allowed_oauth_flows_user_pool_client = true
  allowed_oauth_scopes                 = ["openid", "email", "profile"]
  supported_identity_providers         = local.identity_providers

  callback_urls = var.admin_ui_callback_urls
  logout_urls   = var.admin_ui_logout_urls

  # admin-ui 는 받은 토큰을 그대로 세션 쿠키로 쓰고 refresh 하지 않는다 — 세션 길이 = 토큰 수명.
  access_token_validity  = var.admin_ui_token_validity_hours
  id_token_validity      = var.admin_ui_token_validity_hours
  refresh_token_validity = 1
  token_validity_units {
    access_token  = "hours"
    id_token      = "hours"
    refresh_token = "days"
  }

  enable_token_revocation       = true
  prevent_user_existence_errors = "ENABLED"

  # Hosted UI 로그인만 쓴다. 비밀번호를 API 로 직접 받는 흐름(USER_PASSWORD_AUTH)은 열지 않는다.
  explicit_auth_flows = [
    "ALLOW_USER_SRP_AUTH",
    "ALLOW_REFRESH_TOKEN_AUTH",
  ]

  read_attributes = ["email", "email_verified", "name", "custom:entra_groups"]

  depends_on = [aws_cognito_identity_provider.entra]
}

# ------------------------------------------------------------------------------
# 사용자 그룹 (terraform 으로 미리 생성, admin 이 사용자를 콘솔에서 추가)
# ------------------------------------------------------------------------------
resource "aws_cognito_user_group" "groups" {
  for_each = toset(local.effective_groups)

  user_pool_id = aws_cognito_user_pool.this.id
  name         = each.value
  description  = "LLM Gateway team mapping group"
}

# ------------------------------------------------------------------------------
# Config S3 — Entra group map (Pre Token Lambda 가 런타임에 읽음)
# ------------------------------------------------------------------------------
resource "aws_s3_bucket" "cognito_config" {
  count  = var.enable_pre_token_generation ? 1 : 0
  bucket = local.cognito_config_bucket_name

  tags = merge(var.tags, {
    Name = local.cognito_config_bucket_name
  })
}

resource "aws_s3_bucket_server_side_encryption_configuration" "cognito_config" {
  count  = var.enable_pre_token_generation ? 1 : 0
  bucket = aws_s3_bucket.cognito_config[0].id

  rule {
    apply_server_side_encryption_by_default {
      sse_algorithm = "AES256"
    }
  }
}

resource "aws_s3_bucket_public_access_block" "cognito_config" {
  count  = var.enable_pre_token_generation ? 1 : 0
  bucket = aws_s3_bucket.cognito_config[0].id

  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

resource "aws_s3_bucket_ownership_controls" "cognito_config" {
  count  = var.enable_pre_token_generation ? 1 : 0
  bucket = aws_s3_bucket.cognito_config[0].id

  rule {
    object_ownership = "BucketOwnerEnforced"
  }
}

resource "aws_s3_bucket_versioning" "cognito_config" {
  count  = var.enable_pre_token_generation ? 1 : 0
  bucket = aws_s3_bucket.cognito_config[0].id

  versioning_configuration {
    status = "Enabled"
  }
}

# 초기 시드만 TF 가 올린다. 이후 팀 맵 갱신은 aws s3 cp (ignore_changes).
resource "aws_s3_object" "entra_group_map" {
  count  = var.enable_pre_token_generation ? 1 : 0
  bucket = aws_s3_bucket.cognito_config[0].id
  key    = local.entra_group_map_s3_key
  source = local.entra_group_map_seed_path
  etag   = filemd5(local.entra_group_map_seed_path)

  content_type = "application/json"

  lifecycle {
    ignore_changes = [etag, content, content_type, source]
  }
}

# ------------------------------------------------------------------------------
# Pre Token Generation Lambda — Entra map (S3) + default team group 주입
# ------------------------------------------------------------------------------
data "archive_file" "pre_token_gen" {
  count       = var.enable_pre_token_generation ? 1 : 0
  type        = "zip"
  source_file = "${path.module}/lambda/pre_token_gen/handler.py"
  output_path = "${path.module}/lambda/pre_token_gen/handler.zip"
}

resource "aws_iam_role" "pre_token_gen" {
  count = var.enable_pre_token_generation ? 1 : 0
  name  = "${var.project}-${var.environment}-cognito-pre-token"

  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Service = "lambda.amazonaws.com" }
      Action    = "sts:AssumeRole"
    }]
  })

  tags = var.tags
}

resource "aws_iam_role_policy" "pre_token_gen" {
  count = var.enable_pre_token_generation ? 1 : 0
  name  = "cognito-admin-add-to-group"
  role  = aws_iam_role.pre_token_gen[0].id

  # User pool ARN 을 직접 참조하면 lambda ↔ pool 순환 의존이 생긴다.
  # 동일 계정의 cognito-idp 로 한정하고, 로그는 함수명 prefix 로 제한한다.
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect = "Allow"
        Action = [
          "cognito-idp:AdminAddUserToGroup",
          "cognito-idp:CreateGroup",
        ]
        Resource = "arn:aws:cognito-idp:${var.aws_region}:*:userpool/*"
      },
      {
        Effect   = "Allow"
        Action   = ["s3:GetObject"]
        Resource = "${aws_s3_bucket.cognito_config[0].arn}/${local.entra_group_map_s3_key}"
      },
      {
        Effect = "Allow"
        Action = [
          "logs:CreateLogGroup",
          "logs:CreateLogStream",
          "logs:PutLogEvents",
        ]
        Resource = "arn:aws:logs:${var.aws_region}:*:log-group:/aws/lambda/${var.project}-${var.environment}-cognito-pre-token*"
      },
    ]
  })
}

resource "aws_lambda_function" "pre_token_gen" {
  count = var.enable_pre_token_generation ? 1 : 0

  function_name    = "${var.project}-${var.environment}-cognito-pre-token"
  role             = aws_iam_role.pre_token_gen[0].arn
  handler          = "handler.handler"
  runtime          = "python3.12"
  filename         = data.archive_file.pre_token_gen[0].output_path
  source_code_hash = data.archive_file.pre_token_gen[0].output_base64sha256
  timeout          = 10
  memory_size      = 128

  environment {
    variables = {
      OIDC_GROUP_PREFIX                 = var.oidc_group_prefix
      OIDC_DEFAULT_TEAM_GROUP           = var.default_team_group
      ADMIN_GROUP                       = var.admin_group
      ENTRA_GROUPS_ATTR                 = "custom:entra_groups"
      ENTRA_GROUP_MAP_S3_BUCKET         = aws_s3_bucket.cognito_config[0].id
      ENTRA_GROUP_MAP_S3_KEY            = local.entra_group_map_s3_key
      ENTRA_GROUP_MAP_CACHE_TTL_SECONDS = "60"
    }
  }

  tags = var.tags

  depends_on = [
    aws_iam_role_policy.pre_token_gen,
    aws_s3_object.entra_group_map,
  ]
}

resource "aws_lambda_permission" "pre_token_gen" {
  count = var.enable_pre_token_generation ? 1 : 0

  statement_id  = "AllowCognitoInvoke"
  action        = "lambda:InvokeFunction"
  function_name = aws_lambda_function.pre_token_gen[0].function_name
  principal     = "cognito-idp.amazonaws.com"
  source_arn    = aws_cognito_user_pool.this.arn
}

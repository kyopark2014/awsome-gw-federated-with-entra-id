# Copyright 2026 © Amazon.com and Affiliates: This deliverable is considered Developed Content as defined in the AWS Service Terms.

"""codex Mantle OpenAI 기본 → bedrock-runtime OpenAI (BEDROCK_RUNTIME_OPENAI)

Revision ID: 0048
Revises: 0047
Create Date: 2026-11-27

## 배경

``BEDROCK_MANTLE_OPENAI`` Codex 시드(``codex-gpt`` / ``codex-gpt-5.6-*``)는
Ohio Mantle의 GPT-5.5·5.6 네 개뿐이라 모델 선택이 좁다. 같은 리전의
``BEDROCK_RUNTIME_OPENAI`` 평면(``gpt-5.6-*``, ``gpt-6*`` 등)은 CRIS id로
더 많은 OpenAI 모델을 Responses/Chat에 쓸 수 있다(migration 0032·0041).

plane은 alias ``provider`` 가 결정하고, 프로필은 ``/v1/responses`` 자격과
``default_model`` 폴백만 담당한다(``routers/openai_compat.py``).
따라서 기본값을 Runtime alias로 바꾸고 ``backend`` 를 ``bedrock_openai`` 로
표시한다(0032 가 CHECK에 추가).

## 변경

* ``model.routing_profiles`` client=``codex``:
  ``backend=bedrock_openai``, ``default_model=gpt-5.6-terra``
  (이후 ``0049`` 에서 ``gpt-6.1-sol`` 로 승격),
  ``region=us-east-2``, ``account_role_arn=NULL``, ``external_id=NULL``

Mantle ``codex-gpt*`` alias 행은 삭제하지 않는다(명시 요청 시 Rule/resolve 로 도달 가능).
"""

from __future__ import annotations

from typing import Sequence, Union

from alembic import op

revision: str = "0048"
down_revision: Union[str, None] = "0047"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute(
        """
        UPDATE model.routing_profiles
           SET backend = 'bedrock_openai',
               region = 'us-east-2',
               account_role_arn = NULL,
               external_id = NULL,
               default_model = 'gpt-5.6-terra'
         WHERE client = 'codex'
        """
    )


def downgrade() -> None:
    op.execute(
        """
        UPDATE model.routing_profiles
           SET backend = 'mantle',
               region = 'us-east-2',
               account_role_arn = NULL,
               external_id = NULL,
               default_model = 'codex-gpt-5.6-terra'
         WHERE client = 'codex'
        """
    )

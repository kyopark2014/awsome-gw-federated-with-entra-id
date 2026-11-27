# Copyright 2026 © Amazon.com and Affiliates: This deliverable is considered Developed Content as defined in the AWS Service Terms.

"""cowork Mantle 강제 → Bedrock Runtime (invoke), Claude Code와 동일

Revision ID: 0047
Revises: 0046
Create Date: 2026-11-27

## 배경

Seoul(``ap-northeast-2``) Mantle은 region-only 모델인 Claude Opus 5 / Sonnet 5만
제공한다(``opus-4-8`` 등 404). GPT도 Seoul Mantle 미지원(US Mantle 한정).
따라서 Cowork를 Rule A(``backend=mantle`` + ``default_model=cowork-opus``)로
Mantle에 고정하지 말고, Claude Code와 같이 ``bedrock-runtime`` 경로
(``backend=invoke``, ``default_model=NULL``)로 맞춘다.

## 변경

* ``model.routing_profiles`` client=``cowork``:
  ``backend=invoke``, ``default_model=NULL``,
  ``region=ap-northeast-2``, ``account_role_arn=NULL``, ``external_id=NULL``

``cowork-opus`` Mantle alias 행은 삭제하지 않는다(Rule B 명시 요청용으로 잔존 가능).
"""

from __future__ import annotations

from typing import Sequence, Union

from alembic import op

revision: str = "0047"
down_revision: Union[str, None] = "0046"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute(
        """
        UPDATE model.routing_profiles
           SET backend = 'invoke',
               region = 'ap-northeast-2',
               account_role_arn = NULL,
               external_id = NULL,
               default_model = NULL
         WHERE client = 'cowork'
        """
    )


def downgrade() -> None:
    # 0046 시점의 Seoul Mantle + cowork-opus 강제(Rule A)로 복구
    op.execute(
        """
        UPDATE model.routing_profiles
           SET backend = 'mantle',
               region = 'ap-northeast-2',
               account_role_arn = NULL,
               external_id = NULL,
               default_model = 'cowork-opus'
         WHERE client = 'cowork'
        """
    )

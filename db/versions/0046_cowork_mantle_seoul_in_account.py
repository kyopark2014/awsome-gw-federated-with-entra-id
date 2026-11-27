# Copyright 2026 © Amazon.com and Affiliates: This deliverable is considered Developed Content as defined in the AWS Service Terms.

"""cowork Mantle: Tokyo placeholder(2222…) → Seoul in-account

Revision ID: 0046
Revises: 0045
Create Date: 2026-11-27

## 배경

0009 시드는 Cowork를 Tokyo Mantle + placeholder 계정
``arn:aws:iam::222233334444:role/llm-gateway-cowork-bedrock`` 으로 넣었다.
``bedrock-mantle`` 엔드포인트는 Seoul(``ap-northeast-2``)에도 있으며, 게이트웨이
배포 계정 IRSA로 in-account 호출하는 편이 운영에 맞다
(이전 awsome-ai-gateway prod 에서도 placeholder Mantle을 정리함).

## 변경

* ``model.routing_profiles`` client=``cowork``:
  ``region=ap-northeast-2``, ``account_role_arn=NULL``, ``external_id=NULL``
  (backend=``mantle``, default_model=``cowork-opus`` 유지)
* ``model.model_aliases`` alias=``cowork-opus``:
  ``endpoint_url`` → ``https://bedrock-mantle.ap-northeast-2.api.aws/anthropic``

IRSA ``mantle_regions`` 에 ``ap-northeast-2`` 가 포함돼야 한다
(environments/llm-gateway-*/variables.tf).
"""

from __future__ import annotations

from typing import Sequence, Union

from alembic import op

revision: str = "0046"
down_revision: Union[str, None] = "0045"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_SEOUL_ENDPOINT = "https://bedrock-mantle.ap-northeast-2.api.aws/anthropic"
_TOKYO_ENDPOINT = "https://bedrock-mantle.ap-northeast-1.api.aws/anthropic"
_PLACEHOLDER_ROLE = "arn:aws:iam::222233334444:role/llm-gateway-cowork-bedrock"


def upgrade() -> None:
    op.execute(
        f"""
        UPDATE model.routing_profiles
           SET region = 'ap-northeast-2',
               account_role_arn = NULL,
               external_id = NULL
         WHERE client = 'cowork'
        """
    )
    op.execute(
        f"""
        UPDATE model.model_aliases
           SET endpoint_url = '{_SEOUL_ENDPOINT}',
               provider_model_id = 'anthropic.claude-opus-5',
               description = 'Cowork -> in-account Seoul Mantle (anthropic.claude-opus-5)'
         WHERE alias = 'cowork-opus'
        """
    )


def downgrade() -> None:
    op.execute(
        f"""
        UPDATE model.routing_profiles
           SET region = 'ap-northeast-1',
               account_role_arn = '{_PLACEHOLDER_ROLE}',
               external_id = 'cowork-bedrock'
         WHERE client = 'cowork'
        """
    )
    op.execute(
        f"""
        UPDATE model.model_aliases
           SET endpoint_url = '{_TOKYO_ENDPOINT}',
               description = 'Cowork -> 905 Bedrock Mantle Opus 4.8 (Tokyo)'
         WHERE alias = 'cowork-opus'
        """
    )

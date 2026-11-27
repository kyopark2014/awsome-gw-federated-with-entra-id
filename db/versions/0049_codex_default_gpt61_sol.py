# Copyright 2026 © Amazon.com and Affiliates: This deliverable is considered Developed Content as defined in the AWS Service Terms.

"""codex default_model: gpt-5.6-terra → gpt-6.1-sol (Runtime OpenAI)

Revision ID: 0049
Revises: 0048
Create Date: 2026-11-27

0048 이 Codex를 ``bedrock_openai`` + ``gpt-5.6-terra`` 로 옮겼다.
운영 기본 모델을 Runtime GPT-6.1 Sol(``us.openai.gpt-6.1-sol``)로 올린다.
"""

from __future__ import annotations

from typing import Sequence, Union

from alembic import op

revision: str = "0049"
down_revision: Union[str, None] = "0048"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

NEW_DEFAULT = "gpt-6.1-sol"
OLD_DEFAULT = "gpt-5.6-terra"


def upgrade() -> None:
    op.execute(
        f"""
        UPDATE model.routing_profiles
           SET default_model = '{NEW_DEFAULT}'
         WHERE client = 'codex'
           AND default_model = '{OLD_DEFAULT}'
        """
    )


def downgrade() -> None:
    op.execute(
        f"""
        UPDATE model.routing_profiles
           SET default_model = '{OLD_DEFAULT}'
         WHERE client = 'codex'
           AND default_model = '{NEW_DEFAULT}'
        """
    )

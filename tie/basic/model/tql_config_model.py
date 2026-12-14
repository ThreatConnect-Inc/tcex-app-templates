"""Models for the Configure page's saved TQL export configurations.

App-owned (not core): each egress app shapes its own configs, for example an app
can drop sort. Core's Configure endpoints import these from `model.tql_config_model`,
and JsonDB stores the records under this module path, so the app's Download and
Scheduler tasks must load this same model.

A TQL config is a user-authored, saved query (owners + indicator types + free-text
TQL + sort) that the egress Download task executes in full on every scheduled run.
`TqlConfigModel` represents a persisted record as returned to the UI (GET
/api/tql-config); `TqlConfigPostModel` validates incoming config definitions on
save/test (POST /api/tql-config, POST /api/tql-config/test).
"""

import re

from core.json_db import Index
from core.model.model_base import ModelBase
from pydantic import BaseModel, field_validator


class TqlConfigModel(ModelBase):
    """A persisted TQL export configuration, as returned to the UI."""

    id: str = Index()
    owners: list[str]
    rank: int
    sort_direction: str
    sort_field: str
    tql: str
    types: list[str]
    version: str

    @field_validator('owners', 'types', mode='before')
    @classmethod
    def _split_csv(cls, v):
        return v.split(',') if isinstance(v, str) else v


class TqlConfigPostModel(BaseModel):
    """Validates an incoming TQL export configuration on save/test."""

    rank: int
    owners: list[str]
    sort_direction: str
    sort_field: str
    tql: str
    types: list[str]
    version: str | None = None

    @field_validator('owners', 'types', mode='before')
    @classmethod
    def _non_empty_list(cls, v):
        if not v:
            raise ValueError('must not be empty')
        return v

    @field_validator('tql', 'sort_field', 'sort_direction', mode='before')
    @classmethod
    def _non_empty_str(cls, v):
        if not v or not str(v).strip():
            raise ValueError('must not be empty')
        return v

    @field_validator('tql', mode='after')
    @classmethod
    def _no_owner_or_type_clause(cls, v):
        if re.search(r'\bownerName\b', v, re.IGNORECASE) or re.search(
            r'\btypeName\b', v, re.IGNORECASE
        ):
            raise ValueError(
                'TQL must not contain ownerName or typeName filters — owners and indicator '
                'types are controlled exclusively by the Owners and Indicator Types dropdowns.'
            )
        return v

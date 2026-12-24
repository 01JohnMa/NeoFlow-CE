"""Pydantic models for the AI template generation flow."""

from enum import Enum
from typing import List, Optional

from pydantic import BaseModel, Field


class SDKSessionState(str, Enum):
    PARSING = "parsing"
    PARSED = "parsed"
    PARSE_FAILED = "parse_failed"
    ANALYZED = "analyzed"
    TEMPLATE_CONFIRMED = "template_confirmed"
    PROMPT_GENERATED = "prompt_generated"
    COMMITTED = "committed"


class DetectedField(BaseModel):
    field_key: str
    field_label: str
    field_type: str = "text"
    extraction_hint: str = ""
    sample_value: Optional[str] = None


class DocumentAnalysis(BaseModel):
    detected_fields: List[DetectedField] = Field(default_factory=list)


class ConfirmTemplateRequest(BaseModel):
    template_name: str
    template_code: str
    description: Optional[str] = None
    fields: List[DetectedField]


class CommitSessionRequest(BaseModel):
    prompt: Optional[str] = None


class CommitResult(BaseModel):
    tenant_id: str
    configuration_id: str
    revision_id: Optional[str] = None
    revision_number: Optional[int] = None
    field_count: int = 0
    status: str = "draft"


class SDKSession(BaseModel):
    id: str
    file_name: str
    file_path: str
    tenant_id: str
    template_name: str
    template_code: str
    instruction: Optional[str] = None
    document_id: str
    parse_job_id: str
    parse_mode: str = "pipeline"
    parse_error: Optional[str] = None
    user_id: str
    state: SDKSessionState
    created_at: float
    updated_at: float
    analysis: Optional[DocumentAnalysis] = None
    confirmed_template: Optional[ConfirmTemplateRequest] = None
    prompt: Optional[str] = None
    commit_result: Optional[CommitResult] = None


class SDKSessionResponse(BaseModel):
    id: str
    file_name: str
    tenant_id: str
    template_name: str
    template_code: str
    instruction: Optional[str] = None
    document_id: str
    parse_job_id: str
    parse_mode: str
    parse_error: Optional[str] = None
    parse_progress: Optional[int] = None
    state: SDKSessionState
    analysis: Optional[DocumentAnalysis] = None
    confirmed_template: Optional[ConfirmTemplateRequest] = None
    prompt: Optional[str] = None
    commit_result: Optional[CommitResult] = None


class ParseRetryRequest(BaseModel):
    parse_mode: Optional[str] = None

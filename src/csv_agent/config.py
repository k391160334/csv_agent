from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

from pydantic import Field, model_validator

from .contracts import StrictModel


class ModelConfig(StrictModel):
    adapter: Literal["openai_compatible_json"] = "openai_compatible_json"
    base_url: str = "http://127.0.0.1:8000/v1"
    model_id: str = Field(min_length=1)
    api_key_env: str = "CSV_AGENT_API_KEY"
    request_timeout_seconds: int = Field(default=120, ge=1)
    structured_output: Literal["json_schema", "json_object"] = "json_schema"
    system_policy: str = Field(default="", max_length=4000)
    generation_parameters: dict = Field(default_factory=dict)
    tokenizer_path: str | None = None

    @model_validator(mode="after")
    def safe_connection(self):
        url = urlsplit(self.base_url)
        if url.scheme not in {"http", "https"} or not url.netloc or url.username or url.password or url.query or url.fragment:
            raise ValueError("base_url must be an HTTP(S) endpoint without credentials or query parameters")
        allowed = {"temperature", "top_p", "top_k", "min_p", "repetition_penalty", "seed", "presence_penalty", "frequency_penalty", "chat_template_kwargs"}
        if set(self.generation_parameters) - allowed:
            raise ValueError("unsupported or reserved generation parameter")
        chat = self.generation_parameters.get("chat_template_kwargs", {})
        if not isinstance(chat, dict) or set(chat) - {"enable_thinking", "preserve_thinking", "reasoning_effort"}:
            raise ValueError("unsupported chat template parameter")
        json.dumps(self.generation_parameters, allow_nan=False)
        return self


class CSVConfig(StrictModel):
    encoding: str = "utf-8-sig"
    delimiter: str = Field(default=",", min_length=1, max_length=1)
    quotechar: str = Field(default='"', min_length=1, max_length=1)
    doublequote: bool = True
    escapechar: str | None = Field(default=None, min_length=1, max_length=1)
    has_header: Literal[True] = True
    max_input_bytes: int = Field(default=52428800, ge=1)
    max_field_characters: int = Field(default=1000000, ge=1)

    @model_validator(mode="after")
    def dialect_distinct(self):
        chars = [self.delimiter, self.quotechar] + ([self.escapechar] if self.escapechar else [])
        if len(set(chars)) != len(chars) or any(c in "\r\n\0" for c in chars):
            raise ValueError("CSV dialect characters must be distinct and cannot be line breaks or NUL")
        import codecs
        codecs.lookup(self.encoding)
        return self


class PolicyConfig(StrictModel):
    rule_detection: bool = True
    independent_llm_detection: bool = True
    prioritize_first_semantic_batch: bool = False
    progressive_batch_rows: int | None = Field(default=None, ge=1)
    supported_format_repairs: bool = False
    mode: Literal["conservative"] = "conservative"
    preserve_row_and_column_order: Literal[True] = True
    allow_model_prior_only_content_repair: Literal[False] = False
    allow_row_or_column_structure_changes: Literal[False] = False
    max_candidates_per_issue: int = Field(default=3, ge=1, le=3)
    max_additional_investigation_rounds: int = Field(default=2, ge=0, le=2)


class BudgetConfig(StrictModel):
    max_llm_calls: int = Field(default=200, ge=0)
    max_prompt_tokens_per_call: int = Field(default=6000, ge=256)
    max_output_tokens_per_call: int = Field(default=1500, ge=32)
    max_elapsed_seconds: int | None = Field(default=None, ge=1)
    max_response_retries: int = Field(default=2, ge=0, le=2)
    retry_rejected_response: bool = True
    finalization_timeout_seconds: int = Field(default=60, ge=1)


class OutputConfig(StrictModel):
    write_trace: bool = True
    overwrite_existing_run: Literal[False] = False


class AgentConfig(StrictModel):
    schema_version: Literal["1.0.0"] = "1.0.0"
    model: ModelConfig
    csv: CSVConfig = Field(default_factory=CSVConfig)
    policy: PolicyConfig = Field(default_factory=PolicyConfig)
    budget: BudgetConfig = Field(default_factory=BudgetConfig)
    output: OutputConfig = Field(default_factory=OutputConfig)


def load_config(path: Path | None):
    data = json.loads(path.read_text(encoding="utf-8")) if path else {}
    model = data.setdefault("model", {})
    for key, variable in {"model_id": "CSV_AGENT_MODEL_ID", "base_url": "CSV_AGENT_BASE_URL", "tokenizer_path": "CSV_AGENT_TOKENIZER_PATH"}.items():
        if variable in os.environ:
            model[key] = os.environ[variable]
    return AgentConfig.model_validate(data)

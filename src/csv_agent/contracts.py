from __future__ import annotations

from typing import Annotated, Literal, Union

from pydantic import BaseModel, ConfigDict, Field, model_validator


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, validate_assignment=True, protected_namespaces=())


class CellRef(StrictModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    row_id: str = Field(pattern=r"^r[0-9]{6,}$")
    column_id: str = Field(pattern=r"^c[0-9]{4,}$")


class Span(StrictModel):
    start: int = Field(ge=0)
    end: int = Field(ge=0)
    quote: str


class TargetFormat(StrictModel):
    operation: str = Field(min_length=1)
    options: dict


class ValueMapping(StrictModel):
    from_value: str
    to_value: str


class RequestParameters(StrictModel):
    row_filters: list[dict] = Field(default_factory=list)
    target_format: TargetFormat | None = None
    value_mapping: list[ValueMapping] = Field(default_factory=list)
    preserve: list[str] = Field(default_factory=list)


class RequestItemDraft(StrictModel):
    span: Span
    target_column_ids: list[str]
    interpretation: str = Field(min_length=1)
    binding_status: Literal["resolved", "ambiguous", "unsupported"]
    parameters: RequestParameters


class RequestItem(RequestItemDraft):
    item_id: str


class RequestAnalysis(StrictModel):
    intent: list[Literal["detect", "repair"]] = Field(min_length=1)
    directives: list[RequestItemDraft]
    hypotheses: list[RequestItemDraft]
    constraints: list[RequestItemDraft]
    unresolved_items: list[RequestItemDraft]


class RequestSpec(StrictModel):
    intent: list[Literal["detect", "repair"]]
    directives: list[RequestItem]
    hypotheses: list[RequestItem]
    constraints: list[RequestItem]
    unresolved_items: list[RequestItem]


Template = Literal[
    "required_value", "parseable_number", "allowed_values", "pattern_match",
    "numeric_range", "representation_consistency", "same_key_consistency",
    "cross_column_relation", "rare_value_candidate",
]
Operation = Literal[
    "explicit_mapping", "trim_outer_whitespace", "normalize_case", "normalize_number",
    "copy_from_original", "split_fields", "replace_literal",
]


class RuleDraft(StrictModel):
    template: Template
    column_ids: list[str] = Field(min_length=1)
    parameters: dict
    filters: list[dict] = Field(default_factory=list)
    evidence_ids: list[str] = Field(default_factory=list)


class RuleSpec(RuleDraft):
    rule_id: str
    origin: Literal["user_instruction", "builtin_general", "model_hypothesis"]
    status: Literal["hypothesis", "validated", "rejected"]


class IssueDraft(StrictModel):
    scope: Literal["cell", "group"]
    error_type: str = Field(min_length=1, max_length=120)
    detection_status: Literal["confirmed", "suspected"]
    related_cells: list[CellRef] = Field(min_length=1)
    localized_error_cells: list[CellRef]
    evidence_ids: list[str]
    rationale: str = Field(min_length=1, max_length=2000)
    model_claim: str | None = Field(default=None, max_length=2000)

    @model_validator(mode="after")
    def check_scope(self):
        related = set(self.related_cells)
        if len(related) != len(self.related_cells) or len(set(self.localized_error_cells)) != len(self.localized_error_cells):
            raise ValueError("duplicate cell references")
        if (self.scope == "cell" and len(related) != 1) or (self.scope == "group" and len(related) < 2):
            raise ValueError("scope and related cells disagree")
        if not set(self.localized_error_cells) <= related:
            raise ValueError("localized cells must be related cells")
        return self


class DetectionBatch(StrictModel):
    issues: list[IssueDraft] = Field(max_length=100)


class PatchChange(StrictModel):
    cell: CellRef
    expected_before: str
    proposed_after: str


class RepairProposal(StrictModel):
    expected_dataset_version: int = Field(ge=0)
    operation_type: Operation
    parameters: dict
    changes: list[PatchChange] = Field(min_length=1, max_length=200)
    issue_ids: list[str] = Field(min_length=1)
    evidence_ids: list[str] = Field(min_length=1)


class CallTool(StrictModel):
    action: Literal["call_tool"]
    tool: Literal["inspect_csv", "profile_columns", "query_records", "aggregate_groups", "run_rules", "get_cell_context", "preview_patch", "validate_patch"]
    arguments: dict


class ProposeRule(StrictModel):
    action: Literal["propose_rule"]
    rule: RuleDraft


class ProposeIssue(StrictModel):
    action: Literal["propose_issue"]
    issue: IssueDraft


class ProposePatch(StrictModel):
    action: Literal["propose_patch"]
    proposal: RepairProposal


class DeferIssue(StrictModel):
    action: Literal["defer_issue"]
    issue_id: str
    disposition: Literal["unresolved", "suspected", "confirmed", "dismissed"]
    reason: str = Field(min_length=1, max_length=2000)
    evidence_ids: list[str]


class FinishReview(StrictModel):
    action: Literal["finish_review"]
    reason: str = Field(min_length=1, max_length=2000)


class NextAction(StrictModel):
    next_action: Annotated[Union[CallTool, ProposeRule, ProposeIssue, ProposePatch, DeferIssue, FinishReview], Field(discriminator="action")]


class ExplanationDraft(StrictModel):
    explanation: str = Field(min_length=1, max_length=2000)
    evidence_ids: list[str]


def utc_now():
    from datetime import datetime, timezone
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def unique(items):
    return list(dict.fromkeys(items))


class ColumnCheck(StrictModel):
    column_id: str
    test: Literal["nonempty", "decimal", "trim_outer_whitespace", "canonical_decimal", "case_variants"]


class BatchFinding(StrictModel):
    column_id: str
    row_ids: list[str] = Field(min_length=1)
    status: Literal["suspected", "confirmed"]
    reason: str = Field(min_length=1, max_length=400)
    model_claim: str | None = Field(default=None, max_length=400)


class BatchReview(StrictModel):
    rules: list[ColumnCheck] = Field(max_length=50)
    findings: list[BatchFinding] = Field(max_length=50)

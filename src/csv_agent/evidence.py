from __future__ import annotations

import json

from .contracts import Span


class EvidenceStore:
    def __init__(self, snapshot, request, model_id):
        self.snapshot, self.request, self.model_id = snapshot, request, model_id
        self.items = {}
        self._cache = {}

    def add(self, kind, payload, name, producer_kind="tool"):
        fingerprint = json.dumps([kind, payload, name], sort_keys=True, ensure_ascii=False)
        if fingerprint in self._cache:
            return self._cache[fingerprint]
        identifier = f"e{len(self.items):06d}"
        self.items[identifier] = {"evidence_id": identifier, "kind": kind, "snapshot_version": 0,
                                  "producer": {"kind": producer_kind, "name": name, "version": "1.0.0"},
                                  "payload": payload}
        self._cache[fingerprint] = identifier
        return identifier

    def span(self, span):
        span = Span.model_validate(span) if isinstance(span, dict) else span
        if span.end <= span.start or span.end > len(self.request) or self.request[span.start:span.end] != span.quote:
            raise ValueError("request quote/Unicode offsets do not match the request")
        return self.add("user_span", span.model_dump(), "verify_request_span")

    def cell(self, cell):
        return self.add("original_cell", {"cell": cell.model_dump(), "value": self.snapshot.value(cell)}, "get_cell_context")

    def prior(self, claim):
        return self.add("model_prior", {"claim": claim, "model_id": self.model_id, "verified": False}, "semantic_reviewer", "model")

    def validate_refs(self, identifiers):
        if len(identifiers) != len(set(identifiers)) or any(i not in self.items for i in identifiers):
            raise ValueError("unknown or duplicate evidence reference")

    def validate_draft(self, issue):
        for cell in issue.related_cells:
            self.snapshot.indices(cell)
        self.validate_refs(issue.evidence_ids)
        if not issue.evidence_ids and not issue.model_claim:
            raise ValueError("issue must cite observations or declare unverified model knowledge")

    def summary(self, identifiers=None):
        return [self.items[i] for i in (identifiers if identifiers is not None else self.items)]

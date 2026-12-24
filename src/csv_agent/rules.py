from __future__ import annotations

from collections import Counter, defaultdict
from decimal import Decimal, InvalidOperation
from typing import Literal

import regex
from pydantic import Field, model_validator

from .contracts import RuleSpec, StrictModel, unique


class NumberFormat(StrictModel):
    decimal_separator: Literal[".", ","] = "."
    thousands_separator: Literal[".", ",", " ", "_"] | None = None
    allow_scientific: bool = False

    @model_validator(mode="after")
    def distinct_separators(self):
        if self.decimal_separator == self.thousands_separator:
            raise ValueError("decimal and thousands separators must differ")
        return self


def parse_number(value: str, fmt: NumberFormat | dict | None = None):
    fmt = fmt if isinstance(fmt, NumberFormat) else NumberFormat.model_validate(fmt or {})
    if len(value) > 4096:
        raise ValueError("numeric representation too long")
    integer = r"[0-9]+"
    if fmt.thousands_separator:
        separator = regex.escape(fmt.thousands_separator)
        integer = rf"(?:[0-9]+|[0-9]{{1,3}}(?:{separator}[0-9]{{3}})+)"
    pattern = rf"[+-]?(?:{integer}(?:{regex.escape(fmt.decimal_separator)}[0-9]+)?)"
    if fmt.allow_scientific:
        pattern += r"(?:[eE][+-]?[0-9]{1,4})?"
    if regex.fullmatch(pattern, value, timeout=0.02) is None:
        raise ValueError("not an unambiguous finite number in the requested format")
    normalized = value.replace(fmt.thousands_separator, "") if fmt.thousands_separator else value
    normalized = normalized.replace(fmt.decimal_separator, ".")
    try:
        number = Decimal(normalized)
        if not number.is_finite() or abs(number.adjusted()) > 4096:
            raise ValueError("nonfinite or excessively large number")
        return number
    except InvalidOperation as error:
        raise ValueError("invalid decimal") from error


def canonical_number(value, fmt=None):
    number = parse_number(value, fmt)
    result = format(number, "f")
    if "." in result:
        result = result.rstrip("0").rstrip(".")
    return "0" if number == 0 else result


def has_leading_zero(value):
    return bool(regex.match(r"^[+-]?0[0-9]", value))


def check_pattern(pattern, flags=()):
    if not isinstance(pattern, str) or not pattern or len(pattern) > 256:
        raise ValueError("pattern must contain 1..256 characters")
    if set(flags) - {"IGNORECASE", "ASCII", "MULTILINE"}:
        raise ValueError("unsupported pattern flag")
    if regex.search(r"\\[1-9]|\(\?R|\(\?0|\(\?&|\(\?P=|\(\?\(", pattern):
        raise ValueError("backreferences, recursion and conditionals are unsupported")
    mask = sum(getattr(regex, flag) for flag in unique(flags))
    return regex.compile(pattern, mask)


def validate_filters(filters, snapshot, depth=0):
    if depth > 12 or not isinstance(filters, list) or len(filters) > 100:
        raise ValueError("filter size/depth limit")
    for leaf in filters:
        if not isinstance(leaf, dict):
            raise ValueError("filters must be structured objects")
        op = leaf.get("op")
        if op in {"and", "or"}:
            if set(leaf) != {"op", "clauses"} or not leaf["clauses"]:
                raise ValueError("boolean filter requires nonempty clauses")
            validate_filters(leaf["clauses"], snapshot, depth + 1)
        elif op in {"eq", "neq", "in", "is_empty", "decimal_lt", "decimal_lte", "decimal_gt", "decimal_gte"}:
            snapshot.column_index(leaf.get("column_id"))
            keys = {"op", "column_id"}
            if op == "in":
                keys.add("values")
                if not isinstance(leaf.get("values"), list) or not all(isinstance(v, str) for v in leaf["values"]):
                    raise ValueError("in filter requires string values")
            elif op != "is_empty":
                keys.add("value")
                if not isinstance(leaf.get("value"), str):
                    raise ValueError("filter value must be a string")
            if op.startswith("decimal_"):
                keys.add("number_format")
                parse_number(leaf["value"], leaf.get("number_format"))
            if set(leaf) != keys:
                raise ValueError("unexpected or missing filter arguments")
        else:
            raise ValueError("unknown filter operation")


def matches(row, filters, snapshot):
    def one(leaf):
        op = leaf["op"]
        if op == "and":
            return all(one(c) for c in leaf["clauses"])
        if op == "or":
            return any(one(c) for c in leaf["clauses"])
        value = row[snapshot.column_index(leaf["column_id"])]
        if op == "eq":
            return value == leaf["value"]
        if op == "neq":
            return value != leaf["value"]
        if op == "in":
            return value in leaf["values"]
        if op == "is_empty":
            return value == ""
        try:
            left, right = parse_number(value, leaf["number_format"]), parse_number(leaf["value"], leaf["number_format"])
        except ValueError:
            return False
        return {"decimal_lt": left < right, "decimal_lte": left <= right, "decimal_gt": left > right, "decimal_gte": left >= right}[op]
    return all(one(leaf) for leaf in filters)


def selected_rows(snapshot, filters, rows=None, checkpoint=None):
    validate_filters(filters, snapshot)
    rows = snapshot.rows if rows is None else rows
    result = []
    for i, row in enumerate(rows):
        if checkpoint and i % 128 == 0:
            checkpoint()
        if matches(row, filters, snapshot):
            result.append(i)
    return result


class RequiredParams(StrictModel):
    missing_literals: list[str]


class AllowedParams(StrictModel):
    values: list[str]
    case_sensitive: bool


class PatternParams(StrictModel):
    pattern: str
    mode: Literal["fullmatch", "search"]
    flags: list[str] = Field(default_factory=list)


class RangeParams(StrictModel):
    min: str | None
    max: str | None
    include_min: bool
    include_max: bool
    number_format: NumberFormat = Field(default_factory=NumberFormat)


class RepresentationParams(StrictModel):
    normalizer: Literal["trim_outer_whitespace", "casefold", "canonical_decimal"]
    require_normalized: bool


class SameKeyParams(StrictModel):
    key_column_ids: list[str] = Field(min_length=1)
    ignore_literals: list[str]


class RelationParams(StrictModel):
    left_column_id: str
    right_column_id: str
    operator: Literal["eq", "neq", "lt", "lte", "gt", "gte"]
    compare_as: Literal["string", "decimal"]


class RareParams(StrictModel):
    max_frequency_ratio: float = Field(ge=0, le=1, allow_inf_nan=False)
    min_total_count: int = Field(ge=1)


PARAMETERS = {"required_value": RequiredParams, "parseable_number": NumberFormat,
              "allowed_values": AllowedParams, "pattern_match": PatternParams,
              "numeric_range": RangeParams, "representation_consistency": RepresentationParams,
              "same_key_consistency": SameKeyParams, "cross_column_relation": RelationParams,
              "rare_value_candidate": RareParams}


def validate_rule(rule, snapshot):
    rule = RuleSpec.model_validate(rule) if isinstance(rule, dict) else rule
    if len(set(rule.column_ids)) != len(rule.column_ids):
        raise ValueError("duplicate rule columns")
    for col in rule.column_ids:
        snapshot.column_index(col)
    validate_filters(rule.filters, snapshot)
    params = PARAMETERS[rule.template].model_validate(rule.parameters)
    if isinstance(params, PatternParams):
        check_pattern(params.pattern, params.flags)
    if isinstance(params, RangeParams):
        low = parse_number(params.min) if params.min is not None else None
        high = parse_number(params.max) if params.max is not None else None
        if low is not None and high is not None and low > high:
            raise ValueError("inverted numeric range")
    if isinstance(params, SameKeyParams):
        for col in params.key_column_ids:
            snapshot.column_index(col)
    if isinstance(params, RelationParams):
        for col in (params.left_column_id, params.right_column_id):
            snapshot.column_index(col)
        if not {params.left_column_id, params.right_column_id} <= set(rule.column_ids):
            raise ValueError("relation columns must be in rule coverage")
    return rule, params


def normalizer(value, mode):
    if mode == "trim_outer_whitespace":
        return value.strip()
    if mode == "casefold":
        return value.casefold()
    return canonical_number(value)


def evaluate_rule(rule, snapshot, rows=None, checkpoint=None):
    rule, params = validate_rule(rule, snapshot)
    rows = snapshot.rows if rows is None else rows
    indices = selected_rows(snapshot, rule.filters, rows, checkpoint)
    tick = checkpoint or (lambda: None)
    findings = []

    def finding(cells, scope="cell", certain=True):
        findings.append({"cells": [c.model_dump() for c in cells], "scope": scope,
                         "localized": [c.model_dump() for c in cells] if scope == "cell" else [],
                         "confirmed": certain and rule.origin == "user_instruction"})

    if rule.template == "same_key_consistency":
        groups = defaultdict(list)
        for row in indices:
            if row % 128 == 0:
                tick()
            key = tuple(rows[row][snapshot.column_index(c)] for c in params.key_column_ids)
            groups[key].append(row)
        for group in groups.values():
            tick()
            for col_id in rule.column_ids:
                col = snapshot.column_index(col_id)
                related = [r for r in group if rows[r][col] not in params.ignore_literals]
                if len({rows[r][col] for r in related}) > 1:
                    finding([snapshot.ref(r, col) for r in related], "group")
    elif rule.template == "cross_column_relation":
        left_col, right_col = snapshot.column_index(params.left_column_id), snapshot.column_index(params.right_column_id)
        for row in indices:
            if row % 128 == 0:
                tick()
            left, right = rows[row][left_col], rows[row][right_col]
            try:
                if params.compare_as == "decimal":
                    left, right = parse_number(left), parse_number(right)
                valid = {"eq": left == right, "neq": left != right, "lt": left < right,
                         "lte": left <= right, "gt": left > right, "gte": left >= right}[params.operator]
            except ValueError:
                valid = False
            if not valid:
                finding([snapshot.ref(row, left_col), snapshot.ref(row, right_col)], "group")
    else:
        for col_id in rule.column_ids:
            tick()
            col = snapshot.column_index(col_id)
            counts = Counter(rows[r][col] for r in indices)
            normalized = defaultdict(set)
            if isinstance(params, RepresentationParams):
                for value in counts:
                    try:
                        normalized[normalizer(value, params.normalizer)].add(value)
                    except ValueError:
                        pass
            for row in indices:
                if row % 128 == 0:
                    tick()
                value = rows[row][col]
                certain = True
                try:
                    if isinstance(params, RequiredParams):
                        violation = value in params.missing_literals
                    elif rule.template == "parseable_number":
                        parse_number(value, params)
                        violation = False
                    elif isinstance(params, AllowedParams):
                        violation = value not in params.values if params.case_sensitive else value.casefold() not in {v.casefold() for v in params.values}
                    elif isinstance(params, PatternParams):
                        compiled = check_pattern(params.pattern, params.flags)
                        violation = getattr(compiled, params.mode)(value, timeout=0.02) is None
                    elif isinstance(params, RangeParams):
                        number = parse_number(value, params.number_format)
                        low = parse_number(params.min) if params.min is not None else None
                        high = parse_number(params.max) if params.max is not None else None
                        violation = ((low is not None and (number < low or (number == low and not params.include_min))) or
                                     (high is not None and (number > high or (number == high and not params.include_max))))
                    elif isinstance(params, RepresentationParams):
                        canonical = normalizer(value, params.normalizer)
                        violation = value != canonical if params.require_normalized else len(normalized[canonical]) > 1
                        certain = params.require_normalized
                    elif isinstance(params, RareParams):
                        violation = len(indices) >= params.min_total_count and counts[value] / len(indices) <= params.max_frequency_ratio
                        certain = False
                    else:
                        raise ValueError("unknown rule parameters")
                except ValueError:
                    violation = rule.template in {"parseable_number", "numeric_range"}
                if violation:
                    finding([snapshot.ref(row, col)], certain=certain)
    covered = unique(rule.column_ids + (params.key_column_ids if isinstance(params, SameKeyParams) else []))
    return findings, indices, covered


def row_ranges(indices):
    result = []
    for index in sorted(set(indices)):
        if result and result[-1][1] == index:
            result[-1][1] += 1
        else:
            result.append([index, index + 1])
    return result

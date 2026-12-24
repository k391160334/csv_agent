from collections import Counter

from .rules import parse_number


def format_class(value):
    if value == "":
        return "empty"
    if value.isspace():
        return "whitespace_only"
    try:
        parse_number(value)
        return "finite_decimal"
    except ValueError:
        return "text"


def profile(snapshot, column_ids=None, indices=None, checkpoint=None):
    column_ids = snapshot.column_ids if column_ids is None else column_ids
    indices = list(range(len(snapshot.rows))) if indices is None else indices
    view = snapshot.analysis_view()
    result = {}
    for col_id in column_ids:
        if checkpoint:
            checkpoint()
        snapshot.column_index(col_id)
        values = list(view.loc[indices, col_id])
        counts = Counter(values)
        lengths = [len(v) for v in values]
        formats = Counter()
        for i, value in enumerate(values):
            if checkpoint and i % 128 == 0:
                checkpoint()
            formats[format_class(value)] += 1
        result[col_id] = {"population_count": len(values), "unique_count": len(counts),
                          "empty_count": counts[""], "format_counts": dict(formats),
                          "min_length": min(lengths, default=None), "max_length": max(lengths, default=None),
                          "top_values": [{"value": v if len(v) <= 160 else v[:160], "count": n,
                                          "value_truncated": len(v) > 160} for v, n in counts.most_common(12)],
                          "distinct_values_truncated": len(counts) > 12}
    return result

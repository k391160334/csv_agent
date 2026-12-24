"""Synthetic review fixtures. No inference or reference answers."""

import json
import tempfile
import unittest
from pathlib import Path

from review import review, template
from review_inputs import accepted_batches


class BinaryReviewTests(unittest.TestCase):
    def setUp(self):
        self.samples = {
            "demo": {
                (i, 1): dict(dataset="demo", sample_row=i, column=1, original=v)
                for i, v in enumerate(["A", "B", "C"], 1)
            }
        }
        self.subjects = dict(
            patterns=[
                dict(pattern="p1", rows=[1], explanation="possible typo for AB"),
                dict(pattern="p2", rows=[1], explanation="case variation"),
            ],
            cells=[dict(self.samples["demo"][1, 1], scenario="S1", patterns=["p1", "p2"])],
            rules=[dict(rule_id="u1", scenario="S2", test="case_variants")],
            hits=[
                dict(self.samples["demo"][2, 1], scenario="S2", rule_id="u1", test="case_variants")
            ],
            proposals=[dict(self.samples["demo"][1, 1], proposed_value="AB")],
        )
        self.form = template(self.subjects)
        for section in self.subjects:
            for row in self.form[section]:
                row.update(verdict="승인", reason="verified in sample")
        self.form["cells"][0]["verdict"] = "거부"

    def verify(self):
        return review(self.subjects, self.form, self.samples)

    def test_distinct_questions(self):
        result = self.verify()
        self.assertEqual(len(result["patterns"]), 2)
        self.assertEqual(result["cells"][0]["verdict"], "거부")
        self.assertEqual(result["proposals"][0]["verdict"], "승인")

    def test_missing_verdict_and_reason(self):
        for section in self.subjects:
            for field, invalid in (("verdict", None), ("verdict", "보류"), ("reason", " ")):
                with self.subTest(section=section, field=field):
                    row = self.form[section][0]
                    old = row[field]
                    row[field] = invalid
                    with self.assertRaises(ValueError):
                        self.verify()
                    row[field] = old

    def test_forged_proposal_and_missing_cell(self):
        row = self.form["proposals"][0]
        row["proposed_value"] = "invented"
        with self.assertRaises(ValueError):
            self.verify()
        row["proposed_value"] = "AB"
        self.form["cells"].clear()
        with self.assertRaises(ValueError):
            self.verify()

    def test_text_requires_quote_and_target(self):
        item = dict(
            pattern="p1",
            sample_row=1,
            value="AB",
            quote="typo for AB",
            verdict="거부",
            reason="not enough support",
        )
        self.form["text_proposals"].append(item)
        self.verify()
        for field, value in (("value", "ABC"), ("quote", "use AB"), ("sample_row", 2)):
            self.form["text_proposals"][0] = dict(item, **{field: value})
            with self.assertRaises(ValueError):
                self.verify()

    def test_coverage_and_duplicates(self):
        extra = self.form["additional"]
        for loc in self.samples["demo"].values():
            extra.append(dict(loc, kind="format", reason="other issue"))
        self.assertEqual(
            [x["coverage"] for x in self.verify()["additional"]], ["direct", "rule_only", "neither"]
        )
        extra.append(extra[0])
        with self.assertRaises(ValueError):
            self.verify()
        extra.pop()
        extra[0]["original"] = "changed"
        with self.assertRaises(ValueError):
            self.verify()

    def test_replay_only_accepted_batches(self):
        run = dict(
            calls=[
                dict(role="request", call=1, valid=True),
                dict(role="batch", call=2, valid=False),
                dict(role="batch", call=3, valid=True),
            ]
        )
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "stderr.log"
            lines = [
                json.dumps(dict(event="response", call=i, content="{}")) + "\n" for i in (1, 2, 3)
            ]
            path.write_text("".join(lines))
            self.assertEqual(list(accepted_batches(run, path)), [(3, 3, {})])
            for changed in (lines[:2], lines + lines[2:]):
                path.write_text("".join(changed))
                with self.assertRaises(ValueError):
                    list(accepted_batches(run, path))


if __name__ == "__main__":
    unittest.main()

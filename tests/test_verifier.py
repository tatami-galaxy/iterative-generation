"""Regression tests for final-draft scoring and the separate post-think fallback."""

import unittest

from expts.grpo.rewards import score_single_rollout
from utils.trace_utils import check_math_match_verify, verify_final_draft


class DraftVerifierTests(unittest.TestCase):
    def test_incidental_expression_is_not_an_answer(self):
        # deepmath_19837 previously passed because the boundary condition matched the gold count.
        draft = r"[TBD: Apply Rouche's theorem on \(|z|=1\) to count the zeros.]"
        self.assertFalse(verify_final_draft([{"content": draft}], "1"))

    def test_last_box_must_be_complete_and_nonempty(self):
        for ending in (r"\boxed{", r"\boxed{   }", r"\boxed{\frac{1}{2}"):
            with self.subTest(ending=ending):
                self.assertFalse(check_math_match_verify(r"\boxed{1} then " + ending, "1"))

    def test_only_last_box_counts(self):
        draft = r"First \boxed{1}, corrected to \boxed{\frac{1}{2}}."
        self.assertTrue(check_math_match_verify(draft, "0.5"))
        self.assertFalse(check_math_match_verify(draft, "1"))

    def test_boxed_option_number_with_explanation(self):
        self.assertTrue(check_math_match_verify(r"\boxed{2.\; N(0,\frac14)}", "2"))

    def test_multiline_box(self):
        draft = r"""\boxed{\begin{pmatrix}
1 & 2\\
-3 & -5
\end{pmatrix}}"""
        self.assertTrue(check_math_match_verify(draft, r"\begin{pmatrix} 1 & 2 \\ -3 & -5 \end{pmatrix}"))
        self.assertFalse(check_math_match_verify(draft, "-5"))

    def test_strict_word_answers_must_also_be_boxed(self):
        self.assertTrue(check_math_match_verify(r"\boxed{\text{Hyperbola}}", "hyperbola"))
        self.assertFalse(check_math_match_verify("hyperbola", "hyperbola"))
        self.assertFalse(check_math_match_verify(r"Not a hyperbola. \boxed{ellipse}", "hyperbola"))

    def test_reward_uses_only_the_final_draft(self):
        # Neither a correct intermediate answer nor a correct post-think answer can rescue the final.
        for final in ("$5$", "No answer.", "TBD: $4$", ""):
            meta = {"drafts": [{"content": r"\boxed{4}"}, {"content": final}], "post_clean": "$4$"}
            for mode in ("draft_only", "draft_or_post"):
                with self.subTest(final=final, mode=mode):
                    self.assertEqual(score_single_rollout(meta, "4", mode), (0.0, False, True))

    def test_complete_unboxed_final_uses_standard_extraction(self):
        for final, gold in (("Final answer: 4", "4"), (r"$\frac12$", "0.5"), ("Hyperbola", "hyperbola")):
            meta = {"drafts": [{"content": r"[TBD] \boxed{5}"}, {"content": final}], "post_clean": ""}
            for mode in ("draft_only", "draft_or_post"):
                with self.subTest(final=final, mode=mode):
                    self.assertEqual(score_single_rollout(meta, gold, mode), (1.0, True, False))

    def test_no_fallback_for_incomplete_final(self):
        for marker in ("[TBD]", "tbd", "TODO", "[In progress]"):
            with self.subTest(marker=marker):
                self.assertFalse(verify_final_draft([{"content": f"{marker} Final answer: 4"}], "4"))

    def test_explicit_box_remains_authoritative(self):
        for box in (r"\boxed{5}", r"\boxed{}", r"\boxed{"):
            with self.subTest(box=box):
                final = box + " The final answer is $4$."
                self.assertFalse(verify_final_draft([{"content": final}], "4"))
        self.assertTrue(verify_final_draft([{"content": r"[TBD] \boxed{4}"}], "4"))

    def test_reject_draft_spanning_a_sync(self):
        malformed = r"\boxed{4}</draft><file_sync>updated</file_sync>stray"
        self.assertFalse(verify_final_draft([{"content": malformed}], "4"))

    def test_post_answer_fallback_without_any_draft(self):
        meta = {"drafts": [], "post_clean": "$4$"}
        self.assertEqual(score_single_rollout(meta, "4", "draft_only"), (0.0, False, True))
        self.assertEqual(score_single_rollout(meta, "4", "draft_or_post"), (1.0, False, True))

    def test_standard_mode_box_is_authoritative(self):
        # Standard mode (`require_boxed=False`) allows unboxed extraction, but a box overrides prose.
        self.assertTrue(check_math_match_verify("Final answer: 4", "4", require_boxed=False))
        for bad in (r"\boxed{5} (earlier got 4)", r"\boxed{} (answer 4)", r"\boxed{ (answer 4)"):
            with self.subTest(bad=bad):
                self.assertFalse(check_math_match_verify(bad, "4", require_boxed=False))
        self.assertFalse(check_math_match_verify(r"Not a hyperbola. \boxed{ellipse}", "hyperbola", require_boxed=False))
        multiline = r"""\boxed{\begin{pmatrix}
1 & 2\\
-3 & -5
\end{pmatrix}}"""
        self.assertTrue(
            check_math_match_verify(multiline, r"\begin{pmatrix} 1 & 2 \\ -3 & -5 \end{pmatrix}", require_boxed=False)
        )

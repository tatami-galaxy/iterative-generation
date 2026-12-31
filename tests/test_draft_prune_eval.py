"""Unit tests for superseded draft pruning without starting vLLM."""

from types import SimpleNamespace
import unittest
from unittest.mock import Mock

from expts.draft_prune.eval import (
    add_draft_prune_summary,
    delete_draft_span,
    resolve_draft_prune_out_dir,
    run_draft_prune_rollouts,
)
from expts.sft.eval import EvalConfig, summarize_results


def scripted_draft_prune_llm():
    """Return a mock vLLM engine that records every prompt passed across a 3-draft rollout."""
    chunks = [
        "<think>\nstep 1\n<draft>\ndraft one\n</draft>\n",
        "stray</draft>",
        "step 2\n<draft>\ndraft two\n</draft>",
        "step 3\n<draft>\n\\boxed{4}\n</draft>\n",
        "verify done\n</think>\n",
        "<done/>",
    ]
    seen_prompts: list[str] = []

    def fake_generate(prompts, params, use_tqdm=False):
        seen_prompts.append(bytes(prompts[0]["prompt_token_ids"]).decode())
        text = chunks.pop(0)
        comp = SimpleNamespace(text=text, token_ids=list(text.encode()), finish_reason="stop")
        return [SimpleNamespace(outputs=[comp])]

    llm = Mock()
    llm.generate.side_effect = fake_generate
    return llm, seen_prompts


class DraftPruneEvalTests(unittest.TestCase):
    def setUp(self):
        self.tokenizer = Mock(eos_token_id=0, eos_token="!")
        self.tokenizer.apply_chat_template.return_value = "PROMPT\n"
        self.tokenizer.encode.side_effect = lambda text, **kwargs: list(text.encode())

    def test_delete_draft_span_preserves_clean_newline_before_sync(self):
        ctx = "<think>thought<draft>v1</draft>\n<file_sync>s1</file_sync>\n"
        start = ctx.index("<draft>")
        end = ctx.index("<file_sync>")
        updated, removed, delta = delete_draft_span(ctx, (start, end))
        self.assertEqual(updated, "<think>thought\n<file_sync>s1</file_sync>\n")
        self.assertEqual(removed, "<draft>v1</draft>\n")
        self.assertEqual(delta, len(removed) - 1)

    def test_deletes_superseded_drafts_progressively_and_keeps_full_trace(self):
        sample = {
            "sample_id": "s1",
            "question": "2+2?",
            "metadata": {"final_answer": "4", "difficulty": 3.5},
            "num_drafts": 3,
            "drafts": [{"word_count": 2}],
            "initial_cot_tokens": 5,
            "total_cot_tokens": 15,
        }
        llm, seen_prompts = scripted_draft_prune_llm()
        cfg = EvalConfig(model_dir="unused", use_system_prompt=False)
        (rec,) = run_draft_prune_rollouts(llm, self.tokenizer, [sample], cfg)

        # Turn 1 sees only base prompt; Turn 2 (and Turn 3 after stray close) still see draft 1 in full.
        self.assertEqual(seen_prompts[0], "PROMPT\n")
        self.assertIn(
            "<draft>\ndraft one\n</draft>\n<file_sync>response.txt updated (version 1, 2 words).</file_sync>\n",
            seen_prompts[1],
        )
        self.assertIn(
            "<draft>\ndraft one\n</draft>\n<file_sync>response.txt updated (version 1, 2 words).</file_sync>\nstray</draft>",
            seen_prompts[2],
        )

        # Turn 4 (after draft 2 synced) has draft 1 deleted, its file_sync kept, and draft 2 intact.
        self.assertNotIn("draft one", seen_prompts[3])
        self.assertIn("<file_sync>response.txt updated (version 1, 2 words).</file_sync>\n", seen_prompts[3])
        self.assertIn(
            "stray</draft>step 2\n<draft>\ndraft two\n</draft>\n<file_sync>response.txt updated (version 2, 2 words).</file_sync>\n",
            seen_prompts[3],
        )

        # Turn 5 (after draft 3 synced) has both draft 1 and draft 2 deleted, draft 3 intact.
        self.assertNotIn("draft one", seen_prompts[4])
        self.assertNotIn("draft two", seen_prompts[4])
        self.assertIn("<file_sync>response.txt updated (version 1, 2 words).</file_sync>\n", seen_prompts[4])
        self.assertIn("<file_sync>response.txt updated (version 2, 2 words).</file_sync>\n", seen_prompts[4])
        self.assertIn(
            "<draft>\n\\boxed{4}\n</draft>\n<file_sync>response.txt updated (version 3, 1 words).</file_sync>\n",
            seen_prompts[4],
        )

        # Post-</think> sees the same pruned context plus </think>.
        self.assertNotIn("draft one", seen_prompts[5])
        self.assertNotIn("draft two", seen_prompts[5])
        self.assertTrue(seen_prompts[5].endswith("verify done\n</think>\n"))

        # Saved full trace keeps all three drafts; scoring and draft-pruning diagnostics are exact.
        self.assertEqual([d["content"] for d in rec["drafts"]], ["draft one", "draft two", r"\boxed{4}"])
        self.assertIn("draft one", rec["assistant_trace"])
        self.assertIn("draft two", rec["assistant_trace"])
        self.assertNotIn("draft one", rec["context_trace"])
        self.assertNotIn("draft two", rec["context_trace"])
        self.assertEqual(rec["num_pruned_drafts"], 2)
        self.assertEqual(
            rec["pruned_draft_tokens"],
            len("<draft>\ndraft one\n</draft>\n") + len("<draft>\ndraft two\n</draft>\n"),
        )
        self.assertTrue(rec["clean_done"])
        self.assertTrue(rec["math_on_draft"])

        summary = add_draft_prune_summary(summarize_results([rec], cfg, 1.0), [rec])
        self.assertEqual(summary["draft_prune"]["mean_pruned_drafts"], 2.0)
        self.assertEqual(summary["draft_prune"]["pruned_rollouts_pct"], 100.0)

    def test_resolve_draft_prune_out_dir_prefixes_once(self):
        cfg = EvalConfig(model_dir="unused", out_dir="/tmp/eval/final_nosys_val500_t32768_s42")
        resolve_draft_prune_out_dir(cfg)
        self.assertEqual(cfg.out_dir, "/tmp/eval/draft_prune_final_nosys_val500_t32768_s42")
        resolve_draft_prune_out_dir(cfg)
        self.assertEqual(cfg.out_dir, "/tmp/eval/draft_prune_final_nosys_val500_t32768_s42")

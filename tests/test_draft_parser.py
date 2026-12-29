"""Stray closing tags must never reopen a draft from a previous sync."""

from types import SimpleNamespace
import unittest
from unittest.mock import Mock

from expts.eval.prepare_items import extract_full_prefixes
from expts.grpo.rollout import make_stage1_rollout_func
from expts.sft.eval import EvalConfig, run_vllm_rollouts
from utils.draft_faith.audit_faithfulness import extract_transitions


def scripted_llm(first="first", final=r"\boxed{4}"):
    """Replay the same vLLM stop points in the evaluation and training loops."""
    chunks = [
        f"<think>start<draft>{first}</draft>\n",
        "stray</draft>",
        f"revise<draft>{final}</draft>",
        r"outside \boxed{5}</draft>",
        "</think>",
        "<done/>",
    ]
    llm = Mock()
    outputs = []
    for text in chunks:
        completion = SimpleNamespace(text=text, token_ids=list(text.encode()), logprobs=None, finish_reason="stop")
        outputs.append([SimpleNamespace(outputs=[completion])])
    llm.generate.side_effect = outputs
    return llm


class DraftParserTests(unittest.TestCase):
    def setUp(self):
        # One byte per token keeps the actual rollout code independent of any model weights.
        self.tokenizer = Mock(eos_token_id=0, eos_token="!")
        self.tokenizer.apply_chat_template.return_value = "prompt"
        self.tokenizer.encode.side_effect = lambda text, **kwargs: list(text.encode())
        self.tokenizer.decode.side_effect = lambda ids, **kwargs: bytes(ids).decode()

    def check_rollout(self, record, trace):
        self.assertEqual([d["content"] for d in record["drafts"]], ["first", r"\boxed{4}"])
        self.assertEqual([d["version"] for d in record["drafts"]], [1, 2])
        self.assertEqual(trace.count("<file_sync>"), 2)
        self.assertIn("stray</draft>revise", trace)
        self.assertTrue(record["clean_done"])

    def test_live_evaluation(self):
        sample = {
            "sample_id": "sample", "question": "2+2", "metadata": {"final_answer": "4", "difficulty": 1},
            "num_drafts": 0, "drafts": [], "initial_cot_tokens": 0, "total_cot_tokens": 0,
        }
        cfg = EvalConfig(model_dir="unused")
        record, = run_vllm_rollouts(scripted_llm(), self.tokenizer, [sample], cfg)
        self.check_rollout(record, record["assistant_trace"])
        self.assertTrue(record["math_on_draft"])

        # The stray close after the last real draft must not change the unboxed answer.
        for first, final, expected in ((r"\boxed{5}", "$4$", True), (r"\boxed{4}", "$5$", False)):
            with self.subTest(final=final):
                record, = run_vllm_rollouts(scripted_llm(first, final), self.tokenizer, [sample], cfg)
                self.assertEqual(record["math_on_draft"], expected)

    def test_live_grpo_and_ppo(self):
        trainer = SimpleNamespace(
            use_vllm=True, processing_class=self.tokenizer, max_completion_length=1024,
            vllm_generation=SimpleNamespace(mode="colocate", llm=scripted_llm(), enable_sleep_mode=False),
            top_k=None, min_p=None, temperature=0.6, top_p=0.95, repetition_penalty=1.0,
        )
        rollout = make_stage1_rollout_func()
        result = rollout([[{"role": "user", "content": "2+2"}]], trainer)
        record = result["rollout_meta"][0]
        self.check_rollout(record, record["trace_text"])

    def test_saved_trace_skips_invalid_sync_and_recovers_next_version(self):
        # Historical rollouts can include a sync and stored draft for an unmatched close.
        trace = {
            "sample_id": "sample",
            "question": "2+2",
            "assistant_trace": (
                "<think>start<draft>first</draft>\n<file_sync>response.txt updated (version 1, 1 words).</file_sync>\n"
                "stray</draft>\n<file_sync>response.txt updated (version 2, 3 words).</file_sync>\n"
                "revise<draft>last</draft>\n<file_sync>response.txt updated (version 3, 1 words).</file_sync>\n"
            ),
            "drafts": [{"content": "first"}, {"content": "bogus"}, {"content": "last"}],
        }
        transitions = extract_transitions(trace, "pending")
        self.assertEqual([t.draft_version for t in transitions], [1, 3])
        self.assertEqual(transitions[-1].prev_draft, "first")
        self.assertEqual(transitions[-1].grounding_thoughts, "revise")
        self.assertEqual(transitions[-1].new_draft, "last")
        self.assertEqual(list(extract_full_prefixes(trace)), [1, 3])

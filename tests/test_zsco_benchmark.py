import json
import runpy
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest
import requests
from dotenv import dotenv_values

from maica.maica_utils import G, MaicaSession, MaicaSessionItem


ROOT = Path(__file__).resolve().parents[1]
zsco = SimpleNamespace(**runpy.run_path(str(ROOT / "document/maica_std_test_v2_zsco.py")))


@pytest.mark.parametrize("elapsed, expected_tps", [(0.0, "N/A / N/A"), (2.0, "12.0 / 66.0")])
def test_zsco_preserves_v2_requests_and_stats(monkeypatch, capsys, elapsed, expected_tps):
    models = Mock()
    models.json.return_value = {"data": [{"id": "test-model"}]}
    reply = Mock()
    reply.json.return_value = {
        "choices": [{"message": {"content": "reply"}}],
        "usage": {"completion_tokens": 2, "total_tokens": 11},
    }
    monkeypatch.setattr(requests, "get", Mock(return_value=models))
    post = Mock(return_value=reply)
    monkeypatch.setattr(requests, "post", post)

    def run(filename):
        post.reset_mock()
        path = ROOT / "document" / filename
        monkeypatch.setattr(sys, "argv", [str(path), "-s"])
        with patch("time.perf_counter", side_effect=[10.0, 10.0 + elapsed]):
            runpy.run_path(str(path), run_name="__main__")
        output = capsys.readouterr().out.splitlines()
        assert "Tokens: 24 / 132" in output
        assert f"Time Consumed: {elapsed}" in output
        assert f"TPS: {expected_tps}" in output
        return [json.loads(call.kwargs["data"]) for call in post.call_args_list]

    baseline = run("maica_std_test_v2.py")
    guided = run("maica_std_test_v2_zsco.py")
    assert len(baseline) == len(guided) == 12
    for original, actual in zip(baseline, guided):
        prompt, question = original["messages"]
        original["messages"] = zsco.build_messages(prompt["content"], question["content"], 5)
        assert actual == original


def test_zsco_examples_match_generic_prompt(monkeypatch):
    env = dotenv_values(ROOT / "maica/env_basis")
    monkeypatch.setattr(G.A, "MCORE_GENERIC", "1")
    monkeypatch.setattr(G.A, "PROMPT_ZC", "custom prompt")
    monkeypatch.setattr(G.A, "PROMPT_ZGP", env["MAICA_PROMPT_ZGP"])
    for query, examples in zsco.ZSCO_EXAMPLES.items():
        assert len(examples) == len(set(examples)) == 10
        assert all(row.startswith("user: ") and "; assistant: " in row for row in examples)
        for k in (0, 1, 5, 10):
            session = MaicaSession()
            item = MaicaSessionItem("user", query, target_lang="zh")
            item.context.nsfw_acceptive = False
            item.context.generic_help = examples[:k]
            session.append(item)
            session._utilize_context()
            assert zsco.build_messages("custom prompt", query, k) == [
                {"role": "system", "content": session[0].content},
                {"role": "user", "content": query},
            ]


def test_zsco_topk_settings(monkeypatch):
    assert zsco.read_settings(["-s"])["topk"] == 5
    assert zsco.read_settings(["-s", "--topk", "10"])["topk"] == 10
    monkeypatch.setattr("builtins.input", lambda prompt: "3" if "topk" in prompt else "")
    assert zsco.read_settings([])["topk"] == 3
    assert zsco.read_settings(["--topk", "0"])["topk"] == 0
    for invalid in ("-1", "11", "1.5"):
        with pytest.raises(SystemExit):
            zsco.read_settings(["-s", "--topk", invalid])

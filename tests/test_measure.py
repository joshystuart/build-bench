"""Measurements from transcripts, through `judge` and against saved fixtures."""

import json
from pathlib import Path

import pytest
from conftest import results_folder

from build_bench.settings import Price
from build_bench.transcript import command_kind, default_prices, measure, tokens_and_cost

FIXTURES = Path(__file__).parent / "fixtures" / "transcripts"


def test_tokens_and_cost_include_subagents_and_count_each_message_once():
    m = measure(FIXTURES / "subagents", default_prices())
    # Hand-computed from the ten distinct message ids across the three files
    # (the main transcript writes one message on three lines).
    assert m["tokens"] == {
        "input": 20,
        "output": 2700,
        "cache_read": 132978,
        "cache_write": 26625,
        "total": 162323,
    }
    # 20*0.10 + 2700*0.50 + 132978*0.01 + 16972*0.125 + 9653*0.20, per million.
    # Claude Code itself reported total_cost_usd 0.00673388 for this run.
    assert m["cost_usd"] == pytest.approx(0.00673388, abs=1e-10)
    assert [a["agent"] for a in m["by_agent"]] == [
        "main",
        "Count words in README and calc.py",
        "Run calc tests",
    ]
    assert sum(a["tokens"]["total"] for a in m["by_agent"]) == 162323
    assert m["unpriced_models"] == []


def test_prices_in_the_settings_override_the_defaults():
    prices = {**default_prices(), "claude-haiku-5-5": Price(input=1.0, output=5.0)}
    m = measure(FIXTURES / "subagents", prices)
    assert m["cost_usd"] == pytest.approx(0.0673388, abs=1e-9)


def test_an_unknown_model_is_listed_not_guessed():
    m = measure(FIXTURES / "subagents", {})
    assert m["cost_usd"] == 0
    assert m["unpriced_models"] == ["claude-haiku-5-5"]


def test_times_with_two_overlapping_subagents():
    m = measure(FIXTURES / "subagents", default_prices())
    # 09:00:21.292 to 09:00:35.474
    assert m["total_seconds"] == pytest.approx(14.182)
    subs = {s["name"]: s for s in m["subagents"]}
    assert subs["Count words in README and calc.py"]["seconds"] == pytest.approx(2.747)
    assert subs["Run calc tests"]["seconds"] == pytest.approx(4.094)
    # Waits 23.474-26.266 and 24.339-28.451 overlap: counted once, 23.474-28.451.
    assert m["wait_seconds"] == pytest.approx(4.977)
    assert m["wait_intervals"] == [[pytest.approx(2.182), pytest.approx(7.159)]]


def test_waiting_on_a_background_subagent():
    # Real Claude Code launched this kind of subagent in the background: the
    # Agent call returns at once, the main agent ends its turn at 3.0 s and is
    # woken at 6.0 s when the subagent (1.5 s to 5.5 s) finishes.
    m = measure(FIXTURES / "background", default_prices())
    assert m["subagents"][0]["background"] is True
    assert m["wait_intervals"] == [[1.0, 1.01], [3.0, 5.5]]
    assert m["wait_seconds"] == pytest.approx(2.51)


def test_agents_a_workflow_started_are_counted():
    # Claude Code saves a Workflow's agents a level deeper, under
    # subagents/workflows/wf_<run>/, beside a journal.jsonl with no usage.
    m = measure(FIXTURES / "workflow", default_prices())
    assert m["tokens"] == {
        "input": 203,
        "output": 530,
        "cache_read": 1000,
        "cache_write": 500,
        "total": 2233,
    }
    # Main: 3*0.10 + 30*0.50. skeptic-A: 100*2 + 200*10 + 1000*0.10.
    # skeptic-B: 100*2 + 300*10 + 500*2.50. Per million.
    assert m["cost_usd"] == pytest.approx(0.0067653, abs=1e-10)
    assert [(s["name"], s["type"]) for s in m["subagents"]] == [
        ("skeptic-A", "workflow-subagent"),
        ("skeptic-B", "workflow-subagent"),
    ]
    assert [a["agent"] for a in m["by_agent"]] == ["main", "skeptic-A", "skeptic-B"]
    # The skeptics ran 1.5-4.0 s and 2.0-5.5 s; the main agent ended its turn
    # at 3.0 s and was woken at 6.0 s.
    assert m["most_subagents_at_once"] == 2
    assert m["wait_intervals"] == [[3.0, 5.5]]


def test_a_long_idle_wait_is_left_out_of_active_time():
    m = measure(FIXTURES / "wakeup", default_prices())
    assert m["total_seconds"] == pytest.approx(1090.0)
    # The two-minute wait counts as active; the fifteen-minute one does not.
    assert m["idle_intervals"] == [[180.0, 1080.0]]
    assert m["idle_seconds"] == pytest.approx(900.0)
    assert m["active_seconds"] == pytest.approx(190.0)
    assert m["ends_idle"] is True
    assert m["most_subagents_at_once"] == 0


def test_waiting_on_subagents_is_not_idle():
    two = measure(FIXTURES / "subagents", default_prices())
    assert (two["idle_seconds"], two["most_subagents_at_once"]) == (0, 2)
    background = measure(FIXTURES / "background", default_prices())
    assert background["idle_seconds"] == 0 and background["ends_idle"] is False
    assert background["active_seconds"] == background["total_seconds"]


def test_tool_time_is_grouped_by_first_word_and_tool_name():
    m = measure(FIXTURES / "toolchains", default_prices())
    assert m["tool_seconds"] == {
        "Bash: cargo": pytest.approx(40.0),
        "Bash: git": pytest.approx(0.5),
        "Bash: npm": pytest.approx(7.5),
        "Read": pytest.approx(0.25),
    }


@pytest.mark.parametrize(
    "command, kind",
    [
        ("cd /x && cargo test", "cargo"),
        ("FOO=1 BAR=2 npm test", "npm"),
        ("/usr/local/bin/go test ./...", "go"),
        ("cd /x; pytest -q", "pytest"),
        ("cd /x", "cd"),
    ],
)
def test_command_kind(command, kind):
    assert command_kind(command) == kind


# --- Through the command line --------------------------------------------------------


def test_judge_measures_the_latest_results_folder_or_the_one_given(experiment, fake, cli):
    settings = experiment()
    assert cli("run", settings)[0] == 0
    first = results_folder(settings)
    assert cli("run", settings)[0] == 0
    second = sorted((settings.parent / ".bench" / "results" / "demo").iterdir())[-1]
    assert first != second

    code, out, _ = cli("judge", settings)
    assert code == 0, out
    assert f"Results: {second}" in out
    assert (second / "trials/alpha-1/measurements.json").is_file()
    assert not (first / "trials/alpha-1/measurements.json").exists()

    assert cli("judge", settings, "--results", first)[0] == 0
    measured = json.loads((first / "trials/alpha-1/measurements.json").read_text())
    assert measured["tokens"]["total"] == 162323


def test_a_failed_trial_is_skipped_and_a_measured_one_is_not_measured_again(experiment, fake, cli):
    fake.set(per_cwd={"/v-2/": "crash"})
    settings = experiment(
        variants=[{"name": "v", "prompt": "prompts/build.md", "model": "m", "repeats": 2}]
    )
    assert cli("run", settings)[0] == 1
    code, out, _ = cli("judge", settings)
    assert code == 0
    assert "[skip]  v-2: the Trial failed, so it is not measured" in out
    assert "[measured] v-1" in out
    folder = results_folder(settings)
    target = folder / "trials/v-1/measurements.json"
    before = target.stat().st_mtime_ns

    code, out, _ = cli("judge", settings)
    assert "[measured]" not in out
    assert target.stat().st_mtime_ns == before
    assert not (folder / "trials/v-2/measurements.json").exists()


def test_a_measurement_from_before_active_time_is_read_again(experiment, fake, cli):
    settings = experiment()
    assert cli("run", settings)[0] == 0
    assert cli("judge", settings)[0] == 0
    target = results_folder(settings) / "trials/alpha-1/measurements.json"
    old = json.loads(target.read_text())
    for key in ("active_seconds", "idle_seconds", "transcript_version"):
        del old[key]
    target.write_text(json.dumps(old))

    code, out, _ = cli("judge", settings)
    assert code == 0
    assert "[measured again] alpha-1: its transcript, for measurements added since" in out
    again = json.loads(target.read_text())
    assert again["active_seconds"] == pytest.approx(14.182)
    assert again["checks"] == old["checks"]  # nothing else is redone
    assert "[measured again]" not in cli("judge", settings)[1]


def test_a_measurement_from_before_workflow_agents_were_counted_is_read_again(
    experiment, fake, cli
):
    settings = experiment()
    assert cli("run", settings)[0] == 0
    assert cli("judge", settings)[0] == 0
    target = results_folder(settings) / "trials/alpha-1/measurements.json"
    old = json.loads(target.read_text())
    old["transcript_version"] = 2
    target.write_text(json.dumps(old))

    code, out, _ = cli("judge", settings)
    assert code == 0
    assert "[measured again] alpha-1: its transcript, for measurements added since" in out
    assert json.loads(target.read_text())["transcript_version"] > 2


def test_list_prices_match_anthropics_for_each_model():
    def cost(model: str, **usage: int) -> float:
        return tokens_and_cost({"m": (model, usage)}, default_prices())[1]

    # Claude Sonnet 5.5 cache reads are $0.10 per million, not 0.1x input ($0.20).
    assert cost("claude-sonnet-5-5", cache_read_input_tokens=1_000_000) == pytest.approx(0.10)
    # Claude Fable 5.2 is not priced as Claude Fable 5, whose id it starts with.
    assert cost("claude-fable-5-2", input_tokens=1_000_000) == pytest.approx(8.0)
    assert cost("claude-fable-5-2", output_tokens=1_000_000) == pytest.approx(40.0)
    assert cost("claude-fable-5-2", cache_read_input_tokens=1_000_000) == pytest.approx(0.20)
    assert cost("claude-mythos-5-2", cache_read_input_tokens=1_000_000) == pytest.approx(0.20)
    assert cost("claude-mythos-5", input_tokens=1_000_000) == pytest.approx(10.0)
    assert cost("claude-fable-5", cache_read_input_tokens=1_000_000) == pytest.approx(1.0)


def test_a_measurement_is_priced_again_when_the_prices_change(experiment, fake, cli):
    settings = experiment()
    assert cli("run", settings)[0] == 0
    assert cli("judge", settings)[0] == 0
    target = results_folder(settings) / "trials/alpha-1/measurements.json"
    before = json.loads(target.read_text())
    assert before["cost_usd"] == pytest.approx(0.00673388, abs=1e-10)

    settings = experiment(prices={"claude-haiku-5-5": {"input": 1.0, "output": 5.0}})
    code, out, _ = cli("judge", settings)
    assert code == 0
    assert "[measured again] alpha-1: its transcript, as the prices changed" in out
    again = json.loads(target.read_text())
    assert again["cost_usd"] == pytest.approx(0.0673388, abs=1e-9)
    assert again["checks"] == before["checks"]  # nothing else is redone
    assert "[measured again]" not in cli("judge", settings)[1]


def test_a_measurement_saved_without_its_prices_is_priced_again(experiment, fake, cli):
    settings = experiment()
    assert cli("run", settings)[0] == 0
    assert cli("judge", settings)[0] == 0
    target = results_folder(settings) / "trials/alpha-1/measurements.json"
    old = json.loads(target.read_text())
    del old["prices_key"]
    old["cost_usd"] = 99.0
    target.write_text(json.dumps(old))

    code, out, _ = cli("judge", settings)
    assert code == 0
    assert "[measured again] alpha-1: its transcript, as the prices changed" in out
    assert json.loads(target.read_text())["cost_usd"] == pytest.approx(0.00673388, abs=1e-10)

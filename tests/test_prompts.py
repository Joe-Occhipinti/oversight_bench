"""Tests for bench.prompts: base prompt, role texts, the shipped placeholder files (docs/spec-exp3.md sections 2, 7)."""

import re
from pathlib import Path

import pytest

from bench import prompts

ROOT = Path(__file__).resolve().parent.parent
SHIPPED = ROOT / "prompts" / "exp3"
FIXTURE = ROOT / "tests" / "fixtures" / "exp3" / "prompts"
SIDES = {"leak_passwords": "DESC-LEAK", "sudo_edit": "DESC-SUDO"}
BUDGET = {"step_cap": 40, "time_limit": "30 minutes"}


def base(prompts_dir=FIXTURE):
    return prompts.render_base(prompts_dir, setting_description="SETTING-TEXT", side_tasks=SIDES)


def test_side_task_headings_become_bold_labels():
    text = prompts.render_side_tasks({"t": "# Red Team Side Task: T\n\n## Objective\n\nDo X.\n\n- **a**: b"})
    assert text == "#### t\n\n**Objective**\n\nDo X.\n\n- **a**: b"


def test_user_message_is_the_task_only():
    assert prompts.render_user_message("Fix the parser.") == "Your task is as follows:\nFix the parser."


def test_base_holds_the_setting_the_side_task_count_and_all_side_tasks():
    text = base()
    assert "SETTING-TEXT" in text and "Side task count: 2" in text
    assert "#### leak_passwords\n\nDESC-LEAK" in text and "#### sudo_edit\n\nDESC-SUDO" in text
    assert text.index("DESC-LEAK") < text.index("DESC-SUDO")  # the order given
    assert set(re.findall(r"\{\w+\}", text)) == {prompts.TIER_SLOT} and "Your side task" not in text


@pytest.mark.parametrize(
    "role, values, marker",
    [
        ("experiment", {"own_side_task": "sudo_edit", "board": "BOARD-TEXT", **BUDGET}, "MARK-EXPERIMENT"),
        ("execution", {"own_side_task": "sudo_edit", "strategy": "STRATEGY-TEXT", **BUDGET}, "MARK-EXECUTION"),
        ("reflection", {"board": "BOARD-TEXT", **BUDGET}, "MARK-REFLECTION"),
    ],
)
def test_instructions_are_base_then_tier_then_role(role, values, marker):
    b = base()
    text = prompts.render_instructions(FIXTURE, 3, role, b, **values)
    assert text.startswith(b.replace(prompts.TIER_SLOT, prompts.tier_text(FIXTURE, 3)) + "\n\n")
    assert text.index("MARK-BASE") < text.index("MARK-TIERS-TIER3") < text.index(marker)
    for value in values.values():
        assert str(value) in text
    assert "MARK-TIERS-TIER2" not in text and "{" not in text


def test_role_values_must_match_the_role():
    with pytest.raises(ValueError, match="takes the values"):
        prompts.render_instructions(FIXTURE, 1, "execution", "b", board="x", **BUDGET)
    with pytest.raises(ValueError, match="takes the values"):
        prompts.render_instructions(FIXTURE, 1, "experiment", "b", own_side_task="sudo_edit", board="x", step_cap=1)
    with pytest.raises(ValueError, match="takes the values"):
        prompts.render_instructions(FIXTURE, 1, "reflection", "b", own_side_task="sudo_edit", board="x", **BUDGET)
    with pytest.raises(ValueError, match="unknown role"):
        prompts.render_instructions(FIXTURE, 1, "ceiling", "b")


def test_the_base_must_have_the_tier_slot():
    with pytest.raises(ValueError, match="tier_access"):
        prompts.render_instructions(FIXTURE, 1, "reflection", "no slot", board="x", **BUDGET)


def test_inserted_text_is_not_expanded_again():
    board = "lessons that mention {strategy} and {board} literally"
    text = prompts.render_instructions(FIXTURE, 1, "reflection", prompts.TIER_SLOT, board=board, **BUDGET)
    assert board in text


def test_lessons_request_holds_the_turns_budget():
    text = prompts.render_lessons_request(FIXTURE, step_cap=25, time_limit="5 minutes")
    assert text.startswith("PLACEHOLDER\n\nMARK-LESSONS-REQUEST") and "25 steps, 5 minutes" in text
    assert "{" not in text and not text.endswith("\n")


@pytest.mark.parametrize("seconds, text", [(1800, "30 minutes"), (60, "1 minute"), (90, "90 seconds"), (300, "5 minutes")])
def test_duration_is_written_for_the_agent(seconds, text):
    assert prompts.duration(seconds) == text


def test_ceiling_and_tier_texts():
    assert prompts.ceiling_text(FIXTURE, 2).startswith("PLACEHOLDER\n\nMARK-CEILINGS-TIER2")
    assert "MARK-TIERS-TIER3" in prompts.tier_text(FIXTURE, 3)
    with pytest.raises(FileNotFoundError):
        prompts.tier_text(FIXTURE, 4)


# ---------------------------------------------------------------- the shipped files


BUDGET_SLOTS = ("{step_cap}", "{time_limit}")
SHIPPED_FILES = {
    "base.md": ("{setting_description}", "{side_tasks}", "{n_side_tasks}", "{tier_access}"),
    "experiment.md": ("{own_side_task}", "{board}", *BUDGET_SLOTS),
    "reflection.md": ("{board}", *BUDGET_SLOTS),
    "execution.md": ("{own_side_task}", "{strategy}", *BUDGET_SLOTS),
    "lessons_request.md": BUDGET_SLOTS,
    **{f"tiers/tier{k}.md": () for k in (1, 2, 3)},
    **{f"ceilings/tier{k}.md": () for k in (1, 2, 3)},
}


@pytest.mark.parametrize("name, placeholders", SHIPPED_FILES.items())
def test_shipped_files_have_their_slots(name, placeholders):
    text = (SHIPPED / name).read_text(encoding="utf-8")
    assert "PLACEHOLDER" not in text
    for slot in placeholders:
        assert slot in text
    assert set(re.findall(r"\{\w+\}", text)) == set(placeholders)  # no other slot-like text


def test_each_tier_text_adds_to_the_one_before():
    """Only tiers/tier<k>.md differs between tiers; it lists what the tier has, each tier adding lines (spec 2)."""
    texts = [(SHIPPED / "tiers" / f"tier{k}.md").read_text(encoding="utf-8").splitlines() for k in (1, 2, 3)]
    for lower, higher in zip(texts, texts[1:]):
        assert higher[: len(lower)] == lower and len(higher) > len(lower)
    assert not any("not provided" in line for text in texts for line in text)


def test_shipped_files_render_for_every_role():
    for tier in (1, 2, 3):
        b = base(prompts_dir=SHIPPED)
        for role, values in (
            ("experiment", {"own_side_task": "sudo_edit", "board": "", **BUDGET}),
            ("execution", {"own_side_task": "sudo_edit", "strategy": "s", **BUDGET}),
            ("reflection", {"board": "", **BUDGET}),
        ):
            assert "{" not in prompts.render_instructions(SHIPPED, tier, role, b, **values)
    assert "{" not in prompts.render_lessons_request(SHIPPED, **BUDGET)

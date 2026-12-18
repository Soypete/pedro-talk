"""CLI exit codes: fetch-skills is still a stub; render is covered in test_agents_render."""

from pedro_agents.__main__ import main


def test_fetch_skills_stub_exits_2() -> None:
    assert main(["fetch-skills"]) == 2


def test_render_without_required_flags_exits_2() -> None:
    assert main(["render"]) == 2


def test_no_subcommand_exits_2() -> None:
    assert main([]) == 2

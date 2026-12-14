import importlib.util
from pathlib import Path

import pytest

SCRIPT = Path(__file__).parent.parent / "tools" / "commit_msg.py"
_spec = importlib.util.spec_from_file_location("commit_msg", SCRIPT)
assert _spec is not None and _spec.loader is not None
commit_msg = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(commit_msg)

GIT_TEMPLATE = "\n# Please enter the commit message for your changes.\n# On branch x\n"


@pytest.mark.parametrize(
    "message",
    [
        "feat: add weather map\n",
        "fix(observability): wrap long URL\n",
        "refactor!: drop the old driver\n",
        "chore: bump\n" + GIT_TEMPLATE,
        "docs: x\n# ------------------------ >8 ------------------------\n+added line\n-removed\n",
        "Merge branch 'main' into feat/x\n\nbody is fine here\n",
        "fixup! feat: add weather map\n",
        f"feat: {'x' * 94}\n",
    ],
)
def test_accepted(message):
    assert commit_msg.problems(message) == []


@pytest.mark.parametrize(
    ("message", "problem"),
    [
        ("add weather map\n", "Conventional Commits"),
        ("feature: add weather map\n", "Conventional Commits"),
        ("feat(Obs): add\n", "Conventional Commits"),
        ("feat:missing space\n", "Conventional Commits"),
        (f"feat: {'x' * 95}\n", "101 characters"),
        ("feat: add\n\nwith a body\n", "single line"),
        ("feat: add\n\nco-authored-by: someone <a@b>\n", "Co-Authored-By"),
        (GIT_TEMPLATE, "empty"),
    ],
)
def test_rejected(message, problem):
    assert any(problem in p for p in commit_msg.problems(message))


def test_main_reads_the_message_file(tmp_path, capsys):
    path = tmp_path / "COMMIT_EDITMSG"
    path.write_text("nope\n")
    assert commit_msg.main(["commit_msg.py", str(path)]) == 1
    assert "Conventional Commits" in capsys.readouterr().err
    path.write_text("test: ok\n")
    assert commit_msg.main(["commit_msg.py", str(path)]) == 0

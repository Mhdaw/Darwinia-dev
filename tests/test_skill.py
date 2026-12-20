from pathlib import Path

import yaml


def test_orchestrator_frontmatter_and_dispatch_protocol():
    root = Path(__file__).resolve().parents[1]
    assert not (root / "skill.md").exists()
    text = (root / "skills/darwinia/SKILL.md").read_text(encoding="utf-8")
    assert text.startswith("---\nname: darwinia\ndescription: ")
    header, body = text[4:].split("\n---\n", 1)
    assert yaml.safe_load(header) == {
        "name": "darwinia",
        "description": "Harness-agnostic evolutionary algorithmic discovery orchestrator. "
                       "Use whenever running, managing, or bootstrapping a Darwinia evolutionary "
                       "optimization project across verifiable, quantifiable tasks.",
    }
    instructions = body.split("### Step 3:", 1)[1].split("### Step 5:", 1)[0]
    assert "--type task_dispatched --island <island> --role orchestrator --agent main" in instructions
    assert "--type task_withdrawn --island <island> --role orchestrator --agent <aborted_agent>" in instructions

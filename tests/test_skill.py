import json
import re
from pathlib import Path

import yaml

from darwinia import Workspace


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


def test_documented_evaluator_contract_works(tmp_path):
    root = Path(__file__).resolve().parents[1]
    contract = (root / "skills/darwinia/SKILL.md").read_text(encoding="utf-8").split("### Evaluator Contract", 1)[1]
    config, result = (re.search(f"```{kind}\n(.*?)```", contract, re.DOTALL)[1] for kind in ("yaml", "json"))
    (tmp_path / "darwinia.yaml").write_text(config)
    (tmp_path / "eval.py").write_text(
        f"import json, sys\nresult = json.loads({result!r})\n"
        "assert sys.argv[1] == '--candidate' and sys.argv[3] == '--stage'\n"
        "print(json.dumps(result | {'stage': sys.argv[4]}))\n")
    (tmp_path / "solver.py").write_text("answer = 42")
    submitted = Workspace.init(tmp_path).submit("solver.py")
    assert submitted["valid"] and submitted["stage_reached"] == "full", submitted["failure_reason"]
    assert submitted["metrics"] == json.loads(result)["metrics"]

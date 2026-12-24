"""The configuration is written once, completely, and stays under the user's control."""
import os
from pathlib import Path

import pytest

from darwinia import EvaluatorTamperedError
from darwinia.config import load_config, lock_config, sha256_file

project_yaml = """# Tour length experiment
project_name: fixture   # shown on the dashboard
eval_sha256: null  # filled in by darwinia init
objectives:
  - {name: cost, direction: minimize, primary: true}  # total length
stagnation_window: 3
"""


@pytest.fixture
def root(tmp_path):
    (tmp_path / "eval.py").write_text("pass")
    (tmp_path / "darwinia.yaml").write_text(project_yaml)
    return tmp_path


@pytest.mark.parametrize("line", ["eval_sha256: null", "eval_sha256:", None])
def test_initialization_keeps_comments_and_layout(root, line):
    text = project_yaml
    entry = f"eval_sha256: {sha256_file(root / 'eval.py')}"
    if line is None:
        text = text.replace("eval_sha256: null  # filled in by darwinia init\n", "")
        expected = text + entry + "\n"
    else:
        text = text.replace("eval_sha256: null", line)
        expected = None
    (root / "darwinia.yaml").write_text(text)
    config = lock_config(root)
    written = (root / "darwinia.yaml").read_text()
    assert entry in written and config == load_config(root) == lock_config(root)
    assert "# Tour length experiment" in written and "# total length" in written
    if expected is None:
        assert "# filled in by darwinia init" in written
        assert len(written.splitlines()) == len(text.splitlines())
    else:
        assert written == expected


def test_flow_style_configuration_is_rewritten(root):
    (root / "darwinia.yaml").write_text(
        "{project_name: fixture, objectives: [{name: cost, direction: minimize, primary: true}]}")
    config = lock_config(root)
    assert config.eval_sha256 and load_config(root) == config


def test_git_may_restore_the_file_from_before_initialization(root):
    config = lock_config(root)
    (root / "darwinia.yaml").write_text(project_yaml)
    assert load_config(root) == lock_config(root) == config


@pytest.mark.parametrize("before,after", [
    ("stagnation_window: 3", "stagnation_window: 4"),
    ("minimize", "maximize"),
    ("project_name: fixture", "project_name: other"),
    ("stagnation_window: 3", "stagnation_window: 3\nstage_timeouts_s: {smoke: 1, proxy: 1, full: 1}"),
    ("stagnation_window: 3", "stagnation_window: 3\neval_script: other.py"),
])
def test_every_setting_is_locked(root, before, after):
    lock_config(root)
    path = root / "darwinia.yaml"
    (root / "other.py").write_text("pass")
    path.write_text(path.read_text().replace(before, after))
    for check in (load_config, lock_config):
        with pytest.raises(EvaluatorTamperedError, match="differs"):
            check(root)


@pytest.mark.parametrize("setting,error,message", [
    ("eval_script: missing.py", FileNotFoundError, "Evaluator not found"),
    ("eval_script: ../outside.py", ValueError, "inside the project"),
    ("max_broker_workers: 4", ValueError, "must be 1"),
    ("unknown_setting: 1", ValueError, "unknown_setting"),
    (f"eval_sha256: {'a' * 64}", EvaluatorTamperedError, "delete that line and run darwinia init"),
])
def test_rejected_project_is_left_untouched(root, setting, error, message):
    text = project_yaml.replace("eval_sha256: null", "# No digest yet") + setting + "\n"
    (root / "darwinia.yaml").write_text(text)
    (root.parent / "outside.py").write_text("pass")
    with pytest.raises(error, match=message):
        lock_config(root)
    assert (root / "darwinia.yaml").read_text() == text
    assert sorted(p.name for p in root.iterdir()) == ["darwinia.yaml", "eval.py"]


def test_failed_write_keeps_the_previous_file(root, monkeypatch):
    def full_disk(descriptor):
        raise OSError("No space left on device")

    with monkeypatch.context() as patch:
        patch.setattr(os, "fsync", full_disk)
        with pytest.raises(OSError, match="No space"):
            lock_config(root)
    assert (root / "darwinia.yaml").read_text() == project_yaml
    assert not [p for p in Path(root).rglob("*") if p.suffix == ".tmp"]
    assert lock_config(root).eval_sha256

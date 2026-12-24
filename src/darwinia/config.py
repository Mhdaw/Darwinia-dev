"""Initialize a project once. Later invocations verify the original configuration."""
import hashlib
import os
import re
import shutil
from pathlib import Path

import yaml
from filelock import FileLock

from .models import ProjectConfig


class EvaluatorTamperedError(RuntimeError):
    """The evaluator or its locked configuration changed."""


def sha256_file(path: Path) -> str:
    with path.open("rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest()


def _replace(path: Path, text: str) -> None:
    """Swap in the complete content, so that a failed write leaves the previous file intact."""
    path = path.resolve()
    draft = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        with draft.open("w", encoding="utf-8") as file:
            file.write(text)
            file.flush()
            os.fsync(file.fileno())
        if path.exists():
            shutil.copymode(path, draft)
        draft.replace(path)
    finally:
        draft.unlink(missing_ok=True)


def load_config(root: Path) -> ProjectConfig:
    path = root / "darwinia.yaml"
    try:
        config = ProjectConfig.model_validate(yaml.safe_load(path.read_text(encoding="utf-8")))
    except yaml.YAMLError as exc:
        raise ValueError(f"Invalid YAML in {path}") from exc
    lock = root / ".darwinia" / "config.lock.json"
    if lock.exists():
        locked = ProjectConfig.model_validate_json(lock.read_bytes())
        if config.eval_sha256 is None:
            # Git can restore the YAML from before initialization. The lock still holds the digest.
            config = config.model_copy(update={"eval_sha256": locked.eval_sha256})
        if config != locked:
            raise EvaluatorTamperedError("darwinia.yaml differs from the initialized project")
    return config


def _with_digest(text: str, config: ProjectConfig) -> str:
    """Record the evaluator digest and leave the user's comments and layout alone."""
    entry = f"eval_sha256: {config.eval_sha256}"
    text, found = re.subn(r"(?m)^eval_sha256:[^\n#]*?(?=[ \t]*(#|$))", entry, text)
    if not found:
        text = f"{text.rstrip()}\n{entry}\n"
    try:
        if ProjectConfig.model_validate(yaml.safe_load(text)) == config:
            return text
    except (yaml.YAMLError, ValueError):
        pass  # Flow-style documents cannot take another line.
    return yaml.safe_dump(config.model_dump(), sort_keys=False)


def save_config(root: Path, config: ProjectConfig) -> None:
    if (root / ".darwinia" / "config.lock.json").exists():
        raise EvaluatorTamperedError("Project configuration is locked")
    path = root / "darwinia.yaml"
    current = path.read_text(encoding="utf-8") if path.exists() else ""
    _replace(path, _with_digest(current, config))


def verify_evaluator(root: Path, config: ProjectConfig) -> Path:
    path = (root / config.eval_script).resolve()
    if not path.is_relative_to(root.resolve()) or not path.is_file():
        raise EvaluatorTamperedError("Evaluator is missing or outside the project")
    if not config.eval_sha256 or sha256_file(path) != config.eval_sha256:
        raise EvaluatorTamperedError(
            f"Evaluator SHA-256 mismatch. Restore the {config.eval_script} that this workspace was initialized "
            "with. A new version needs a new workspace.")
    return path


def check_inputs(root: Path, config: ProjectConfig) -> Path:
    """Reject an incomplete project before initialization writes anything."""
    root = Path(root).resolve()
    path = (root / config.eval_script).resolve()
    if not path.is_relative_to(root):
        raise ValueError("Evaluator must be inside the project")
    if not path.is_file():
        raise FileNotFoundError(f"Evaluator not found: {path}")
    if config.max_broker_workers != 1:
        raise ValueError("max_broker_workers must be 1. Darwinia runs one evaluator at a time.")
    if config.eval_sha256 and sha256_file(path) != config.eval_sha256:
        raise EvaluatorTamperedError(
            "Evaluator SHA-256 mismatch. The eval_sha256 line in darwinia.yaml belongs to another "
            f"{config.eval_script}. To lock the current one, delete that line and run darwinia init again.")
    return path


def lock_config(root: Path) -> ProjectConfig:
    root = Path(root).resolve()
    state = root / ".darwinia"
    lock = state / "config.lock.json"
    if not lock.exists():
        check_inputs(root, load_config(root))
    state.mkdir(exist_ok=True)
    with FileLock(str(state / "init.lock")):
        config = load_config(root)
        if not config.eval_sha256:
            config = config.model_copy(update={"eval_sha256": sha256_file(check_inputs(root, config))})
            verify_evaluator(root, config)
            save_config(root, config)
        verify_evaluator(root, config)
        if not lock.exists():
            _replace(lock, config.model_dump_json(indent=2))
        return config

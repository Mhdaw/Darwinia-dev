"""Initialize a project once. Later invocations verify the original configuration."""
import hashlib
from pathlib import Path

import yaml
from filelock import FileLock

from .models import ProjectConfig


class EvaluatorTamperedError(RuntimeError):
    """The evaluator or its locked configuration changed."""


def sha256_file(path: Path) -> str:
    with path.open("rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest()


def load_config(root: Path) -> ProjectConfig:
    path = root / "darwinia.yaml"
    try:
        config = ProjectConfig.model_validate(yaml.safe_load(path.read_text(encoding="utf-8")))
    except yaml.YAMLError as exc:
        raise ValueError(f"Invalid YAML in {path}") from exc
    lock = root / ".darwinia" / "config.lock.json"
    if lock.exists() and ProjectConfig.model_validate_json(lock.read_bytes()) != config:
        raise EvaluatorTamperedError("darwinia.yaml differs from the initialized project")
    return config


def save_config(root: Path, config: ProjectConfig) -> None:
    if (root / ".darwinia" / "config.lock.json").exists():
        raise EvaluatorTamperedError("Project configuration is locked")
    path = root / "darwinia.yaml"
    path.write_text(yaml.safe_dump(config.model_dump(), sort_keys=False), encoding="utf-8")


def verify_evaluator(root: Path, config: ProjectConfig) -> Path:
    path = (root / config.eval_script).resolve()
    if not path.is_relative_to(root.resolve()) or not path.is_file():
        raise EvaluatorTamperedError("Evaluator is missing or outside the project")
    if not config.eval_sha256 or sha256_file(path) != config.eval_sha256:
        raise EvaluatorTamperedError("Evaluator SHA-256 mismatch")
    return path


def lock_config(root: Path) -> ProjectConfig:
    root = Path(root).resolve()
    state = root / ".darwinia"
    state.mkdir(exist_ok=True)
    with FileLock(str(state / "init.lock")):
        config = load_config(root)
        lock = state / "config.lock.json"
        if not config.eval_sha256:
            path = (root / config.eval_script).resolve()
            if not path.is_relative_to(root):
                raise ValueError("Evaluator must be inside the project")
            config = config.model_copy(update={"eval_sha256": sha256_file(path)})
            verify_evaluator(root, config)
            save_config(root, config)
        verify_evaluator(root, config)
        if not lock.exists():
            with lock.open("x", encoding="utf-8") as file:
                file.write(config.model_dump_json(indent=2))
        return config

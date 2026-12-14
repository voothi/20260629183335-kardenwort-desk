"""Session-scoped AST parse cache and structured diagnostic helpers for static fitness tests."""
from __future__ import annotations

import ast
from pathlib import Path

import pytest


REPO_ROOT = Path(__file__).resolve().parents[2]
EXTRA_DESK_MODULES = ("text_tokenizer.py", "b64util.py", "http_server.py")


def format_violation(rule: str, because: str, fix: str) -> str:
    """Return a self-healing RULE / BECAUSE / FIX assertion diagnostic."""
    return f"\nRULE: {rule}\nBECAUSE: {because}\nFIX: {fix}"


class AstParseCache:
    """Session-scoped cache ensuring each Python source file is parsed at most once."""

    def __init__(self, repo_root: Path) -> None:
        self.repo_root = repo_root.resolve()
        self._sources: dict[Path, str] = {}
        self._trees: dict[Path, ast.Module] = {}
        self._parse_counts: dict[Path, int] = {}

    def source(self, path: Path) -> str:
        resolved = path.resolve()
        if resolved not in self._sources:
            self._sources[resolved] = resolved.read_text(encoding="utf-8-sig")
        return self._sources[resolved]

    def parse(self, path: Path) -> ast.Module:
        resolved = path.resolve()
        if resolved not in self._trees:
            self._trees[resolved] = ast.parse(self.source(resolved), filename=str(resolved))
            self._parse_counts[resolved] = self._parse_counts.get(resolved, 0) + 1
        return self._trees[resolved]

    def parse_count(self, path: Path) -> int:
        return self._parse_counts.get(path.resolve(), 0)

    def desk_module_paths(self) -> tuple[Path, ...]:
        primary = sorted(self.repo_root.glob("kardenwort_*.py"))
        extras = [self.repo_root / name for name in EXTRA_DESK_MODULES]
        return tuple(primary + extras)


@pytest.fixture(scope="session")
def repo_root() -> Path:
    return REPO_ROOT


@pytest.fixture(scope="session")
def ast_cache() -> AstParseCache:
    return AstParseCache(REPO_ROOT)

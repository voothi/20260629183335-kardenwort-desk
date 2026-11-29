"""Diagnostic core stays pure and new provider shell branches stay bounded."""
import ast
from pathlib import Path

from tests.test_intent_architecture import complexity, functions
from tests.test_preference_architecture import imports


def test_diagnostics_are_pure_and_bounded():
    root = Path(__file__).resolve().parents[1]
    tree = ast.parse((root / 'kardenwort_provider_diagnostics.py').read_text(encoding='utf-8'))
    assert imports(tree) == {'re'}
    assert all(complexity(node) <= 7 for node in functions(tree))
    calls = {node.func.id for node in ast.walk(tree) if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)}
    assert not calls.intersection({'open', 'exec', 'eval', '__import__', 'print'})


def test_new_provider_shell_has_bounded_complexity():
    root = Path(__file__).resolve().parents[1]
    names = {
        'kardenwort_desk.py': {'query_intellifiller_server', '_dispatch_intellifiller_request'},
        'kardenwort_controller.py': {'_reword_failure', '_reword_secrets', '_reword_sources', '_reword_skip', '_reword_has_lemmas'},
    }
    for filename, required in names.items():
        tree = ast.parse((root / filename).read_text(encoding='utf-8'))
        measured = {node.name: complexity(node) for node in functions(tree)
                    if node.name in required or node.name.startswith('_intellifiller_') or node.name == '_legacy_intellifiller_error'}
        assert required <= measured.keys()
        assert max(measured.values()) <= 7, measured

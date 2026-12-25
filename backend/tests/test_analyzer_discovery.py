"""Regression tests for fault-tolerant analyzer discovery."""

import logging

import pytest

from app.analyzers.registry import AnalyzerRegistry


def _plugin(name: str, metadata: str = "", decorated: bool = False) -> str:
    decorator = "@register_analyzer\n" if decorated else ""
    return (
        "from app.analyzers.base import AnalyzerResult, BaseAnalyzer\n"
        "from app.analyzers.registry import register_analyzer\n"
        f"{decorator}"
        "class TestAnalyzer(BaseAnalyzer):\n"
        f"    name = {name!r}\n"
        "    label = 'Test analyzer'\n"
        "    supported_mimes = frozenset({'image/png'})\n"
        f"    {metadata}\n"
        "    def run(self, ctx):\n"
        "        return AnalyzerResult(status='nothing', summary='ok')\n"
    )


def _package(tmp_path, monkeypatch, name, modules):
    directory = tmp_path / name
    directory.mkdir()
    (directory / "__init__.py").write_text("", encoding="utf-8")

    for filename, source in modules.items():
        (directory / filename).write_text(source, encoding="utf-8")

    monkeypatch.syspath_prepend(str(tmp_path))
    return name


def test_discovery_continues_after_failed_import(tmp_path, monkeypatch, caplog):
    package = _package(
        tmp_path,
        monkeypatch,
        "broken_discovery_plugins",
        {
            "a_broken.py": "raise RuntimeError('broken plugin')",
            "z_working.py": _plugin("working"),
        },
    )

    with caplog.at_level(logging.WARNING):
        registry = AnalyzerRegistry.discover(package)

    assert [analyzer.name for analyzer in registry.all()] == ["working"]
    assert f"{package}.a_broken" in caplog.text
    assert "RuntimeError" in caplog.text


def test_discovery_preserves_duplicate_name_errors(tmp_path, monkeypatch):
    package = _package(
        tmp_path,
        monkeypatch,
        "duplicate_discovery_plugins",
        {
            "first.py": _plugin("duplicate"),
            "second.py": _plugin("duplicate"),
        },
    )

    with pytest.raises(ValueError, match="Duplicate analyzer name"):
        AnalyzerRegistry.discover(package)


@pytest.mark.parametrize("decorated", [False, True])
def test_discovery_preserves_metadata_validation(
    tmp_path, monkeypatch, decorated
):
    package = _package(
        tmp_path,
        monkeypatch,
        f"invalid_metadata_plugins_{decorated}",
        {"invalid.py": _plugin("invalid", "label = ''", decorated)},
    )

    with pytest.raises(ValueError, match="label"):
        AnalyzerRegistry.discover(package)

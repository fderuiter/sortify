import sys

import pytest

from scripts.validate_architecture import main


@pytest.fixture(scope="module")
def parsed_app_files():
    from scripts.validate_architecture import _collect_parsed_app_files

    return _collect_parsed_app_files("smart_autosorter")


@pytest.mark.slow
def test_validate_architecture_full_scan_pass(monkeypatch):
    monkeypatch.setattr(sys, "argv", ["validate_architecture.py"])
    with pytest.raises(SystemExit) as exc_info:
        main()
    assert exc_info.value.code == 0


def test_validate_architecture_incremental_pass(monkeypatch):
    monkeypatch.setattr(
        sys, "argv", ["validate_architecture.py", "smart_autosorter/core/crypto.py"]
    )
    with pytest.raises(SystemExit) as exc_info:
        main()
    assert exc_info.value.code == 0


def test_validate_architecture_incremental_irrelevant_file(monkeypatch):
    monkeypatch.setattr(
        sys, "argv", ["validate_architecture.py", "README.md", "tests/test_foo.py"]
    )
    with pytest.raises(SystemExit) as exc_info:
        main()
    assert exc_info.value.code == 0


def _run_duplication_check(
    errors: list[str],
    target_files: set[str] | None = None,
) -> None:
    from scripts.validate_architecture import (
        _CHECK_HASH_INDEX_ONLY,
        ArchitectureASTVisitor,
        _collect_parsed_app_files,
        _report_duplicate_function_hashes,
    )

    function_hashes: dict[str, list[tuple[str, int, str]]] = {}
    for filepath, tree in _collect_parsed_app_files("smart_autosorter"):
        if target_files is None or filepath in target_files:
            ArchitectureASTVisitor(
                filepath, errors, function_hashes=function_hashes
            ).visit(tree)
        else:
            ArchitectureASTVisitor(
                filepath,
                [],
                function_hashes=function_hashes,
                checks=_CHECK_HASH_INDEX_ONLY,
            ).visit(tree)
    _report_duplicate_function_hashes(
        errors, function_hashes, target_files=target_files
    )


def test_validate_architecture_incremental_duplication_order_independent(
    monkeypatch, tmp_path
):
    monkeypatch.chdir(tmp_path)
    core_dir = tmp_path / "smart_autosorter" / "core"
    core_dir.mkdir(parents=True, exist_ok=True)

    # File A and File B have identical functions
    file_a = core_dir / "zz_dup_a.py"
    file_b = core_dir / "zz_dup_b.py"
    fn_code = "def helper_x(val: int) -> int:\n    a = val + 1\n    b = a * 2\n    return b + 3\n"
    file_a.write_text(fn_code, encoding="utf-8")
    file_b.write_text(fn_code, encoding="utf-8")

    path_a = "smart_autosorter/core/zz_dup_a.py"
    path_b = "smart_autosorter/core/zz_dup_b.py"

    # Test incremental target on File A
    errors_a: list[str] = []
    _run_duplication_check(errors_a, target_files={path_a})
    assert any(
        "Duplicate function body found" in err and path_a in err for err in errors_a
    )

    # Test incremental target on File B
    errors_b: list[str] = []
    _run_duplication_check(errors_b, target_files={path_b})
    assert any(
        "Duplicate function body found" in err and path_b in err for err in errors_b
    )


def test_validate_architecture_same_file_ui_duplicate_methods_fail(
    monkeypatch, tmp_path
):
    monkeypatch.chdir(tmp_path)
    modals_dir = tmp_path / "smart_autosorter" / "ui" / "modals"
    modals_dir.mkdir(parents=True, exist_ok=True)

    modal_file = modals_dir / "dup_modal.py"
    modal_file.write_text(
        "class FirstModal:\n"
        "    def action_cancel(self) -> None:\n"
        '        """Cancel first modal."""\n'
        "        self.action_close()\n\n"
        "class SecondModal:\n"
        "    def action_cancel(self) -> None:\n"
        '        """Cancel second modal."""\n'
        "        self.action_close()\n",
        encoding="utf-8",
    )
    rel_path = "smart_autosorter/ui/modals/dup_modal.py"

    full_errors: list[str] = []
    _run_duplication_check(full_errors)
    assert any(
        "Duplicate function body found for 'action_cancel'" in err and rel_path in err
        for err in full_errors
    )

    inc_errors: list[str] = []
    _run_duplication_check(inc_errors, target_files={rel_path})
    assert any(
        "Duplicate function body found for 'action_cancel'" in err and rel_path in err
        for err in inc_errors
    )


def test_validate_architecture_allows_docstring_stubs_and_overloads(
    monkeypatch, tmp_path
):
    monkeypatch.chdir(tmp_path)
    app_dir = tmp_path / "app"
    app_dir.mkdir(parents=True, exist_ok=True)

    (app_dir / "stream_stubs.py").write_text(
        "from typing import overload\n\n"
        "class NullA:\n"
        "    def isatty(self) -> bool:\n"
        '        """Return False for null stream."""\n'
        "        return False\n\n"
        "class NullB:\n"
        "    def isatty(self) -> bool:\n"
        '        """Return False for null stream."""\n'
        "        return False\n\n"
        "@overload\n"
        "def query(sel: str) -> int: ...\n"
        "@overload\n"
        "def query(sel: bytes) -> str: ...\n"
        "def query(sel: object) -> object:\n"
        "    return sel\n",
        encoding="utf-8",
    )

    errors: list[str] = []
    _run_duplication_check(errors)
    assert errors == []


def test_validate_architecture_flags_duplicate_multi_stmt_nested_closures(
    monkeypatch, tmp_path
):
    monkeypatch.chdir(tmp_path)
    core_dir = tmp_path / "smart_autosorter" / "core"
    core_dir.mkdir(parents=True, exist_ok=True)

    closure_body = (
        "        total = 0\n"
        "        for item in items:\n"
        "            total += item * 2\n"
        "        scaled = total + 1\n"
        "        return scaled\n"
    )
    (core_dir / "closure_a.py").write_text(
        f"def outer_a(items):\n    def _flush_a():\n{closure_body}    return _flush_a()\n",
        encoding="utf-8",
    )
    (core_dir / "closure_b.py").write_text(
        f"def outer_b(items):\n    def _flush_b():\n{closure_body}    return _flush_b()\n",
        encoding="utf-8",
    )

    full_errors: list[str] = []
    _run_duplication_check(full_errors)
    assert any(
        "Duplicate function body found for '_flush_b'" in err
        or "Duplicate function body found for '_flush_a'" in err
        for err in full_errors
    )

    inc_errors: list[str] = []
    _run_duplication_check(
        inc_errors, target_files={"smart_autosorter/core/closure_b.py"}
    )
    assert any(
        "Duplicate function body found for '_flush_b'" in err
        and "smart_autosorter/core/closure_a.py" in err
        for err in inc_errors
    )


def test_validate_architecture_ignores_short_nested_closures(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    core_dir = tmp_path / "smart_autosorter" / "core"
    core_dir.mkdir(parents=True, exist_ok=True)

    (core_dir / "short_a.py").write_text(
        "def outer_a(x):\n"
        "    def _step():\n"
        "        y = x + 1\n"
        "        return y\n"
        "    return _step() + 10\n",
        encoding="utf-8",
    )
    (core_dir / "short_b.py").write_text(
        "def outer_b(z):\n"
        "    def _step():\n"
        "        w = z + 1\n"
        "        return w\n"
        "    return _step() * 3\n",
        encoding="utf-8",
    )

    errors: list[str] = []
    _run_duplication_check(errors)
    assert errors == []


def test_validate_architecture_flags_renamed_same_file_multi_stmt_clones(
    monkeypatch, tmp_path
):
    monkeypatch.chdir(tmp_path)
    core_dir = tmp_path / "smart_autosorter" / "core"
    core_dir.mkdir(parents=True, exist_ok=True)

    target = core_dir / "renamed_clones.py"
    target.write_text(
        "def _purge_alpha(base_dir: str, sid: str) -> int:\n"
        "    if not base_dir:\n"
        "        return 0\n"
        "    val = len(base_dir) + len(sid)\n"
        "    res = val * 2\n"
        "    return res\n\n"
        "def _purge_beta(root_dir: str, session_id: str) -> int:\n"
        "    if not root_dir:\n"
        "        return 0\n"
        "    out = len(root_dir) + len(session_id)\n"
        "    ans = out * 2\n"
        "    return ans\n",
        encoding="utf-8",
    )
    rel_path = "smart_autosorter/core/renamed_clones.py"

    full_errors: list[str] = []
    _run_duplication_check(full_errors)
    assert any(
        "Duplicate function body found for '_purge_beta'" in err
        and "'_purge_alpha'" in err
        and rel_path in err
        for err in full_errors
    )

    inc_errors: list[str] = []
    _run_duplication_check(inc_errors, target_files={rel_path})
    assert any(
        "Duplicate function body found for '_purge_beta'" in err and rel_path in err
        for err in inc_errors
    )


def test_modal_shell_conventions_flag_direct_modal_screen_and_inlined_css():
    import ast

    from scripts.validate_architecture import ArchitectureASTVisitor

    bad_source = (
        "from textual.screen import ModalScreen\n"
        "from smart_autosorter.ui.layout import ResponsiveModalScreen\n\n"
        "class LegacyDialogModal(ModalScreen[bool]):\n"
        '    CSS = "LegacyDialogModal { align: center middle; background: rgba(0, 0, 0, 0.6); }"\n\n'
        "class ReInlinedModal(ResponsiveModalScreen[None]):\n"
        '    MODAL_CSS = ".button-row { dock: bottom; align: right middle; }"\n'
    )
    good_source = (
        "from smart_autosorter.ui.layout import ResponsiveModalScreen\n\n"
        "class CleanModal(ResponsiveModalScreen[bool]):\n"
        '    MODAL_CSS = ".modal-box { max-width: 60; }"\n'
    )

    errors: list[str] = []
    for filepath, tree in (
        ("smart_autosorter/ui/modals/bad.py", ast.parse(bad_source)),
        ("smart_autosorter/ui/modals/good.py", ast.parse(good_source)),
    ):
        ArchitectureASTVisitor(filepath, errors).visit(tree)
    assert any("inherits directly from 'ModalScreen'" in err for err in errors)
    assert any("defines 'CSS' directly" in err for err in errors)
    assert any("re-inlines shared modal shell CSS rules" in err for err in errors)
    assert not any("good.py" in err for err in errors)


def test_modal_shell_conventions_reject_unnested_breakpoint_selectors():
    import ast

    from scripts.validate_architecture import ArchitectureASTVisitor

    bad_top_level = (
        "from smart_autosorter.ui.layout import ResponsiveModalScreen\n\n"
        "class TopLevelCompactModal(ResponsiveModalScreen[None]):\n"
        '    MODAL_CSS = ".compact .modal-box { width: 98%; }"\n\n'
        "class TopLevelNarrowModal(ResponsiveModalScreen[None]):\n"
        '    MODAL_CSS = ".narrow .button-row { grid-size: 2; }"\n\n'
        "class UnboundNestedModal(ResponsiveModalScreen[None]):\n"
        '    MODAL_CSS = "UnboundNestedModal { .compact .button-row { margin-top: 0; } }"\n\n'
        "class TopLevelAmpersandModal(ResponsiveModalScreen[None]):\n"
        '    MODAL_CSS = "&.compact .modal-box { width: 98%; }"\n'
    )
    good_nested = (
        "from smart_autosorter.ui.layout import ResponsiveModalScreen\n\n"
        "class ProperlyNestedModal(ResponsiveModalScreen[None]):\n"
        '    MODAL_CSS = """\n'
        "    .narrow-input { width: 12; }\n"
        "    ProperlyNestedModal {\n"
        "        &.compact .narrow-input { height: 1; }\n"
        "        &.narrow .button-row { grid-size: 2; }\n"
        "    }\n"
        '    """\n'
    )

    errors: list[str] = []
    for filepath, tree in (
        ("smart_autosorter/ui/modals/bad_bp.py", ast.parse(bad_top_level)),
        ("smart_autosorter/ui/modals/good_bp.py", ast.parse(good_nested)),
    ):
        ArchitectureASTVisitor(filepath, errors).visit(tree)
    for cls_name in (
        "TopLevelCompactModal",
        "TopLevelNarrowModal",
        "UnboundNestedModal",
        "TopLevelAmpersandModal",
    ):
        assert any(
            cls_name in err and "un-nested '.compact' or '.narrow'" in err
            for err in errors
        ), f"Expected un-nested breakpoint error for {cls_name}, got {errors}"
    assert not any("good_bp.py" in err for err in errors)


def test_validate_architecture_incremental_violation(monkeypatch, tmp_path):
    bad_file = tmp_path / "bad_module.py"
    bad_file.write_text("import sys\nx = sys.frozen\n", encoding="utf-8")

    rel_path = f"smart_autosorter/{bad_file.name}"
    real_bad_path = tmp_path / rel_path
    real_bad_path.parent.mkdir(parents=True, exist_ok=True)
    real_bad_path.write_text("import sys\nx = sys.frozen\n", encoding="utf-8")

    monkeypatch.chdir(tmp_path)
    (tmp_path / "smart_autosorter").mkdir(exist_ok=True)

    monkeypatch.setattr(sys, "argv", ["validate_architecture.py", rel_path])
    with pytest.raises(SystemExit) as exc_info:
        main()
    assert exc_info.value.code == 1


def _layer_errors(filepath, source):
    import ast

    from scripts.validate_architecture import ArchitectureASTVisitor

    errors: list[str] = []
    ArchitectureASTVisitor(filepath, errors).visit(ast.parse(source))
    return errors


def test_import_layers_flag_function_local_upward_import():
    source = "def f():\n    from smart_autosorter.ui.notifications import NotificationManager\n"
    errors = _layer_errors("smart_autosorter/core/example.py", source)
    assert len(errors) == 1
    assert "smart_autosorter/core/example.py:2" in errors[0]
    assert "'smart_autosorter.ui'" in errors[0]


def test_import_layers_flag_entrypoint_and_tooling_imports():
    assert _layer_errors(
        "smart_autosorter/ui/view.py", "import smart_autosorter.main\n"
    )
    assert _layer_errors(
        "smart_autosorter/cli/tool.py",
        "from smart_autosorter.main import build_parser\n",
    )
    assert _layer_errors("smart_autosorter/main.py", "import pytest\n")
    assert _layer_errors(
        "smart_autosorter/core/x.py", "from scripts import validate_links\n"
    )


def test_import_layers_allow_downward_and_similar_names():
    assert not _layer_errors(
        "smart_autosorter/ui/view.py", "from smart_autosorter.core import mover\n"
    )
    assert not _layer_errors(
        "smart_autosorter/core/x.py", "import smart_autosorter.main_helpers\n"
    )
    assert not _layer_errors("smart_autosorter/core/x.py", "from . import ui\n")
    assert not _layer_errors(
        "smart_autosorter/config.py", "import smart_autosorter.ui\n"
    )


def test_import_layers_have_no_docs_generator_exemption():
    # The docs generator moved to scripts/, so smart_autosorter.cli gets no exemption.
    assert _layer_errors(
        "smart_autosorter/cli/generate_docs.py", "import sandbox_cli\n"
    )


@pytest.mark.parametrize(
    "source",
    [
        "import smart_autosorter.ui.tui",
        "from smart_autosorter.ui.tui import AutoSorterTUI",
        "from smart_autosorter.ui import tui",
        "def f():\n    from ...ui import tui",
        "def f():\n    from ...ui.tui import AutoSorterTUI",
    ],
)
def test_plugin_cannot_import_full_tui(source):
    assert _layer_errors("smart_autosorter/plugins/example/views.py", source)


def test_relative_imports_resolve_from_package_initializers():
    assert _layer_errors(
        "smart_autosorter/plugins/example/__init__.py", "from ...ui import tui"
    )
    assert _layer_errors(
        "smart_autosorter/core/example.py", "from ..ui import notifications"
    )
    assert not _layer_errors(
        "smart_autosorter/plugins/example/views.py", "from ...ui import a11y"
    )
    assert not _layer_errors(
        "smart_autosorter/plugins/example/views.py", "from ...ui.a11y import A11yMixin"
    )


def _settings_key_errors(
    source, declared=frozenset({"MAX_WORKERS", "MAX_SPREADSHEET_ROWS"})
):
    import ast

    from scripts.validate_architecture import ArchitectureASTVisitor

    errors: list[str] = []
    ArchitectureASTVisitor(
        "smart_autosorter/core/x.py", errors, declared_settings=set(declared)
    ).visit(ast.parse(source))
    return errors


def test_settings_keys_flag_undeclared_getattr_reads():
    assert _settings_key_errors('getattr(settings, "WORKER_CONCURRENCY", 4)\n')
    assert _settings_key_errors('getattr(self.settings, "PROTECTED_DIRECTORIES")\n')
    assert _settings_key_errors('getattr(runtime_settings, "MOVE_CHUNK_SIZE", None)\n')


def test_settings_keys_allow_declared_keys_and_unrelated_getattrs():
    assert not _settings_key_errors('getattr(settings, "MAX_WORKERS", 4)\n')
    assert not _settings_key_errors('getattr(settings, "MAX_SPREADSHEET_ROWS", 10)\n')
    assert not _settings_key_errors('getattr(settings, "cancel_check", None)\n')
    assert not _settings_key_errors('getattr(obj, "UNDECLARED", None)\n')


def test_declared_settings_keys_include_fields_and_property_aliases():
    from scripts.validate_architecture import declared_settings_keys

    keys = declared_settings_keys()
    assert {"MAX_QUEUE_CAPACITY", "DEDUP_WINDOW", "WORKER_TIMEOUT"} <= keys
    assert "MAX_SPREADSHEET_ROWS" in keys
    assert "WORKER_CONCURRENCY" not in keys


def _global_errors(source):
    import ast

    from scripts.validate_architecture import ArchitectureASTVisitor

    errors: list[str] = []
    ArchitectureASTVisitor("smart_autosorter/core/x.py", errors).visit(
        ast.parse(source)
    )
    return errors


def test_import_time_globals_flag_module_level_patches():
    assert _global_errors('import sys\nsys.modules["sqlite3"] = object()\n')
    assert _global_errors("import socket\nsocket.socket.connect = None\n")
    assert _global_errors(
        'import sys\ntry:\n    import x\nexcept ImportError:\n    sys.modules["x"] = None\n'
    )
    assert _global_errors("import socket\nclass C:\n    socket.getfqdn = None\n")


def test_import_time_globals_allow_install_functions_and_reads():
    assert not _global_errors(
        "import socket\ndef install():\n    socket.getfqdn = None\n"
    )
    assert not _global_errors('import sys\ntorch = sys.modules["torch"]\n')
    assert not _global_errors('import sys\nsys.modules["torch"].set_num_threads(1)\n')


def test_app_has_no_import_time_global_patches(parsed_app_files):
    from scripts.validate_architecture import ArchitectureASTVisitor

    errors: list[str] = []
    for filepath, tree in parsed_app_files:
        ArchitectureASTVisitor(filepath, errors).visit(tree)
    assert errors == []


def _detection_errors(source):
    import ast

    from scripts.validate_architecture import ArchitectureASTVisitor

    errors: list[str] = []
    ArchitectureASTVisitor("smart_autosorter/core/x.py", errors).visit(
        ast.parse(source)
    )
    return errors


def test_test_detection_flags_mock_checks_and_pytest_env():
    assert _detection_errors("import unittest.mock\n")
    assert _detection_errors("from unittest import mock\n")
    assert _detection_errors("from unittest.mock import MagicMock\n")
    assert _detection_errors("def f(x):\n    return isinstance(x, MagicMock)\n")
    assert _detection_errors("import unittest\nunittest.mock.NonCallableMock\n")
    assert _detection_errors('import os\nos.environ.get("PYTEST_CURRENT_TEST")\n')
    assert _detection_errors('hasattr(obj, "mock_add_spec")\n')


def test_test_detection_allows_ordinary_code():
    assert not _detection_errors("import unittest\nimport shutil\n")
    assert not _detection_errors('import os\nos.environ.get("SORTIFY_DEBUG")\n')
    assert not _detection_errors("mock_mode = False\n")


def test_app_has_no_test_detection(parsed_app_files):
    from scripts.validate_architecture import ArchitectureASTVisitor

    errors: list[str] = []
    for filepath, tree in parsed_app_files:
        ArchitectureASTVisitor(filepath, errors).visit(tree)
    assert errors == []


def _ml_errors(source, filepath="smart_autosorter/core/example.py"):
    import ast

    from scripts.validate_architecture import ArchitectureASTVisitor

    errors: list[str] = []
    ArchitectureASTVisitor(filepath, errors).visit(ast.parse(source))
    return errors


@pytest.mark.parametrize(
    "pkg",
    [
        "torch",
        "transformers",
        "easyocr",
        "onnxruntime",
        "llama_cpp",
        "sentence_transformers",
    ],
)
def test_lazy_ml_imports_flag_top_level_packages(pkg):
    errors_import = _ml_errors(f"import {pkg}\n")
    assert len(errors_import) == 1
    assert "smart_autosorter/core/example.py:1" in errors_import[0]
    assert pkg in errors_import[0]
    assert "lazily imported" in errors_import[0]

    errors_from = _ml_errors(f"from {pkg} import helper\n")
    assert len(errors_from) == 1
    assert "smart_autosorter/core/example.py:1" in errors_from[0]
    assert pkg in errors_from[0]


def test_lazy_ml_imports_flag_submodules_and_multiple_aliases():
    assert _ml_errors("import torch.nn as nn\n")
    assert _ml_errors("from transformers.models.bert import BertModel\n")
    assert _ml_errors("from sentence_transformers.util import cos_sim\n")

    multiple = _ml_errors("import os, torch, transformers\n")
    assert len(multiple) == 2
    assert any("torch" in e for e in multiple)
    assert any("transformers" in e for e in multiple)


def test_lazy_ml_imports_flag_class_level_imports():
    source_class_import = """
class TextClassifier:
    import torch
"""
    errors = _ml_errors(source_class_import)
    assert len(errors) == 1
    assert "torch" in errors[0]

    source_class_from = """
class ModelPipeline:
    from sentence_transformers import SentenceTransformer
"""
    errors_from = _ml_errors(source_class_from)
    assert len(errors_from) == 1
    assert "sentence_transformers" in errors_from[0]


def test_lazy_ml_imports_flag_unguarded_control_flow():
    assert _ml_errors("if True:\n    import torch\n")
    assert _ml_errors("try:\n    import easyocr\nexcept ImportError:\n    pass\n")
    assert _ml_errors("if not TYPE_CHECKING:\n    import onnxruntime\n")
    assert _ml_errors("if TYPE_CHECKING:\n    pass\nelse:\n    import llama_cpp\n")


def test_lazy_ml_imports_allow_function_and_method_scopes():
    func_source = """
def run_embedding():
    import torch
    from transformers import AutoModel
    return AutoModel
"""
    assert _ml_errors(func_source) == []

    async_source = """
async def async_embed():
    from sentence_transformers import SentenceTransformer
    return SentenceTransformer
"""
    assert _ml_errors(async_source) == []

    method_source = """
class EmbeddingEngine:
    def __init__(self):
        self.ready = True

    def compute(self):
        import onnxruntime as ort
        from llama_cpp import Llama
        return ort

    async def ocr(self):
        import easyocr
        return easyocr
"""
    assert _ml_errors(method_source) == []


def test_lazy_ml_imports_allow_type_checking_guards():
    name_guard = """
if TYPE_CHECKING:
    import torch
    from transformers import AutoModel
    from sentence_transformers import SentenceTransformer
"""
    assert _ml_errors(name_guard) == []

    attr_guard = """
import typing

if typing.TYPE_CHECKING:
    import easyocr
    from onnxruntime import InferenceSession
"""
    assert _ml_errors(attr_guard) == []

    and_guard = """
import sys

if TYPE_CHECKING and sys.version_info >= (3, 11):
    import llama_cpp
"""
    assert _ml_errors(and_guard) == []

    class_guard = """
class Classifier:
    if TYPE_CHECKING:
        from torch import Tensor
"""
    assert _ml_errors(class_guard) == []


def test_lazy_ml_imports_allow_unrelated_packages():
    ordinary_code = """
import os
import sys
import sklearn
from pathlib import Path

class Foo:
    pass
"""
    assert _ml_errors(ordinary_code) == []


def test_app_has_no_eager_ml_imports(parsed_app_files):
    from scripts.validate_architecture import ArchitectureASTVisitor

    errors: list[str] = []
    for filepath, tree in parsed_app_files:
        ArchitectureASTVisitor(filepath, errors).visit(tree)
    assert errors == []


def test_validate_architecture_incremental_ml_violation(monkeypatch, tmp_path):
    bad_file = tmp_path / "bad_ml_module.py"
    bad_file.write_text("import torch\n", encoding="utf-8")

    rel_path = f"smart_autosorter/{bad_file.name}"
    real_bad_path = tmp_path / rel_path
    real_bad_path.parent.mkdir(parents=True, exist_ok=True)
    real_bad_path.write_text("import torch\n", encoding="utf-8")

    monkeypatch.chdir(tmp_path)
    (tmp_path / "smart_autosorter").mkdir(exist_ok=True)

    monkeypatch.setattr(sys, "argv", ["validate_architecture.py", rel_path])
    with pytest.raises(SystemExit) as exc_info:
        main()
    assert exc_info.value.code == 1


@pytest.mark.parametrize(
    "source",
    [
        "DBWorker()",
        "def f():\n    db_worker.DBWorker()",
        "from smart_autosorter.core.db_worker import DBWorker as Writer\nWriter()",
    ],
)
def test_writer_construction_requires_composition_root(source):
    import ast

    from scripts.validate_architecture import ArchitectureASTVisitor

    errors: list[str] = []
    ArchitectureASTVisitor("smart_autosorter/ui/example.py", errors).visit(
        ast.parse(source)
    )
    assert errors
    errors = []
    ArchitectureASTVisitor("smart_autosorter/core/services.py", errors).visit(
        ast.parse(source)
    )
    assert not errors


def test_validate_architecture_single_app_walk_and_zero_deepcopy(monkeypatch, tmp_path):
    """Verify full validate_architecture scan walks smart_autosorter/ once, parses each app file once, and skips copy.deepcopy."""
    import ast
    import copy
    import os

    from scripts.diagram_schema import SYSTEM_DIAGRAM_SPECS

    core_dir = tmp_path / "smart_autosorter" / "core"
    modals_dir = tmp_path / "smart_autosorter" / "ui" / "modals"
    diagrams_dir = tmp_path / "docs" / "assets" / "diagrams"
    core_dir.mkdir(parents=True)
    modals_dir.mkdir(parents=True)
    diagrams_dir.mkdir(parents=True)

    (tmp_path / "smart_autosorter" / "config.py").write_text(
        "class Settings:\n    MAX_DEPTH: int = 3\n",
        encoding="utf-8",
    )
    (core_dir / "scanner.py").write_text(
        "def compute_budget(items: list[int]) -> int:\n"
        "    total = sum(items)\n"
        "    return total * 2\n",
        encoding="utf-8",
    )
    (modals_dir / "sample_modal.py").write_text(
        "from smart_autosorter.ui.layout import ResponsiveModalScreen\n\n"
        "class SampleModal(ResponsiveModalScreen[bool]):\n"
        '    MODAL_CSS = "SampleModal { &.compact .modal-box { max-width: 60; } }"\n\n'
        "    def format_summary(self, count: int) -> str:\n"
        "        label = f'{count} item(s)'\n"
        "        return label.strip()\n",
        encoding="utf-8",
    )
    for spec_id, spec in SYSTEM_DIAGRAM_SPECS.items():
        (diagrams_dir / f"{spec_id}.mmd").write_text(
            spec.to_mermaid(), encoding="utf-8"
        )
        (diagrams_dir / f"{spec_id}.svg").write_text("<svg/>\n", encoding="utf-8")

    monkeypatch.chdir(tmp_path)

    real_walk = os.walk
    app_walk_calls = 0

    def counting_walk(top, *args, **kwargs):
        nonlocal app_walk_calls
        if str(top) == "smart_autosorter":
            app_walk_calls += 1
        return real_walk(top, *args, **kwargs)

    real_parse = ast.parse
    parsed_files: list[str] = []

    def counting_parse(source, filename="<unknown>", *args, **kwargs):
        if isinstance(filename, str) and filename.replace("\\", "/").startswith(
            "smart_autosorter/"
        ):
            parsed_files.append(filename.replace("\\", "/"))
        return real_parse(source, filename, *args, **kwargs)

    monkeypatch.setattr(os, "walk", counting_walk)
    monkeypatch.setattr(ast, "parse", counting_parse)
    monkeypatch.setattr(
        copy,
        "deepcopy",
        lambda *_a, **_kw: (_ for _ in ()).throw(
            AssertionError("copy.deepcopy must not be called")
        ),
    )
    monkeypatch.setattr(sys, "argv", ["validate_architecture.py"])

    with pytest.raises(SystemExit) as exc_info:
        main()
    assert exc_info.value.code == 0
    assert app_walk_calls == 1
    assert len(parsed_files) == 3
    assert len(parsed_files) == len(set(parsed_files))


def test_validate_architecture_full_scan_visits_each_ast_once_without_ast_walk(
    monkeypatch,
):
    """Verify full scan visits each parsed smart_autosorter/ Module AST once and never calls ast.walk."""
    import ast

    real_parse = ast.parse
    parsed_paths: list[str] = []

    def tracking_parse(source, filename="<unknown>", *args, **kwargs):
        parsed_paths.append(str(filename).replace("\\", "/"))
        return real_parse(source, filename, *args, **kwargs)

    real_visit = ast.NodeVisitor.visit
    visited_module_ids: list[int] = []

    def tracking_visit(self, node):
        if isinstance(node, ast.Module):
            visited_module_ids.append(id(node))
        return real_visit(self, node)

    with monkeypatch.context() as mp:
        mp.setattr(ast, "parse", tracking_parse)
        mp.setattr(ast.NodeVisitor, "visit", tracking_visit)
        mp.setattr(
            ast,
            "walk",
            lambda *_a, **_kw: (_ for _ in ()).throw(
                AssertionError(
                    "ast.walk must not be called during validate_architecture"
                )
            ),
        )
        mp.setattr(sys, "argv", ["validate_architecture.py"])

        with pytest.raises(SystemExit) as exc_info:
            main()
    assert exc_info.value.code == 0
    app_parses = [
        p for p in parsed_paths if p.startswith("smart_autosorter/") or "/app/" in p
    ]
    script_parses = [
        p for p in parsed_paths if p.startswith("scripts/") or "/scripts/" in p
    ]
    assert app_parses
    assert script_parses
    assert len(app_parses) == len(set(app_parses))
    assert len(script_parses) == len(set(script_parses))
    assert len(visited_module_ids) == len(app_parses) + len(script_parses)
    assert len(visited_module_ids) == len(set(visited_module_ids))


def _forbid_app_ast_parse(monkeypatch: pytest.MonkeyPatch, message: str) -> None:
    """Fail if validate_architecture parses app/config ASTs, while allowing stdlib signature & pytest source helpers."""
    import ast

    real_parse = ast.parse

    def _guarded_parse(source, filename="<unknown>", mode="exec", *args, **kwargs):
        norm_filename = str(filename).replace("\\", "/")
        if norm_filename == "source":
            return real_parse(source, filename, mode, *args, **kwargs)
        if norm_filename == "<unknown>" and isinstance(source, (str, bytes)):
            text = (
                source.decode("utf-8", errors="ignore")
                if isinstance(source, bytes)
                else source
            )
            if text.lstrip().startswith("def "):
                return real_parse(source, filename, mode, *args, **kwargs)
        raise AssertionError(message)

    monkeypatch.setattr(ast, "parse", _guarded_parse)


def test_validate_architecture_drifted_diagram_inputs_fail_without_parsing_app(
    monkeypatch, tmp_path, capsys
):
    """Passing drifted diagram asset or diagram_schema.py runs diagram validation without parsing app/."""
    diagrams_dir = tmp_path / "docs" / "assets" / "diagrams"
    diagrams_dir.mkdir(parents=True)
    (diagrams_dir / "core_architecture.mmd").write_text(
        "flowchart TD\n    DRIFTED[stale]\n", encoding="utf-8"
    )
    (diagrams_dir / "core_architecture.svg").write_text("<svg/>", encoding="utf-8")
    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts" / "diagram_schema.py").write_text(
        "# stub\n", encoding="utf-8"
    )

    monkeypatch.chdir(tmp_path)
    guard_msg = "smart_autosorter/ ASTs must not be parsed for diagram-only inputs"
    _forbid_app_ast_parse(monkeypatch, guard_msg)

    for cli_arg in (
        "docs/assets/diagrams/core_architecture.mmd",
        "scripts/diagram_schema.py",
    ):
        monkeypatch.setattr(sys, "argv", ["validate_architecture.py", cli_arg])
        with pytest.raises(SystemExit) as exc_info:
            main()
        assert exc_info.value.code == 1
        out = capsys.readouterr().out
        assert guard_msg not in out
        assert "core_architecture" in out


def test_validate_architecture_targeted_diagram_hydrates_single_spec(monkeypatch):
    """Passing a single diagram asset hydrates only that spec key in LazyDiagramSpecsDict."""
    from scripts import diagram_schema

    saved_specs = dict(diagram_schema._INSTANTIATED_SPECS)
    diagram_schema._INSTANTIATED_SPECS.clear()
    try:
        _forbid_app_ast_parse(
            monkeypatch,
            "smart_autosorter/ ASTs must not be parsed for diagram asset checks",
        )
        monkeypatch.setattr(
            sys,
            "argv",
            ["validate_architecture.py", "docs/assets/diagrams/setup_wizard_flow.mmd"],
        )
        with pytest.raises(SystemExit) as exc_info:
            main()
        assert exc_info.value.code == 0
        assert set(diagram_schema._INSTANTIATED_SPECS.keys()) == {"setup_wizard_flow"}
    finally:
        diagram_schema._INSTANTIATED_SPECS.clear()
        diagram_schema._INSTANTIATED_SPECS.update(saved_specs)


def test_validate_architecture_non_core_edit_defers_diagram_schema_import(monkeypatch):
    """Non-core smart_autosorter/ edits do not import scripts.diagram_schema."""
    monkeypatch.setitem(sys.modules, "scripts.diagram_schema", None)
    monkeypatch.setattr(
        sys, "argv", ["validate_architecture.py", "smart_autosorter/main.py"]
    )
    with pytest.raises(SystemExit) as exc_info:
        main()
    assert exc_info.value.code == 0


def test_validate_architecture_config_and_pyproject_escalate_to_full_scan(
    monkeypatch, tmp_path
):
    """Passing pyproject.toml or smart_autosorter/config.py runs full Settings and architecture validation."""
    monkeypatch.chdir(tmp_path)
    (tmp_path / "pyproject.toml").write_text(
        "[project]\nname = 'test'\n", encoding="utf-8"
    )
    app_dir = tmp_path / "smart_autosorter"
    app_dir.mkdir()
    (app_dir / "config.py").write_text(
        "class Settings:\n    DECLARED_KEY: int = 1\n", encoding="utf-8"
    )
    (app_dir / "reader.py").write_text(
        'val = getattr(settings, "UNDECLARED_KEY", 0)\n', encoding="utf-8"
    )

    for trigger in ("pyproject.toml", "smart_autosorter/config.py"):
        monkeypatch.setattr(sys, "argv", ["validate_architecture.py", trigger])
        with pytest.raises(SystemExit) as exc_info:
            main()
        assert exc_info.value.code == 1


def test_validate_architecture_unrelated_paths_do_not_parse_app(monkeypatch):
    """Unrelated CLI paths exit 0 immediately without walking or parsing app/."""
    import os

    monkeypatch.setattr(
        os,
        "walk",
        lambda *_a, **_kw: (_ for _ in ()).throw(
            AssertionError("os.walk must not run on unrelated paths")
        ),
    )
    _forbid_app_ast_parse(monkeypatch, "ast.parse must not run on unrelated paths")
    monkeypatch.setattr(
        sys, "argv", ["validate_architecture.py", "README.md", "tests/test_foo.py"]
    )
    with pytest.raises(SystemExit) as exc_info:
        main()
    assert exc_info.value.code == 0


def test_writer_construction_catches_alias_imported_after_call():
    """Verify single-pass service ownership check catches aliases imported later in module."""
    import ast

    from scripts.validate_architecture import ArchitectureASTVisitor

    source = "def build():\n    return Writer()\n\nfrom smart_autosorter.core.db_worker import DBWorker as Writer\n"
    errors: list[str] = []
    ArchitectureASTVisitor("smart_autosorter/ui/example.py", errors).visit(
        ast.parse(source)
    )
    assert len(errors) == 1
    assert "DBWorker" in errors[0]


def test_validate_architecture_ast_cache_detects_duplicate_against_cached_file(
    monkeypatch, tmp_path
):
    """Verify warm AST cache skips reparsing unchanged smart_autosorter/ files while still catching cross-file duplicates and failing closed on corruption."""
    import ast

    import scripts.validate_architecture as va

    monkeypatch.chdir(tmp_path)
    core_dir = tmp_path / "smart_autosorter" / "core"
    core_dir.mkdir(parents=True, exist_ok=True)
    (tmp_path / "smart_autosorter" / "config.py").write_text(
        "class Settings:\n    DEBUG: bool = False\n", encoding="utf-8"
    )
    (core_dir / "original.py").write_text(
        "def compute_score(items):\n"
        "    total = 0\n"
        "    for item in items:\n"
        "        total += len(item) * 3\n"
        "    return total\n",
        encoding="utf-8",
    )
    (core_dir / "staged.py").write_text(
        "def helper_only(x):\n    return x + 1\n",
        encoding="utf-8",
    )

    cache_path = tmp_path / va.ARCHITECTURE_AST_CACHE_REL_PATH

    # 1. Warm the AST cache with a clean full pass
    warm_errors: list[str] = []
    va._run_ast_validation(
        warm_errors, target_files=None, use_cache=True, cache_path=cache_path
    )
    assert warm_errors == []
    assert cache_path.is_file()

    # 2. Introduce a duplicate function in staged.py while original.py stays unchanged
    (core_dir / "staged.py").write_text(
        "def compute_score_copy(values):\n"
        "    acc = 0\n"
        "    for value in values:\n"
        "        acc += len(value) * 3\n"
        "    return acc\n",
        encoding="utf-8",
    )

    parsed_filenames: list[str] = []
    orig_parse = ast.parse

    def _recording_parse(source, filename="<unknown>", *args, **kwargs):
        parsed_filenames.append(str(filename))
        return orig_parse(source, filename=filename, *args, **kwargs)

    monkeypatch.setattr(ast, "parse", _recording_parse)

    scoped_errors: list[str] = []
    va._run_ast_validation(
        scoped_errors,
        target_files={"smart_autosorter/core/staged.py"},
        use_cache=True,
        cache_path=cache_path,
    )
    assert any(
        "Duplicate function body found for 'compute_score_copy'" in err
        and "smart_autosorter/core/original.py" in err
        for err in scoped_errors
    )
    assert "smart_autosorter/core/staged.py" in parsed_filenames
    assert "smart_autosorter/core/original.py" not in parsed_filenames, (
        "Unchanged cached smart_autosorter/ files should reuse cached function hashes without ast.parse"
    )

    # 3. Corrupt cache fails closed and reparses original.py
    cache_path.write_text("{corrupt", encoding="utf-8")
    parsed_filenames.clear()
    corrupt_errors: list[str] = []
    va._run_ast_validation(
        corrupt_errors,
        target_files={"smart_autosorter/core/staged.py"},
        use_cache=True,
        cache_path=cache_path,
    )
    assert "smart_autosorter/core/original.py" in parsed_filenames
    assert any("compute_score_copy" in err for err in corrupt_errors)

    # 4. use_cache=False (--no-cache) reparses original.py
    parsed_filenames.clear()
    nocache_errors: list[str] = []
    va._run_ast_validation(
        nocache_errors,
        target_files={"smart_autosorter/core/staged.py"},
        use_cache=False,
        cache_path=cache_path,
    )
    assert "smart_autosorter/core/original.py" in parsed_filenames
    assert any("compute_score_copy" in err for err in nocache_errors)


def test_validate_architecture_detects_duplicate_functions_in_scripts_full_and_incremental(
    monkeypatch, tmp_path, capsys
):
    """Verify validate_architecture flags duplicate multi-statement functions across scripts/ in full and incremental runs."""
    monkeypatch.chdir(tmp_path)
    app_dir = tmp_path / "app"
    scripts_dir = tmp_path / "scripts"
    app_dir.mkdir()
    scripts_dir.mkdir()
    (app_dir / "config.py").write_text(
        "class Settings:\n    DEBUG: bool = False\n", encoding="utf-8"
    )
    (scripts_dir / "alpha.py").write_text(
        "def build_payload(owner, repo):\n"
        "    headers = {'Accept': 'application/vnd.github+json'}\n"
        "    url = f'https://api.github.com/repos/{owner}/{repo}'\n"
        "    data = {'url': url, 'headers': headers}\n"
        "    return data\n",
        encoding="utf-8",
    )
    (scripts_dir / "beta.py").write_text(
        "def make_request_info(org, name):\n"
        "    hdrs = {'Accept': 'application/vnd.github+json'}\n"
        "    endpoint = f'https://api.github.com/repos/{org}/{name}'\n"
        "    result = {'url': endpoint, 'headers': hdrs}\n"
        "    return result\n",
        encoding="utf-8",
    )

    # Full scan flags cross-script duplicate
    monkeypatch.setattr(sys, "argv", ["validate_architecture.py", "--no-cache"])
    with pytest.raises(SystemExit) as full_exc:
        main()
    assert full_exc.value.code == 1
    full_out = capsys.readouterr().out
    assert "Duplicate function body found for 'make_request_info'" in full_out
    assert "scripts/alpha.py" in full_out

    # Incremental scan on scripts/beta.py also flags duplicate against scripts/alpha.py
    monkeypatch.setattr(sys, "argv", ["validate_architecture.py", "scripts/beta.py"])
    with pytest.raises(SystemExit) as inc_exc:
        main()
    assert inc_exc.value.code == 1
    inc_out = capsys.readouterr().out
    assert "Duplicate function body found for 'make_request_info'" in inc_out
    assert "scripts/alpha.py" in inc_out


def test_validate_architecture_enforces_canonical_registry_on_scripts_without_app_only_rules(
    monkeypatch, tmp_path, capsys
):
    """Verify scripts/*.py enforce CANONICAL_UTILITY_REGISTRY while skipping app/-only architecture rules."""
    monkeypatch.chdir(tmp_path)
    app_dir = tmp_path / "app"
    scripts_dir = tmp_path / "scripts"
    app_dir.mkdir()
    scripts_dir.mkdir()
    (app_dir / "config.py").write_text(
        "class Settings:\n    DEBUG: bool = False\n", encoding="utf-8"
    )

    # Script using app/-only forbidden patterns (Settings, DBWorker, ModalScreen, sys.frozen) must pass
    (scripts_dir / "tooling.py").write_text(
        "import sys\n"
        "from smart_autosorter.core.db_worker import DBWorker\n"
        "from textual.screen import ModalScreen\n\n"
        "class FakeModal(ModalScreen):\n"
        "    CSS = 'FakeModal { align: center middle; }'\n\n"
        "def run_helper(settings):\n"
        "    _ = getattr(settings, 'UNDECLARED_SCRIPT_SETTING', None)\n"
        "    _ = getattr(sys, 'frozen', False)\n"
        "    return DBWorker()\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(
        sys, "argv", ["validate_architecture.py", "--no-cache", "scripts/tooling.py"]
    )
    with pytest.raises(SystemExit) as ok_exc:
        main()
    assert ok_exc.value.code == 0
    capsys.readouterr()

    # Re-defining canonical GitHub App auth utility outside scripts/_github_app_auth.py must fail
    (scripts_dir / "rogue_auth.py").write_text(
        "def create_github_app_jwt(app_id, key):\n"
        "    return f'{app_id}:{key}'\n\n"
        "def mint_github_app_installation_token(app_id, key, owner, repo):\n"
        "    return f'{owner}/{repo}'\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(
        sys,
        "argv",
        ["validate_architecture.py", "--no-cache", "scripts/rogue_auth.py"],
    )
    with pytest.raises(SystemExit) as fail_exc:
        main()
    assert fail_exc.value.code == 1
    out = capsys.readouterr().out
    assert "Re-definition of canonical utility 'create_github_app_jwt'" in out
    assert "scripts._github_app_auth.create_github_app_jwt" in out
    assert (
        "Re-definition of canonical utility 'mint_github_app_installation_token'" in out
    )
    assert "scripts._github_app_auth.mint_github_app_installation_token" in out


def test_validate_architecture_flags_duplicated_test_isolation_and_session_fixtures(
    monkeypatch, tmp_path, capsys
):
    """Guardrail flags local find_abandoned_sessions or AUTOSORTER_APP_DIR fixtures under tests/ outside conftest.py."""
    monkeypatch.chdir(tmp_path)
    tests_dir = tmp_path / "tests"
    tests_dir.mkdir(parents=True, exist_ok=True)

    # conftest.py is allowed to define the canonical shared fixtures
    (tests_dir / "conftest.py").write_text(
        "import pytest\n\n"
        "@pytest.fixture(autouse=True)\n"
        "def suppress_abandoned_sessions(monkeypatch):\n"
        "    monkeypatch.setattr('smart_autosorter.core.session_catalog.find_abandoned_sessions', lambda *a, **k: [])\n\n"
        "@pytest.fixture\n"
        "def isolated_app_dir(monkeypatch, tmp_path):\n"
        "    monkeypatch.setenv('AUTOSORTER_APP_DIR', str(tmp_path))\n"
        "    return tmp_path\n",
        encoding="utf-8",
    )

    # A clean test module composing isolated_app_dir or patching inside a test function must pass
    (tests_dir / "test_clean_module.py").write_text(
        "import pytest\n\n"
        "@pytest.fixture\n"
        "def custom_env(isolated_app_dir):\n"
        "    return isolated_app_dir\n\n"
        "def test_inline_override(monkeypatch, custom_env):\n"
        "    monkeypatch.setattr('smart_autosorter.core.session_catalog.find_abandoned_sessions', lambda *a, **k: ['x'])\n"
        "    monkeypatch.setenv('AUTOSORTER_APP_DIR', str(custom_env))\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(
        sys,
        "argv",
        ["validate_architecture.py", "--no-cache", "tests/test_clean_module.py"],
    )
    with pytest.raises(SystemExit) as clean_exc:
        main()
    assert clean_exc.value.code == 0
    capsys.readouterr()

    # A test module re-introducing duplicated autouse fixtures must fail
    (tests_dir / "test_rogue_fixtures.py").write_text(
        "import pytest\n\n"
        "@pytest.fixture(autouse=True)\n"
        "def mock_find_abandoned_sessions(monkeypatch):\n"
        "    monkeypatch.setattr('smart_autosorter.core.session_catalog.find_abandoned_sessions', lambda *a, **k: [])\n\n"
        "@pytest.fixture(autouse=True)\n"
        "def local_isolated_dir(monkeypatch, tmp_path):\n"
        "    monkeypatch.setenv('AUTOSORTER_APP_DIR', str(tmp_path))\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(
        sys,
        "argv",
        ["validate_architecture.py", "--no-cache", "tests/test_rogue_fixtures.py"],
    )
    with pytest.raises(SystemExit) as fail_exc:
        main()
    assert fail_exc.value.code == 1
    out = capsys.readouterr().out
    assert (
        "Test fixture 'mock_find_abandoned_sessions' monkeypatches 'find_abandoned_sessions'"
        in out
    )
    assert "Test fixture 'local_isolated_dir' sets 'AUTOSORTER_APP_DIR' directly" in out

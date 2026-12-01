#!/usr/bin/env python3
"""
Tests for FindFile's helpers, search engine, CLI parser, and Textual UI.

Runs with plain Python (``python3 test_findfile.py``) and with pytest.
"""

from __future__ import annotations

import asyncio
import contextlib
import io
import os
import plistlib
import subprocess
import sys
import tempfile
import threading
import time
import traceback
from pathlib import Path
from unittest import mock

from textual.widgets import Checkbox, DataTable, Input, Label

from findfile import (
    FilePreviewModal,
    FindFileApp,
    FolderPickerModal,
    HelpModal,
    SearchEngine,
    SearchResult,
    build_highlight_pattern,
    build_parser,
    file_extension,
    format_mtime,
    format_print_line,
    format_size,
    has_glob,
    highlight_match,
    is_binary_file,
    main,
    parse_extensions,
    read_line_window,
    run_print_mode,
)

# -----------------------------------------------------------------------------
# Helpers
# -----------------------------------------------------------------------------

def _write_tree(root: str, files: dict[str, object]) -> None:
    for relative, content in files.items():
        path = Path(root) / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(content, bytes):
            path.write_bytes(content)
        else:
            path.write_text(str(content), encoding="utf-8")


def _sample_tree() -> dict[str, object]:
    return {
        "config_prod.json": '{\n  "database_url": "postgres://localhost/db",\n'
        '  "api_key": "my_secret_token_123"\n}\n',
        "readme.txt": "Instruções de instalação:\n"
        "1. Execute o comando pip install\n"
        "2. Configure a api_key no arquivo config\n",
        "app_worker.py": "import os\n\ndef run_worker_42():\n    print('Worker running')\n",
        "subfolder/secret_key.env": "API_KEY=my_secret_token_123\nDEBUG=True\n",
        "subfolder/relatorio_ação.md": "Título: CONFIGURAÇÃO DE PRODUÇÃO\nStatus: Operação normal\n",
        "subfolder/data.bin": b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR api_key",
    }


def _run_engine(root: str, query: str, **kwargs):
    collected = []
    engine = SearchEngine(
        root_dir=root,
        query=query,
        on_batch=collected.extend,
        **kwargs,
    )
    scanned, found, elapsed = engine.run()
    return engine, collected, scanned, found, elapsed


def _installer_fixture(root: Path):
    project = root / "project"
    _write_tree(str(project), {
        "findfile.py": '__version__ = "9.9.9"\nprint(__version__)\n',
        "requirements.txt": "textual>=0.82.0\nrich>=13.0.0\n",
        "assets/AppIcon.icns": b"test icon",
    })
    script = project / "build_app.sh"
    source = Path(__file__).with_name("build_app.sh").read_text()
    register = "/System/Library/Frameworks/CoreServices.framework/Frameworks/LaunchServices.framework/Support/lsregister"
    script.write_text(source.replace(register, str(root / "no-lsregister")))
    target = root / "Applications" / "FindFile.app"
    _write_tree(str(target), {"Contents/old-version.txt": "keep old app\n"})
    plist = target / "Contents" / "Info.plist"
    plist.write_bytes(plistlib.dumps({"CFBundleIdentifier": "com.cassio.findfile"}, fmt=plistlib.FMT_BINARY))
    tools = root / "tools"
    tools.mkdir()
    env = dict(os.environ, PATH=f"{tools}{os.pathsep}{os.environ['PATH']}", HOME=str(root / "home"))
    return script, target, tools, env


def _fake_header(column_key: str):
    class Event:
        pass

    class Key:
        value = column_key

    event = Event()
    event.column_key = Key()
    return event


def _cell_plain(cell) -> str:
    return cell.plain if hasattr(cell, "plain") else str(cell)


def _widget_text(widget) -> str:
    """Read a Static/Label across Textual versions (content vs renderable)."""
    content = getattr(widget, "content", None)
    if content is None:
        content = getattr(widget, "renderable", "")
    plain = getattr(content, "plain", None)
    return plain if plain is not None else str(content)


async def _wait_for_idle(app: FindFileApp, pilot, timeout: float = 15.0) -> None:
    deadline = time.monotonic() + timeout
    while app.is_searching and time.monotonic() < deadline:
        await pilot.pause()
        await asyncio.sleep(0.01)
    assert not app.is_searching, "the search did not finish in time"
    await pilot.pause()


async def _run_ui_search(
    app: FindFileApp,
    pilot,
    query: str,
    content: bool = False,
) -> None:
    app.query_one("#input_query", Input).value = query
    app.query_one("#chk_content", Checkbox).value = content
    app.start_search()
    await _wait_for_idle(app, pilot)


# -----------------------------------------------------------------------------
# Helpers and small utilities
# -----------------------------------------------------------------------------

def test_format_size() -> None:
    assert format_size(500) == "500 B"
    assert format_size(2048) == "2.0 KB"
    assert format_size(1024 * 1024 * 3) == "3.0 MB"
    assert format_size(int(1.5 * 1024**3)) == "1.50 GB"


def test_format_mtime() -> None:
    formatted = format_mtime(1_700_000_000)
    assert len(formatted) == 16 and formatted[4] == "-"
    assert format_mtime(float("nan")) == "-"


def test_parse_extensions() -> None:
    assert parse_extensions("") is None
    assert parse_extensions("   ") is None
    assert parse_extensions("py, .JS, *.ts; txt") == {"py", "js", "ts", "txt"}
    assert parse_extensions(", ,") is None


def test_highlight_match() -> None:
    literal = highlight_match("minha_funcao_teste.py", "funcao")
    assert len(literal.spans) == 1
    assert literal.plain == "minha_funcao_teste.py"

    with_regex = highlight_match("worker_123.py", r"worker_\d+", use_regex=True)
    assert len(with_regex.spans) == 1

    accented = highlight_match("Configuração", "configuração")
    assert len(accented.spans) == 1

    empty = highlight_match("text", "")
    assert empty.plain == "text" and not empty.spans

    zero_length = highlight_match("abc", r"x*", use_regex=True)
    assert zero_length.plain == "abc"


def test_build_highlight_pattern() -> None:
    assert build_highlight_pattern("") is None
    assert build_highlight_pattern("(", use_regex=True) is None
    assert build_highlight_pattern("(", use_regex=False) is not None
    assert build_highlight_pattern("worker", use_regex=False) is not None


def test_glob_highlight_pattern() -> None:
    pattern = build_highlight_pattern("*.py", glob=True)
    assert pattern is not None
    text = highlight_match("worker.py", "*.py", pattern=pattern)
    assert [span for span in text.spans] and text.spans[0].start == 0
    assert text.spans[0].end == len("worker.py")

    # Without glob=True the wildcard is literal and highlights nothing here.
    literal = highlight_match("worker.py", "*.py")
    assert not literal.spans


def test_read_line_window() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "big.txt"
        path.write_text("".join(f"line {n}\n" for n in range(1, 1001)), encoding="utf-8")

        code, start = read_line_window(str(path), 500, 502)
        assert start == 500
        assert code == "line 500\nline 501\nline 502\n"

        code, start = read_line_window(str(path), -10, 2)
        assert start == 1
        assert code == "line 1\nline 2\n"

        long_path = Path(tmp) / "long.txt"
        long_path.write_text("x" * 50_000 + "\n", encoding="utf-8")
        code, _ = read_line_window(str(long_path), 1, 1)
        assert len(code) < 2100


def test_is_binary_file() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        text_file = Path(tmp) / "notes.txt"
        text_file.write_text("plain text", encoding="utf-8")
        binary_file = Path(tmp) / "raw.dat"
        binary_file.write_bytes(b"abc\x00def")
        image_file = Path(tmp) / "photo.png"
        image_file.write_bytes(b"not really a png")

        assert is_binary_file(str(text_file)) is False
        assert is_binary_file(str(binary_file)) is True
        assert is_binary_file(str(image_file)) is True


# -----------------------------------------------------------------------------
# Search engine
# -----------------------------------------------------------------------------

def test_name_search() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        _write_tree(tmp, _sample_tree())
        engine, results, scanned, found, _ = _run_engine(
            tmp, "config", search_name=True, search_content=False
        )
        assert found == 1 == len(results)
        assert results[0].file_name == "config_prod.json"
        assert results[0].rel_path == "config_prod.json"
        assert results[0].file_size > 0
        assert scanned >= 6


def test_name_wildcards() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        _write_tree(
            tmp,
            {
                "a1.txt": "x",
                "a2.txt": "x",
                "b1.txt": "x",
                "app_worker.py": "x",
            },
        )

        _, results, _, found, _ = _run_engine(
            tmp, "a[12].txt", search_name=True, search_content=False
        )
        assert found == 2
        assert {result.file_name for result in results} == {"a1.txt", "a2.txt"}

        _, results, _, found, _ = _run_engine(
            tmp, "app_?orker.py", search_name=True, search_content=False
        )
        assert found == 1
        assert results[0].file_name == "app_worker.py"


def test_content_search_skips_binaries() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        _write_tree(tmp, _sample_tree())
        _, results, _, found, _ = _run_engine(
            tmp, "api_key", search_name=False, search_content=True
        )
        assert found == 3 == len(results)
        names = {result.file_name for result in results}
        assert "data.bin" not in names
        assert {result.match_type for result in results} == {"content"}


def test_case_sensitive_search() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        _write_tree(tmp, _sample_tree())
        _, results, _, found, _ = _run_engine(
            tmp,
            "API_KEY",
            search_name=False,
            search_content=True,
            case_sensitive=True,
        )
        assert found == 1
        assert results[0].file_name == "secret_key.env"


def test_unicode_case_insensitive() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        _write_tree(tmp, _sample_tree())
        _, results, _, found, _ = _run_engine(
            tmp,
            "configuração",
            search_name=False,
            search_content=True,
            case_sensitive=False,
        )
        assert found == 1
        assert results[0].file_name == "relatorio_ação.md"


def test_case_sensitive_accented_content() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        _write_tree(tmp, {"acentos.txt": "Título: CONFIGURAÇÃO\nOutra linha\n"})
        _, _, _, found_upper, _ = _run_engine(
            tmp,
            "CONFIGURAÇÃO",
            search_name=False,
            search_content=True,
            case_sensitive=True,
        )
        _, _, _, found_lower, _ = _run_engine(
            tmp,
            "configuração",
            search_name=False,
            search_content=True,
            case_sensitive=True,
        )
        assert found_upper == 1
        assert found_lower == 0


def test_unreadable_file_is_counted() -> None:
    if os.name == "nt":
        return
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "secret.txt"
        path.write_text("needle\n", encoding="utf-8")
        path.chmod(0)
        try:
            engine, _, _, found, _ = _run_engine(
                tmp, "needle", search_name=False, search_content=True
            )
        finally:
            path.chmod(0o600)
        if getattr(os, "geteuid", lambda: 1)() == 0:
            assert found == 1  # root can read anything
        else:
            assert found == 0
            assert engine.errors >= 1


def test_regex_search() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        _write_tree(tmp, _sample_tree())
        _, results, _, found, _ = _run_engine(
            tmp,
            r"def\s+run_worker_\d+\(\):",
            search_name=False,
            search_content=True,
            use_regex=True,
        )
        assert found == 1
        assert results[0].file_name == "app_worker.py"
        assert results[0].line_number == 3


def test_extension_filter() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        _write_tree(tmp, _sample_tree())
        _, results, _, found, _ = _run_engine(
            tmp,
            "api_key",
            search_name=False,
            search_content=True,
            ext_filter={"json"},
        )
        assert found == 1
        assert results[0].file_name == "config_prod.json"


def test_name_and_content_together() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        _write_tree(tmp, _sample_tree())
        _, results, _, found, _ = _run_engine(
            tmp, "config", search_name=True, search_content=True
        )
        assert found == 3
        assert {result.match_type for result in results} == {"name", "content"}


def test_ignored_directories() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        _write_tree(
            tmp,
            {
                "visible.txt": "needle\n",
                "node_modules/pkg/index.js": "needle\n",
                ".hidden/secret.txt": "needle\n",
            },
        )

        _, _, _, found, _ = _run_engine(
            tmp, "needle", search_name=False, search_content=True
        )
        assert found == 1

        _, results, _, found, _ = _run_engine(
            tmp,
            "needle",
            search_name=False,
            search_content=True,
            ignore_caches=False,
        )
        assert found == 3
        assert {result.file_name for result in results} == {
            "visible.txt",
            "index.js",
            "secret.txt",
        }


def test_app_bundles_match_by_name() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        _write_tree(tmp, {
            "Example Editor.app/Contents/Info.plist": "metadata\n",
            "Nested/Other.APP/Contents/Info.plist": "metadata\n",
            "Example Folder/readme.txt": "ordinary folder\n",
        })
        for query, options, expected in [
            ("example", {}, {"Example Editor.app"}),
            ("*.app", {}, {"Example Editor.app", "Other.APP"}),
            (r"Editor\.app$", {"use_regex": True}, {"Example Editor.app"}),
            ("example", {"case_sensitive": True}, set()),
            ("example", {"ext_filter": {"app"}}, {"Example Editor.app"}),
            ("example", {"ext_filter": {"txt"}}, set()),
        ]:
            _, results, _, found, _ = _run_engine(tmp, query, **options)
            assert {result.file_name for result in results} == expected
            assert found == len(expected)
            assert all(result.match_type == "name" for result in results)


def test_app_bundle_contents_remain_searchable() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        _write_tree(tmp, {"Example.app/Contents/readme.txt": "needle\n"})
        _, results, _, found, _ = _run_engine(tmp, "readme")
        assert found == 1 and results[0].file_name == "readme.txt"
        _, results, _, found, _ = _run_engine(
            tmp, "needle", search_name=False, search_content=True
        )
        assert found == 1 and results[0].match_type == "content"


def test_app_bundles_respect_ignored_directories_and_result_cap() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        _write_tree(tmp, {
            "Visible.app/Contents/Info.plist": "metadata\n",
            ".hidden/Secret.app/Contents/Info.plist": "metadata\n",
            "node_modules/Cache.app/Contents/Info.plist": "metadata\n",
        })
        _, results, _, found, _ = _run_engine(tmp, "*.app")
        assert found == 1 and results[0].file_name == "Visible.app"
        _, results, _, found, _ = _run_engine(tmp, "*.app", ignore_caches=False)
        assert found == 3 == len(results)
        engine, results, _, found, _ = _run_engine(
            tmp, "*.app", ignore_caches=False, max_results=1
        )
        assert engine.limit_reached and found == 1 == len(results)


def test_overlapping_search_roots_do_not_duplicate_results() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        _write_tree(tmp, {
            "Example.app/Contents/Info.plist": "metadata\n",
            "Tools/helper": "script\n",
        })
        _, results, _, found, _ = _run_engine(
            tmp, "*", extra_roots=[tmp, str(Path(tmp) / "Tools")]
        )
        assert found == 3 == len({result.file_path for result in results})


def test_symlinked_files_are_searched() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        target = Path(tmp) / "target.py"
        target.write_text("needle\n", encoding="utf-8")
        link = Path(tmp) / "link.py"
        try:
            link.symlink_to(target)
        except OSError:
            return  # Platform without symlink support.

        _, results, _, found, _ = _run_engine(
            tmp, "needle", search_name=False, search_content=True
        )
        assert found == 2
        assert {result.file_name for result in results} == {"target.py", "link.py"}


def test_max_results_cap() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        _write_tree(tmp, _sample_tree())
        engine, results, _, found, _ = _run_engine(
            tmp,
            "api_key",
            search_name=False,
            search_content=True,
            max_results=2,
        )
        assert found == 2 == len(results)
        assert engine.limit_reached is True


def test_max_matches_per_file() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        _write_tree(tmp, {"many.txt": "needle\n" * 50})
        _, results, _, found, _ = _run_engine(
            tmp, "needle", search_name=False, search_content=True
        )
        assert found == 40 == len(results)


def test_snippet_is_truncated() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        long_line = ("a" * 300) + " needle " + ("b" * 300)
        end_line = ("x" * 300) + " needle"
        regex_line = ("p" * 260) + " token_987 " + ("q" * 260)
        _write_tree(
            tmp,
            {
                "long.txt": long_line + "\n",
                "end.txt": end_line + "\n",
                "regex.txt": regex_line + "\n",
            },
        )
        _, results, _, found, _ = _run_engine(
            tmp, "needle", search_name=False, search_content=True
        )
        assert found == 2
        by_name = {result.file_name: result for result in results}
        assert len(by_name["long.txt"].snippet) == 200
        assert by_name["long.txt"].snippet.startswith("...")
        assert by_name["long.txt"].snippet.endswith("...")
        assert "needle" in by_name["long.txt"].snippet

        assert len(by_name["end.txt"].snippet) == 200
        assert by_name["end.txt"].snippet.startswith("...")
        assert by_name["end.txt"].snippet.endswith("needle")

        _, regex_results, _, regex_found, _ = _run_engine(
            tmp, r"token_\d+", search_name=False, search_content=True, use_regex=True
        )
        assert regex_found == 1
        assert len(regex_results[0].snippet) == 200
        assert "token_987" in regex_results[0].snippet


def test_has_glob_unclosed_bracket() -> None:
    assert has_glob("*.py") is True
    assert has_glob("app_?orker.py") is True
    assert has_glob("a[12].txt") is True
    assert has_glob("file[1") is False
    assert has_glob("[red") is False
    assert has_glob("arr[]") is False

    with tempfile.TemporaryDirectory() as tmp:
        _write_tree(
            tmp,
            {
                "file[1.txt": "x",
                "[red]evil.txt": "x",
                "arr[].py": "x",
                "a1.txt": "x",
                "a2.txt": "x",
                "b1.txt": "x",
            },
        )
        _, results, _, found, _ = _run_engine(tmp, "file[1", search_name=True)
        assert found == 1 and results[0].file_name == "file[1.txt"

        _, results, _, found, _ = _run_engine(tmp, "[red", search_name=True)
        assert found == 1 and results[0].file_name == "[red]evil.txt"

        _, results, _, found, _ = _run_engine(tmp, "arr[]", search_name=True)
        assert found == 1 and results[0].file_name == "arr[].py"

        _, results, _, found, _ = _run_engine(tmp, "a[12].txt", search_name=True)
        assert found == 2
        assert {result.file_name for result in results} == {"a1.txt", "a2.txt"}


def test_dotfile_extension_filter() -> None:
    assert file_extension(".env") == "env"
    assert file_extension("app.py") == "py"
    assert file_extension("Makefile") == ""

    with tempfile.TemporaryDirectory() as tmp:
        _write_tree(
            tmp,
            {
                ".env": "API_TOKEN=xyz\n",
                "notes.txt": "API_TOKEN=xyz\n",
            },
        )
        _, results, _, found, _ = _run_engine(
            tmp,
            "API_TOKEN",
            search_name=False,
            search_content=True,
            ext_filter={"env"},
        )
        assert found == 1
        assert results[0].file_name == ".env"


def test_consistent_line_numbers_with_carriage_returns() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "mixed.log"
        path.write_bytes(b"first\rinner\nsecond_line\r\nthird needle\r\n")

        _, byte_hits, _, byte_found, _ = _run_engine(
            tmp, "needle", search_name=False, search_content=True
        )
        _, regex_hits, _, regex_found, _ = _run_engine(
            tmp, r"needle$", search_name=False, search_content=True, use_regex=True
        )
        assert byte_found == 1 and regex_found == 1
        assert byte_hits[0].line_number == 3
        assert regex_hits[0].line_number == 3

        code, start = read_line_window(str(path), 1, 5)
        assert start == 1
        assert code.splitlines()[2] == "third needle"

        long_path = Path(tmp) / "wide.log"
        long_path.write_text(
            ("a" * 3000) + " focus_hit " + ("b" * 3000) + "\n",
            encoding="utf-8",
        )
        clipped, _ = read_line_window(
            str(long_path), 1, 1, focus_line=1, query="focus_hit"
        )
        assert "focus_hit" in clipped
        assert clipped.startswith("… ") and clipped.rstrip("\n").endswith(" …")


def test_shallow_first_sorted_traversal() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        _write_tree(
            tmp,
            {
                "root.txt": "needle\n",
                "b_dir/sub.txt": "needle\n",
                "a_dir/sub.txt": "needle\n",
            },
        )
        orig_stat = os.stat

        def zero_inode_stat(path, *args, **kwargs):
            real = orig_stat(path, *args, **kwargs)
            return os.stat_result(
                (
                    real.st_mode,
                    0,
                    real.st_dev,
                    real.st_nlink,
                    real.st_uid,
                    real.st_gid,
                    real.st_size,
                    real.st_atime,
                    real.st_mtime,
                    real.st_ctime,
                )
            )

        with mock.patch("findfile.os.stat", side_effect=zero_inode_stat):
            _, results, _, found, _ = _run_engine(
                tmp, "needle", search_name=False, search_content=True
            )
        assert found == 3
        assert {result.rel_path for result in results} == {
            "root.txt",
            os.path.join("a_dir", "sub.txt"),
            os.path.join("b_dir", "sub.txt"),
        }


def test_stop_before_run() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        _write_tree(tmp, {"a.txt": "test\n"})
        collected = []
        engine = SearchEngine(
            root_dir=tmp,
            query="test",
            search_name=True,
            search_content=True,
            on_batch=collected.extend,
        )
        engine.stop()
        _, found, _ = engine.run()
        assert engine.is_stopped()
        assert found == 0 and not collected


def test_stop_mid_run_delivers_every_registered_result() -> None:
    """Regression test: cancelling must not lose results already counted."""
    with tempfile.TemporaryDirectory() as tmp:
        _write_tree(
            tmp,
            {f"file_{index}.txt": "needle\n" * 3 for index in range(1500)},
        )
        collected = []
        engine = SearchEngine(
            root_dir=tmp,
            query="needle",
            search_name=False,
            search_content=True,
            max_workers=8,
            on_batch=collected.extend,
        )

        threading.Thread(
            target=lambda: (time.sleep(0.03), engine.stop()),
            daemon=True,
        ).start()
        engine.run()

        # Sleep for late deliveries, then compare the engine counter with the
        # rows that actually reached the caller.
        time.sleep(0.1)
        assert engine.matches_found > 0
        assert len(collected) == engine.matches_found


def test_invalid_regex_raises() -> None:
    try:
        SearchEngine(root_dir=".", query="(", use_regex=True)
    except ValueError as exc:
        assert "Invalid regular expression" in str(exc)
    else:
        raise AssertionError("SearchEngine should reject an invalid regex")


def test_missing_root_and_empty_query() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        _, found, _ = SearchEngine(
            root_dir=os.path.join(tmp, "missing"),
            query="x",
        ).run()
        assert found == 0

        _, found, _ = SearchEngine(root_dir=tmp, query="").run()
        assert found == 0


# -----------------------------------------------------------------------------
# CLI parser
# -----------------------------------------------------------------------------

def test_cli_parser_flags() -> None:
    parser = build_parser()
    args = parser.parse_args(
        [".", "needle", "-c", "-r", "-s", "-e", "py,js", "-w", "4", "--max-results", "10"]
    )
    assert args.folder == "."
    assert args.query == "needle"
    assert args.content and args.regex and args.case_sensitive
    assert args.ext == "py,js"
    assert args.workers == 4
    assert args.max_results == 10
    assert args.no_ignore is False


def test_cli_print_mode() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        _write_tree(tmp, _sample_tree())

        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            status = main([tmp, "api_key", "--no-name", "-p"])
        lines = out.getvalue().splitlines()
        assert status == 0
        assert lines == sorted(lines)
        assert any(line.endswith("config_prod.json:3:\"api_key\": \"my_secret_token_123\"")
                   for line in lines)
        # --no-name means content only: no bare-path name rows.
        assert all(line.count(":") >= 2 for line in lines)

        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            status = main([tmp, "*.py", "-p"])
        assert status == 0
        assert out.getvalue().splitlines() == [os.path.join(tmp, "app_worker.py")]

        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            status = main([tmp, "no_such_term_anywhere", "-p", "-c"])
        assert status == 1
        assert out.getvalue() == ""


def test_cli_files_with_matches_and_null() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        _write_tree(
            tmp,
            {
                "config_hit.txt": "config appears once\nconfig appears twice\n",
                "other.txt": "config inside content\n",
            },
        )

        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            status = main([tmp, "config", "-c", "-l", "-0"])
        assert status == 0
        entries = [item for item in out.getvalue().split("\0") if item]
        assert entries == sorted(
            [
                os.path.join(tmp, "config_hit.txt"),
                os.path.join(tmp, "other.txt"),
            ]
        )

        try:
            with contextlib.redirect_stderr(io.StringIO()):
                main([tmp, "config", "-0"])
        except SystemExit as exc:
            assert exc.code == 2
        else:
            raise AssertionError("--null without --print or -l should exit with error")


def test_print_mode_broken_pipe() -> None:
    class BrokenWriter(io.StringIO):
        def __init__(self) -> None:
            super().__init__()
            self.write_called = False

        def write(self, s: str) -> int:
            self.write_called = True
            raise BrokenPipeError

    with tempfile.TemporaryDirectory() as tmp:
        _write_tree(tmp, {"alpha.txt": "hello\n"})
        args = build_parser().parse_args([tmp, "hello", "-c", "-p"])
        writer = BrokenWriter()
        assert run_print_mode(args, stdout=writer, stderr=io.StringIO()) == 0
        assert writer.write_called is True


def test_format_print_line() -> None:
    name_hit = SearchResult(1, "name", "/r/a/b.txt", "b.txt", "a/b.txt")
    content_hit = SearchResult(2, "content", "/r/a/b.txt", "b.txt", "a/b.txt", 7, "hi")
    assert format_print_line(name_hit, ".") == os.path.normpath("a/b.txt")
    assert format_print_line(content_hit, "/r") == f"{os.path.normpath('/r/a/b.txt')}:7:hi"


def test_installer_unknown_option_exits_with_error() -> None:
    script = Path(__file__).with_name("build_app.sh")
    result = subprocess.run(["bash", str(script), "--unknown-option"], capture_output=True, text=True, timeout=10)
    assert result.returncode == 1 and "Unknown option" in result.stdout


def test_macos_installer_preserves_old_app_on_failure() -> None:
    if sys.platform != "darwin":
        return
    for command in ("cp", "mv"):
        with tempfile.TemporaryDirectory(prefix="findfile installer ") as tmp:
            root = Path(tmp).resolve()
            script, target, tools, env = _installer_fixture(root)
            wrapper = tools / command
            if command == "cp":
                wrapper.write_text("#!/bin/bash\nexit 7\n")
            else:
                wrapper.write_text(
                    '#!/bin/bash\nif [[ "$1" == */FindFile.app && "$2" == */Applications/FindFile.app ]]; then exit 7; fi\n'
                    'exec /bin/mv "$@"\n'
                )
            wrapper.chmod(0o755)
            result = subprocess.run(
                ["bash", str(script), "--target", str(target), "--no-cli"],
                env=env, capture_output=True, text=True, timeout=30,
            )
            assert result.returncode != 0, result.stdout
            assert (target / "Contents" / "old-version.txt").read_text() == "keep old app\n"
            assert not list(target.parent.glob(".FindFile-build.*"))


def test_macos_installer_retains_backup_when_rollback_fails() -> None:
    if sys.platform != "darwin":
        return
    with tempfile.TemporaryDirectory(prefix="findfile installer ") as tmp:
        root = Path(tmp).resolve()
        script, target, tools, env = _installer_fixture(root)
        wrapper = tools / "mv"
        wrapper.write_text(
            '#!/bin/bash\nif [[ "$2" == */Applications/FindFile.app ]]; then exit 7; fi\n'
            'exec /bin/mv "$@"\n'
        )
        wrapper.chmod(0o755)
        result = subprocess.run(
            ["bash", str(script), "--target", str(target), "--no-cli"],
            env=env, capture_output=True, text=True, timeout=30,
        )
        assert result.returncode != 0 and "Backup retained at:" in result.stderr
        backups = list(target.parent.glob(".FindFile-build.*/previous.app"))
        assert len(backups) == 1
        assert (backups[0] / "Contents" / "old-version.txt").read_text() == "keep old app\n"


def test_macos_installer_replaces_bundle_and_uses_final_cli_path() -> None:
    if sys.platform != "darwin":
        return
    with tempfile.TemporaryDirectory(prefix="findfile installer ") as tmp:
        root = Path(tmp).resolve()
        script, target, _, env = _installer_fixture(root)
        result = subprocess.run(
            ["bash", str(script), "--target", str(target)],
            env=env, capture_output=True, text=True, timeout=30,
        )
        assert result.returncode == 0, result.stdout + result.stderr
        assert not (target / "Contents" / "old-version.txt").exists()
        info = plistlib.loads((target / "Contents" / "Info.plist").read_bytes())
        assert info["CFBundleShortVersionString"] == "9.9.9"
        assert not list(target.parent.glob(".FindFile-build.*"))
        cli = root / "home" / ".local" / "bin" / "findfile"
        result = subprocess.run([str(cli), "--version"], env=env, capture_output=True, text=True, timeout=30)
        assert result.returncode == 0 and result.stdout.strip() == "9.9.9"


def test_macos_installer_rejects_unrelated_bundle_and_symlink() -> None:
    if sys.platform != "darwin":
        return
    with tempfile.TemporaryDirectory(prefix="findfile installer ") as tmp:
        root = Path(tmp).resolve()
        script, target, _, env = _installer_fixture(root)
        plist = target / "Contents" / "Info.plist"
        plist.write_bytes(plistlib.dumps({"CFBundleIdentifier": "com.example.other"}))
        result = subprocess.run(
            ["bash", str(script), "--target", str(target), "--no-cli"],
            env=env, capture_output=True, text=True, timeout=30,
        )
        assert result.returncode != 0 and "not a FindFile bundle" in result.stdout
        assert (target / "Contents" / "old-version.txt").exists()
        alias = target.parent / "Alias.app"
        alias.symlink_to(target)
        result = subprocess.run(
            ["bash", str(script), "--target", str(alias), "--no-cli"],
            env=env, capture_output=True, text=True, timeout=30,
        )
        assert result.returncode != 0 and "symlink" in result.stdout
        assert alias.is_symlink() and (target / "Contents" / "old-version.txt").exists()


def test_cli_parser_defaults() -> None:
    args = build_parser().parse_args([])
    assert args.folder == "."
    assert args.query == ""
    assert not args.content and not args.regex
    assert not args.no_name and not args.print_only
    assert not args.files_with_matches and not args.null


# -----------------------------------------------------------------------------
# Textual UI (headless)
# -----------------------------------------------------------------------------

def test_app_search_and_counters() -> None:
    async def scenario() -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _write_tree(
                tmp,
                {
                    "alpha.py": "header\nhello world\n",
                    "beta.txt": "hello world\n",
                },
            )
            app = FindFileApp(initial_folder=tmp)
            async with app.run_test(size=(160, 50)) as pilot:
                await pilot.pause()
                await _run_ui_search(app, pilot, "hello", content=True)

                table = app.query_one("#results_table", DataTable)
                assert table.row_count == 2
                assert "Done" in _widget_text(app.query_one("#lbl_status", Label))
                assert "2 matches" in _widget_text(app.query_one("#pill_matches", Label))
                assert app.query_one("#empty_hint").display is False

    asyncio.run(scenario())


def test_apps_scope_searches_bundles_and_restores_folder() -> None:
    async def scenario() -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            folder = root / "Documents"
            apps = root / "Applications"
            tools = root / "bin"
            _write_tree(str(folder), {"editor_notes.txt": "notes\n"})
            _write_tree(str(apps), {"Editor.app/Contents/Info.plist": "metadata\n"})
            _write_tree(str(tools), {"editor-cli": "script\n"})
            app = FindFileApp(initial_folder=str(folder))
            async with app.run_test(size=(160, 50)) as pilot:
                await pilot.pause()
                app.query_one("#input_query", Input).value = "editor"
                with mock.patch("findfile.app_search_dirs", return_value=[str(apps), str(tools)]):
                    await pilot.click("#btn_apps")
                    await _wait_for_idle(app, pilot)
                    assert app.app_scope
                    assert {result.file_name for result in app.results_map.values()} == {
                        "Editor.app", "editor-cli",
                    }
                    assert app.query_one("#input_folder", Input).value == str(folder)
                    table = app.query_one("#results_table", DataTable)
                    bundle_row = next(
                        row for row in range(table.row_count)
                        if _cell_plain(table.get_row_at(row)[2]) == "Editor.app"
                    )
                    table.move_cursor(row=bundle_row)
                    table.focus()
                    await pilot.press("enter")
                    await pilot.pause()
                    assert isinstance(app.screen, FilePreviewModal)
                    preview = app.screen._build_preview_widget()
                    assert "Application bundle" in _widget_text(preview)
                    with mock.patch("findfile.open_file_in_system", return_value=True) as opener:
                        await pilot.press("o")
                        await pilot.pause()
                        opener.assert_called_once_with(str(apps / "Editor.app"))
                    await pilot.press("escape")
                    await pilot.click("#btn_apps")
                    await _wait_for_idle(app, pilot)
                assert not app.app_scope
                assert {result.file_name for result in app.results_map.values()} == {"editor_notes.txt"}

    asyncio.run(scenario())


def test_apps_scope_empty_query_and_missing_locations() -> None:
    async def scenario() -> None:
        with tempfile.TemporaryDirectory() as tmp:
            for locations in ([tmp], []):
                app = FindFileApp(initial_folder=tmp)
                messages = []
                app.notify = lambda message, **kwargs: messages.append(str(message))
                async with app.run_test(size=(160, 50)) as pilot:
                    await pilot.pause()
                    with mock.patch("findfile.app_search_dirs", return_value=locations):
                        await pilot.click("#btn_apps")
                        await pilot.pause()
                    assert not app.is_searching
                    if locations:
                        assert app.app_scope
                        assert app.focused is app.query_one("#input_query", Input)
                        assert "type a term" in _widget_text(app.query_one("#lbl_status", Label))
                    else:
                        assert not app.app_scope
                        assert any("No app folders" in message for message in messages)

    asyncio.run(scenario())


def test_app_compact_layout_keeps_apps_and_preview_controls_visible() -> None:
    async def scenario() -> None:
        for size in ((80, 24), (100, 30)):
            with tempfile.TemporaryDirectory() as tmp:
                _write_tree(tmp, {"Example.app/Contents/Info.plist": "metadata\n"})
                app = FindFileApp(initial_folder=tmp)
                async with app.run_test(size=size) as pilot:
                    await pilot.pause()
                    app.query_one("#input_query", Input).value = "Example"
                    with mock.patch("findfile.app_search_dirs", return_value=[tmp]):
                        assert await pilot.click("#btn_apps")
                        await _wait_for_idle(app, pilot)
                    table = app.query_one("#results_table", DataTable)
                    assert table.row_count == 1
                    assert table.content_region.height >= 2
                    button = app.query_one("#btn_apps")
                    assert button.region.right <= app.size.width
                    table.focus()
                    await pilot.press("enter")
                    await pilot.pause()
                    assert isinstance(app.screen, FilePreviewModal)
                    assert await pilot.click("#btn_close")
                    await pilot.pause()
                    assert not isinstance(app.screen, FilePreviewModal)
                    await pilot.resize_terminal(160, 50)
                    await pilot.pause()
                    assert not app.has_class("compact")

    asyncio.run(scenario())


def test_app_no_match_message() -> None:
    async def scenario() -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _write_tree(tmp, {"alpha.txt": "nothing here\n"})
            app = FindFileApp(initial_folder=tmp)
            async with app.run_test(size=(160, 50)) as pilot:
                await pilot.pause()
                await _run_ui_search(app, pilot, "absent-term", content=True)

                table = app.query_one("#results_table", DataTable)
                assert table.row_count == 0
                hint = _widget_text(app.query_one("#empty_hint"))
                assert "No matches" in hint
                assert app.query_one("#empty_hint").display is True

    asyncio.run(scenario())


def test_app_stopped_message() -> None:
    async def scenario() -> None:
        with tempfile.TemporaryDirectory() as tmp:
            app = FindFileApp(initial_folder=tmp)
            async with app.run_test(size=(160, 50)) as pilot:
                await pilot.pause()

                # Deterministic: finish a search that was stopped before start.
                app._last_query = "term"
                app._search_id += 1
                engine = SearchEngine(root_dir=tmp, query="term")
                engine.stop()
                app._finish_search_ui(app._search_id, engine, 0, 0, 0.01, None)
                await pilot.pause()

                assert "Stopped" in _widget_text(app.query_one("#lbl_status", Label))
                assert "stopped before any match" in _widget_text(
                    app.query_one("#empty_hint")
                ).lower()

    asyncio.run(scenario())


def test_app_invalid_regex_is_rejected() -> None:
    async def scenario() -> None:
        with tempfile.TemporaryDirectory() as tmp:
            app = FindFileApp(initial_folder=tmp)
            messages: list[str] = []
            app.notify = lambda message, **kwargs: messages.append(str(message))  # type: ignore[method-assign]

            async with app.run_test(size=(160, 50)) as pilot:
                await pilot.pause()
                app.query_one("#input_query", Input).value = "("
                app.query_one("#chk_regex", Checkbox).value = True
                app.start_search()
                await pilot.pause()

                assert app.is_searching is False
                assert any("Invalid regular expression" in message for message in messages)
                assert app.query_one("#results_table", DataTable).row_count == 0

    asyncio.run(scenario())


def test_app_clear_results() -> None:
    async def scenario() -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _write_tree(tmp, {"alpha.py": "hello\n"})
            app = FindFileApp(initial_folder=tmp)
            async with app.run_test(size=(160, 50)) as pilot:
                await pilot.pause()
                await _run_ui_search(app, pilot, "hello")

                app.clear_results()
                await pilot.pause()

                table = app.query_one("#results_table", DataTable)
                assert table.row_count == 0
                assert app.results_map == {}
                assert "cleared" in _widget_text(app.query_one("#lbl_status", Label)).lower()
                assert app.query_one("#empty_hint").display is True

    asyncio.run(scenario())


def test_app_sort_toggles_direction() -> None:
    async def scenario() -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _write_tree(
                tmp,
                {
                    "zeta.txt": "hit\n",
                    "alpha.txt": "hit\n",
                    "middle.txt": "hit\n",
                },
            )
            app = FindFileApp(initial_folder=tmp)
            async with app.run_test(size=(160, 50)) as pilot:
                await pilot.pause()
                await _run_ui_search(app, pilot, "hit", content=True)

                table = app.query_one("#results_table", DataTable)
                app.on_header_selected(_fake_header("name"))
                await pilot.pause()
                assert _cell_plain(table.get_row_at(0)[2]) == "alpha.txt"
                assert "▲" in _widget_text(app.query_one("#pill_sort", Label))
                assert app.query_one("#pill_sort").display is True

                app.on_header_selected(_fake_header("name"))
                await pilot.pause()
                assert _cell_plain(table.get_row_at(0)[2]) == "zeta.txt"
                assert "▼" in _widget_text(app.query_one("#pill_sort", Label))

    asyncio.run(scenario())


def test_app_preview_modal_opens_and_closes() -> None:
    async def scenario() -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _write_tree(tmp, {"alpha.py": "line one\nhello world\n"})
            app = FindFileApp(initial_folder=tmp)
            async with app.run_test(size=(160, 50)) as pilot:
                await pilot.pause()
                await _run_ui_search(app, pilot, "hello", content=True)

                result = next(iter(app.results_map.values()))
                app.push_screen(FilePreviewModal(result))
                await pilot.pause()
                assert isinstance(app.screen, FilePreviewModal)
                assert "alpha.py" in _widget_text(app.screen.query_one(".dialog_title"))

                await pilot.press("escape")
                await pilot.pause()
                assert not isinstance(app.screen, FilePreviewModal)

    asyncio.run(scenario())


def test_app_folder_picker_opens_and_confirms() -> None:
    async def scenario() -> None:
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "chosen"
            target.mkdir()
            app = FindFileApp(initial_folder=tmp)
            async with app.run_test(size=(160, 50)) as pilot:
                await pilot.pause()
                app.open_folder_picker()
                await pilot.pause()
                assert isinstance(app.screen, FolderPickerModal)

                field = app.screen.query_one("#modal_folder_input", Input)
                field.value = str(target)
                await pilot.press("enter")
                await pilot.pause()
                await pilot.pause()

                assert not isinstance(app.screen, FolderPickerModal)
                assert app.query_one("#input_folder", Input).value == str(target.resolve())

    asyncio.run(scenario())


def test_app_initial_query_autostarts() -> None:
    async def scenario() -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _write_tree(tmp, {"alpha.txt": "hello\n", "beta.txt": "bye\n"})
            app = FindFileApp(initial_folder=tmp, initial_query="alpha")
            async with app.run_test(size=(160, 50)) as pilot:
                await pilot.pause()
                await _wait_for_idle(app, pilot)

                table = app.query_one("#results_table", DataTable)
                assert table.row_count == 1
                assert _cell_plain(table.get_row_at(0)[2]) == "alpha.txt"

    asyncio.run(scenario())


def test_app_renders_markup_like_file_names_literally() -> None:
    async def scenario() -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _write_tree(tmp, {"[red]evil.txt": "hello\n"})
            app = FindFileApp(initial_folder=tmp)
            async with app.run_test(size=(160, 50)) as pilot:
                await pilot.pause()
                await _run_ui_search(app, pilot, "evil")

                table = app.query_one("#results_table", DataTable)
                assert table.row_count == 1
                assert _cell_plain(table.get_row_at(0)[2]) == "[red]evil.txt"

    asyncio.run(scenario())


def test_app_slash_focuses_the_search_field() -> None:
    async def scenario() -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _write_tree(tmp, {"alpha.txt": "hello\n"})
            app = FindFileApp(initial_folder=tmp)
            async with app.run_test(size=(160, 50)) as pilot:
                await pilot.pause()
                await _run_ui_search(app, pilot, "hello")

                table = app.query_one("#results_table", DataTable)
                table.focus()
                await pilot.pause()
                await pilot.press("/")
                await pilot.pause()

                assert app.focused is app.query_one("#input_query", Input)

    asyncio.run(scenario())


def test_app_help_modal_opens_and_closes() -> None:
    async def scenario() -> None:
        with tempfile.TemporaryDirectory() as tmp:
            app = FindFileApp(initial_folder=tmp)
            async with app.run_test(size=(160, 50)) as pilot:
                await pilot.pause()
                app.action_show_help()
                await pilot.pause()
                assert isinstance(app.screen, HelpModal)

                await pilot.press("escape")
                await pilot.pause()
                assert not isinstance(app.screen, HelpModal)

                app.action_show_help()
                await pilot.pause()
                assert isinstance(app.screen, HelpModal)
                await pilot.press("q")
                await pilot.pause()
                assert not isinstance(app.screen, HelpModal)

    asyncio.run(scenario())


def test_app_down_arrow_focuses_results_and_sort_keeps_selection() -> None:
    async def scenario() -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _write_tree(
                tmp,
                {
                    "zeta.txt": "hit\n",
                    "alpha.txt": "hit\n",
                    "middle.txt": "hit\n",
                },
            )
            app = FindFileApp(initial_folder=tmp)
            async with app.run_test(size=(160, 50)) as pilot:
                await pilot.pause()
                await _run_ui_search(app, pilot, "hit", content=True)

                search_input = app.query_one("#input_query", Input)
                search_input.focus()
                await pilot.pause()
                await pilot.press("down")
                await pilot.pause()

                table = app.query_one("#results_table", DataTable)
                assert app.focused is table

                table.move_cursor(row=1)
                await pilot.pause()
                chosen = app.get_selected_result()
                assert chosen is not None

                app.on_header_selected(_fake_header("name"))
                await pilot.pause()
                after_sort = app.get_selected_result()
                assert after_sort is not None
                assert after_sort.idx == chosen.idx

                app.push_screen(FilePreviewModal(after_sort, query="hit"))
                await pilot.pause()
                assert isinstance(app.screen, FilePreviewModal)
                await pilot.press("q")
                await pilot.pause()
                assert not isinstance(app.screen, FilePreviewModal)

    asyncio.run(scenario())


# -----------------------------------------------------------------------------
# Plain-Python runner (pytest also discovers the same functions)
# -----------------------------------------------------------------------------

if __name__ == "__main__":
    tests = [
        (name, value)
        for name, value in sorted(globals().items())
        if name.startswith("test_") and callable(value)
    ]
    failures = 0
    for name, test in tests:
        try:
            test()
        except Exception:  # noqa: BLE001 - the runner reports every failure
            failures += 1
            print(f"FAIL {name}")
            traceback.print_exc()
        else:
            print(f"PASS {name}")

    print(f"\n{len(tests) - failures}/{len(tests)} tests passed.")
    raise SystemExit(1 if failures else 0)

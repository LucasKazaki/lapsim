"""Cross-check the offline map against the Python source it documents."""

from __future__ import annotations

import ast
import hashlib
import importlib.util
import io
import json
import os
import re
import shutil
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest

REPO = Path(__file__).resolve().parents[1]
MAP = REPO / "docs" / "simulator_flowchart"
spec = importlib.util.spec_from_file_location("flowchart_inventory", MAP / "generate_inventory.py")
inventory_module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(inventory_module)


def walk(node):
    yield node
    for child in node.get("children", []):
        yield from walk(child)


@pytest.fixture(scope="module")
def inventory():
    return inventory_module.build_catalog()


@pytest.fixture
def inventory_cli(tmp_path, monkeypatch):
    source = tmp_path / "src" / "fixture.py"
    source.parent.mkdir()
    source.write_text("π_n = 1\n", encoding="utf-8", newline="\n")
    target = tmp_path / "source-inventory.js"
    monkeypatch.setattr(inventory_module, "REPO", tmp_path)
    monkeypatch.setattr(inventory_module, "TARGET", target)
    monkeypatch.setattr(sys, "argv", ["generate_inventory.py"])
    return target, source


@pytest.mark.parametrize("newline", (b"\n", b"\r\n"), ids=("LF", "CRLF"))
def test_inventory_main_preserves_current_bytes_and_mtime(inventory_cli, newline, monkeypatch):
    target, _ = inventory_cli
    current = inventory_module.serialize(inventory_module.build_catalog()).encode("utf-8")
    target.write_bytes(current.replace(b"\n", newline))
    # Use a clearly older timestamp, capturing the filesystem's own precision.
    os.utime(target, ns=(946684800_000000000, 946684800_000000000))
    before = target.read_bytes(), target.stat().st_mtime_ns
    assert inventory_module.main() == 0
    assert (target.read_bytes(), target.stat().st_mtime_ns) == before
    monkeypatch.setattr(sys, "argv", ["generate_inventory.py", "--check"])
    assert inventory_module.main() == 0
    assert (target.read_bytes(), target.stat().st_mtime_ns) == before


@pytest.mark.parametrize("initial", ("missing", "stale", "invalid_utf8", "bom"))
def test_inventory_main_regenerates_missing_stale_or_corrupt_output(inventory_cli, initial):
    target, _ = inventory_cli
    expected = inventory_module.serialize(inventory_module.build_catalog()).encode("utf-8")
    original = {
        "stale": b"stale generated catalog\r\n",
        "invalid_utf8": b"\xff\xfecorrupt UTF-8",
        "bom": b"\xef\xbb\xbf" + expected,
    }
    if initial != "missing":
        target.write_bytes(original[initial])
    assert inventory_module.main() == 0
    assert target.read_bytes() == expected


def test_inventory_main_refreshes_catalog_after_real_source_change(inventory_cli):
    target, source = inventory_cli
    before = inventory_module.serialize(inventory_module.build_catalog()).encode("utf-8")
    target.write_bytes(before.replace(b"\n", b"\r\n"))
    source.write_text("π_n = 2\n", encoding="utf-8", newline="\n")
    expected = inventory_module.serialize(inventory_module.build_catalog()).encode("utf-8")
    assert expected != before
    assert inventory_module.main() == 0
    assert target.read_bytes() == expected


@pytest.mark.parametrize("initial", (None, b"stale catalog\r\n", b"\xff\xfecorrupt UTF-8"))
def test_inventory_check_rejects_missing_stale_or_corrupt_without_writing(
    inventory_cli, initial, monkeypatch, capsys
):
    target, _ = inventory_cli
    before = None
    if initial is not None:
        target.write_bytes(initial)
        os.utime(target, ns=(946684800_000000000, 946684800_000000000))
        before = target.read_bytes(), target.stat().st_mtime_ns
    monkeypatch.setattr(sys, "argv", ["generate_inventory.py", "--check"])
    assert inventory_module.main() == 1
    assert "Source inventory is stale" in capsys.readouterr().out
    if initial is None:
        assert not target.exists()
    else:
        assert (target.read_bytes(), target.stat().st_mtime_ns) == before


@pytest.mark.parametrize("initial", ["missing", "stale", "invalid_utf8", "bom"])
def test_stale_check_reports_required_utf8(inventory_cli, initial, monkeypatch, capsys):
    target, _ = inventory_cli
    content = inventory_module.serialize(inventory_module.build_catalog())
    required = content.encode("utf-8")
    assert len(required) > len(content)  # The fixture includes π.
    if initial != "missing":
        target.write_bytes({
            "stale": b"unrelated old catalog\r\n" * 1000,
            "invalid_utf8": b"\xff",
            "bom": b"\xef\xbb\xbf" + required,
        }[initial])
    before = _inventory_snapshot(target)
    monkeypatch.setattr(sys, "argv", ["generate_inventory.py", "--check"])
    monkeypatch.setattr(inventory_module, "uuid4", lambda: pytest.fail("unexpected staging"))
    assert inventory_module.main() == 1
    output = capsys.readouterr().out
    assert output == (
        f"Source inventory is stale. Required UTF-8 bytes={len(required)} "
        f"sha256={hashlib.sha256(required).hexdigest()}\n"
    )
    assert len(output) < 150
    assert _inventory_snapshot(target) == before


def _inventory_snapshot(path):
    if not path.exists():
        return None
    return path.read_bytes(), path.stat().st_mtime_ns


@pytest.mark.parametrize("initial", ["prior", "absent"])
@pytest.mark.parametrize("phase", [
    "short", "interrupt", "close", "changed", "trailing",
    "reader_close", "swapped", "replace", "success",
])
def test_inventory_refresh_publication(inventory_cli, initial, phase, monkeypatch):
    target, _ = inventory_cli
    required = inventory_module.serialize(inventory_module.build_catalog()).encode("utf-8")
    if initial == "prior":
        target.write_bytes(b"old catalog\r\n")
        os.utime(target, ns=(946684800_000000000, 946684800_000000000))
    before = _inventory_snapshot(target)
    events, stages = [], []
    original_open = Path.open

    @contextmanager
    def writer(path):
        try:
            with original_open(path, "xb") as stream:
                def write(data):
                    events.append("write")
                    assert data == required
                    if phase == "short":
                        return stream.write(data[:-1])
                    if phase == "interrupt":
                        stream.write(data[:7])
                        raise KeyboardInterrupt
                    if phase == "changed":
                        return stream.write(b"!" + data[1:])
                    if phase == "trailing":
                        return stream.write(data + b"!") - 1
                    return stream.write(data)

                yield SimpleNamespace(fileno=stream.fileno, write=write)
        finally:
            events.append("writer closed")
        if phase == "close":
            raise OSError("writer close failed")
        if phase == "swapped":
            foreign = path.with_name("other.tmp")
            with original_open(foreign, "xb") as other:
                other.write(required)
            os.replace(foreign, path)  # Same bytes, new file identity.

    @contextmanager
    def reader(path):
        events.append("read")
        with original_open(path, "rb") as stream:
            yield stream
        events.append("reader closed")
        if phase == "reader_close":
            raise OSError("reader close failed")

    def tracked_open(path, mode="r", *args, **kwargs):
        if mode == "xb":
            assert path.parent == target.parent and path != target
            stages.append(path)
            return writer(path)
        if mode == "rb" and path in stages:
            return reader(path)
        return original_open(path, mode, *args, **kwargs)

    def publish(path, destination):
        events.append("replace")
        assert stages == [path] and destination == target
        assert _inventory_snapshot(target) == before
        with original_open(path, "rb") as stream:
            assert stream.read() == required
        if phase == "replace":
            raise OSError("replace failed")
        os.replace(path, destination)

    monkeypatch.setattr(Path, "open", tracked_open)
    monkeypatch.setattr(inventory_module, "replace", publish)
    if phase == "success":
        assert inventory_module.main() == 0
        assert target.read_bytes() == required
    else:
        with pytest.raises(KeyboardInterrupt if phase == "interrupt" else OSError):
            inventory_module.main()
        assert _inventory_snapshot(target) == before
    expected = ["write", "writer closed"]
    if phase not in {"short", "interrupt", "close", "swapped"}:
        expected.extend(["read", "reader closed"])
    if phase in {"replace", "success"}:
        expected.append("replace")
    assert events == expected
    assert len(stages) == 1
    if phase == "swapped":
        with original_open(stages[0], "rb") as other:
            assert other.read() == required
    else:
        assert not stages[0].exists()


def test_inventory_stage_collision_preserves_foreign_file(inventory_cli, monkeypatch):
    target, _ = inventory_cli
    monkeypatch.setattr(inventory_module, "uuid4", lambda: SimpleNamespace(hex="fixed"))
    foreign = target.with_name(f".{target.name}.fixed.tmp")
    foreign.write_bytes(b"other export")
    before = _inventory_snapshot(foreign)
    with pytest.raises(FileExistsError):
        inventory_module.main()
    assert _inventory_snapshot(foreign) == before
    assert not target.exists()


def test_inventory_cleanup_skips_displaced_stage(inventory_cli, monkeypatch):
    target, _ = inventory_cli
    target.write_bytes(b"stale")
    before = _inventory_snapshot(target)
    foreign = target.with_name("other.tmp")
    foreign.write_bytes(b"unrelated")
    stages = []

    def fail_after_swap(stage, destination):
        stages.append(stage)
        os.replace(foreign, stage)
        raise OSError("replacement refused")

    monkeypatch.setattr(inventory_module, "replace", fail_after_swap)
    with pytest.raises(OSError, match="replacement refused"):
        inventory_module.main()
    assert _inventory_snapshot(target) == before
    assert len(stages) == 1 and stages[0].read_bytes() == b"unrelated"


def test_inventory_cleanup_error_keeps_primary_failure(inventory_cli, monkeypatch):
    target, _ = inventory_cli
    target.write_bytes(b"stale")
    before = _inventory_snapshot(target)
    stages = []

    def fail_replace(stage, destination):
        stages.append(stage)
        raise OSError("replace refused")

    def fail_cleanup(stage, *args, **kwargs):
        assert stages == [stage]
        raise PermissionError("cleanup refused")

    monkeypatch.setattr(inventory_module, "replace", fail_replace)
    with monkeypatch.context() as cleanup:
        cleanup.setattr(Path, "unlink", fail_cleanup)
        with pytest.raises(OSError, match="replace refused") as problem:
            inventory_module.main()
    assert "cleanup refused" in problem.value.__notes__[0]
    assert len(stages) == 1 and stages[0].is_file()
    assert _inventory_snapshot(target) == before


def test_inventory_unverifiable_identity_keeps_prior_catalog(inventory_cli, monkeypatch):
    target, _ = inventory_cli
    target.write_bytes(b"stale")
    before = _inventory_snapshot(target)
    monkeypatch.setattr(inventory_module, "uuid4", lambda: SimpleNamespace(hex="unknown"))
    monkeypatch.setattr(inventory_module, "fstat", lambda _: SimpleNamespace(st_ino=0))
    with pytest.raises(OSError, match="Cannot identify staged inventory"):
        inventory_module.main()
    assert _inventory_snapshot(target) == before
    assert target.with_name(f".{target.name}.unknown.tmp").read_bytes() == b""


def bounded_stdlib_segment(lines, node):
    """Keep the independent stdlib oracle without rescanning unrelated lines."""
    start = node.lineno - 1
    span = "".join(lines[start:node.end_lineno])
    location = SimpleNamespace(
        lineno=1,
        end_lineno=node.end_lineno - start,
        col_offset=node.col_offset,
        end_col_offset=node.end_col_offset,
    )
    return ast.get_source_segment(span, location)


@pytest.mark.parametrize("newline", ("\n", "\r\n", "\r"))
@pytest.mark.parametrize("trailing_newline", (False, True))
def test_source_segments_match_stdlib_with_utf8_and_multiline_source(
    newline, trailing_newline
):
    # Columns count UTF-8 bytes, not characters. The non-newline separators
    # inside a string must not become parser line boundaries.
    text = (
        "π = 3; value = π + 1\n"
        "class Sample:\n"
        "    def compute(self, café=2):\n"
        "        text = '''é\f\v\u0085\u2028\u2029\n"
        "        😀'''\n"
        "        result = (\n"
        "            café + π\n"
        "        )\n"
        "        return result, text\n"
    ).replace("\n", newline)
    if not trailing_newline:
        text = text.removesuffix(newline)
    catalog = inventory_module.Catalog("fixture.py", text)
    lines = list(io.StringIO(text, newline=""))
    for node in ast.walk(ast.parse(text)):
        if getattr(node, "end_lineno", None) is not None:
            expected = ast.get_source_segment(text, node)
            assert catalog.snippet(node) == (expected or ast.unparse(node))
            assert bounded_stdlib_segment(lines, node) == expected
    # Definitions keep the original declaration-line behavior as well.
    children = catalog.scope(ast.parse(text).body, "")
    for node in walk({"children": children}):
        if "declaration" in node:
            assert node["declaration"] == text.splitlines()[node["sources"][0]["line"] - 1].strip()


def test_source_segment_falls_back_for_nodes_without_locations():
    catalog = inventory_module.Catalog("fixture.py", "value = 1\n")
    node = ast.Name(id="generated", ctx=ast.Load())
    assert catalog.snippet(node) == ast.unparse(node)


def test_source_catalog_is_current(inventory):
    # A stale catalog can be several megabytes. Keep the equality check exact
    # without asking pytest to compute an enormous character-by-character diff.
    if inventory_module.TARGET.read_text(encoding="utf-8") != inventory_module.serialize(inventory):
        pytest.fail(
            "Source catalog is stale; run python docs/simulator_flowchart/generate_inventory.py",
            pytrace=False,
        )


def test_stale_catalog_failure_has_a_bounded_diagnostic(tmp_path, monkeypatch):
    target = tmp_path / "source-inventory.js"
    target.write_text("saved source expression\n" * 1000, encoding="utf-8")
    monkeypatch.setattr(inventory_module, "TARGET", target)
    monkeypatch.setattr(inventory_module, "serialize", lambda _: "updated source expression\n" * 1000)
    with pytest.raises(pytest.fail.Exception, match="Source catalog is stale") as failure:
        test_source_catalog_is_current({})
    assert len(str(failure.value)) < 150


def test_source_catalog_covers_all_modules_declarations_and_exact_expressions(inventory):
    files = sorted([*(REPO / "src").rglob("*.py"), *(REPO / "web").glob("*.py")])
    assert inventory["counts"]["modules"] == len(files)
    assert {item["path"] for item in inventory["sources"]} == {file.relative_to(REPO).as_posix() for file in files}
    nodes = list(walk(inventory["root"]))
    recorded = {
        (node["sources"][0]["path"], expression["line"], expression["text"])
        for node in nodes
        for expression in node.get("expressions", [])
    }
    function_count = 0
    for file in files:
        path = file.relative_to(REPO).as_posix()
        text = file.read_bytes().decode("utf-8-sig").replace("\r\n", "\n")
        lines = list(io.StringIO(text, newline=""))
        for item in ast.walk(ast.parse(text)):
            if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                function_count += 1
            if isinstance(item, (ast.Assign, ast.AnnAssign, ast.AugAssign)):
                assert (path, item.lineno, bounded_stdlib_segment(lines, item)) in recorded, (path, item.lineno)
            if isinstance(item, (ast.If, ast.While)):
                assert (path, item.test.lineno, bounded_stdlib_segment(lines, item.test)) in recorded, (path, item.lineno)
            if isinstance(item, ast.Return) and item.value:
                assert (path, item.lineno, bounded_stdlib_segment(lines, item)) in recorded, (path, item.lineno)
    assert inventory["counts"]["solver"] == function_count


def test_units_do_not_guess_unknown_quantities():
    unit = inventory_module.unit_metadata
    assert unit("normal_load_n")["unit"] == "N"
    assert unit("air_density_kgpm3")["unit"] == "kg/m³"
    assert unit("curvature_per_m")["unit"] == "1/m"
    assert unit("yaw_inertia_kg_m2")["unit"] == "kg·m²"
    assert unit("enabled", "bool")["unit"] == "boolean"
    for name in ("r", "q", "arbitrary", "matrix", "values"):
        assert unit(name)["unit"] == "not declared"


def test_offline_map_integrity_and_equation_disclosure():
    node_exe = shutil.which("node")
    if node_exe is None:
        pytest.skip("Node.js is needed only for map-data integrity, not the simulator")
    scripts = re.findall(r'<script src="([^"]+)"', (MAP / "index.html").read_text(encoding="utf-8"))
    assert all(not script.startswith(("http:", "https:")) for script in scripts)
    code = r"""
const fs = require('fs'), vm = require('vm'), assert = require('assert'), path = require('path');
const directory = process.argv[1], scripts = JSON.parse(process.argv[2]);
const context = vm.createContext({window: {}});
for (const script of scripts.filter(p => p.startsWith('data/') || p === 'data.js')) vm.runInContext(fs.readFileSync(path.join(directory, script), 'utf8'), context, {filename:script});
const root = context.window.LAPSIM_FLOWCHART_DATA.root, nodes = [];
function visit(n) {nodes.push(n); for(const child of n.children || []) visit(child);}
visit(root);
const ids = new Set();
for (const n of nodes) {assert(n.id && n.title && n.kind && n.status); assert(!ids.has(n.id), `Duplicate id ${n.id}`); ids.add(n.id);}
for (const n of nodes) {
  for (const id of n.related || []) assert(ids.has(id), `Missing related id ${id}`);
  for (const source of n.sources || []) {
    assert(fs.existsSync(path.join(directory, '../..', source.path)), `Missing source ${source.path}`);
    if(source.catalogId) assert(ids.has(source.catalogId));
  }
  if(n.equations && n.equations.length && !/-eq-\d+$/.test(n.id)) {
    assert((n.children || []).some(child => child.id.startsWith(n.id+'-eq-')), `No equation disclosure in ${n.id}`);
  }
}
const find = id => nodes.find(n => n.id===id);
assert(find('aero-pressure-eq-1').children.some(n=>n.variable.name==='rho' && n.variable.unit==='kg/m\u00b3'));
assert(find('planar-slip-eq-2').children.some(n=>n.variable.name==='kappa' && n.variable.unit==='dimensionless'));
assert(find('battery-current-root').equations.some(e=>e.includes('2*P_request')));
assert(!find('rl-objective-eq-2').children.some(n=>n.variable.name==='m'));
assert(find('rl-audit-bound-eq-2').children.some(n=>n.variable.name==='r' && n.variable.unit==='m'));
assert(find('source-catalog').children.length >= 77);
console.log(JSON.stringify({nodes:nodes.length, variables:nodes.filter(n=>n.kind==='variable').length}));
"""
    result = subprocess.run([node_exe, "-e", code, str(MAP), json.dumps(scripts)], text=True, encoding="utf-8", capture_output=True, timeout=30)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["variables"] > 6000


@pytest.mark.parametrize("initial", ["prior", "absent"])
@pytest.mark.parametrize("ownership", ["owned", "swapped"])
@pytest.mark.parametrize("role", ["writer", "reader"])
@pytest.mark.parametrize("error_type", [KeyboardInterrupt, OSError], ids=["interrupt", "io"])
def test_inventory_operation_and_close_fail(inventory_cli, initial, ownership, role, error_type, monkeypatch):
    target, _ = inventory_cli
    if initial == "prior":
        target.write_bytes(b"old catalog\r\n")
        os.utime(target, ns=(946684800_000000000, 946684800_000000000))
    before = _inventory_snapshot(target)
    foreign = target.with_name("unrelated.tmp")
    foreign.write_bytes(b"unrelated file")
    unrelated = _inventory_snapshot(foreign)
    primary = error_type("operation failed")
    secondary = OSError("close failed during unwinding")
    fault_mode = "xb" if role == "writer" else "rb"
    original_open = Path.open
    stages, operations, exits, replacements = [], [], [], []

    class FaultyStream:
        def __enter__(self):
            self.stream = original_open(stages[0], fault_mode)
            return self

        def fileno(self):
            return self.stream.fileno()

        def write(self, data):
            self.stream.write(data[:7])
            operations.append("writer")
            raise primary

        def read(self, size):
            self.stream.read(min(size, 7))
            operations.append("reader")
            raise primary

        def __exit__(self, exc_type, error, traceback):
            exits.append((error, self.stream))
            self.stream.close()
            if ownership == "swapped":
                stages[0].unlink()
                foreign.rename(stages[0])
            raise secondary

    def tracked_open(path, mode="r", *args, **kwargs):
        if mode == "xb":
            stages.append(path)
        if path in stages and mode == fault_mode:
            return FaultyStream()
        return original_open(path, mode, *args, **kwargs)

    with monkeypatch.context() as faults:
        faults.setattr(Path, "open", tracked_open)
        faults.setattr(inventory_module, "replace", lambda *args: replacements.append(args))
        with pytest.raises(error_type) as problem:
            inventory_module.main()

    assert problem.value is primary
    assert primary.__notes__ == [f"Inventory {role} close failed (OSError: {secondary})"]
    assert operations == [role]
    assert len(exits) == 1 and exits[0][0] is primary and exits[0][1].closed
    assert replacements == []
    assert _inventory_snapshot(target) == before
    assert len(stages) == 1
    if ownership == "swapped":
        assert not foreign.exists()
        assert _inventory_snapshot(stages[0]) == unrelated
    else:
        assert not stages[0].exists()
        assert _inventory_snapshot(foreign) == unrelated

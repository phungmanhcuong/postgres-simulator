"""The documentation is part of the product: the example in the README runs and prints what the README shows, the
generated pages are up to date, and links between pages resolve."""
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))

import gen_docs  # noqa: E402

DOCS = [ROOT / "README.md", ROOT / "CONTRIBUTING.md", *sorted((ROOT / "docs").glob("*.md"))]


def test_readme_example_is_the_file_and_prints_what_is_shown():
    text = (ROOT / "README.md").read_text()
    code = re.search(r"<!-- file: examples/quickstart.py -->\n```python\n(.*?)\n```", text, re.S).group(1)
    shown = re.search(r"<!-- output: examples/quickstart.py -->\n```text\n(.*?)\n```", text, re.S).group(1)
    assert code == (ROOT / "examples/quickstart.py").read_text().rstrip()
    run = subprocess.run([sys.executable, "examples/quickstart.py"], cwd=ROOT, capture_output=True, text=True)
    assert run.returncode == 0, run.stderr[-1500:]
    assert run.stdout.rstrip() == shown


@pytest.mark.parametrize("path", list(gen_docs.outputs()), ids=lambda p: p.relative_to(ROOT).as_posix())
def test_generated_docs_are_up_to_date(path):
    assert path.read_text() == gen_docs.outputs()[path], f"run: python tools/gen_docs.py ({path.name})"


@pytest.mark.parametrize("path", DOCS, ids=lambda p: p.relative_to(ROOT).as_posix())
def test_relative_links_resolve(path):
    for target in re.findall(r"\]\(([^)#]+)(?:#[^)]*)?\)", path.read_text()):
        if "://" in target or target.startswith("mailto:"):
            continue
        assert (path.parent / target).exists(), f"{path.name}: broken link {target}"


GUIDES = ["docs/recipes.md"]


def python_blocks(page: str) -> list:
    return re.findall(r"^```python\n(.*?)\n```", (ROOT / page).read_text(), re.S | re.M)


@pytest.mark.parametrize("page", GUIDES)
def test_every_python_block_runs(page, tmp_path):
    """Blocks of one page share a namespace, in order (recipes start with a helper). A block that defines test_
    functions is run by pytest with the package's fixtures; the README example is checked above."""
    shared: dict = {}
    import importlib.util
    for i, code in enumerate(python_blocks(page)):
        if "<!-- file:" in code:
            continue
        if "from moto import" in code and importlib.util.find_spec("moto") is None:
            continue                     # the moto examples run where moto is installed (pip install .[compare])
        if re.search(r"^def test_", code, re.M):
            path = tmp_path / f"test_block_{i}.py"
            path.write_text(code + "\n")
            from conftest import PLUGIN_INSTALLED
            plugin = [] if PLUGIN_INSTALLED else ["-p", "postgres_simulator.pytest_plugin"]
            run = subprocess.run([sys.executable, "-m", "pytest", "-q", *plugin, str(path)],
                                 capture_output=True, text=True, cwd=tmp_path, env={**os.environ, "PYTHONPATH": str(ROOT)})
            assert run.returncode == 0, f"{page} block {i}:\n{run.stdout[-1500:]}"
            continue
        exec(compile(code, f"{page}#block{i}", "exec"), shared)

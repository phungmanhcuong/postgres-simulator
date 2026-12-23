"""The documentation is part of the product: the example in the README runs and prints what the README shows, the
generated pages are up to date, links between pages resolve, and every Python block of the guides runs.

Written as stories (mockkit): Given / When / Then."""
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest
from mockkit.story import feature

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))

import gen_docs  # noqa: E402

pytestmark = feature("Documentation")

DOCS = [ROOT / "README.md", ROOT / "CONTRIBUTING.md", *sorted((ROOT / "docs").glob("*.md"))]
GUIDES = ["docs/recipes.md"]


def test_readme_example_is_the_file_and_prints_what_is_shown(story):
    """A reader who copies the README example gets the output the README shows."""
    story.given("the README's 30-second example and the output it shows")
    text = (ROOT / "README.md").read_text()
    code = re.search(r"<!-- file: examples/quickstart.py -->\n```python\n(.*?)\n```", text, re.S).group(1)
    shown = re.search(r"<!-- output: examples/quickstart.py -->\n```text\n(.*?)\n```", text, re.S).group(1)

    with story.when("examples/quickstart.py is run") as run:
        run.value = subprocess.run([sys.executable, "examples/quickstart.py"], cwd=ROOT, capture_output=True,
                                   text=True)

    with story.then("the example in the README is that file"):
        assert code == (ROOT / "examples/quickstart.py").read_text().rstrip()
    with story.then("it runs and prints what the README shows"):
        assert run.value.returncode == 0, run.value.stderr[-1500:]
        assert run.value.stdout.rstrip() == shown


@pytest.mark.parametrize("path", list(gen_docs.outputs()), ids=lambda p: p.relative_to(ROOT).as_posix())
def test_generated_docs_are_up_to_date(story, path):
    """A generated page shows the current numbers."""
    story.given(f"{path.name} as committed")
    with story.when("tools/gen_docs.py writes it again from the data") as written:
        written.value = gen_docs.outputs()[path]
    with story.then("nothing changes"):
        assert path.read_text() == written.value, f"run: python tools/gen_docs.py ({path.name})"


@pytest.mark.parametrize("path", DOCS, ids=lambda p: p.relative_to(ROOT).as_posix())
def test_relative_links_resolve(story, path):
    """Every link between pages leads somewhere."""
    story.given(f"the page {path.name}")
    with story.when("its relative links are collected") as links:
        links.value = [t for t in re.findall(r"\]\(([^)#]+)(?:#[^)]*)?\)", path.read_text())
                       if "://" not in t and not t.startswith("mailto:")]
    with story.then("each one names a file that exists"):
        broken = [t for t in links.value if not (path.parent / t).exists()]
        assert broken == [], f"{path.name}: broken links {broken}"


def python_blocks(page: str) -> list:
    return re.findall(r"^```python\n(.*?)\n```", (ROOT / page).read_text(), re.S | re.M)


def run_blocks(page: str, tmp_path: Path):
    """Blocks of one page share a namespace, in order (recipes start with a helper). A block that defines test_
    functions is run by pytest with the package's fixtures."""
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


@pytest.mark.parametrize("page", GUIDES)
def test_every_python_block_runs(story, page, tmp_path):
    """Every Python example in a guide works as copied."""
    story.given(f"the Python blocks of {page}")
    with story.when("they are run in order (test blocks with pytest)") as ran:
        run_blocks(page, tmp_path)
    with story.then("none of them fails"):
        assert not ran.raised(Exception)

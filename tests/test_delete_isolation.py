"""check_delete_isolation.py: the image build fails if code that deletes, moves or overwrites files
appears anywhere but worker.py."""
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
SCRIPT = REPO / "check_delete_isolation.py"


def run(folder: Path) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, str(folder / SCRIPT.name)], capture_output=True, text=True)


@pytest.fixture
def app_dir(tmp_path) -> Path:
    """A copy of the check next to one clean module and a worker.py that deletes."""
    shutil.copy(SCRIPT, tmp_path)
    (tmp_path / "clean.py").write_text("import os\n\ndef size(p):\n    return os.path.getsize(p)\n")
    (tmp_path / "worker.py").write_text("import os, shutil\nos.remove('x')\nshutil.rmtree('y')\n")
    return tmp_path


def test_this_repository_passes():
    result = run(REPO)
    assert result.returncode == 0, result.stdout
    assert "ok" in result.stdout


def test_clean_app_passes(app_dir):
    result = run(app_dir)
    assert result.returncode == 0, result.stdout


@pytest.mark.parametrize("line", [
    "os.remove(path)",
    "os.unlink(path)",
    "path.unlink()",
    "path.unlink(missing_ok=True)",
    "shutil.rmtree(folder)",
    "os.rmdir(folder)",
    "os.removedirs(folder)",
    "os.rename(a, b)",
    "os.replace(a, b)",
    "src.rename(dest)",
    "src.replace(dest)",
    "src.replace(target_path)",
    "shutil.move(a, b)",
    "os.truncate(path, 0)",
    "open(path, 'w')",
    "open(path, \"wb\")",
    "open(path, 'a')",
    "open(path, 'w+')",
    "upload.save(path)",
])
def test_delete_move_or_overwrite_outside_worker_fails(app_dir, line):
    (app_dir / "web.py").write_text(f"import os, shutil\n\ndef go(path, a, b, src, dest, folder, upload, target_path):\n    {line}\n")

    result = run(app_dir)

    assert result.returncode == 1
    assert "web.py:4" in result.stdout


@pytest.mark.parametrize("line", [
    "text.replace('a', 'b')",          # a string's replace is not a file operation
    "open(path, 'rb')",
    "open(path, 'xb')",                # x never overwrites
    "removed = 0",
])
def test_harmless_lines_pass(app_dir, line):
    (app_dir / "web.py").write_text(f"def go(path, text):\n    {line}\n")

    result = run(app_dir)

    assert result.returncode == 0, result.stdout


@pytest.mark.parametrize("line", [
    "Path(path).write_text('')",
    "Path(path).write_bytes(b'')",
    "shutil.copyfile(a, path)",
    "copyfile(a, path)",
    "shutil.copy(a, path)",
    "shutil.copy2(a, path)",
    "shutil.copytree(a, path)",
    "open(path, mode='r+')",
    "open(path, 'rb+')",
    "open(path, 'r+b')",
    "open(path, 'ab')",
    "open(path, 'x+')",
    "Path(path).open('w')",
    "os.open(path, os.O_WRONLY | os.O_TRUNC)",
    "os.open(path, os.O_RDWR)",
    "os.open(path, os.O_APPEND | os.O_CREAT | os.O_EXCL)",
])
def test_other_ways_to_overwrite_fail(app_dir, line):
    (app_dir / "web.py").write_text(f"import os, shutil\nfrom pathlib import Path\n\ndef go(path, a):\n    {line}\n")

    result = run(app_dir)

    assert result.returncode == 1
    assert "web.py:5" in result.stdout


@pytest.mark.parametrize("line", [
    "shutil.copyfileobj(stream, out)",       # writes to a file opened elsewhere, which the check sees
    "os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)",   # only ever a new file
    "settings = defaults.copy()",
])
def test_harmless_lines_pass_too(app_dir, line):
    (app_dir / "web.py").write_text(f"import os, shutil\n\ndef go(path, stream, out, defaults):\n    {line}\n")

    result = run(app_dir)

    assert result.returncode == 0, result.stdout


@pytest.mark.parametrize("folder", ["pkg", "pkg/deeper", "templates"])
def test_modules_in_subfolders_are_checked(app_dir, folder):
    (app_dir / folder).mkdir(parents=True)
    (app_dir / folder / "helpers.py").write_text("import os\nos.remove('x')\n")

    result = run(app_dir)

    assert result.returncode == 1
    assert f"{folder}/helpers.py:2" in result.stdout


def test_worker_py_in_a_subfolder_is_not_allowed(app_dir):
    (app_dir / "pkg").mkdir()
    (app_dir / "pkg" / "worker.py").write_text("import os\nos.remove('x')\n")

    result = run(app_dir)

    assert result.returncode == 1
    assert "pkg/worker.py:2" in result.stdout


@pytest.mark.parametrize("folder", ["tests", "pkg/tests", ".venv/lib", ".git", "__pycache__"])
def test_tests_and_hidden_folders_are_skipped(app_dir, folder):
    (app_dir / folder).mkdir(parents=True)
    (app_dir / folder / "test_files.py").write_text("import os\nos.remove('x')\n")

    result = run(app_dir)

    assert result.returncode == 0, result.stdout


def test_virtual_environment_with_any_name_is_skipped(app_dir):
    env = app_dir / "env"
    (env / "lib").mkdir(parents=True)
    (env / "pyvenv.cfg").write_text("home = /usr/bin\n")
    (env / "lib" / "shutil.py").write_text("import os\nos.remove('x')\n")

    result = run(app_dir)

    assert result.returncode == 0, result.stdout

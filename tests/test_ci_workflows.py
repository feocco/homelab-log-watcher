import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def job_runs(workflow: str, job: str) -> list[str]:
    lines = (ROOT / ".github/workflows" / workflow).read_text(encoding="utf-8").splitlines()
    start = lines.index(f"  {job}:")
    runs: list[str] = []
    for line in lines[start + 1 :]:
        if line.strip() and len(line) - len(line.lstrip()) <= 2:
            break
        if line.strip().startswith("run:"):
            runs.append(line.strip())
    return runs


def test_every_check_job_runs_through_verify():
    assert job_runs("tests.yml", "test") == ["run: scripts/verify --job test"]
    assert job_runs("tests.yml", "lint") == ["run: scripts/verify --job lint"]
    assert job_runs("tests.yml", "verify") == ["run: scripts/verify --job verify-skill"]
    assert job_runs("container.yml", "test") == ["run: scripts/verify --job test"]


def test_verify_lists_every_ci_job():
    result = subprocess.run(
        [str(ROOT / "scripts/verify"), "--list"], capture_output=True, text=True, check=True
    )
    assert result.stdout.split() == ["test", "lint", "verify-skill"]

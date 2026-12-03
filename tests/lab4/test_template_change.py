import json
from pathlib import Path

from school_lab.adapters.dto import parse_submission
from school_lab.analyzers.basic import TemplateAnalyzer
from school_lab.bootstrap import load_assignments
from school_lab.domain.models import AnalysisContext


def test_changed_assignment_template_uses_new_lines_and_config_hash(
    data_dir: Path, payload: dict, tmp_path: Path
) -> None:
    config = tmp_path / "assignments.json"
    assignments = json.loads((data_dir / "assignments.json").read_text(encoding="utf-8"))
    assignment = next(a for a in assignments if a["assignment_id"] == payload["assignment_id"])
    assignment["allowed_template"] = "def solve(values: Iterable[int]) -> int:\n"
    config.write_text(json.dumps(assignments), encoding="utf-8")
    submission = parse_submission(payload)

    def analyze(file: Path):
        context = AnalysisContext(load_assignments(file)[submission.assignment_id])
        return TemplateAnalyzer().analyze(submission, context)

    before = analyze(data_dir / "assignments.json")
    after = analyze(config)
    assert before.submission_hash == after.submission_hash
    assert before.config_hash != after.config_hash
    assert [e.start_line for e in before.findings[0].evidence] == [1]
    assert [e.start_line for e in after.findings[0].evidence] == [3]

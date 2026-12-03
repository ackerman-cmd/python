import json
import os
import sys
from dataclasses import asdict
from threading import Thread

from school_lab.adapters.dto import parse_assignment, parse_submission
from school_lab.bootstrap import build_application
from school_lab.domain.models import AnalysisContext

INVALID_SOURCE_EXIT = 65


def exit_if_parent_disappears() -> None:
    if not os.read(sys.stdin.fileno(), 1):
        os._exit(1)


def main() -> None:
    payload = json.loads(sys.stdin.buffer.readline())
    Thread(target=exit_if_parent_disappears, daemon=True).start()
    app = build_application()
    submission = parse_submission(payload["submission"])
    try:
        compile(submission.code, "<submission>", "exec", dont_inherit=True)
    except (SyntaxError, RecursionError, ValueError):
        raise SystemExit(INVALID_SOURCE_EXIT) from None
    app.submission_service.accept(submission)
    snapshot = payload["context"]
    context = AnalysisContext(parse_assignment(snapshot["assignment"]), snapshot["config_version"])
    report = app.analysis_service.run(submission.submission_id, payload["analyzer_id"], context)
    sys.stdout.buffer.write(json.dumps(asdict(report), ensure_ascii=False).encode())


if __name__ == "__main__":
    main()

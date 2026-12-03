from dataclasses import dataclass
from datetime import datetime
from typing import Literal
from uuid import UUID

type DecisionOutcome = Literal["no_issue", "needs_clarification", "policy_violation"]


def validate_decision(outcome: DecisionOutcome, rationale: str) -> None:
    if outcome not in ("no_issue", "needs_clarification", "policy_violation"):
        raise ValueError("Invalid decision outcome")
    if not isinstance(rationale, str) or len(rationale) > 4000:
        raise ValueError("Rationale must be a string of at most 4000 characters")
    if "\x00" in rationale:
        raise ValueError("Rationale contains a null character")
    try:
        rationale.encode("utf-8")
    except UnicodeEncodeError:
        raise ValueError("Rationale contains invalid Unicode") from None
    if outcome == "policy_violation" and not rationale.strip():
        raise ValueError("Policy violation requires a rationale")


@dataclass(frozen=True, slots=True)
class TeacherDecision:
    decision_id: UUID
    report_id: str
    teacher_id: str
    outcome: DecisionOutcome
    rationale: str
    created_at: datetime

    def __post_init__(self) -> None:
        validate_decision(self.outcome, self.rationale)
        for value in (self.report_id, self.teacher_id):
            if not isinstance(value, str) or not value.strip() or "\x00" in value:
                raise ValueError("Report and teacher identifiers must be valid strings")
            try:
                value.encode("utf-8")
            except UnicodeEncodeError:
                raise ValueError("Identifier contains invalid Unicode") from None
        if self.created_at.tzinfo is None or self.created_at.utcoffset() is None:
            raise ValueError("Decision timestamp must include a timezone")


@dataclass(frozen=True, slots=True)
class DecisionFeedback:
    decision_id: UUID
    report_id: str
    outcome: DecisionOutcome
    rationale: str
    created_at: datetime

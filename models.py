from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any


SCHEMA_VERSION = 3

MIN_DELAY_SECS = 1
MAX_DELAY_SECS = 7 * 24 * 3600  # 7 days
DEFAULT_DELAY_SECS = 30 * 60  # 30 minutes

MAX_SNOOZE_CAP = 999

MIN_TIMEOUT_SECS = 1
MAX_TIMEOUT_SECS = 600
DEFAULT_TIMEOUT_SECS = 10


@dataclass
class EligibilityMask:
    new: bool = True
    learning: bool = True
    review: bool = True
    relearning: bool = True

    def allows(self, stage: str) -> bool:
        return bool(getattr(self, stage, False))

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> "EligibilityMask":
        if not isinstance(data, dict):
            return cls()
        return cls(
            new=bool(data.get("new", True)),
            learning=bool(data.get("learning", True)),
            review=bool(data.get("review", True)),
            relearning=bool(data.get("relearning", True)),
        )


@dataclass
class PresetPolicy:
    """Local policy payload. The desktop UI uses the global policy row.

    Legacy Auto-Snooze fields are retained for existing databases and exports.
    """

    manual_enabled: bool = True
    auto_enabled: bool = False
    deferral_delay_secs: int = DEFAULT_DELAY_SECS
    overall_cap: int = 0  # 0 = unlimited
    auto_cap: int = 1
    manual_eligibility: EligibilityMask = field(default_factory=EligibilityMask)
    auto_eligibility: EligibilityMask = field(default_factory=EligibilityMask)
    auto_timeout_secs: int = DEFAULT_TIMEOUT_SECS
    restrict_grades_manual: bool = False
    restrict_grades_auto: bool = False
    show_progress_bar: bool = False
    cue_only_mode: bool = False
    reduced_motion: bool = False

    def validated(self) -> "PresetPolicy":
        delay = max(MIN_DELAY_SECS, min(MAX_DELAY_SECS, int(self.deferral_delay_secs)))
        timeout = max(MIN_TIMEOUT_SECS, min(MAX_TIMEOUT_SECS, int(self.auto_timeout_secs)))
        overall_cap = max(0, min(MAX_SNOOZE_CAP, int(self.overall_cap)))
        auto_cap = max(0, int(self.auto_cap))
        return PresetPolicy(
            manual_enabled=bool(self.manual_enabled),
            auto_enabled=False,  # Auto-Snooze disabled for now
            deferral_delay_secs=delay,
            overall_cap=overall_cap,
            auto_cap=auto_cap,
            manual_eligibility=EligibilityMask(
                new=bool(self.manual_eligibility.new),
                learning=bool(self.manual_eligibility.learning),
                review=bool(self.manual_eligibility.review),
                relearning=bool(self.manual_eligibility.relearning),
            ),
            auto_eligibility=EligibilityMask(
                new=bool(self.auto_eligibility.new),
                learning=bool(self.auto_eligibility.learning),
                review=bool(self.auto_eligibility.review),
                relearning=bool(self.auto_eligibility.relearning),
            ),
            auto_timeout_secs=timeout,
            restrict_grades_manual=bool(self.restrict_grades_manual),
            restrict_grades_auto=False,
            show_progress_bar=False,
            cue_only_mode=False,
            reduced_motion=bool(self.reduced_motion),
        )

    def to_dict(self) -> dict[str, Any]:
        p = self.validated()
        d = asdict(p)
        d["units"] = {
            "deferral_delay_secs": "seconds",
            "auto_timeout_secs": "seconds",
        }
        return d

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> "PresetPolicy":
        if not isinstance(data, dict):
            return cls()
        return cls(
            manual_enabled=bool(data.get("manual_enabled", True)),
            auto_enabled=False,
            deferral_delay_secs=int(data.get("deferral_delay_secs", DEFAULT_DELAY_SECS)),
            overall_cap=int(data.get("overall_cap", 0)),
            auto_cap=int(data.get("auto_cap", 1)),
            manual_eligibility=EligibilityMask.from_dict(data.get("manual_eligibility")),
            auto_eligibility=EligibilityMask.from_dict(data.get("auto_eligibility")),
            auto_timeout_secs=int(data.get("auto_timeout_secs", DEFAULT_TIMEOUT_SECS)),
            restrict_grades_manual=bool(data.get("restrict_grades_manual", False)),
            restrict_grades_auto=bool(data.get("restrict_grades_auto", False)),
            show_progress_bar=bool(data.get("show_progress_bar", False)),
            cue_only_mode=bool(data.get("cue_only_mode", False)),
            reduced_motion=bool(data.get("reduced_motion", False)),
        ).validated()


@dataclass
class BuryPolicySnapshot:
    bury_new: bool = False
    bury_reviews: bool = False
    bury_interday_learning: bool = False

    def blocks_stage(self, stage: str) -> bool:
        if stage == "new":
            return self.bury_new
        if stage == "review":
            return self.bury_reviews
        if stage == "interday_learning":
            return self.bury_interday_learning
        # Intraday learning/relearning are exempt from sibling burying per Anki semantics
        return False

    def to_dict(self) -> dict[str, bool]:
        return {
            "bury_new": bool(self.bury_new),
            "bury_reviews": bool(self.bury_reviews),
            "bury_interday_learning": bool(self.bury_interday_learning),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> "BuryPolicySnapshot":
        if not isinstance(data, dict):
            return cls()
        return cls(
            bury_new=bool(data.get("bury_new", False)),
            bury_reviews=bool(data.get("bury_reviews", False)),
            bury_interday_learning=bool(data.get("bury_interday_learning", False)),
        )


def card_stage_from_type_queue(card_type: int, card_queue: int) -> str:
    """Derive stage (new, learning, review, relearning) from Anki card type/queue."""
    # Anki card.type: 0=new, 1=learn, 2=review, 3=relearn
    # Anki card.queue: 0=new, 1=learn, 2=review, 3=day_learn
    if card_type == 3:
        return "relearning"
    if card_type == 1 or card_queue in (1, 3):
        return "learning"
    if card_type == 2 or card_queue == 2:
        return "review"
    return "new"


def sibling_bury_stage(card_type: int, card_queue: int) -> str:
    """Stage used for synthetic sibling hold checks (distinguishes interday learning)."""
    if card_queue == 3:
        return "interday_learning"
    if card_queue == 2 or (card_type == 2 and card_queue not in (1, 3)):
        return "review"
    if card_type == 0 or card_queue == 0:
        return "new"
    return "intraday_learning"

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from typing import Any, Callable, Iterable, Protocol

from .models import (
    BuryPolicySnapshot,
    PresetPolicy,
    card_stage_from_type_queue,
    sibling_bury_stage,
)
from .storage import ActiveCycle, SnoozeStore, now_utc_ms


class CardSnapshot(Protocol):
    id: int
    nid: int
    type: int
    queue: int
    did: int
    odid: int
    mod: int
    reps: int
    due: int


@dataclass
class EligibilityResult:
    allowed: bool
    reason: str = ""


def compute_history_hash(recent_revlogs: list[tuple[int, int, int]]) -> str:
    """Hash recent genuine revlog tuples (id, ease, ivl) to detect out-of-order external reviews."""
    payload = "|".join(f"{rid}:{ease}:{ivl}" for rid, ease, ivl in recent_revlogs)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:24]


def compute_card_hash(card_type: int, card_queue: int, did: int, odid: int, reps: int, due: int) -> str:
    payload = f"{card_type}:{card_queue}:{did}:{odid}:{reps}:{due}"
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:24]


def check_snooze_eligibility(
    *,
    policy: PresetPolicy,
    active_cycle: ActiveCycle | None,
    card_type: int,
    card_queue: int,
    is_filtered: bool,
    trigger_type: str,
    session_auto_enabled: bool = True,
    card_auto_overridden: bool = False,
    in_resolve_pass: bool = False,
) -> EligibilityResult:
    if is_filtered:
        return EligibilityResult(False, "filtered_or_custom_study")

    stage = card_stage_from_type_queue(card_type, card_queue)

    if trigger_type == "manual":
        if not policy.manual_enabled:
            return EligibilityResult(False, "manual_disabled")
        if not policy.manual_eligibility.allows(stage):
            return EligibilityResult(False, f"stage_not_eligible:{stage}")
    elif trigger_type == "auto":
        if in_resolve_pass:
            return EligibilityResult(False, "resolve_pass_pauses_auto")
        if not policy.auto_enabled:
            return EligibilityResult(False, "auto_disabled")
        if not session_auto_enabled:
            return EligibilityResult(False, "session_auto_off")
        if card_auto_overridden:
            return EligibilityResult(False, "card_auto_overridden")
        if not policy.auto_eligibility.allows(stage):
            return EligibilityResult(False, f"stage_not_eligible:{stage}")
    else:
        return EligibilityResult(False, "unknown_trigger")

    if active_cycle is not None:
        if policy.overall_cap > 0 and active_cycle.snooze_count >= policy.overall_cap:
            return EligibilityResult(False, "overall_cap_reached")
        if trigger_type == "auto" and policy.auto_cap > 0 and active_cycle.auto_count >= policy.auto_cap:
            return EligibilityResult(False, "auto_cap_reached")

    return EligibilityResult(True, "")


def filter_candidate_cards(
    candidates: Iterable[Any],
    *,
    active_cycles: list[ActiveCycle],
    now_ms: int,
    get_card_fields: Callable[[Any], tuple[int, int, int, int]],
    resolve_card_ids: set[int] | None = None,
) -> list[Any]:
    """
    Filter queued candidate cards against active snooze holds and synthetic sibling holds.

    `get_card_fields(item)` returns `(card_id, note_id, card_type, card_queue)`.
    Rules (Spec Section 3):
    - An actively snoozed card is excluded while `now_ms < scheduled_resume_ts` unless overridden by `resolve_card_ids`.
    - Active cycles maintain synthetic sibling holds for their `note_id` according to captured `bury_policy`.
    - The returning owner is exempt from its own synthetic hold.
    - If multiple active cycles share a `note_id`, the oldest eligible expired owner (`initial_snooze_ts ASC, cycle_uuid ASC`)
      takes precedence among synthetic holds.
    - When `resolve_card_ids` is non-None, only cards in `resolve_card_ids` are returned (in native order).
    """
    if not active_cycles and resolve_card_ids is None:
        return list(candidates)

    cycle_by_card: dict[int, ActiveCycle] = {c.card_id: c for c in active_cycles}
    cycles_by_note: dict[int, list[ActiveCycle]] = {}
    for c in active_cycles:
        cycles_by_note.setdefault(c.note_id, []).append(c)

    # Determine the winning expired owner per note (active_cycles is already ordered by initial_snooze_ts, cycle_uuid)
    note_winner: dict[int, int] = {}
    for nid, ncycles in cycles_by_note.items():
        for c in ncycles:
            is_ready = (now_ms >= c.scheduled_resume_ts) or (
                resolve_card_ids is not None and c.card_id in resolve_card_ids
            )
            if is_ready:
                note_winner[nid] = c.card_id
                break

    result: list[Any] = []
    for item in candidates:
        cid, nid, ctype, cqueue = get_card_fields(item)

        if resolve_card_ids is not None and cid not in resolve_card_ids:
            continue

        own_cycle = cycle_by_card.get(cid)
        if own_cycle is not None:
            is_ready = (now_ms >= own_cycle.scheduled_resume_ts) or (
                resolve_card_ids is not None and cid in resolve_card_ids
            )
            if not is_ready:
                continue

        # Check synthetic sibling holds from other active cycles on the same note
        note_cycles = cycles_by_note.get(nid)
        if note_cycles:
            bstage = sibling_bury_stage(ctype, cqueue)
            blocked_by_sibling = False
            for other in note_cycles:
                if other.card_id == cid:
                    continue
                if other.bury_policy.blocks_stage(bstage):
                    # If cid is itself the winning expired owner on this note, it takes precedence over other synthetic holds
                    if own_cycle is not None and note_winner.get(nid) == cid:
                        continue
                    blocked_by_sibling = True
                    break
            if blocked_by_sibling:
                continue

        result.append(item)

    return result


def next_expiry_ms(active_cycles: list[ActiveCycle], now_ms: int) -> int | None:
    future = [c.scheduled_resume_ts for c in active_cycles if c.scheduled_resume_ts > now_ms]
    return min(future) if future else None


def reconcile_with_collection(store: SnoozeStore, col: Any, session_uuid: str | None = None) -> dict[str, int]:
    """
    Reconcile pending_grade markers and active snooze cycles against live collection state.
    Called on profile open, collection reopen, and after collection sync commit.
    """
    counts = {
        "pending_completed": 0,
        "pending_restored": 0,
        "pending_ambiguous": 0,
        "invalidated_external_review": 0,
        "invalidated_state_change": 0,
    }

    # 1. Recover any unresolved pending_grade markers
    for pg in store.list_pending_grades():
        cid = int(pg["card_id"])
        cycle_uuid = str(pg["cycle_uuid"])
        baseline_rid = int(pg["baseline_revlog_id"]) if pg["baseline_revlog_id"] is not None else 0
        expected_grade = int(pg["expected_grade"])
        rows = col.db.all(
            "SELECT id, ease, type FROM revlog WHERE cid = ? AND id > ? AND type IN (0, 1, 2, 3) ORDER BY id ASC",
            cid,
            baseline_rid,
        )
        if len(rows) == 1 and int(rows[0][1]) == expected_grade:
            store.complete_pending_grade(cycle_uuid, expected_grade, int(rows[0][0]), session_uuid=session_uuid)
            counts["pending_completed"] += 1
        elif len(rows) == 0:
            store.clear_pending_grade(cycle_uuid)
            store.log_lifecycle(
                "pending_grade_cleared_no_commit",
                session_uuid=session_uuid,
                cycle_uuid=cycle_uuid,
                reason="no_new_revlog_on_reopen",
            )
            counts["pending_restored"] += 1
        else:
            store.invalidate_cycle(
                cycle_uuid,
                "ambiguous_commit",
                f"ambiguous_revlogs_on_reopen:count={len(rows)}",
                session_uuid=session_uuid,
            )
            counts["pending_ambiguous"] += 1

    # 2. Reconcile active cycles
    for cycle in store.list_active_cycles():
        row = col.db.first(
            "SELECT nid, did, odid, type, queue, mod, reps, due FROM cards WHERE id = ?",
            cycle.card_id,
        )
        if row is None:
            store.invalidate_cycle(
                cycle.cycle_uuid,
                "invalidated_state_change",
                "card_deleted",
                session_uuid=session_uuid,
            )
            counts["invalidated_state_change"] += 1
            continue

        _nid, did, odid, ctype, cqueue, _mod, reps, due = row
        if int(cqueue) == -1:
            store.invalidate_cycle(
                cycle.cycle_uuid,
                "invalidated_state_change",
                "card_suspended",
                session_uuid=session_uuid,
            )
            counts["invalidated_state_change"] += 1
            continue
        if int(odid) != 0:
            store.invalidate_cycle(
                cycle.cycle_uuid,
                "invalidated_state_change",
                "moved_to_filtered_deck",
                session_uuid=session_uuid,
            )
            counts["invalidated_state_change"] += 1
            continue

        baseline_rid = cycle.baseline_revlog_id or 0
        new_revlogs = col.db.all(
            "SELECT id, ease, ivl FROM revlog WHERE cid = ? AND id > ? AND type IN (0, 1, 2, 3) ORDER BY id ASC",
            cycle.card_id,
            baseline_rid,
        )
        if new_revlogs:
            store.invalidate_cycle(
                cycle.cycle_uuid,
                "invalidated_external_review",
                f"new_revlog_id={new_revlogs[-1][0]}",
                session_uuid=session_uuid,
            )
            counts["invalidated_external_review"] += 1
            continue

        # Check recent history digest for out-of-order revlog inserts
        recent = col.db.all(
            "SELECT id, ease, ivl FROM revlog WHERE cid = ? AND type IN (0, 1, 2, 3) ORDER BY id DESC LIMIT 10",
            cycle.card_id,
        )
        if compute_history_hash([(int(r[0]), int(r[1]), int(r[2])) for r in recent]) != cycle.history_hash:
            store.invalidate_cycle(
                cycle.cycle_uuid,
                "invalidated_external_review",
                "revlog_history_hash_changed",
                session_uuid=session_uuid,
            )
            counts["invalidated_external_review"] += 1
            continue

        # Pure USN/mod churn does NOT invalidate; only reps/type/queue drop or major unattributed change
        if int(reps) != cycle.reps_at_snooze:
            store.invalidate_cycle(
                cycle.cycle_uuid,
                "invalidated_state_change",
                f"reps_changed:{cycle.reps_at_snooze}->{reps}",
                session_uuid=session_uuid,
            )
            counts["invalidated_state_change"] += 1
            continue

    return counts


def extract_bury_policy_from_deck_config(deck_config: dict[str, Any] | None) -> BuryPolicySnapshot:
    if not isinstance(deck_config, dict):
        return BuryPolicySnapshot()
    new_cfg = deck_config.get("new") or {}
    rev_cfg = deck_config.get("rev") or {}
    return BuryPolicySnapshot(
        bury_new=bool(new_cfg.get("bury", False)),
        bury_reviews=bool(rev_cfg.get("bury", False)),
        bury_interday_learning=bool(deck_config.get("buryInterdayLearning", False)),
    )


def get_effective_preset_id(col: Any, card: Any) -> int:
    deck_id = int(card.odid) if int(getattr(card, "odid", 0)) != 0 else int(card.did)
    cfg = col.decks.config_dict_for_deck_id(deck_id)
    return int(cfg.get("id", 1)) if isinstance(cfg, dict) else 1

from __future__ import annotations

import datetime as dt
import itertools
from collections.abc import Mapping, Sequence
from typing import Any

from app.infrastructure.db import ActionLogModel
from app.orchestration.rebuild.contracts import (
    EVENT_TASK_ASSIGNED,
    EVENT_TASK_CREATED,
    EVENT_TASK_DELETED,
    EVENT_TASK_MOVED,
    EVENT_TASK_RESTORED,
    parse_int,
    parse_positive_int,
)

UserLoadSeries = dict[dt.date, tuple[int, int, int]]


def _lookup_cached_final_ids(
    *,
    board_id: int | None,
    project_id: int | None,
    final_columns_cache: Mapping[tuple[str, int], frozenset[int]],
) -> frozenset[int]:
    if board_id is not None:
        return final_columns_cache.get(("board", board_id), frozenset())
    if project_id is not None:
        return final_columns_cache.get(("project", project_id), frozenset())
    return frozenset()


def _simulate_user_project_load(
    *,
    user_id: int,
    owned_unknown_ids: frozenset[int],
    unknown_row_ids: frozenset[int],
    events: Sequence[ActionLogModel],
    created_assignee_cache: Mapping[int, int | None],
    final_columns_cache: Mapping[tuple[str, int], frozenset[int]],
) -> UserLoadSeries:
    """Точно воспроизводит траекторию `TaskLoadCalculator` пользователя в рамках проекта."""
    series: UserLoadSeries = {}
    latest_vals = (0, 0, 0)
    task_states: dict[int, tuple[int | None, bool, bool]] = {}

    def _apply_delta(ev_date: dt.date, tot_d: int, act_d: int, comp_d: int) -> None:
        nonlocal latest_vals
        base_tot, base_act, base_comp = latest_vals
        new_act = max(base_act + act_d, 0)
        new_comp = max(base_comp + comp_d, 0)
        raw_tot = max(base_tot + tot_d, 0)
        new_tot = max(raw_tot, new_act + new_comp)
        latest_vals = (new_tot, new_act, new_comp)
        series[ev_date] = latest_vals

    for ev in events:
        meta: Mapping[str, Any] = ev.metadata_ if isinstance(ev.metadata_, Mapping) else {}
        ev_date = ev.created_at.date()
        tid = ev.entity_id
        atype = ev.action_type

        if atype == EVENT_TASK_CREATED:
            if ev.project_id is None or ev.board_id is None:
                continue
            try:
                col_id = parse_int(meta, "column_id", strict=True)
                if col_id is None:
                    continue
                if ev.id in unknown_row_ids:
                    created_uid = user_id if ev.id in owned_unknown_ids else None
                elif ev.id in created_assignee_cache:
                    created_uid = created_assignee_cache[ev.id]
                else:
                    parse_int(meta, "assignedTo", strict=True)
                    created_uid = parse_positive_int(meta, "assignedTo")
            except ValueError:
                continue

            final_ids = _lookup_cached_final_ids(
                board_id=ev.board_id,
                project_id=ev.project_id,
                final_columns_cache=final_columns_cache,
            )
            is_comp = bool(final_ids and col_id in final_ids)
            if created_uid == user_id:
                _apply_delta(ev_date, 1, 0 if is_comp else 1, 1 if is_comp else 0)
            task_states[tid] = (created_uid, is_comp, False)
            continue

        has_state = tid in task_states
        state_uid, state_comp, state_del = task_states.get(tid, (None, False, False))

        if atype == EVENT_TASK_ASSIGNED:
            try:
                parse_int(meta, "assignedTo", strict=True)
            except ValueError:
                continue
            new_uid = parse_positive_int(meta, "assignedTo")
            old_uid = state_uid if has_state else None
            if (old_uid is not None or new_uid is not None) and old_uid != new_uid:
                if old_uid == user_id:
                    _apply_delta(ev_date, -1, 0 if state_comp else -1, -1 if state_comp else 0)
                if new_uid == user_id:
                    _apply_delta(ev_date, 1, 0 if state_comp else 1, 1 if state_comp else 0)
            if new_uid is not None or old_uid is not None:
                task_states[tid] = (new_uid, state_comp, state_del)
            continue

        if atype == EVENT_TASK_MOVED:
            if ev.project_id is None or ev.board_id is None:
                continue
            try:
                old_col = parse_int(meta, "oldColumnId", strict=True)
                new_col = parse_int(meta, "newColumnId", strict=True)
            except ValueError:
                continue
            if old_col is None or new_col is None:
                continue

            final_ids = _lookup_cached_final_ids(
                board_id=ev.board_id,
                project_id=ev.project_id,
                final_columns_cache=final_columns_cache,
            )
            if final_ids:
                was_final = old_col in final_ids
                is_final = new_col in final_ids
            else:
                was_final = state_comp if has_state else False
                is_final = False
            owner_uid = state_uid if has_state else (ev.user_id if ev.user_id > 0 else None)

            if was_final != is_final:
                if owner_uid == user_id:
                    if is_final:
                        _apply_delta(ev_date, 0, -1, 1)
                    else:
                        _apply_delta(ev_date, 0, 1, -1)
                task_states[tid] = (state_uid, is_final, state_del)
            continue

        if atype == EVENT_TASK_DELETED:
            owner_uid = state_uid if has_state else (ev.user_id if ev.user_id > 0 else None)
            if owner_uid == user_id:
                _apply_delta(ev_date, -1, 0 if state_comp else -1, -1 if state_comp else 0)
            if not (has_state and state_del):
                task_states[tid] = (state_uid, state_comp, True)
            continue

        if atype == EVENT_TASK_RESTORED:
            owner_uid = state_uid if has_state else (ev.user_id if ev.user_id > 0 else None)
            if owner_uid == user_id:
                _apply_delta(ev_date, 1, 0 if state_comp else 1, 1 if state_comp else 0)
            task_states[tid] = (state_uid, state_comp, False)

    return series


def _series_matches_before(
    sim: UserLoadSeries,
    obs: UserLoadSeries,
    *,
    cutoff: dt.date | None,
) -> bool:
    if cutoff is None:
        return sim == obs
    sim_prefix = {day: vals for day, vals in sim.items() if day < cutoff}
    obs_prefix = {day: vals for day, vals in obs.items() if day < cutoff}
    return sim_prefix == obs_prefix


def _find_valid_subsets_for_user(
    *,
    user_id: int,
    target_obs: UserLoadSeries,
    events: Sequence[ActionLogModel],
    unknown_rows: Sequence[ActionLogModel],
    unknown_row_ids: frozenset[int],
    first_assign_dates: Mapping[int, dt.date],
    deleted_on_date_tasks: Mapping[dt.date, set[int]],
    created_assignee_cache: Mapping[int, int | None],
    final_columns_cache: Mapping[tuple[str, int], frozenset[int]],
) -> list[frozenset[int]]:
    """Находит минимальные подмножества старых задач, объясняющие нагрузку пользователя."""
    eligible = [row for row in unknown_rows if row.created_at.date() in target_obs]
    if not eligible:
        sim_empty = _simulate_user_project_load(
            user_id=user_id,
            owned_unknown_ids=frozenset(),
            unknown_row_ids=unknown_row_ids,
            events=events,
            created_assignee_cache=created_assignee_cache,
            final_columns_cache=final_columns_cache,
        )
        return [frozenset()] if sim_empty == target_obs else []

    rows_by_date: dict[dt.date, list[ActionLogModel]] = {}
    for row in eligible:
        rows_by_date.setdefault(row.created_at.date(), []).append(row)
    dates_list = sorted(rows_by_date.keys())
    valid_results: list[frozenset[int]] = []

    def _search(idx: int, chosen: frozenset[int]) -> None:
        if len(valid_results) > 2:
            return
        if idx == len(dates_list):
            sim_final = _simulate_user_project_load(
                user_id=user_id,
                owned_unknown_ids=chosen,
                unknown_row_ids=unknown_row_ids,
                events=events,
                created_assignee_cache=created_assignee_cache,
                final_columns_cache=final_columns_cache,
            )
            if sim_final == target_obs:
                valid_results.append(chosen)
            return

        c_date = dates_list[idx]
        next_c_date = dates_list[idx + 1] if idx + 1 < len(dates_list) else None
        base_sim = _simulate_user_project_load(
            user_id=user_id,
            owned_unknown_ids=chosen,
            unknown_row_ids=unknown_row_ids,
            events=events,
            created_assignee_cache=created_assignee_cache,
            final_columns_cache=final_columns_cache,
        )
        if not _series_matches_before(base_sim, target_obs, cutoff=c_date):
            return

        day_rows = rows_by_date[c_date]
        del_tasks_today = deleted_on_date_tasks.get(c_date, set())
        strict_plus_one_rows = [
            row
            for row in day_rows
            if first_assign_dates.get(row.id) != c_date and row.entity_id not in del_tasks_today
        ]
        zero_net_rows = [
            row
            for row in day_rows
            if first_assign_dates.get(row.id) == c_date or row.entity_id in del_tasks_today
        ]

        prev_dates = [day for day in base_sim if day < c_date]
        prior_tot = base_sim[max(prev_dates)][0] if prev_dates else 0
        base_tot_today = base_sim[c_date][0] if c_date in base_sim else prior_tot
        needed = target_obs[c_date][0] - base_tot_today
        if needed < 0 or needed > len(strict_plus_one_rows):
            return

        for plus_combo in itertools.combinations(strict_plus_one_rows, needed):
            plus_ids = frozenset(row.id for row in plus_combo)
            chosen_with_plus = chosen | plus_ids
            sim_plus = _simulate_user_project_load(
                user_id=user_id,
                owned_unknown_ids=chosen_with_plus,
                unknown_row_ids=unknown_row_ids,
                events=events,
                created_assignee_cache=created_assignee_cache,
                final_columns_cache=final_columns_cache,
            )

            accepted_zero_sims: list[tuple[frozenset[int], UserLoadSeries]] = []
            for z_size in range(len(zero_net_rows) + 1):
                for z_combo in itertools.combinations(zero_net_rows, z_size):
                    z_ids = frozenset(row.id for row in z_combo)
                    cand_ids = chosen_with_plus | z_ids
                    if not z_ids:
                        cand_sim = sim_plus
                    else:
                        cand_sim = _simulate_user_project_load(
                            user_id=user_id,
                            owned_unknown_ids=cand_ids,
                            unknown_row_ids=unknown_row_ids,
                            events=events,
                            created_assignee_cache=created_assignee_cache,
                            final_columns_cache=final_columns_cache,
                        )
                    if any(
                        prev_ids.issubset(z_ids) and prev_sim == cand_sim
                        for prev_ids, prev_sim in accepted_zero_sims
                    ):
                        continue
                    accepted_zero_sims.append((z_ids, cand_sim))
                    if _series_matches_before(cand_sim, target_obs, cutoff=next_c_date):
                        _search(idx + 1, cand_ids)
                        if len(valid_results) > 2:
                            return

    _search(0, frozenset())
    return valid_results


def solve_project_unknown_assignees(
    *,
    events: Sequence[ActionLogModel],
    unknown_rows: Sequence[ActionLogModel],
    target_row_ids: set[int],
    obs_by_user: Mapping[int, UserLoadSeries],
    allow_unassigned_row_ids: set[int],
    first_assign_dates: Mapping[int, dt.date],
    created_assignee_cache: Mapping[int, int | None],
    final_columns_cache: Mapping[tuple[str, int], frozenset[int]],
) -> list[dict[int, int | None]]:
    """Находит глобально согласованные назначения `row_id -> assignee_id` для задач проекта."""
    unknown_row_ids = frozenset(row.id for row in unknown_rows)
    deleted_on_date_tasks: dict[dt.date, set[int]] = {}
    for ev in events:
        if ev.action_type == EVENT_TASK_DELETED:
            deleted_on_date_tasks.setdefault(ev.created_at.date(), set()).add(ev.entity_id)

    per_user_choices: list[tuple[int, list[frozenset[int]]]] = []
    for uid in sorted(obs_by_user.keys()):
        subsets = _find_valid_subsets_for_user(
            user_id=uid,
            target_obs=obs_by_user[uid],
            events=events,
            unknown_rows=unknown_rows,
            unknown_row_ids=unknown_row_ids,
            first_assign_dates=first_assign_dates,
            deleted_on_date_tasks=deleted_on_date_tasks,
            created_assignee_cache=created_assignee_cache,
            final_columns_cache=final_columns_cache,
        )
        if not subsets:
            return []
        if subsets != [frozenset()]:
            per_user_choices.append((uid, subsets))

    unreassigned_ids = target_row_ids - set(first_assign_dates)
    distinct_target_fingerprints: set[tuple[tuple[int, int | None], ...]] = set()
    solutions: list[dict[int, int | None]] = []

    def _combine(idx: int, claimed: dict[int, int]) -> None:
        if len(solutions) > 1:
            return
        if idx == len(per_user_choices):
            mapping: dict[int, int | None] = {}
            for row in unknown_rows:
                owner = claimed.get(row.id)
                if owner is None and row.id not in allow_unassigned_row_ids:
                    return
                mapping[row.id] = owner
            fingerprint = tuple(
                sorted((rid, val) for rid, val in mapping.items() if rid in unreassigned_ids),
            )
            if fingerprint not in distinct_target_fingerprints:
                distinct_target_fingerprints.add(fingerprint)
                solutions.append(mapping)
            return

        uid, options = per_user_choices[idx]
        for subset in options:
            if any(rid in claimed for rid in subset):
                continue
            next_claimed = dict(claimed)
            for rid in subset:
                next_claimed[rid] = uid
            _combine(idx + 1, next_claimed)
            if len(solutions) > 1:
                return

    _combine(0, {})
    return solutions

"""Deterministic 2026-27 NBA CBA salary cap validator.

Pure Python implementation — never delegate salary cap arithmetic to an LLM.
Supports two-team and three-team trades plus the Stepien Rule.
"""

from __future__ import annotations

import re

from opentelemetry import trace

from src.models import ApronStatus, CapValidationResult, Player, TeamCapSheet, TradeProposal
from src.providers.telemetry import weave_op

tracer = trace.get_tracer(__name__)

# Official 2026-27 NBA CBA Thresholds (USD)
SALARY_CAP_2026_27 = 164_961_000
LUXURY_TAX_2026_27 = 200_428_000
FIRST_APRON_2026_27 = 209_015_000
SECOND_APRON_2026_27 = 221_686_000

# CBA Over-Cap (below First Apron) 3-tier matching thresholds
TIER_1_OUTGOING_LIMIT = 7_500_000
TIER_2_OUTGOING_LIMIT = 29_000_000
OVER_CAP_MATCH_CUSHION = 250_000

# Distant pick threshold (7+ years out from 2026-27 season)
DISTANT_PICK_YEAR = 2033


def classify_apron_status(payroll: int) -> ApronStatus:
    """Classify a team's 2026-27 CBA apron status from its total payroll."""
    if payroll >= SECOND_APRON_2026_27:
        return "second_apron"
    if payroll >= FIRST_APRON_2026_27:
        return "first_apron"
    if payroll >= LUXURY_TAX_2026_27:
        return "above_tax"
    if payroll > SALARY_CAP_2026_27:
        return "over_cap"
    return "below_cap"


def max_over_cap_incoming_salary(outgoing_salary: int) -> int:
    """Compute maximum incoming salary for an over-cap team below the First Apron."""
    if outgoing_salary <= TIER_1_OUTGOING_LIMIT:
        return int(outgoing_salary * 2.0) + OVER_CAP_MATCH_CUSHION
    if outgoing_salary <= TIER_2_OUTGOING_LIMIT:
        return outgoing_salary + TIER_1_OUTGOING_LIMIT
    return int(outgoing_salary * 1.25) + OVER_CAP_MATCH_CUSHION


def _find_duplicate_players(players: list[Player]) -> list[str]:
    """Return display names of any duplicate players in a list."""
    seen: set[tuple[str, str]] = set()
    duplicates: list[str] = []
    for player in players:
        key = (
            player.player_id.strip() or player.name.strip().lower(),
            player.team.strip().upper(),
        )
        if key in seen:
            duplicates.append(player.name)
        else:
            seen.add(key)
    return duplicates


def _is_restricted_second_apron_pick(pick: str) -> bool:
    """Return True if a pick string represents a swap or a pick >= 2033."""
    lowered = pick.lower()
    if "swap" in lowered:
        return True
    years = re.findall(r"\b(20\d{2})\b", pick)
    return any(int(y) >= DISTANT_PICK_YEAR for y in years)


def _extract_first_round_pick_years(picks: list[str]) -> list[int]:
    """Extract sorted outright 1st-round pick years (excluding swaps)."""
    years: list[int] = []
    for pick in picks:
        lowered = pick.lower()
        if "swap" in lowered:
            continue
        if "1st" in lowered or "first" in lowered:
            for y in re.findall(r"\b(20\d{2})\b", pick):
                years.append(int(y))
    return sorted(years)


def _check_stepien_rule(
    team_name: str,
    outgoing_picks: list[str],
    team_draft_picks: list[str],
) -> list[str]:
    """Enforce the Stepien Rule: cannot trade consecutive future 1st-round picks."""
    outgoing_years = _extract_first_round_pick_years(outgoing_picks)
    if len(outgoing_years) < 2:
        return []

    # Count how many 1st-round picks the team holds per year if roster pick inventory is supplied.
    owned_counts: dict[int, int] = {}
    for yr in _extract_first_round_pick_years(team_draft_picks):
        owned_counts[yr] = owned_counts.get(yr, 0) + 1

    outgoing_counts: dict[int, int] = {}
    for yr in outgoing_years:
        outgoing_counts[yr] = outgoing_counts.get(yr, 0) + 1

    violations: list[str] = []
    unique_years = sorted(outgoing_counts.keys())
    for idx in range(len(unique_years) - 1):
        y1, y2 = unique_years[idx], unique_years[idx + 1]
        if y2 - y1 == 1:
            retained_y1 = max(0, owned_counts.get(y1, 1) - outgoing_counts[y1])
            retained_y2 = max(0, owned_counts.get(y2, 1) - outgoing_counts[y2])
            if retained_y1 == 0 and retained_y2 == 0:
                violations.append(
                    f"Stepien Rule violation ({team_name}): cannot trade consecutive future "
                    f"1st-round picks ({y1} and {y2}) without retaining a 1st-round pick."
                )
    return violations


def _validate_team_side(
    team_name: str,
    cap_sheet: TeamCapSheet,
    outgoing_players: list[Player],
    incoming_players: list[Player],
    outgoing_picks: list[str],
    outgoing_cash: int,
) -> tuple[int, int, int, ApronStatus, list[str], list[str]]:
    """Validate one team's side of a trade against 2026-27 CBA rules."""
    violations: list[str] = []
    warnings: list[str] = []

    outgoing_salary = sum(p.salary for p in outgoing_players)
    incoming_salary = sum(p.salary for p in incoming_players)
    pre_payroll = cap_sheet.total_payroll
    post_payroll = max(0, pre_payroll - outgoing_salary + incoming_salary)
    pre_apron = classify_apron_status(pre_payroll)
    post_apron = classify_apron_status(post_payroll)

    # 1. Second Apron restrictions (applies if pre-trade payroll is at/above Second Apron)
    if pre_payroll >= SECOND_APRON_2026_27:
        if len(outgoing_players) > 1:
            violations.append(
                f"Second Apron violation ({team_name}): cannot aggregate multiple outgoing "
                f"contracts ({len(outgoing_players)} players) in a single trade."
            )
        if outgoing_cash > 0:
            violations.append(
                f"Second Apron violation ({team_name}): cannot send cash "
                f"(${outgoing_cash:,}) in a trade."
            )
        for pick in outgoing_picks:
            if _is_restricted_second_apron_pick(pick):
                violations.append(
                    f"Second Apron violation ({team_name}): cannot trade distant future "
                    f"picks or pick swaps ({pick})."
                )

    # 2. Stepien Rule check for consecutive future 1st-round picks
    violations.extend(_check_stepien_rule(team_name, outgoing_picks, cap_sheet.draft_picks))

    # 3. Salary matching rules
    if incoming_salary == 0 or post_payroll <= SALARY_CAP_2026_27:
        pass
    elif pre_payroll >= FIRST_APRON_2026_27 or post_payroll > FIRST_APRON_2026_27:
        if incoming_salary > outgoing_salary:
            violations.append(
                f"First Apron violation ({team_name}): incoming salary (${incoming_salary:,}) "
                f"exceeds 100% of outgoing salary (${outgoing_salary:,})."
            )
    else:
        max_incoming = max_over_cap_incoming_salary(outgoing_salary)
        if incoming_salary > max_incoming:
            violations.append(
                f"Salary matching violation ({team_name}): incoming salary (${incoming_salary:,}) "
                f"exceeds CBA matching limit (${max_incoming:,}) for outgoing "
                f"salary (${outgoing_salary:,})."
            )

    # 4. Informational warnings for apron transitions
    if pre_apron != "second_apron" and post_apron == "second_apron":
        warnings.append(
            f"{team_name} crosses into the Second Apron (${post_payroll:,} >= "
            f"${SECOND_APRON_2026_27:,}) post-trade."
        )
    elif pre_apron not in ("first_apron", "second_apron") and post_apron == "first_apron":
        warnings.append(
            f"{team_name} crosses into the First Apron (${post_payroll:,} >= "
            f"${FIRST_APRON_2026_27:,}) post-trade."
        )

    return outgoing_salary, incoming_salary, post_payroll, post_apron, violations, warnings


def _route_incoming_players(
    proposal: TradeProposal,
    teams: list[str],
) -> tuple[dict[str, list[Player]], list[str]]:
    """Route outgoing players to their receiving teams for 2-team and 3-team trades."""
    incoming: dict[str, list[Player]] = {t: [] for t in teams}
    routing_errors: list[str] = []

    team_a, team_b = teams[0], teams[1]
    team_c = teams[2] if len(teams) == 3 else None

    default_target: dict[str, str] = (
        {team_a: team_b, team_b: team_c, team_c: team_a}
        if team_c
        else {team_a: team_b, team_b: team_a}
    )

    normalized_dest = {
        k.strip().lower(): v.strip().upper() for k, v in proposal.player_destinations.items()
    }

    outgoing_by_team = {
        team_a: proposal.team_a_outgoing_players,
        team_b: proposal.team_b_outgoing_players,
    }
    if team_c:
        outgoing_by_team[team_c] = proposal.team_c_outgoing_players

    for src_team, players in outgoing_by_team.items():
        for player in players:
            dest = normalized_dest.get(player.name.strip().lower(), default_target[src_team])
            if dest not in incoming:
                routing_errors.append(
                    f"Routing error: destination '{dest}' for '{player.name}' is not in trade."
                )
            elif dest == src_team:
                routing_errors.append(
                    f"Routing error: '{player.name}' cannot be routed back to {src_team}."
                )
            else:
                incoming[dest].append(player)

    return incoming, routing_errors


@weave_op
def validate_trade(
    proposal: TradeProposal,
    team_a_cap: TeamCapSheet,
    team_b_cap: TeamCapSheet,
    team_c_cap: TeamCapSheet | None = None,
) -> CapValidationResult:
    """Deterministically validate a 2- or 3-team trade against 2026-27 NBA CBA rules."""
    with tracer.start_as_current_span("cap_validator.validate_trade") as span:
        team_a = proposal.team_a.strip().upper()
        team_b = proposal.team_b.strip().upper()
        team_c = proposal.team_c.strip().upper() if proposal.team_c else None

        teams = [team_a, team_b] + ([team_c] if team_c else [])
        span.set_attribute("trade.team_a", team_a)
        span.set_attribute("trade.team_b", team_b)
        if team_c:
            span.set_attribute("trade.team_c", team_c)

        violations: list[str] = []
        warnings: list[str] = []

        if len(set(teams)) != len(teams):
            violations.append(f"Invalid trade: duplicate team in proposal ({', '.join(teams)}).")

        if team_a_cap.team.strip().upper() != team_a:
            violations.append(
                f"Cap sheet mismatch: expected {team_a} cap sheet, got {team_a_cap.team}."
            )
        if team_b_cap.team.strip().upper() != team_b:
            violations.append(
                f"Cap sheet mismatch: expected {team_b} cap sheet, got {team_b_cap.team}."
            )
        if team_c:
            if team_c_cap is None:
                violations.append(f"Cap sheet missing: expected {team_c} cap sheet.")
            elif team_c_cap.team.strip().upper() != team_c:
                violations.append(
                    f"Cap sheet mismatch: expected {team_c} cap sheet, got {team_c_cap.team}."
                )

        for label, cap_sheet in [(team_a, team_a_cap), (team_b, team_b_cap)] + (
            [(team_c, team_c_cap)] if team_c and team_c_cap else []
        ):
            if cap_sheet.source == "fallback":
                violations.append(
                    f"Unverified cap data ({label}): cannot approve trade using fallback payroll."
                )

        has_assets = any(
            [
                proposal.team_a_outgoing_players,
                proposal.team_b_outgoing_players,
                proposal.team_c_outgoing_players,
                proposal.team_a_outgoing_picks,
                proposal.team_b_outgoing_picks,
                proposal.team_c_outgoing_picks,
                proposal.team_a_outgoing_cash > 0,
                proposal.team_b_outgoing_cash > 0,
                proposal.team_c_outgoing_cash > 0,
            ]
        )
        if not has_assets:
            violations.append("Invalid trade: at least one player, pick, or cash asset is required.")

        all_players = [
            *proposal.team_a_outgoing_players,
            *proposal.team_b_outgoing_players,
            *proposal.team_c_outgoing_players,
        ]
        for dup in _find_duplicate_players(all_players):
            violations.append(f"Invalid trade: duplicate player '{dup}' included in proposal.")

        incoming_map, routing_errors = _route_incoming_players(proposal, teams)
        violations.extend(routing_errors)

        a_out, a_in, a_post, a_apron, a_viol, a_warn = _validate_team_side(
            team_name=team_a,
            cap_sheet=team_a_cap,
            outgoing_players=proposal.team_a_outgoing_players,
            incoming_players=incoming_map.get(team_a, []),
            outgoing_picks=proposal.team_a_outgoing_picks,
            outgoing_cash=proposal.team_a_outgoing_cash,
        )
        b_out, b_in, b_post, b_apron, b_viol, b_warn = _validate_team_side(
            team_name=team_b,
            cap_sheet=team_b_cap,
            outgoing_players=proposal.team_b_outgoing_players,
            incoming_players=incoming_map.get(team_b, []),
            outgoing_picks=proposal.team_b_outgoing_picks,
            outgoing_cash=proposal.team_b_outgoing_cash,
        )
        violations.extend(a_viol)
        violations.extend(b_viol)
        warnings.extend(a_warn)
        warnings.extend(b_warn)

        c_out = c_in = c_post = 0
        c_apron: ApronStatus = "below_cap"
        if team_c and team_c_cap is not None:
            c_out, c_in, c_post, c_apron, c_viol, c_warn = _validate_team_side(
                team_name=team_c,
                cap_sheet=team_c_cap,
                outgoing_players=proposal.team_c_outgoing_players,
                incoming_players=incoming_map.get(team_c, []),
                outgoing_picks=proposal.team_c_outgoing_picks,
                outgoing_cash=proposal.team_c_outgoing_cash,
            )
            violations.extend(c_viol)
            warnings.extend(c_warn)

        is_legal = len(violations) == 0
        span.set_attribute("trade.is_legal", is_legal)
        span.set_attribute("trade.violation_count", len(violations))

        if is_legal:
            parts = [
                f"{team_a} (${a_out:,} out / ${a_in:,} in, post-trade {a_apron})",
                f"{team_b} (${b_out:,} out / ${b_in:,} in, post-trade {b_apron})",
            ]
            if team_c:
                parts.append(f"{team_c} (${c_out:,} out / ${c_in:,} in, post-trade {c_apron})")
            summary = "LEGAL TRADE: " + " <-> ".join(parts) + "."
        else:
            summary = f"ILLEGAL TRADE ({len(violations)} violation(s)): " + "; ".join(violations)

        return CapValidationResult(
            is_legal=is_legal,
            violations=violations,
            warnings=warnings,
            team_a_outgoing_salary=a_out,
            team_a_incoming_salary=a_in,
            team_a_post_trade_payroll=a_post,
            team_a_post_trade_apron=a_apron,
            team_b_outgoing_salary=b_out,
            team_b_incoming_salary=b_in,
            team_b_post_trade_payroll=b_post,
            team_b_post_trade_apron=b_apron,
            team_c_outgoing_salary=c_out,
            team_c_incoming_salary=c_in,
            team_c_post_trade_payroll=c_post,
            team_c_post_trade_apron=c_apron,
            summary=summary,
        )

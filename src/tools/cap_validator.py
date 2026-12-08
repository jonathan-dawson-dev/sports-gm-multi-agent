"""Deterministic 2026-27 NBA CBA salary cap validator.

Pure Python implementation — never delegate salary cap arithmetic to an LLM.
"""

from __future__ import annotations

import re

from opentelemetry import trace

from src.models import ApronStatus, CapValidationResult, Player, TeamCapSheet, TradeProposal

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

    # 2. Salary matching rules
    if incoming_salary == 0:
        # Sending out salary/picks/cash without taking back salary is always cap-legal.
        pass
    elif post_payroll <= SALARY_CAP_2026_27:
        # Team remains under the salary cap after the trade; cap space absorbs incoming salary.
        pass
    elif pre_payroll >= FIRST_APRON_2026_27 or post_payroll > FIRST_APRON_2026_27:
        # First Apron (and Second Apron) teams cannot take back > 100% of outgoing salary.
        if incoming_salary > outgoing_salary:
            violations.append(
                f"First Apron violation ({team_name}): incoming salary (${incoming_salary:,}) "
                f"exceeds 100% of outgoing salary (${outgoing_salary:,})."
            )
    else:
        # Over-cap (below First Apron): official 3-tier CBA matching rule.
        max_incoming = max_over_cap_incoming_salary(outgoing_salary)
        if incoming_salary > max_incoming:
            violations.append(
                f"Salary matching violation ({team_name}): incoming salary (${incoming_salary:,}) "
                f"exceeds CBA matching limit (${max_incoming:,}) for outgoing "
                f"salary (${outgoing_salary:,})."
            )

    # 3. Informational warnings for apron transitions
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


def _is_restricted_second_apron_pick(pick: str) -> bool:
    """Return True if a pick string represents a swap or a pick >= 2033."""
    lowered = pick.lower()
    if "swap" in lowered:
        return True
    years = re.findall(r"\b(20\d{2})\b", pick)
    return any(int(y) >= DISTANT_PICK_YEAR for y in years)


def validate_trade(
    proposal: TradeProposal,
    team_a_cap: TeamCapSheet,
    team_b_cap: TeamCapSheet,
) -> CapValidationResult:
    """Deterministically validate a two-team trade against 2026-27 NBA CBA rules."""
    with tracer.start_as_current_span("cap_validator.validate_trade") as span:
        team_a = proposal.team_a.strip().upper()
        team_b = proposal.team_b.strip().upper()
        span.set_attribute("trade.team_a", team_a)
        span.set_attribute("trade.team_b", team_b)

        violations: list[str] = []
        warnings: list[str] = []

        if team_a == team_b:
            violations.append(f"Invalid trade: cannot trade team {team_a} with itself.")

        if team_a_cap.team.strip().upper() != team_a:
            violations.append(
                f"Cap sheet mismatch: expected {team_a} cap sheet, got {team_a_cap.team}."
            )
        if team_b_cap.team.strip().upper() != team_b:
            violations.append(
                f"Cap sheet mismatch: expected {team_b} cap sheet, got {team_b_cap.team}."
            )

        if team_a_cap.source == "fallback":
            violations.append(
                f"Unverified cap data ({team_a}): cannot approve trade using fallback payroll."
            )
        if team_b_cap.source == "fallback":
            violations.append(
                f"Unverified cap data ({team_b}): cannot approve trade using fallback payroll."
            )

        has_assets = any(
            [
                proposal.team_a_outgoing_players,
                proposal.team_b_outgoing_players,
                proposal.team_a_outgoing_picks,
                proposal.team_b_outgoing_picks,
                proposal.team_a_outgoing_cash > 0,
                proposal.team_b_outgoing_cash > 0,
            ]
        )
        if not has_assets:
            violations.append("Invalid trade: at least one player, pick, or cash asset is required.")

        all_players = [*proposal.team_a_outgoing_players, *proposal.team_b_outgoing_players]
        for dup in _find_duplicate_players(all_players):
            violations.append(f"Invalid trade: duplicate player '{dup}' included in proposal.")

        a_out, a_in, a_post, a_apron, a_viol, a_warn = _validate_team_side(
            team_name=team_a,
            cap_sheet=team_a_cap,
            outgoing_players=proposal.team_a_outgoing_players,
            incoming_players=proposal.team_b_outgoing_players,
            outgoing_picks=proposal.team_a_outgoing_picks,
            outgoing_cash=proposal.team_a_outgoing_cash,
        )
        b_out, b_in, b_post, b_apron, b_viol, b_warn = _validate_team_side(
            team_name=team_b,
            cap_sheet=team_b_cap,
            outgoing_players=proposal.team_b_outgoing_players,
            incoming_players=proposal.team_a_outgoing_players,
            outgoing_picks=proposal.team_b_outgoing_picks,
            outgoing_cash=proposal.team_b_outgoing_cash,
        )

        violations.extend(a_viol)
        violations.extend(b_viol)
        warnings.extend(a_warn)
        warnings.extend(b_warn)

        is_legal = len(violations) == 0
        span.set_attribute("trade.is_legal", is_legal)
        span.set_attribute("trade.violation_count", len(violations))

        if is_legal:
            summary = (
                f"LEGAL TRADE: {team_a} (${a_out:,} out / ${a_in:,} in, "
                f"post-trade {a_apron}) <-> {team_b} (${b_out:,} out / ${b_in:,} in, "
                f"post-trade {b_apron})."
            )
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
            summary=summary,
        )

from __future__ import annotations

import argparse
import csv
import json
import os
from collections import Counter
from datetime import datetime, timezone
from html import escape
from pathlib import Path
from typing import Any


DEFAULT_DUMP_DIR = Path(__file__).resolve().parent / "firestore_allowed_dump"
DEFAULT_ROSTERS_PATH = DEFAULT_DUMP_DIR / "starcrafttmgbeta__shared_rosters.json"
DEFAULT_CARDS_PATH = DEFAULT_DUMP_DIR / "starcrafttmgbeta__tactical_cards.json"
DEFAULT_OUTPUT_BASENAME = "tactical_card_roster_stats"
DEFAULT_MINERAL_LIMITS = (500, 1000, 1500, 2000)
RACES = {"Terran", "Protoss", "Zerg"}
RACE_ORDER = ("Terran", "Protoss", "Zerg")
REJECTION_LABELS = {
    "unknown_tactical_card": "Unknown tactical card ID",
    "nonstandard_minerals_limit": "Nonstandard minerals limit",
    "invalid_faction_card": "Invalid faction card",
    "duplicate_unique_tactical_card": "Duplicate unique tactical card",
    "empty_unit_roster": "Empty unit roster",
    "faction_card_race_mismatch": "Faction card race mismatch",
    "incompatible_tactical_card": "Wrong-race tactical card",
    "repeated_single_unit_spam": "Repeated one-unit spam",
    "minerals_used_over_limit": "Minerals over limit",
    "gas_used_over_limit": "Vespene over limit",
    "oversized_unit_roster": "Oversized unit roster",
    "zero_minerals_used": "Zero minerals used",
}


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "Build Tactical Cards (Cost Vespene) pick-rate statistics from "
            "the Firestore shared_rosters dump."
        )
    )
    parser.add_argument("--rosters", type=Path, default=DEFAULT_ROSTERS_PATH)
    parser.add_argument("--cards", type=Path, default=DEFAULT_CARDS_PATH)
    parser.add_argument("--out-dir", type=Path, default=DEFAULT_DUMP_DIR)
    parser.add_argument("--basename", default=DEFAULT_OUTPUT_BASENAME)
    parser.add_argument(
        "--allowed-mineral-limits",
        default=",".join(str(value) for value in DEFAULT_MINERAL_LIMITS),
        help="Comma-separated roster sizes counted as real games.",
    )
    parser.add_argument("--max-roster-units", type=int, default=30)
    parser.add_argument("--max-tactical-cards", type=int, default=12)
    parser.add_argument(
        "--no-rejections",
        action="store_true",
        help="Do not write the filtered roster rejection CSV.",
    )
    return parser.parse_args()


def load_json(path: Path) -> Any:
    with path.open("r", encoding="utf-8") as handle:
        return json.load(handle)


def as_number(value: Any, default: float = 0.0) -> float:
    try:
        if value is None or value == "":
            return default
        return float(value)
    except (TypeError, ValueError):
        return default


def pct(part: int | float, total: int | float) -> float:
    if not total:
        return 0.0
    return round((float(part) / float(total)) * 100.0, 2)


def clean_id(value: Any) -> str:
    return str(value or "").strip()


def faction_tags(card: dict[str, Any]) -> set[str]:
    values = card.get("factionTags")
    if not isinstance(values, list):
        return set()
    return {clean_id(value) for value in values if clean_id(value)}


def is_card_compatible(
    tactical_card: dict[str, Any],
    roster_faction: str,
    faction_card: dict[str, Any],
) -> bool:
    card_faction = clean_id(tactical_card.get("faction"))
    if card_faction == roster_faction:
        return True
    return bool(card_faction and card_faction in faction_tags(faction_card))


def build_rejection(
    roster: dict[str, Any],
    reason: str,
    detail: str = "",
) -> dict[str, Any]:
    state = roster.get("state") if isinstance(roster.get("state"), dict) else {}
    tactical_ids = state.get("tacticalCardIds") if isinstance(state, dict) else []
    if not isinstance(tactical_ids, list):
        tactical_ids = []
    return {
        "roster_id": clean_id(roster.get("id")),
        "reason": reason,
        "detail": detail,
        "created_at": clean_id(roster.get("createdAt")),
        "faction": clean_id(state.get("faction")) if isinstance(state, dict) else "",
        "faction_card_id": clean_id(state.get("factionCardId")) if isinstance(state, dict) else "",
        "minerals_limit": state.get("mineralsLimit") if isinstance(state, dict) else "",
        "minerals_used": state.get("mineralsUsed") if isinstance(state, dict) else "",
        "gas_used": state.get("gasUsed") if isinstance(state, dict) else "",
        "roster_units": len(state.get("roster") or []) if isinstance(state, dict) else 0,
        "tactical_cards": ",".join(clean_id(card_id) for card_id in tactical_ids),
    }


def validate_roster(
    roster: dict[str, Any],
    *,
    tactical_cards_by_id: dict[str, dict[str, Any]],
    faction_cards_by_id: dict[str, dict[str, Any]],
    unique_tactical_ids: set[str],
    allowed_mineral_limits: set[int],
    max_roster_units: int,
    max_tactical_cards: int,
) -> tuple[bool, dict[str, Any] | None]:
    state = roster.get("state") if isinstance(roster, dict) else None
    if not isinstance(state, dict):
        return False, build_rejection(roster, "missing_state")

    roster_faction = clean_id(state.get("faction"))
    faction_card_id = clean_id(state.get("factionCardId"))
    faction_card = faction_cards_by_id.get(faction_card_id)
    if roster_faction not in RACES:
        return False, build_rejection(roster, "invalid_faction", roster_faction)
    if faction_card is None:
        return False, build_rejection(roster, "invalid_faction_card", faction_card_id)
    if clean_id(faction_card.get("faction")) != roster_faction:
        return False, build_rejection(
            roster,
            "faction_card_race_mismatch",
            f"{faction_card_id}:{clean_id(faction_card.get('faction'))}",
        )

    mineral_limit = int(as_number(state.get("mineralsLimit")))
    minerals_used = as_number(state.get("mineralsUsed"))
    if mineral_limit not in allowed_mineral_limits:
        return False, build_rejection(roster, "nonstandard_minerals_limit", str(mineral_limit))

    units = state.get("roster")
    if not isinstance(units, list) or not units:
        return False, build_rejection(roster, "empty_unit_roster")
    if len(units) > max_roster_units:
        return False, build_rejection(roster, "oversized_unit_roster", str(len(units)))

    unit_ids = [clean_id(unit.get("id")) for unit in units if isinstance(unit, dict)]
    if len(unit_ids) >= 8 and len(set(unit_ids)) == 1:
        return False, build_rejection(roster, "repeated_single_unit_spam", unit_ids[0])

    if minerals_used <= 0:
        return False, build_rejection(roster, "zero_minerals_used")
    if minerals_used > mineral_limit:
        return False, build_rejection(roster, "minerals_used_over_limit")

    raw_tactical_ids = state.get("tacticalCardIds")
    if not isinstance(raw_tactical_ids, list):
        return False, build_rejection(roster, "invalid_tactical_cards_shape")

    tactical_ids = [clean_id(card_id) for card_id in raw_tactical_ids if clean_id(card_id)]
    if len(tactical_ids) > max_tactical_cards:
        return False, build_rejection(roster, "too_many_tactical_cards", str(len(tactical_ids)))

    unknown_cards = [card_id for card_id in tactical_ids if card_id not in tactical_cards_by_id]
    if unknown_cards:
        return False, build_rejection(roster, "unknown_tactical_card", ",".join(sorted(set(unknown_cards))))

    tactical_counts = Counter(tactical_ids)
    duplicate_unique_ids = sorted(
        card_id
        for card_id, count in tactical_counts.items()
        if count > 1 and card_id in unique_tactical_ids
    )
    if duplicate_unique_ids:
        return False, build_rejection(
            roster,
            "duplicate_unique_tactical_card",
            ",".join(duplicate_unique_ids),
        )

    incompatible_ids = sorted(
        card_id
        for card_id in set(tactical_ids)
        if not is_card_compatible(tactical_cards_by_id[card_id], roster_faction, faction_card)
    )
    if incompatible_ids:
        return False, build_rejection(
            roster,
            "incompatible_tactical_card",
            ",".join(incompatible_ids),
        )

    gas_limit = int(mineral_limit * 0.10)
    if as_number(state.get("gasUsed")) > gas_limit:
        return False, build_rejection(roster, "gas_used_over_limit", str(gas_limit))

    return True, None


def eligibility_label(card: dict[str, Any]) -> str:
    card_faction = clean_id(card.get("faction"))
    if card_faction in RACES:
        return card_faction
    return card_faction or "Unknown"


def build_stats(
    rosters: list[dict[str, Any]],
    cards: list[dict[str, Any]],
    *,
    allowed_mineral_limits: set[int],
    max_roster_units: int,
    max_tactical_cards: int,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    tactical_cards = [card for card in cards if not card.get("isFactionCard")]
    faction_cards = [card for card in cards if card.get("isFactionCard")]
    tactical_cards_by_id = {clean_id(card.get("id")): card for card in tactical_cards}
    faction_cards_by_id = {clean_id(card.get("id")): card for card in faction_cards}
    unique_tactical_ids = {
        card_id for card_id, card in tactical_cards_by_id.items() if card.get("isUnique")
    }

    valid_rosters: list[dict[str, Any]] = []
    rejections: list[dict[str, Any]] = []
    for roster in rosters:
        ok, rejection = validate_roster(
            roster,
            tactical_cards_by_id=tactical_cards_by_id,
            faction_cards_by_id=faction_cards_by_id,
            unique_tactical_ids=unique_tactical_ids,
            allowed_mineral_limits=allowed_mineral_limits,
            max_roster_units=max_roster_units,
            max_tactical_cards=max_tactical_cards,
        )
        if ok:
            valid_rosters.append(roster)
        elif rejection is not None:
            rejections.append(rejection)

    roster_pick_counts: Counter[str] = Counter()
    copy_counts: Counter[str] = Counter()
    eligible_counts: Counter[str] = Counter()
    valid_by_faction: Counter[str] = Counter()
    valid_by_faction_card: Counter[str] = Counter()
    valid_by_minerals: Counter[str] = Counter()

    for roster in valid_rosters:
        state = roster["state"]
        roster_faction = clean_id(state.get("faction"))
        faction_card_id = clean_id(state.get("factionCardId"))
        faction_card = faction_cards_by_id[faction_card_id]
        tactical_ids = [clean_id(card_id) for card_id in state.get("tacticalCardIds") or []]

        valid_by_faction[roster_faction] += 1
        valid_by_faction_card[faction_card_id] += 1
        valid_by_minerals[str(int(as_number(state.get("mineralsLimit"))))] += 1

        copy_counts.update(tactical_ids)
        for card_id in set(tactical_ids):
            roster_pick_counts[card_id] += 1

        for card_id, tactical_card in tactical_cards_by_id.items():
            if is_card_compatible(tactical_card, roster_faction, faction_card):
                eligible_counts[card_id] += 1

    total_valid = len(valid_rosters)
    card_rows: list[dict[str, Any]] = []
    for card_id, card in tactical_cards_by_id.items():
        picked_rosters = roster_pick_counts[card_id]
        copies = copy_counts[card_id]
        eligible = eligible_counts[card_id]
        card_rows.append(
            {
                "id": card_id,
                "name": clean_id(card.get("name")),
                "faction": clean_id(card.get("faction")),
                "eligibility": eligibility_label(card),
                "cost_vespene": int(as_number(card.get("cost"))),
                "is_unique": bool(card.get("isUnique")),
                "eligible_rosters": eligible,
                "picked_rosters": picked_rosters,
                "picked_copies": copies,
                "pick_rate_pct_eligible": pct(picked_rosters, eligible),
                "pick_rate_pct_all_valid": pct(picked_rosters, total_valid),
                "copies_per_100_eligible_rosters": pct(copies, eligible),
                "copies_per_100_valid_rosters": pct(copies, total_valid),
                "avg_copies_when_selected": round(copies / picked_rosters, 2)
                if picked_rosters
                else 0.0,
            }
        )

    card_rows.sort(
        key=lambda row: (
            -float(row["pick_rate_pct_eligible"]),
            -int(row["picked_rosters"]),
            row["name"],
        )
    )

    rejection_reasons = Counter(row["reason"] for row in rejections)
    rejection_examples = {
        reason: next(row["roster_id"] for row in rejections if row["reason"] == reason)
        for reason in rejection_reasons
    }
    filtered_reasons = [
        {
            "reason": reason,
            "count": count,
            "example_roster_id": rejection_examples.get(reason, ""),
        }
        for reason, count in rejection_reasons.most_common()
    ]

    result = {
        "generated_at": datetime.now(timezone.utc)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z"),
        "source": {
            "rosters_file": str(DEFAULT_ROSTERS_PATH),
            "tactical_cards_file": str(DEFAULT_CARDS_PATH),
        },
        "filters": {
            "allowed_mineral_limits": sorted(allowed_mineral_limits),
            "max_roster_units": max_roster_units,
            "max_tactical_cards": max_tactical_cards,
            "requires_state": True,
            "requires_valid_faction_card": True,
            "requires_faction_card_race_match": True,
            "requires_non_empty_units": True,
            "requires_minerals_used_within_limit": True,
            "requires_known_tactical_cards": True,
            "rejects_duplicate_unique_tactical_cards": True,
            "rejects_incompatible_tactical_cards": True,
            "rejects_gas_used_over_limit": True,
        },
        "summary": {
            "total_rosters": len(rosters),
            "valid_rosters": total_valid,
            "filtered_rosters": len(rejections),
            "valid_roster_rate_pct": pct(total_valid, len(rosters)),
            "tactical_cards_count": len(tactical_cards),
            "faction_cards_count": len(faction_cards),
            "valid_rosters_by_faction": dict(sorted(valid_by_faction.items())),
            "valid_rosters_by_faction_card": dict(sorted(valid_by_faction_card.items())),
            "valid_rosters_by_minerals_limit": dict(sorted(valid_by_minerals.items())),
            "filtered_reasons": filtered_reasons,
        },
        "cards": card_rows,
    }
    return result, rejections


def write_json(path: Path, result: dict[str, Any]) -> None:
    with path.open("w", encoding="utf-8", newline="\n") as handle:
        json.dump(result, handle, ensure_ascii=False, indent=2)
        handle.write("\n")


def write_card_csv(path: Path, rows: list[dict[str, Any]]) -> None:
    fieldnames = [
        "name",
        "id",
        "faction",
        "eligibility",
        "cost_vespene",
        "is_unique",
        "eligible_rosters",
        "picked_rosters",
        "pick_rate_pct_eligible",
        "pick_rate_pct_all_valid",
        "picked_copies",
        "copies_per_100_eligible_rosters",
        "copies_per_100_valid_rosters",
        "avg_copies_when_selected",
    ]
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fieldnames)
        writer.writeheader()
        for row in rows:
            writer.writerow({field: row[field] for field in fieldnames})


def write_rejections_csv(path: Path, rows: list[dict[str, Any]]) -> None:
    fieldnames = [
        "roster_id",
        "reason",
        "detail",
        "created_at",
        "faction",
        "faction_card_id",
        "minerals_limit",
        "minerals_used",
        "gas_used",
        "roster_units",
        "tactical_cards",
    ]
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(rows)


def write_markdown(path: Path, result: dict[str, Any]) -> None:
    summary = result["summary"]
    lines = [
        "# Tactical Cards (Cost Vespene) roster pick rates",
        "",
        f"Generated: {result['generated_at']}",
        "",
        "## Summary",
        "",
        f"- Total rosters: {summary['total_rosters']}",
        f"- Valid rosters after anti-spam filter: {summary['valid_rosters']} "
        f"({summary['valid_roster_rate_pct']}%)",
        f"- Filtered rosters: {summary['filtered_rosters']}",
        "",
        "## Valid rosters by faction",
        "",
        "| Faction | Rosters |",
        "| --- | ---: |",
    ]
    for faction, count in summary["valid_rosters_by_faction"].items():
        lines.append(f"| {faction} | {count} |")

    lines.extend(
        [
            "",
            "## Anti-spam filter reasons",
            "",
            "| Reason | Count | Example roster |",
            "| --- | ---: | --- |",
        ]
    )
    for row in summary["filtered_reasons"]:
        lines.append(
            f"| {row['reason']} | {row['count']} | {row['example_roster_id']} |"
        )

    lines.extend(
        [
            "",
            "## Tactical Card pick rates",
            "",
            (
                "| Card | Eligibility | Cost Vespene | Picked / eligible | "
                "% eligible | Copies | Avg copies when selected |"
            ),
            "| --- | --- | ---: | ---: | ---: | ---: | ---: |",
        ]
    )
    for row in result["cards"]:
        picked = f"{row['picked_rosters']} / {row['eligible_rosters']}"
        lines.append(
            f"| {row['name']} | {row['eligibility']} | {row['cost_vespene']} | "
            f"{picked} | {row['pick_rate_pct_eligible']} | {row['picked_copies']} | "
            f"{row['avg_copies_when_selected']} |"
        )

    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def format_int(value: Any) -> str:
    try:
        return f"{int(value):,}".replace(",", " ")
    except (TypeError, ValueError):
        return "0"


def format_pct(value: Any) -> str:
    try:
        return f"{float(value):.2f}".rstrip("0").rstrip(".") + "%"
    except (TypeError, ValueError):
        return "0%"


def html_attr(value: Any) -> str:
    return escape(str(value or ""), quote=True)


def race_slug(label: str) -> str:
    lowered = str(label or "").strip().lower()
    if "terran" in lowered or "raynor" in lowered:
        return "terran"
    if "protoss" in lowered or "khalai" in lowered or "daelaam" in lowered:
        return "protoss"
    if "zerg" in lowered or "kerrigan" in lowered:
        return "zerg"
    return ""


def race_icon_src(report_path: Path, label: str) -> str:
    slug = race_slug(label)
    if not slug:
        return ""
    icon_path = Path(__file__).resolve().parents[1] / "app" / "static" / "Race" / f"{slug}.svg"
    return Path(os.path.relpath(icon_path, report_path.parent)).as_posix()


def race_badge(report_path: Path, label: str) -> str:
    src = race_icon_src(report_path, label)
    safe_label = escape(str(label or "Unknown"))
    if not src:
        return f'<span class="race-badge">{safe_label}</span>'
    return (
        f'<span class="race-badge race-{html_attr(race_slug(label))}">'
        f'<img src="{html_attr(src)}" alt="" aria-hidden="true">'
        f"<span>{safe_label}</span>"
        "</span>"
    )


def card_row_html(report_path: Path, row: dict[str, Any], *, compact: bool = False) -> str:
    rate = float(row.get("pick_rate_pct_eligible") or 0)
    copies_rate = float(row.get("copies_per_100_eligible_rosters") or 0)
    unique = '<span class="pill unique">Unique</span>' if row.get("is_unique") else ""
    cost = format_int(row.get("cost_vespene"))
    picked = format_int(row.get("picked_rosters"))
    eligible = format_int(row.get("eligible_rosters"))
    copies = format_int(row.get("picked_copies"))
    avg = row.get("avg_copies_when_selected") or 0
    size_class = " card-row-compact" if compact else ""
    return (
        f'<article class="card-row race-line-{html_attr(race_slug(row.get("eligibility", "")))}{size_class}">'
        '<div class="card-row-main">'
        '<div class="card-title-line">'
        f'<h3>{escape(str(row.get("name") or ""))}</h3>'
        f"{unique}"
        "</div>"
        '<div class="card-meta-line">'
        f"{race_badge(report_path, str(row.get('eligibility') or ''))}"
        f'<span class="pill gas">{cost} vespene</span>'
        "</div>"
        "</div>"
        '<div class="bar-cell">'
        '<div class="bar-head">'
        f'<strong>{format_pct(rate)}</strong>'
        f"<span>{picked} / {eligible} rosters</span>"
        "</div>"
        '<div class="bar-track" aria-hidden="true">'
        f'<div class="bar-fill" style="--bar:{rate:.2f}%"></div>'
        "</div>"
        '<div class="bar-foot">'
        f"<span>{copies} copies</span>"
        f"<span>{format_pct(copies_rate)} copies per 100</span>"
        f"<span>{avg:.2f} avg selected</span>"
        "</div>"
        "</div>"
        "</article>"
    )


def rejection_rows_html(summary: dict[str, Any]) -> str:
    reasons = list(summary.get("filtered_reasons") or [])
    max_count = max((int(row.get("count") or 0) for row in reasons), default=1)
    rows = []
    for row in reasons:
        reason = str(row.get("reason") or "")
        count = int(row.get("count") or 0)
        width = (count / max_count) * 100 if max_count else 0
        label = REJECTION_LABELS.get(reason, reason.replace("_", " ").title())
        rows.append(
            "<tr>"
            f"<td>{escape(label)}</td>"
            f"<td>{format_int(count)}</td>"
            '<td><div class="mini-track" aria-hidden="true">'
            f'<span style="--bar:{width:.2f}%"></span>'
            "</div></td>"
            f"<td><code>{escape(str(row.get('example_roster_id') or ''))}</code></td>"
            "</tr>"
        )
    return "\n".join(rows)


def write_html(path: Path, result: dict[str, Any]) -> None:
    summary = result["summary"]
    cards = list(result["cards"])
    total_rosters = int(summary.get("total_rosters") or 0)
    valid_rosters = int(summary.get("valid_rosters") or 0)
    filtered_rosters = int(summary.get("filtered_rosters") or 0)
    filtered_rate = pct(filtered_rosters, total_rosters)
    top_cards = cards[:8]
    cards_by_eligibility: dict[str, list[dict[str, Any]]] = {}
    for row in cards:
        cards_by_eligibility.setdefault(str(row.get("eligibility") or "Unknown"), []).append(row)

    faction_stats = []
    by_faction = summary.get("valid_rosters_by_faction") or {}
    for faction in RACE_ORDER:
        count = int(by_faction.get(faction) or 0)
        faction_stats.append(
            '<div class="metric race-metric">'
            f"{race_badge(path, faction)}"
            f'<strong>{format_int(count)}</strong>'
            f"<span>{format_pct(pct(count, valid_rosters))} of valid rosters</span>"
            "</div>"
        )

    group_order = [
        *RACE_ORDER,
        *sorted(key for key in cards_by_eligibility if key not in RACE_ORDER),
    ]
    eligibility_sections = []
    for label in group_order:
        group_cards = cards_by_eligibility.get(label) or []
        if not group_cards:
            continue
        eligibility_sections.append(
            '<section class="race-panel">'
            '<div class="panel-heading">'
            f"{race_badge(path, label)}"
            f"<span>{len(group_cards)} tactical cards</span>"
            "</div>"
            + "".join(card_row_html(path, row, compact=True) for row in group_cards)
            + "</section>"
        )

    html = f"""<!doctype html>
<html lang="ru">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Tactical Cards roster stats</title>
  <style>
    :root {{
      color-scheme: light;
      --paper: #f6f3ee;
      --ink: #181916;
      --muted: #62655f;
      --line: #d8d1c5;
      --panel: #fffdf8;
      --panel-strong: #ece4d7;
      --terran: #287d8e;
      --protoss: #b78321;
      --zerg: #7b4aa1;
      --good: #3f8f5a;
      --warn: #bc5b35;
      --shadow: 0 18px 40px rgba(36, 31, 23, 0.10);
    }}

    * {{
      box-sizing: border-box;
    }}

    body {{
      margin: 0;
      background: var(--paper);
      color: var(--ink);
      font-family: Inter, "Segoe UI", Arial, sans-serif;
      letter-spacing: 0;
    }}

    .page {{
      width: min(1180px, calc(100% - 32px));
      margin: 0 auto;
      padding: 28px 0 48px;
    }}

    .report-head {{
      display: grid;
      grid-template-columns: minmax(0, 1.35fr) minmax(320px, 0.65fr);
      gap: 22px;
      align-items: stretch;
      padding: 14px 0 8px;
    }}

    .eyebrow {{
      margin: 0 0 10px;
      color: var(--warn);
      font-size: 12px;
      font-weight: 800;
      text-transform: uppercase;
    }}

    h1 {{
      max-width: 760px;
      margin: 0;
      font-size: clamp(30px, 4vw, 54px);
      line-height: 1.02;
      letter-spacing: 0;
    }}

    .lead {{
      max-width: 720px;
      margin: 16px 0 0;
      color: var(--muted);
      font-size: 16px;
      line-height: 1.55;
    }}

    .source-line {{
      margin-top: 22px;
      color: var(--muted);
      font-size: 13px;
    }}

    .metrics {{
      display: grid;
      grid-template-columns: repeat(2, minmax(0, 1fr));
      gap: 10px;
    }}

    .metric {{
      border: 1px solid var(--line);
      background: #fbf7ef;
      border-radius: 8px;
      padding: 14px;
      min-height: 108px;
    }}

    .metric span {{
      display: block;
      color: var(--muted);
      font-size: 12px;
      line-height: 1.35;
    }}

    .metric strong {{
      display: block;
      margin-top: 8px;
      font-size: 28px;
      line-height: 1;
    }}

    .metric-wide {{
      grid-column: 1 / -1;
    }}

    .section {{
      margin-top: 30px;
      border-top: 1px solid var(--line);
      padding: 24px 0 0;
    }}

    .section-head {{
      display: flex;
      align-items: end;
      justify-content: space-between;
      gap: 18px;
      margin-bottom: 16px;
    }}

    .section h2 {{
      margin: 0;
      font-size: 22px;
      letter-spacing: 0;
    }}

    .section-note {{
      margin: 6px 0 0;
      color: var(--muted);
      font-size: 13px;
      line-height: 1.45;
    }}

    .race-strip {{
      display: grid;
      grid-template-columns: repeat(3, minmax(0, 1fr));
      gap: 12px;
      margin-top: 16px;
    }}

    .race-metric {{
      min-height: 128px;
    }}

    .race-badge {{
      display: inline-flex;
      align-items: center;
      gap: 8px;
      min-width: 0;
      color: var(--ink);
      font-size: 13px;
      font-weight: 800;
      white-space: nowrap;
    }}

    .race-badge img {{
      width: 24px;
      height: 24px;
      object-fit: contain;
      flex: 0 0 auto;
    }}

    .pill {{
      display: inline-flex;
      align-items: center;
      height: 24px;
      border-radius: 999px;
      padding: 0 10px;
      border: 1px solid var(--line);
      background: #f8f1e6;
      color: var(--muted);
      font-size: 12px;
      font-weight: 800;
      white-space: nowrap;
    }}

    .pill.gas {{
      color: #6d4c13;
      background: #f6e9c7;
      border-color: #e4c66e;
    }}

    .pill.unique {{
      color: #684080;
      background: #efe2f7;
      border-color: #d3b8df;
    }}

    .top-grid {{
      display: grid;
      grid-template-columns: repeat(2, minmax(0, 1fr));
      gap: 12px;
    }}

    .race-grid {{
      display: grid;
      grid-template-columns: repeat(2, minmax(0, 1fr));
      gap: 14px;
    }}

    .race-panel {{
      padding: 0;
    }}

    .panel-heading {{
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 12px;
      margin-bottom: 12px;
      padding-bottom: 10px;
      border-bottom: 1px solid var(--line);
      color: var(--muted);
      font-size: 12px;
      font-weight: 800;
    }}

    .card-row {{
      display: grid;
      grid-template-columns: minmax(220px, 0.65fr) minmax(260px, 1fr);
      gap: 18px;
      align-items: center;
      position: relative;
      border: 1px solid var(--line);
      border-left-width: 6px;
      border-radius: 8px;
      background: #fffaf1;
      padding: 14px;
    }}

    .card-row + .card-row {{
      margin-top: 10px;
    }}

    .card-row-compact {{
      grid-template-columns: 1fr;
      gap: 10px;
      padding: 12px;
    }}

    .race-line-terran {{
      border-left-color: var(--terran);
    }}

    .race-line-protoss {{
      border-left-color: var(--protoss);
    }}

    .race-line-zerg {{
      border-left-color: var(--zerg);
    }}

    .card-title-line {{
      display: flex;
      align-items: center;
      gap: 10px;
      flex-wrap: wrap;
    }}

    .card-row h3 {{
      margin: 0;
      font-size: 17px;
      line-height: 1.2;
    }}

    .card-row-compact h3 {{
      font-size: 15px;
    }}

    .card-meta-line {{
      display: flex;
      align-items: center;
      gap: 8px;
      flex-wrap: wrap;
      margin-top: 10px;
    }}

    .bar-head,
    .bar-foot {{
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 12px;
    }}

    .bar-head strong {{
      font-size: 24px;
      line-height: 1;
    }}

    .bar-head span,
    .bar-foot span {{
      color: var(--muted);
      font-size: 12px;
      white-space: nowrap;
    }}

    .bar-foot {{
      margin-top: 8px;
      flex-wrap: wrap;
    }}

    .bar-track {{
      height: 12px;
      margin-top: 10px;
      overflow: hidden;
      border-radius: 999px;
      background: #ece1d1;
    }}

    .bar-fill {{
      width: var(--bar);
      height: 100%;
      border-radius: inherit;
      background: var(--good);
    }}

    .race-line-terran .bar-fill {{
      background: var(--terran);
    }}

    .race-line-protoss .bar-fill {{
      background: var(--protoss);
    }}

    .race-line-zerg .bar-fill {{
      background: var(--zerg);
    }}

    .table-wrap {{
      overflow-x: auto;
      border: 1px solid var(--line);
      border-radius: 8px;
    }}

    table {{
      width: 100%;
      border-collapse: collapse;
      min-width: 760px;
      background: #fffaf1;
    }}

    th,
    td {{
      padding: 12px 14px;
      border-bottom: 1px solid var(--line);
      text-align: left;
      font-size: 13px;
    }}

    th {{
      background: var(--panel-strong);
      color: #4a4032;
      font-size: 12px;
      text-transform: uppercase;
    }}

    td:nth-child(2),
    td:nth-child(4) {{
      text-align: right;
      font-variant-numeric: tabular-nums;
    }}

    tr:last-child td {{
      border-bottom: 0;
    }}

    code {{
      font-family: "Cascadia Mono", Consolas, monospace;
      font-size: 12px;
      color: #5d3b0a;
      background: #f4e7ca;
      border-radius: 5px;
      padding: 3px 6px;
    }}

    .mini-track {{
      height: 8px;
      min-width: 120px;
      border-radius: 999px;
      overflow: hidden;
      background: #ece1d1;
    }}

    .mini-track span {{
      display: block;
      width: var(--bar);
      height: 100%;
      border-radius: inherit;
      background: var(--warn);
    }}

    .footer-note {{
      margin-top: 18px;
      color: var(--muted);
      font-size: 12px;
      line-height: 1.45;
    }}

    @media (max-width: 920px) {{
      .report-head,
      .top-grid,
      .race-grid {{
        grid-template-columns: 1fr;
      }}

      .race-strip {{
        grid-template-columns: 1fr;
      }}

      .card-row {{
        grid-template-columns: 1fr;
      }}
    }}

    @media (max-width: 560px) {{
      .page {{
        width: min(100% - 20px, 1180px);
        padding-top: 10px;
      }}

      .report-head,
      .section {{
        padding-top: 16px;
      }}

      .metrics {{
        grid-template-columns: 1fr;
      }}

      .bar-head {{
        align-items: flex-start;
        flex-direction: column;
      }}
    }}
  </style>
</head>
<body>
  <main class="page">
    <header class="report-head">
      <div>
        <p class="eyebrow">Tactical Cards - Cost Vespene</p>
        <h1>Статистика выбора Tactical Cards в ростерах</h1>
        <p class="lead">
          Проценты считаются по валидным shared rosters после антиспам-фильтра.
          Для race-карт знаменатель - только ростеры этой расы, для sub-faction
          карт - только ростеры, где такая карта легальна.
        </p>
        <div class="source-line">Generated: {escape(str(result["generated_at"]))}</div>
      </div>
      <div class="metrics">
        <div class="metric">
          <span>Total rosters</span>
          <strong>{format_int(total_rosters)}</strong>
          <span>source shared_rosters dump</span>
        </div>
        <div class="metric">
          <span>Valid rosters</span>
          <strong>{format_int(valid_rosters)}</strong>
          <span>{format_pct(summary.get("valid_roster_rate_pct"))} kept</span>
        </div>
        <div class="metric">
          <span>Filtered</span>
          <strong>{format_int(filtered_rosters)}</strong>
          <span>{format_pct(filtered_rate)} anti-spam rejects</span>
        </div>
        <div class="metric">
          <span>Tactical cards</span>
          <strong>{format_int(summary.get("tactical_cards_count"))}</strong>
          <span>Faction cards excluded</span>
        </div>
      </div>
    </header>

    <section class="section">
      <div class="section-head">
        <div>
          <h2>Валидные ростеры по расам</h2>
          <p class="section-note">Фильтр оставляет нормальные игровые лимиты, непустые листы и легальные карты.</p>
        </div>
      </div>
      <div class="race-strip">
        {''.join(faction_stats)}
      </div>
    </section>

    <section class="section">
      <div class="section-head">
        <div>
          <h2>Самые популярные карты</h2>
          <p class="section-note">Сортировка по проценту среди eligible ростеров.</p>
        </div>
      </div>
      <div class="top-grid">
        {''.join(card_row_html(path, row) for row in top_cards)}
      </div>
    </section>

    <section class="section">
      <div class="section-head">
        <div>
          <h2>Разбивка по eligibility</h2>
          <p class="section-note">Каждая карточка сравнивается только с ростерами, где ее можно взять.</p>
        </div>
      </div>
      <div class="race-grid">
        {''.join(eligibility_sections)}
      </div>
    </section>

    <section class="section">
      <div class="section-head">
        <div>
          <h2>Антиспам</h2>
          <p class="section-note">Причины, по которым ростеры не попали в статистику.</p>
        </div>
      </div>
      <div class="table-wrap">
        <table>
          <thead>
            <tr>
              <th>Reason</th>
              <th>Count</th>
              <th>Scale</th>
              <th>Example</th>
            </tr>
          </thead>
          <tbody>
            {rejection_rows_html(summary)}
          </tbody>
        </table>
      </div>
      <p class="footer-note">
        CSV with rejected rosters contains exact roster IDs, rejection reason, and tactical card IDs.
      </p>
    </section>

    <section class="section">
      <div class="section-head">
        <div>
          <h2>Полная таблица Tactical Cards</h2>
          <p class="section-note">Pick rate - процент ростеров, где карта выбрана хотя бы один раз.</p>
        </div>
      </div>
      {''.join(card_row_html(path, row) for row in cards)}
    </section>
  </main>
</body>
</html>
"""
    path.write_text(html, encoding="utf-8")


def main() -> None:
    args = parse_args()
    allowed_mineral_limits = {
        int(value.strip())
        for value in str(args.allowed_mineral_limits).split(",")
        if value.strip()
    }
    if not allowed_mineral_limits:
        raise SystemExit("At least one allowed mineral limit is required.")

    rosters = load_json(args.rosters)
    cards = load_json(args.cards)
    if not isinstance(rosters, list):
        raise SystemExit(f"{args.rosters} must contain a JSON array.")
    if not isinstance(cards, list):
        raise SystemExit(f"{args.cards} must contain a JSON array.")

    result, rejections = build_stats(
        rosters,
        cards,
        allowed_mineral_limits=allowed_mineral_limits,
        max_roster_units=args.max_roster_units,
        max_tactical_cards=args.max_tactical_cards,
    )
    result["source"] = {
        "rosters_file": str(args.rosters),
        "tactical_cards_file": str(args.cards),
    }

    args.out_dir.mkdir(parents=True, exist_ok=True)
    json_path = args.out_dir / f"{args.basename}.json"
    csv_path = args.out_dir / f"{args.basename}.csv"
    md_path = args.out_dir / f"{args.basename}.md"
    html_path = args.out_dir / f"{args.basename}.html"
    rejections_path = args.out_dir / f"{args.basename}_filtered_rosters.csv"

    write_json(json_path, result)
    write_card_csv(csv_path, result["cards"])
    write_markdown(md_path, result)
    write_html(html_path, result)
    if not args.no_rejections:
        write_rejections_csv(rejections_path, rejections)

    print(f"Valid rosters: {result['summary']['valid_rosters']} / {result['summary']['total_rosters']}")
    print(f"Filtered rosters: {result['summary']['filtered_rosters']}")
    print(f"Wrote {json_path}")
    print(f"Wrote {csv_path}")
    print(f"Wrote {md_path}")
    print(f"Wrote {html_path}")
    if not args.no_rejections:
        print(f"Wrote {rejections_path}")


if __name__ == "__main__":
    main()

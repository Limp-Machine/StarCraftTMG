"""Profile tactical-card choices in 2,000-mineral shared rosters.

The Firestore dump is large, so read one top-level JSON object at a time.
"""

from __future__ import annotations

import csv
import json
from collections import Counter, defaultdict
from pathlib import Path

from build_tactical_card_roster_stats import (
    as_number,
    clean_id,
    is_card_compatible,
    validate_roster,
)


DUMP = Path(__file__).parent / "firestore_allowed_dump"
ROSTERS = DUMP / "starcrafttmgbeta__shared_rosters.json"
CARDS = DUMP / "starcrafttmgbeta__tactical_cards.json"


def iter_json_array(path: Path):
    decoder = json.JSONDecoder()
    with path.open("r", encoding="utf-8") as handle:
        buffer = ""
        started = False
        eof = False
        while True:
            buffer = buffer.lstrip()
            if not buffer and not eof:
                buffer = handle.read(262144)
                eof = not buffer
                continue
            if not buffer:
                return
            if not started:
                if buffer[0] != "[":
                    raise ValueError("Expected a JSON array")
                started = True
                buffer = buffer[1:]
                continue
            if buffer[0] == ",":
                buffer = buffer[1:]
                continue
            if buffer[0] == "]":
                return
            try:
                value, end = decoder.raw_decode(buffer)
            except json.JSONDecodeError:
                if eof:
                    raise
                more = handle.read(262144)
                eof = not more
                buffer += more
                continue
            yield value
            buffer = buffer[end:]


def main():
    cards = json.loads(CARDS.read_text(encoding="utf-8"))
    tactical = {clean_id(c.get("id")): c for c in cards if not c.get("isFactionCard")}
    factions = {clean_id(c.get("id")): c for c in cards if c.get("isFactionCard")}
    unique = {cid for cid, c in tactical.items() if c.get("isUnique")}
    profile = Counter()
    invalid = Counter()
    records = []

    for roster in iter_json_array(ROSTERS):
        profile["all"] += 1
        state = roster.get("state") or {}
        if int(as_number(state.get("mineralsLimit"))) != 2000:
            continue
        profile["limit_2000"] += 1
        used = as_number(state.get("mineralsUsed"))
        units = state.get("roster") or []
        ids = state.get("tacticalCardIds") or []
        ok, rejection = validate_roster(
            roster,
            tactical_cards_by_id=tactical,
            faction_cards_by_id=factions,
            unique_tactical_ids=unique,
            allowed_mineral_limits={2000},
            max_roster_units=30,
            max_tactical_cards=12,
        )
        if not ok:
            invalid[rejection["reason"]] += 1
        unit_signature = tuple(sorted(
            (
                clean_id(u.get("id")),
                str(u.get("models", "")),
                tuple(sorted(map(str, u.get("activeUpgrades") or []))),
            )
            for u in units if isinstance(u, dict)
        ))
        records.append({
            "id": clean_id(roster.get("id")),
            "created_at": clean_id(roster.get("createdAt")),
            "faction": clean_id(state.get("faction")),
            "faction_card": clean_id(state.get("factionCardId")),
            "used": used,
            "gas_used": as_number(state.get("gasUsed")),
            "unit_ids": [clean_id(u.get("id")) for u in units if isinstance(u, dict)],
            "unit_signature": unit_signature,
            "card_ids": list(map(clean_id, ids)),
            "valid": ok,
            "rejection": rejection["reason"] if rejection else "",
        })

    near_full = [r for r in records if r["used"] >= 1900]
    valid = [r for r in near_full if r["valid"]]
    groups = defaultdict(list)
    for row in valid:
        signature = (
            row["faction_card"],
            row["unit_signature"],
            tuple(sorted(row["card_ids"])),
            row["used"],
            row["gas_used"],
            row["created_at"][:13],
        )
        groups[signature].append(row)
    kept = []
    burst_groups = 0
    for rows in groups.values():
        rows.sort(key=lambda r: (r["created_at"], r["id"]))
        if len(rows) >= 10:
            burst_groups += 1
            kept.extend(rows[:3])
        else:
            kept.extend(rows)

    def card_stats(sample):
        output = []
        for card_id, card in tactical.items():
            eligible = [
                row for row in sample
                if is_card_compatible(card, row["faction"], factions[row["faction_card"]])
            ]
            picked = sum(card_id in row["card_ids"] for row in eligible)
            output.append((card_id, len(eligible), picked, 100 * picked / len(eligible) if eligible else 0))
        return {row[0]: row[1:] for row in output}

    clean_stats = card_stats(kept)
    raw_stats = card_stats(valid)
    card_rows = []
    for card_id, card in tactical.items():
        eligible, picked, rate = clean_stats[card_id]
        _, _, raw_rate = raw_stats[card_id]
        card_rows.append({
            "faction": clean_id(card.get("faction")),
            "card": clean_id(card.get("name")),
            "card_id": card_id,
            "picked_rosters": picked,
            "eligible_rosters": eligible,
            "pick_rate_pct": round(rate, 1),
            "unfiltered_pick_rate_pct": round(raw_rate, 1),
        })
    card_rows.sort(key=lambda row: (
        row["faction"],
        -row["picked_rosters"] / row["eligible_rosters"],
        row["card"],
    ))

    csv_path = DUMP / "tactical_card_2k_pick_rates.csv"
    with csv_path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(card_rows[0]))
        writer.writeheader()
        writer.writerows(card_rows)

    by_faction = Counter(row["faction"] for row in kept)
    lines = [
        "# Тактические карты в армиях на 2000 минералов",
        "",
        "Данные: текущая локальная выгрузка `starcrafttmgbeta__shared_rosters.json` "
        "и справочник `starcrafttmgbeta__tactical_cards.json`.",
        "",
        f"- Всего опубликованных ростеров: {profile['all']}.",
        f"- С лимитом 2000 минералов: {profile['limit_2000']}.",
        f"- Из них набрано 1900–2000 минералов: {len(near_full)}.",
        f"- После проверки корректности: {len(valid)}.",
        f"- Подозрительных серий одинаковых листов: {burst_groups}; "
        f"повторных публикаций отброшено: {len(valid) - len(kept)}.",
        f"- В итоговом расчёте: {len(kept)} листов "
        f"(Terran {by_faction['Terran']}, Protoss {by_faction['Protoss']}, Zerg {by_faction['Zerg']}).",
        "",
        "Доля карты = число листов с этой картой / число листов, которым карта доступна. "
        "Повторные копии карты в одном листе считаются одним выбором. "
        "Для Malignant Creep база — только листы Kerrigan's Swarm.",
        "",
        "Фильтр корректности: существующая фракционная карта нужной расы, непустой состав "
        "не более 30 отрядов, известные и совместимые тактические карты, не более 12 карт, "
        "нет дублированных уникальных карт, ресурсы в лимите, состав не состоит "
        "целиком из 8+ одинаковых отрядов.",
        "",
        "Фильтр серий: если в один час опубликовано 10+ листов с одинаковой "
        "фракционной картой, составом отрядов (включая модели и улучшения), тактическими "
        "картами и расходом ресурсов, учитываются первые три. Это эвристика: в выгрузке "
        "нет идентификаторов игроков или сведений о сыгранных матчах.",
        "",
    ]
    for faction in ("Terran", "Protoss", "Zerg", "Kerrigan's Swarm"):
        lines.extend((f"## {faction}", "", "| Карта | Выбрали | Доступно | Доля | Без фильтра серий |", "| --- | ---: | ---: | ---: | ---: |"))
        for row in card_rows:
            if row["faction"] == faction:
                lines.append(
                    f"| {row['card']} | {row['picked_rosters']} | {row['eligible_rosters']} | "
                    f"{row['pick_rate_pct']:.1f}% | {row['unfiltered_pick_rate_pct']:.1f}% |"
                )
        lines.append("")
    report_path = DUMP / "tactical_card_2k_pick_rates.md"
    report_path.write_text("\n".join(lines), encoding="utf-8")

    print(json.dumps({
        "total_rosters": profile["all"],
        "limit_2000": profile["limit_2000"],
        "near_full": len(near_full),
        "valid": len(valid),
        "burst_groups": burst_groups,
        "burst_duplicates_removed": len(valid) - len(kept),
        "analyzed": len(kept),
        "by_faction": by_faction,
        "invalid_2000": invalid,
        "report": str(report_path),
        "csv": str(csv_path),
    }, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()

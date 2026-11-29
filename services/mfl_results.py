"""Normalize historical MFL schedule and optional weekly-results exports."""
from collections import defaultdict
from hashlib import sha256
from xml.etree import ElementTree as ET

from services.performance_results import (
    BYE, OPPOSITE, PARTIAL, READY, UNAVAILABLE, UNSUPPORTED,
    ProviderError, Result, Week, compare, positive_int, score,
)


def franchise_id(value):
    return str(value).zfill(4) if positive_int(value) else None


def _export_root(xml, allowed):
    try:
        root = ET.fromstring(xml)
    except (ET.ParseError, TypeError):
        raise ProviderError("MFL returned an unreadable historical export.") from None
    if root.tag == "error" or root.find(".//error") is not None:
        raise ProviderError("MFL denied the historical export. Check the league connection and MFL sign-in.")
    if root.tag not in allowed:
        raise ProviderError("MFL returned an unsupported historical export.")
    return root


def _result(node):
    value = (node.get("result") or "").strip().upper()
    return value if value in OPPOSITE else None


def _franchises(matchup):
    rows = {node.get("id") or node.get("franchise"): node for node in matchup.findall("franchise")}
    for attr in ("home", "away"):
        if matchup.get(attr) and matchup.get(attr) not in rows:
            rows[matchup.get(attr)] = ET.Element("franchise", id=matchup.get(attr))
    return rows


def _week(nodes, own_id, known_ids):
    if not nodes:
        return Week(UNAVAILABLE, "MFL returned no schedule for this week.", league_size=len(known_ids))
    scores = defaultdict(set)
    results = {}
    conflicts = set()
    own_seen = False
    bye = False
    uncertain = False
    missing = False
    active_matchups = 0
    unsupported = False
    for node in nodes:
        raw_rows = _franchises(node)
        rows = {franchise_id(fid): row for fid, row in raw_rows.items() if franchise_id(fid)}
        own = rows.get(own_id)
        has_bye = any(str(fid).strip().upper() in {"BYE", "0000", "0"} for fid in raw_rows)
        unknown_side = len(raw_rows) != len(rows) + sum(
            str(fid).strip().upper() in {"BYE", "0000", "0"} for fid in raw_rows
        )
        for fid, row in rows.items():
            points = score(row.get("score"))
            if points is not None:
                scores[fid].add(points)
        if own is None:
            uncertain |= unknown_side or not rows
            continue
        own_seen = True
        if len(rows) == 1 and has_bye and not unknown_side:
            bye = True
            continue
        active_matchups += 1
        kind = "playoff" if node.get("regularSeason") == "0" else "h2h"
        if len(rows) == 2 and not has_bye and not unknown_side:
            opponent = next(fid for fid in rows if fid != own_id)
            their_row = rows[opponent]
            own_result, other_result = _result(own), _result(their_row)
            own_points, other_points = score(own.get("score")), score(their_row.get("score"))
            # Schedule points are present for past weeks according to the API contract.
            # A postseason tie may have a league-specific tiebreaker.
            result = own_result or OPPOSITE.get(other_result)
            if result is None and own_points is not None and other_points is not None:
                if own_points != other_points or node.get("regularSeason") == "1":
                    result = compare(own_points, other_points)
            identity = node.get("id") or node.get("matchupId") or own.get("isHome") or ""
            key = f"{opponent}:{identity}"
            if len(key) > 125 or (own_result and other_result and own_result != OPPOSITE[other_result]):
                missing = True
                continue
            if result is None or key in conflicts:
                missing = True
                continue
            existing = results.get(key)
            if existing and existing.result != result:
                missing = True
                conflicts.add(key)
                results.pop(key)
                continue
            results[key] = Result(key, kind, result, opponent)
        elif len(rows) > 2 and not unknown_side and not has_bye:
            # A field matchup is official when the provider gives each franchise its result.
            if all(_result(row) for row in rows.values()):
                field = ",".join(sorted(rows))
                key = "field:" + sha256(field.encode()).hexdigest()
                field_result = _result(own)
                if key in conflicts or (key in results and results[key].result != field_result):
                    conflicts.add(key)
                    results.pop(key, None)
                    missing = True
                else:
                    results[key] = Result(key, "all_play", field_result)
            else:
                unsupported = True
        else:
            missing = True

    clean_scores = {fid: next(iter(values)) for fid, values in scores.items() if len(values) == 1}
    size = max(len(known_ids), len(scores))
    scores_complete = len(clean_scores) >= 2 and set(clean_scores) == known_ids
    status, note = READY, None
    if missing or unsupported or uncertain:
        status = PARTIAL if results else UNSUPPORTED if unsupported else UNAVAILABLE
        note = "MFL did not provide a verifiable result for every scheduled contest."
    elif not own_seen:
        if nodes and all(node.get("regularSeason") == "0" for node in nodes):
            status, note = BYE, "No scheduled postseason contest."
        else:
            status, note = UNAVAILABLE, "The linked franchise was absent from the MFL schedule."
    elif bye and not active_matchups:
        status, note = BYE, "Scheduled bye."
    return Week(status, note, clean_scores, list(results.values()), scores_complete, size)


def parse_schedule(xml, completed, own_id, known_ids):
    root = _export_root(xml, {"schedule"})
    by_week = defaultdict(list)
    for node in root.findall("weeklySchedule"):
        week = positive_int(node.get("week"))
        if week and week <= completed:
            by_week[week].extend(node.findall("matchup"))
    return {week: _week(by_week[week], own_id, known_ids) for week in range(1, completed + 1)}


def parse_weekly_results(xml, completed, own_id, known_ids):
    root = _export_root(xml, {"allWeeklyResults", "weeklyResults"})
    by_week = defaultdict(list)
    for node in ([root] if root.tag == "weeklyResults" else root.findall("weeklyResults")):
        week = positive_int(node.get("week"))
        if week and week <= completed:
            nodes = node.findall("matchup")
            # All-play exports can have the franchise group directly under weeklyResults.
            by_week[week].extend(nodes or ([node] if node.findall("franchise") else []))
    return {week: _week(nodes, own_id, known_ids) for week, nodes in by_week.items()}

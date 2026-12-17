#!/usr/bin/env python3
"""Collect Grok Bot activity → schema-compatible grok_box_activity.json.

On the box: last-activity from live agents/<id>/ files + store.db (NOT the
frozen agent-transcripts mirror). On the Mac: prefer a synced
grok_box_activity.json, and overlay last-activity from Grok Bot client
transcript replicas under Application Support when those are newer.

Freshness: any roster bot whose source is >24h old while peers are fresh gets
stale:true. Missing agent dirs fail loudly. Collector prints STALE_SOURCES and
exits 1 when any roster bot is stale or missing. A time that cannot be real
(milliseconds read as seconds, ahead of the clock, NaN) is dropped before anything
is ranked or shown, so it never reads as fresh or stops the build.

Only the GROK_ORDER roster is listed (Haiyuan 2026-09-20), one row per bot. Rows
are matched by agent id, so a bot renamed on the box keeps its numbers and never
shows up twice, and another bot never counts as a roster bot because of its name.
Rooms, placeholders and every other bot are dropped.
"""

from __future__ import annotations

import argparse
import base64
import json
import math
import re
import sqlite3
import sys
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

PT = ZoneInfo("America/Los_Angeles")
# The box paths below are read when a function runs, never as a default bound at import: tests redirect them.
BOX_AGENTS = Path("/home/box/agent-data/agents")
BOX_TRANS = Path("/home/box/agent-data/agent-transcripts")

GROK_ORDER = [
    "Agent Analytics Collection Bot",
    "Github Bot CHY1988",
    "Medium Bot",
    "Agent Manage Bot",
    "Jev",
]
GROK_ROLES = {
    "Agent Analytics Collection Bot": "Collection / vault ops",
    "Github Bot CHY1988": "GitHub / hub publish",
    "Medium Bot": "Medium (id was Linkedin)",
    "Agent Manage Bot": "Chief of staff — dual-layer harness (rooms, Lab, Field Brief watch)",
    "Jev": "Intake / routing (company-in-a-box)",
}
ROSTER_IDS = {
    "6a85c81a-8c66-4169-ae76-60d743932802": "Agent Manage Bot",
    "a70a646f-fe6c-4fdf-8fb1-75a73cbccc4b": "Github Bot CHY1988",
    "a81d2a9a-c28e-4a7b-942d-8ffba226b0cc": "Agent Analytics Collection Bot",
    "5c4c5dd4-6a97-476f-b7fa-9f70f629bc51": "Medium Bot",
    "2ef4d2bc-4750-4633-9ea7-20b3b5015689": "Jev",
}
NAME_TO_ID = {v: k for k, v in ROSTER_IDS.items()}
GROK_SKIP_NAMES = {"New Bot", "Field Brief", "Coding EM"}
GROK_NOTE = (
    "Activity share from local Grok Bot transcripts — not Cursor plan dollars. "
    "Last-activity from the box (agents/<id>/ or routine receipts) + Mac client replicas when newer; "
    "Manage from its routine receipts log; Jev from its jev-route logs or chat folder; "
    "roster bots get stale:true when their source is >24h old while peers are fresh, Jev only at >7 days."
)
GROK_LINKS = {
    "usage_billing": "grokbot://app/v1/settings?id=plan",
    "on_demand": "grokbot://app/v1/settings?id=on-demand",
}
STALE_AFTER_HOURS = 36  # cache-level banner (collected_at age)
SOURCE_STALE_AFTER_HOURS = 24.0  # per-bot relative source staleness
CLOCK_SLACK_S = 300  # the clocks of two machines can differ a little; a time further ahead than this is wrong
# Jev is called on demand via /home/box/bin/jev-route; real usage = router logs.
JEV_ID = "2ef4d2bc-4750-4633-9ea7-20b3b5015689"
JEV_LOG_DIR = Path("/home/box/agent-data/jev/logs")
JEV_SOURCE_LABEL = "jev-route logs"
JEV_STALE_AFTER_HOURS = 24.0 * 7  # stale only if BOTH logs + chat folder >7d
_JEV_LOG_RE = re.compile(r"^(\d{8}T\d{6})(\d{3})?Z(?:-(.+))?\.json$")
# Agent Manage Bot works mostly through server routines that never touch
# agents/<id>/, so its chat folder goes quiet while it works. Each Manage routine
# run appends to the shared receipts log via /home/box/bin/receipt:
#   YYYY-MM-DDTHH:MM PT | <routine folder> | ok|skip|fail|parked | note
# (PT local; Z/UTC/offset stamps also accepted). Other bots write there too, so
# only Manage's routine folders count unless a line carries agent=<...>.
# On the Mac the box log is not visible: the box collector embeds the summary as
# bots[Manage].manage_receipts (and .receipts) in grok_box_activity.json and we reuse the newest.
MANAGE_ID = "6a85c81a-8c66-4169-ae76-60d743932802"
RECEIPTS_LOG = Path("/home/box/agent-data/receipts/routine-receipts.log")
MANAGE_RECEIPTS_LABEL = "routine receipts"
MANAGE_RECEIPT_ROUTINES = {
    "weekday-usage-dashboard-refresh",
    "daily-harness-lab-curate-publish",
    "daily-harness-lab-collect-kick",
    "weekly-playbook-card-sync",
    "weekday-specialist-ops-nudge",
    "weekday-pr-board-sweep",
    "30595382-8271-5c77-8818-26c0ebc3f6d3",  # weekday-pr-board-sweep routine id
    "nightly-mac-harness-audit",
    "coding-em-kick-pickup-check",
    "jev-shadow-savings-tally",
    "daily-mac-cli-update",
}
MANAGE_AGENT_NAMES = {"manage", "agent manage bot", "agent-manage", "agent-manage-bot", MANAGE_ID}
_RECEIPT_TS_RE = re.compile(
    r"^(\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(?::\d{2})?)\s*(PT|PDT|PST|UTC|Z|[+-]\d{2}:?\d{2})?$"
)
_RECEIPT_AGENT_RE = re.compile(r"^agent\s*[=:]\s*(.+)$", re.I)
# What "last activity" is made of; when two rows for one bot are merged, all of it comes from one row, except that the
# newest chat time is kept behind a receipt.
ACTIVITY_KEYS = ("last_transcript_activity_pt", "activity_source", "activity_source_detail", "source_mtime_epoch",
                 "chat_folder_last_pt", "chat_folder_source")
# Summaries a row carries of a log outside the chat, with the field that says how recent each one is and its text form.
LOG_SUMMARIES = {"manage_receipts": ("newest_epoch", "newest_pt"), "receipts": ("newest_epoch", "newest_pt"),
                 "jev_calls": ("newest_log_epoch", "newest_log_pt")}
SKIP_BASENAMES = {
    "store.db-shm",
    "conversation-blobs.db-shm",
    "settings.json",
}


def finite_tree(obj):
    """Copy of a JSON-ready tree with every NaN / ±inf float replaced by None, so json.dumps(...,
    allow_nan=False) always succeeds and the output is strict JSON (null, never NaN or Infinity)."""
    if isinstance(obj, dict):
        return {k: finite_tree(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [finite_tree(v) for v in obj]
    if isinstance(obj, float) and not math.isfinite(obj):
        return None
    return obj


def _mtime_pt(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).astimezone(PT).strftime("%Y-%m-%d %H:%M %Z")


def usable_epoch(v, now_ts: float | None = None) -> float | None:
    """v as seconds since 1970, or None when nothing can have happened then: not a number (true is none), NaN,
    infinite, before 2001, or ahead of the clock, which is also where milliseconds read as seconds land."""
    if now_ts is None:
        now_ts = datetime.now(timezone.utc).timestamp()
    return float(v) if type(v) in (int, float) and 1e9 < v <= now_ts + CLOCK_SLACK_S else None


def ms_to_pt(ms: int | float | None) -> str | None:
    if ms is None:
        return None
    try:
        return _mtime_pt(float(ms) / 1000.0)
    except Exception:
        return None


def empty_bot(name: str) -> dict:
    return {
        "id": NAME_TO_ID.get(name),
        "name": name,
        "title": "",
        "role": GROK_ROLES.get(name, ""),
        "messages": {"user": 0, "assistant": 0, "tool": 0, "total": 0, "assistant_tool": 0},
        "transcript_bytes": 0,
        "transcript_mb": 0.0,
        "last_transcript_activity_pt": None,
        "automation_runs": 0,
        "last_automation_started_pt": None,
        "share_assistant_tool_pct": 0.0,
        "missing_transcript": True,
        "missing_agent_dir": False,
        "activity_source": None,
        "source_mtime_epoch": None,
        "stale": False,
        "stale_reason": None,
    }


def _consider(ts, path, best, now_ts=None):
    ts = usable_epoch(ts, now_ts)  # one file or entry with a wrong time must not hide the good ones
    if ts is None:
        return best
    if best is None or ts > best[0]:
        return (ts, path)
    return best


def newest_agent_dir_activity(agent_dir: Path):
    best = None
    if not agent_dir.is_dir():
        return None
    for p in agent_dir.rglob("*"):
        if not p.is_file():
            continue
        if p.name in SKIP_BASENAMES or p.name.endswith(".bak"):
            continue
        try:
            st = p.stat()
        except OSError:
            continue
        if p.name.endswith("-wal") and st.st_size == 0:
            continue
        rel = str(p.relative_to(agent_dir))
        best = _consider(st.st_mtime, f"agents/{agent_dir.name}/{rel}", best)
    return best


def store_db_latest_ts(agent_dir: Path):
    db = agent_dir / "store.db"
    if not db.exists():
        return None
    best = None
    try:
        con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    except Exception:
        return None
    try:
        try:
            for (entry,) in con.execute("SELECT entry FROM transcript_entries"):
                try:
                    obj = json.loads(entry) if isinstance(entry, str) else None
                except Exception:
                    continue
                if not isinstance(obj, dict):
                    continue
                ts = obj.get("timestampMs")
                if isinstance(ts, (int, float)) and ts > 1e11:
                    best = _consider(ts / 1000.0, f"agents/{agent_dir.name}/store.db#transcript_entries", best)
        except Exception:
            pass
        try:
            row = con.execute("SELECT value FROM kv WHERE key='unreadState'").fetchone()
            if row:
                obj = json.loads(row[0])
                for kk in ("lastActivityAt", "lastUnreadActivityAt", "lastViewedAt"):
                    ts = obj.get(kk) or 0
                    if isinstance(ts, (int, float)) and ts > 1e11:
                        best = _consider(ts / 1000.0, f"agents/{agent_dir.name}/store.db#unreadState.{kk}", best)
        except Exception:
            pass
        try:
            row = con.execute("SELECT value FROM kv WHERE key='lastTurnSettlement'").fetchone()
            if row:
                obj = json.loads(row[0])
                ts = obj.get("settledAtMs")
                if isinstance(ts, (int, float)) and ts > 1e11:
                    best = _consider(ts / 1000.0, f"agents/{agent_dir.name}/store.db#lastTurnSettlement", best)
        except Exception:
            pass
    finally:
        con.close()
    return best


def automation_latest(agent_dir: Path):
    autod = agent_dir / "automations"
    best = None
    runs = 0
    if not autod.is_dir():
        return None, 0
    for auto_json in autod.glob("*/automation.json"):
        try:
            data = json.loads(auto_json.read_text())
        except Exception:
            continue
        lr = data.get("lastRunAt")
        if isinstance(lr, (int, float)) and lr > 1e11:
            best = _consider(lr / 1000.0, f"agents/{agent_dir.name}/automations/{auto_json.parent.name}/automation.json#lastRunAt", best)
    for runs_path in autod.glob("*/runs.json"):
        try:
            raw = json.loads(runs_path.read_text())
        except Exception:
            continue
        entries = raw if isinstance(raw, list) else (raw.get("runs") or raw.get("entries") or [])
        if not isinstance(entries, list):
            continue
        runs += len(entries)
        for e in entries:
            if not isinstance(e, dict):
                continue
            sa = e.get("startedAt") or e.get("started_at") or e.get("endedAt")
            if isinstance(sa, (int, float)) and sa > 1e11:
                best = _consider(sa / 1000.0, f"agents/{agent_dir.name}/automations/{runs_path.parent.name}/runs.json", best)
            elif isinstance(sa, (int, float)) and sa > 1e9:
                best = _consider(float(sa), f"agents/{agent_dir.name}/automations/{runs_path.parent.name}/runs.json", best)
    return best, runs


def _collect_one(d: Path, trans_dir: Path) -> dict:
    prof = json.loads((d / "profile.json").read_text())
    aid = d.name
    name = prof.get("name") or aid
    counts: Counter = Counter()
    size = 0
    tp = trans_dir / aid / f"{aid}.jsonl"
    if tp.exists():
        st = tp.stat()
        size = st.st_size
        with tp.open() as f:
            for line in f:
                try:
                    o = json.loads(line)
                except Exception:
                    continue
                r = o.get("role") if isinstance(o, dict) else None
                if r in ("user", "assistant", "tool"):
                    counts[r] += 1
    store = d / "store.db"
    if sum(counts.values()) == 0 and store.exists():
        try:
            con = sqlite3.connect(f"file:{store}?mode=ro", uri=True)
            rows = con.execute("SELECT entry FROM transcript_entries").fetchall()
            con.close()
            for (entry,) in rows:
                try:
                    o = json.loads(entry) if isinstance(entry, str) else {}
                except Exception:
                    continue
                kind = (o.get("kind") or "").lower()
                if kind in ("user-message", "user", "receive-message"):
                    counts["user"] += 1
                elif kind in ("send-message", "assistant"):
                    counts["assistant"] += 1
                elif "tool" in kind:
                    counts["tool"] += 1
                elif kind and kind != "event":
                    counts["assistant"] += 1
            if rows:
                size = max(size, store.stat().st_size)
        except Exception:
            pass

    best = None
    nd = newest_agent_dir_activity(d)
    if nd:
        best = _consider(nd[0], nd[1], best)
    sd = store_db_latest_ts(d)
    if sd:
        best = _consider(sd[0], sd[1], best)
    ad, auto_runs = automation_latest(d)
    if ad:
        best = _consider(ad[0], ad[1], best)

    at = counts["assistant"] + counts["tool"]
    return {
        "id": aid,
        "name": name,
        "title": prof.get("title") or "",
        "role": GROK_ROLES.get(name, prof.get("title") or ""),
        "messages": {
            "user": counts["user"],
            "assistant": counts["assistant"],
            "tool": counts["tool"],
            "total": counts["user"] + counts["assistant"] + counts["tool"],
            "assistant_tool": at,
        },
        "transcript_bytes": size,
        "transcript_mb": round(size / (1024 * 1024), 2),
        "last_transcript_activity_pt": _mtime_pt(best[0]) if best else None,
        "activity_source": best[1] if best else None,
        "source_mtime_epoch": best[0] if best else None,
        "automation_runs": auto_runs,
        "last_automation_started_pt": _mtime_pt(ad[0]) if ad else None,
        "missing_transcript": best is None and sum(counts.values()) == 0,
        "missing_agent_dir": False,
        "stale": False,
        "stale_reason": None,
    }


def jev_route_stats(now: datetime | None = None, log_dir: Path | None = None) -> dict | None:
    """Count jev-route calls from log filenames (UTC stamp + gate). None if dir absent."""
    log_dir = log_dir or JEV_LOG_DIR
    if not log_dir.is_dir():
        return None
    now_ts = (now or datetime.now(timezone.utc)).timestamp()
    total = last_24h = last_7d = 0
    by_gate: dict[str, int] = {}
    newest = None
    for p in log_dir.iterdir():
        m = _JEV_LOG_RE.match(p.name)
        if not m or not p.is_file():
            continue
        try:
            dt = datetime.strptime(m.group(1), "%Y%m%dT%H%M%S").replace(tzinfo=timezone.utc)
        except ValueError:
            continue
        ts = usable_epoch(dt.timestamp() + (int(m.group(2)) / 1000.0 if m.group(2) else 0.0), now_ts)
        if ts is None:  # future-dated, skipped like a receipt
            continue
        gate = m.group(3) or "untagged"
        total += 1
        by_gate[gate] = by_gate.get(gate, 0) + 1
        age_h = (now_ts - ts) / 3600.0
        last_24h += age_h <= 24.0
        last_7d += age_h <= 24.0 * 7
        newest = _consider(ts, f"jev/logs/{p.name}", newest, now_ts)
    return {
        "source": JEV_SOURCE_LABEL,
        "log_dir": str(log_dir),
        "total": total,
        "last_24h": int(last_24h),
        "last_7d": int(last_7d),
        "by_gate": dict(sorted(by_gate.items(), key=lambda kv: (-kv[1], kv[0]))),
        "newest_log": newest[1] if newest else None,
        "newest_log_epoch": newest[0] if newest else None,
        "newest_log_pt": _mtime_pt(newest[0]) if newest else None,
    }


def apply_jev_route_logs(bots: list[dict], now: datetime | None = None) -> list[dict]:
    """Jev last-activity = newer of jev-route logs / chat folder; label 'jev-route logs'."""
    calls = jev_route_stats(now)
    if calls is None:
        return bots
    for b in bots:
        if (b.get("id") or NAME_TO_ID.get(b.get("name") or "")) != JEV_ID:
            continue
        chat_ts, chat_src = b.get("source_mtime_epoch"), b.get("activity_source")
        log_ts = calls.get("newest_log_epoch")
        if log_ts is not None and (chat_ts is None or log_ts > float(chat_ts)):
            win_ts, win_src = log_ts, calls.get("newest_log")
        else:
            win_ts, win_src = chat_ts, chat_src
        b["chat_folder_last_pt"] = _mtime_pt(float(chat_ts)) if chat_ts is not None else None
        b["chat_folder_source"] = chat_src
        b["source_mtime_epoch"] = win_ts
        b["last_transcript_activity_pt"] = _mtime_pt(float(win_ts)) if win_ts is not None else None
        b["activity_source"] = JEV_SOURCE_LABEL
        b["activity_source_detail"] = win_src
        b["jev_calls"] = calls
    return bots


def parse_receipt_ts(raw: str) -> float | None:
    """Receipt stamp -> epoch. 'PT'/no zone = America/Los_Angeles; Z/UTC/offset honored."""
    m = _RECEIPT_TS_RE.match(raw.strip())
    if not m:
        return None
    base, zone = m.group(1).replace(" ", "T"), (m.group(2) or "PT").upper()
    fmt = "%Y-%m-%dT%H:%M:%S" if base.count(":") == 2 else "%Y-%m-%dT%H:%M"
    try:
        dt = datetime.strptime(base, fmt)
    except ValueError:
        return None
    if zone in ("PT", "PDT", "PST"):
        dt = dt.replace(tzinfo=PT)
    elif zone in ("Z", "UTC"):
        dt = dt.replace(tzinfo=timezone.utc)
    else:
        try:
            dt = datetime.fromisoformat(base + (zone if ":" in zone else zone[:3] + ":" + zone[3:]))
        except ValueError:
            return None
    return dt.timestamp()


def _receipt_is_manage(routine: str, extra: list[str]) -> bool:
    for f in extra:
        m = _RECEIPT_AGENT_RE.match(f.strip())
        if m:  # explicit agent field wins over folder attribution
            return m.group(1).strip().lower() in MANAGE_AGENT_NAMES
    return routine in MANAGE_RECEIPT_ROUTINES


def manage_receipt_stats(now: datetime | None = None, log: Path | None = None) -> dict | None:
    """Manage routine runs from the receipts log. None if the log is absent (e.g. Mac)."""
    log = log or RECEIPTS_LOG
    if not log.is_file():
        return None
    now_ts = (now or datetime.now(timezone.utc)).timestamp()
    total = last_24h = last_7d = 0
    by_routine: dict[str, int] = {}
    newest = None
    try:
        lines = log.read_text(errors="replace").splitlines()
    except OSError:
        return None
    for line in lines:
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        parts = [x.strip() for x in line.split(" | ")]
        if len(parts) < 3:
            continue
        ts = usable_epoch(parse_receipt_ts(parts[0]), now_ts)
        if ts is None:  # unparseable or future-dated
            continue
        routine, outcome = parts[1], parts[2]
        if not _receipt_is_manage(routine, parts[2:]):
            continue
        total += 1
        by_routine[routine] = by_routine.get(routine, 0) + 1
        age_h = (now_ts - ts) / 3600.0
        last_24h += age_h <= 24.0
        last_7d += age_h <= 24.0 * 7
        if newest is None or ts >= newest[0]:
            newest = (ts, routine, outcome)
    return {
        "source": MANAGE_RECEIPTS_LABEL,
        "log": str(log),
        "total": total,
        "last_24h": int(last_24h),
        "last_7d": int(last_7d),
        "by_routine": dict(sorted(by_routine.items(), key=lambda kv: (-kv[1], kv[0]))),
        "newest_routine": newest[1] if newest else None,
        "newest_outcome": newest[2] if newest else None,
        "newest_epoch": newest[0] if newest else None,
        "newest_pt": _mtime_pt(newest[0]) if newest else None,
    }


def apply_manage_receipts(bots: list[dict], now: datetime | None = None, log: Path | None = None) -> list[dict]:
    """Manage last-activity = its newest routine receipt; chat signals only when it has none.

    The newest receipt counts wherever it stands: in the live box log when visible, in a
    summary the box collector embedded in grok_box_activity.json (bots[Manage].manage_receipts
    or .receipts), or as the last activity the row already has.
    Staleness threshold is unchanged (apply_source_freshness decides).
    """
    now_ts = (now or datetime.now(timezone.utc)).timestamp()
    live = manage_receipt_stats(now, log)
    for b in bots:
        if (b.get("id") or NAME_TO_ID.get(b.get("name") or "")) != MANAGE_ID:
            continue
        b.update(usable_times(b, now_ts))
        stats = newest_summary("newest_epoch", live, b.get("manage_receipts"), b.get("receipts"))
        if stats is None:
            continue
        cur_ts, cur_src = b.get("source_mtime_epoch"), b.get("activity_source")
        if live is not None or "chat_folder_source" not in b:
            if cur_src != MANAGE_RECEIPTS_LABEL:
                b["chat_folder_last_pt"] = _mtime_pt(float(cur_ts)) if cur_ts is not None else None
                b["chat_folder_source"] = cur_src
        b["manage_receipts"] = stats
        r_ts = stats.get("newest_epoch")
        if r_ts is None or (_shows_receipt(b) and cur_ts > r_ts):
            continue
        b["source_mtime_epoch"] = float(r_ts)
        b["last_transcript_activity_pt"] = _mtime_pt(float(r_ts))
        b["activity_source"] = MANAGE_RECEIPTS_LABEL
        b["activity_source_detail"] = (
            f"receipts/routine-receipts.log#{stats.get('newest_routine')} @ {stats.get('newest_pt')}"
        )
        b["missing_transcript"] = False
    return bots


def _is_jev(b: dict) -> bool:
    return (b.get("id") or NAME_TO_ID.get(b.get("name") or "")) == JEV_ID


def _shows_receipt(b: dict) -> bool:
    """A Manage row whose own last activity is a routine receipt: no chat time may replace it."""
    return ((b.get("id") or NAME_TO_ID.get(b.get("name") or "")) == MANAGE_ID
            and b.get("activity_source") == MANAGE_RECEIPTS_LABEL and b.get("source_mtime_epoch") is not None)


def _is_roster(b: dict) -> bool:
    return b.get("id") in ROSTER_IDS or b.get("name") in GROK_ORDER


def apply_source_freshness(bots: list[dict], now: datetime | None = None) -> list[str]:
    """Stale marks + problem labels for roster bots. A bot outside the roster gets its source age but
    no stale mark: an idle side bot is not a broken source, and it must not fail the collector."""
    now_ts = (now or datetime.now(timezone.utc)).timestamp()

    def age_hours(b):
        """Hours since the row's source time, never below zero; None without a usable time."""
        ts = usable_epoch(b.get("source_mtime_epoch"), now_ts)
        return None if ts is None else max(0.0, (now_ts - ts) / 3600.0)

    fresh_exists = any(
        age is not None and age <= SOURCE_STALE_AFTER_HOURS for age in (age_hours(b) for b in bots if _is_roster(b))
    )
    problems = []
    for b in bots:
        age_h = age_hours(b)
        b.pop("source_age_hours", None)  # worked out here, never kept from the box file
        if age_h is not None:
            b["source_age_hours"] = round(age_h, 1)
        if not _is_roster(b):
            b["stale"] = False
            b["stale_reason"] = None
            continue
        if b.get("missing_agent_dir"):
            b["stale"] = True
            b["stale_reason"] = f"roster agent dir missing: agents/{b.get('id')}"
            problems.append(f"{b.get('name')}(missing_dir)")
            continue
        if age_h is None:
            b["stale"] = True
            b["stale_reason"] = "no activity source under agents/<id>/ (or client replica)"
            problems.append(f"{b.get('name')}(no_source)")
            continue
        if _is_jev(b):
            # On-demand: source_mtime_epoch = max(jev-route log, chat folder) → both >7d.
            if age_h > JEV_STALE_AFTER_HOURS:
                b["stale"] = True
                b["stale_reason"] = (
                    f"jev-route logs and chat folder both >{JEV_STALE_AFTER_HOURS:.0f}h old "
                    f"(newest {age_h:.0f}h)"
                )
                problems.append(f"{b.get('name')}({age_h:.0f}h)")
            else:
                b["stale"] = False
                b["stale_reason"] = None
            continue
        if fresh_exists and age_h > SOURCE_STALE_AFTER_HOURS:
            b["stale"] = True
            b["stale_reason"] = (
                f"source {b.get('activity_source')} is {age_h:.0f}h old "
                f"(>{SOURCE_STALE_AFTER_HOURS:.0f}h) while other bots are fresh"
            )
            problems.append(f"{b.get('name')}({age_h:.0f}h)")
        else:
            b["stale"] = False
            b["stale_reason"] = None
    return problems


def roster_name(b: dict) -> str | None:
    """The roster bot a row belongs to: by agent id, because the box can rename a bot and any other bot can
    carry a roster name. Only a row without an id is matched by its exact name."""
    if b.get("id"):
        return ROSTER_IDS.get(b["id"])
    return b.get("name") if b.get("name") in GROK_ORDER else None


def _rank(v) -> float:
    """v as a number to compare; missing or unusable values (text, true, NaN, infinity) rank below every real one."""
    return v if type(v) in (int, float) and -math.inf < v < math.inf else -math.inf


def usable_times(b: dict, now_ts: float | None = None) -> dict:
    """A copy of a row without the times nothing can have happened at (usable_epoch), their text form included.
    Every row goes through this before its times are ranked or shown: a wrong one would win over a good one, read
    as fresh, or fail the step that counts all five bots. The counts of a summary stay."""
    b = dict(b)
    for key, (stamp, text) in LOG_SUMMARIES.items():
        s = b.get(key)
        if isinstance(s, dict) and s.get(stamp) is not None and usable_epoch(s[stamp], now_ts) is None:
            b[key] = {**s, stamp: None, text: None}
    own = b.get("source_mtime_epoch")
    if own is not None and usable_epoch(own, now_ts) is None:
        b.update(source_mtime_epoch=None, last_transcript_activity_pt=None, activity_source=None,
                 activity_source_detail=None)
    return b


def _count(v) -> int | None:
    """v as a whole number, 120.0 as 120, when it can be a number of messages or log entries; else None (text, true, a
    fraction, below zero, absurd)."""
    return int(v) if type(v) in (int, float) and 0 <= v < 10 ** 12 and v == int(v) else None


def message_counts(b: dict) -> tuple[int, dict]:
    """(how complete, the five message counts) of a row. Each count comes out as a whole number, because one without
    would stop the step that adds up all five bots. 2: the row states all five; 1: what it lacks is worked out from the
    others (tool = assistant_tool - assistant); 0: they do not say how many of a kind there were, so it counts as zero."""
    given = b.get("messages") if isinstance(b.get("messages"), dict) else {}
    stated = [_count(given.get(k)) for k in ("user", "assistant", "tool", "assistant_tool", "total")]
    user, assistant, tool, both, total = stated

    def rest(whole, part):
        return None if None in (whole, part) else _count(whole - part)

    if both is None:
        both = rest(total, user) if None in (assistant, tool) else assistant + tool
    if assistant is None:
        assistant = rest(both, tool)
    if tool is None:
        tool = rest(both, assistant)
    if user is None:
        user = rest(total, both)
    complete = (None not in (user, assistant, tool)) + (None not in stated)
    user, assistant, tool = user or 0, assistant or 0, tool or 0
    both = assistant + tool if both is None else both
    total = user + both if total is None else total
    return complete, {"user": user, "assistant": assistant, "tool": tool, "total": total, "assistant_tool": both}


def newest_summary(stamp: str, *found) -> dict | None:
    """The log summary with the newest time; of two equally new the one with more entries, and then the one that lacks
    fewer figures. If those are equal too, nothing was logged in between, so the counts over 24 hours and 7 days can
    only have fallen and the smaller one is the later reading. A figure the chosen one lacks comes from the next best
    that has it: the page would show a missing one as zero. None when there is none."""
    def figures(s):
        counts = {k: _count(s.get(k)) for k in ("total", "last_24h", "last_7d")}
        parts = {k: s[k] for k in ("by_gate", "by_routine") if isinstance(s.get(k), dict)}
        return {**{k: n for k, n in counts.items() if n is not None}, **parts}

    def rank(s):
        has = figures(s)
        return (_rank(s.get(stamp)), has.get("total", -1), len(has),
                -has.get("last_24h", math.inf), -has.get("last_7d", math.inf))

    found = sorted((s for s in found if isinstance(s, dict)), key=rank, reverse=True)
    if not found:
        return None
    best = dict(found[0])
    for s in reversed(found):  # the best one last, so that its own figures stand
        best.update(figures(s))
    return best


def merge_roster_rows(name: str, rows: list[dict]) -> dict:
    """One row for a roster bot. Several rows for one bot are views of the same chat, so counts are never
    added up: the row with the most messages is kept, and a field only another row has is filled in. How
    recent something is does not depend on who saw the most messages: the last activity comes whole from the
    row with the newest source (for Manage the newest receipt, a chat only when no row shows a receipt), and
    each log summary from the row with the newest one. Router calls count for Jev alone, and only here at the
    end: its last activity is the newest call when no chat is newer, but a call says nothing about messages."""
    def newest(b):
        return _rank(b.get("source_mtime_epoch"))

    def fullest(b):
        """The most messages go first; being complete does not outweigh them, because an empty placeholder is complete
        too. Of equals: the row that states more counts itself, the newer one, and last the text of the row, so that
        the order they come in never decides."""
        complete, counts = message_counts(b)
        return counts["total"], complete, newest(b), json.dumps(b, sort_keys=True, default=str)

    rows = sorted(rows, key=fullest, reverse=True)
    out = dict(rows[0], messages=message_counts(rows[0])[1])
    if len(rows) > 1:
        for other in rows[1:]:
            out.update({k: v for k, v in other.items() if out.get(k) is None})
        latest = max(rows, key=lambda b: (_shows_receipt(b), newest(b)))
        for k in ACTIVITY_KEYS:
            out.pop(k, None)
            if k in latest:
                out[k] = latest[k]
        if _shows_receipt(latest):  # the chat behind the receipt is no part of it: keep the newest any row knows
            chats = [(b.get("chat_folder_last_pt"), b.get("chat_folder_source")) if _shows_receipt(b) else
                     (b.get("last_transcript_activity_pt"), b.get("activity_source")) for b in (latest, *rows)]
            out["chat_folder_last_pt"], out["chat_folder_source"] = max(
                chats, key=lambda chat: _rank(usable_epoch(parse_receipt_ts(str(chat[0])))))
        for key, (stamp, _) in LOG_SUMMARIES.items():
            summary = newest_summary(stamp, *(b.get(key) for b in rows))
            if summary is not None:
                out[key] = summary
        out["automation_runs"] = max((b.get("automation_runs") or 0 for b in rows), key=_rank)
        out["missing_transcript"] = all(b.get("missing_transcript") for b in rows)
        out["missing_agent_dir"] = any(b.get("missing_agent_dir") for b in rows)  # never hidden by another row
    out["id"] = NAME_TO_ID[name]  # a row matched by name came without one
    if out.get("name") != name:
        out["name"], out["role"] = name, GROK_ROLES[name]
    calls = out.get("jev_calls")
    if not _is_jev(out):
        out.pop("jev_calls", None)
    elif isinstance(calls, dict) and _rank(calls.get("newest_log_epoch")) > newest(out):
        called = calls["newest_log_epoch"]
        out.update(source_mtime_epoch=called, last_transcript_activity_pt=_mtime_pt(called),
                   activity_source=JEV_SOURCE_LABEL, activity_source_detail=calls.get("newest_log"))
    return out


def normalize_bots(bots: list[dict]) -> list[dict]:
    """Exactly one row per GROK_ORDER bot, in that order; a zero row when the source has none. Rooms,
    placeholders and bots outside the roster are dropped."""
    found: dict[str, list[dict]] = {n: [] for n in GROK_ORDER}
    for b in bots:
        name = roster_name(b)
        if name:
            found[name].append(usable_times(b))
    bots = [merge_roster_rows(n, rows) if rows else empty_bot(n) for n, rows in found.items()]
    fleet_at = sum((b.get("messages") or {}).get("assistant_tool") or 0 for b in bots)
    for b in bots:
        at = (b.get("messages") or {}).get("assistant_tool") or 0
        b["share_assistant_tool_pct"] = round(100.0 * at / fleet_at, 1) if fleet_at else 0.0
        b.setdefault("stale", False)
        b.setdefault("stale_reason", None)
        b.setdefault("activity_source", None)
        b.setdefault("source_mtime_epoch", None)
        b.setdefault("missing_agent_dir", False)
    return bots


def build_payload(bots: list[dict], source: str, now: datetime | None = None, problems: list[str] | None = None) -> dict:
    now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    problems = list(problems or [])
    return {
        "ok": len(problems) == 0,
        "source": source,
        "note": GROK_NOTE,
        "collected_at_pt": now.astimezone(PT).strftime("%Y-%m-%d %H:%M:%S %Z"),
        "collected_at_utc": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "bots": bots,
        "fleet_messages_total": sum(b["messages"]["total"] for b in bots),
        "fleet_assistant_tool_total": sum(b["messages"]["assistant_tool"] for b in bots),
        "links": dict(GROK_LINKS),
        "freshness": {
            "stale_after_hours": SOURCE_STALE_AFTER_HOURS,
            "stale_or_missing": problems,
        },
    }


def collect_box_bots(agents_dir: Path | None = None, trans_dir: Path | None = None) -> list[dict] | None:
    agents_dir, trans_dir = agents_dir or BOX_AGENTS, trans_dir or BOX_TRANS
    if not agents_dir.exists():
        return None
    bots = []
    seen = set()
    for d in sorted(agents_dir.iterdir()):
        if not d.is_dir() or not (d / "profile.json").exists():
            continue
        try:
            b = _collect_one(d, trans_dir)
        except Exception as e:
            print(f"collect_grok_box_activity: skip {d.name}: {e}", file=sys.stderr)
            continue
        if b.get("name") in GROK_SKIP_NAMES:
            continue
        bots.append(b)
        seen.add(d.name)
    for rid, rname in ROSTER_IDS.items():
        if rid not in seen:
            bots.append({**empty_bot(rname), "id": rid, "missing_agent_dir": not (agents_dir / rid).is_dir()})
    bots = normalize_bots(bots)
    apply_jev_route_logs(bots)
    apply_manage_receipts(bots)
    apply_source_freshness(bots)
    return bots


# ── Mac client transcript replicas (live UI clocks) ─────────────────────────

def _b32_decode_name(name: str) -> bytes | None:
    s = name.replace(".blob", "").upper()
    pad = (-len(s)) % 8
    try:
        return base64.b32decode(s + "=" * pad)
    except Exception:
        return None


def client_persistence_root() -> Path:
    return Path.home() / "Library/Application Support/Grok Bot/sand-client-persistence"


def read_client_replica_activity(agent_id: str) -> tuple[float | None, str | None]:
    """Return (epoch_seconds, source_label) from Mac Grok Bot transcript replica."""
    root = client_persistence_root()
    if not root.exists():
        return None, None
    needle = f"transcript.replicas.{agent_id}".encode()
    best_ts = None
    best_label = None
    for blob in root.glob("*.blob"):
        dec = _b32_decode_name(blob.name)
        if not dec or needle not in dec:
            continue
        try:
            data = json.loads(blob.read_text())
            val = data.get("value") or {}
            entries = val.get("entries") or []
        except Exception:
            continue
        ts = None
        if isinstance(entries, list):
            for e in reversed(entries):
                if not isinstance(e, dict):
                    continue
                for kk in ("timestampMs", "createdAt", "at", "persistedAt"):
                    v = e.get(kk)
                    if isinstance(v, (int, float)) and v > 1e9:  # seconds, or milliseconds from 1e11 up
                        ts = usable_epoch(v / 1000.0 if 1e11 < v < 1e14 else v)
                    if ts:
                        break
                if ts:
                    break
        if ts is None:
            # fall back to blob mtime
            ts = usable_epoch(blob.stat().st_mtime)
        if ts is None:
            continue
        label = f"mac-client-replica:{agent_id}"
        if best_ts is None or ts > best_ts:
            best_ts, best_label = ts, label
    return best_ts, best_label


def overlay_client_replicas(bots: list[dict]) -> list[dict]:
    """Prefer Mac client replica last-activity when newer than box source."""
    for b in bots:
        aid = b.get("id") or NAME_TO_ID.get(b.get("name") or "")
        if not aid:
            continue
        if _shows_receipt(b):
            continue
        ts, label = read_client_replica_activity(aid)
        if ts is None:
            continue
        cur = b.get("source_mtime_epoch")
        if cur is None or float(ts) > float(cur):
            b["source_mtime_epoch"] = float(ts)
            b["last_transcript_activity_pt"] = _mtime_pt(float(ts))
            if _is_jev(b) and b.get("jev_calls"):
                b["activity_source_detail"] = label  # keep "jev-route logs" label
            else:
                b["activity_source"] = label
            b["missing_transcript"] = False
    apply_source_freshness(bots)
    return bots


def parse_collected_at(data: dict) -> datetime | None:
    raw = data.get("collected_at_utc")
    if isinstance(raw, str) and raw.strip():
        try:
            dt = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.astimezone(timezone.utc)
        except ValueError:
            pass
    raw = data.get("collected_at_pt")
    if isinstance(raw, str) and raw.strip():
        parts = raw.strip().split()
        base = " ".join(parts[:2])
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
            try:
                return datetime.strptime(base, fmt).replace(tzinfo=PT).astimezone(timezone.utc)
            except ValueError:
                continue
    return None


def staleness(data: dict | None, now: datetime | None = None) -> tuple[bool, str | None]:
    if data is None:
        return True, "no grok_box_activity.json cache — box activity was never synced to this Mac"
    dt = parse_collected_at(data)
    if dt is None:
        return True, "collected_at_utc / collected_at_pt missing or unparseable — cache age unknown"
    now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    age_h = (now - dt).total_seconds() / 3600.0
    if age_h > STALE_AFTER_HOURS:
        shown = data.get("collected_at_pt") or data.get("collected_at_utc")
        return True, f"cache is {age_h:.0f}h old (> {STALE_AFTER_HOURS}h; collected {shown})"
    return False, None


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("-o", "--output", default="-")
    ap.add_argument("--agents-dir", type=Path, default=BOX_AGENTS)
    ap.add_argument("--transcripts-dir", type=Path, default=BOX_TRANS)
    args = ap.parse_args(argv)
    bots = collect_box_bots(args.agents_dir, args.transcripts_dir)
    if bots is None:
        print(f"collect_grok_box_activity: {args.agents_dir} not found — run this on the box", file=sys.stderr)
        return 2
    bots = overlay_client_replicas(bots)
    problems = [f"{b.get('name')}({b.get('stale_reason')})" for b in bots if b.get("stale")]
    # compact labels like box collector
    problems = []
    for b in bots:
        if not b.get("stale"):
            continue
        if b.get("missing_agent_dir"):
            problems.append(f"{b.get('name')}(missing_dir)")
        elif b.get("source_mtime_epoch") is None:
            problems.append(f"{b.get('name')}(no_source)")
        else:
            problems.append(f"{b.get('name')}({b.get('source_age_hours')}h)")
    payload = build_payload(
        bots,
        "box agents/<id>/ live mtimes + store.db (+ Mac client replicas when newer)",
        problems=problems,
    )
    text = json.dumps(finite_tree(payload), indent=2, ensure_ascii=False, allow_nan=False) + "\n"
    if args.output == "-":
        sys.stdout.write(text)
    else:
        out = Path(args.output)
        tmp = out.with_name(out.name + ".tmp")
        tmp.write_text(text)
        tmp.replace(out)
        print(f"wrote {out} ({len(bots)} bots)", file=sys.stderr)
    if problems:
        print("STALE_SOURCES: " + ", ".join(problems))
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

#!/usr/bin/env python3
"""Checks for the 2026-12-16 fleet refresh of the usage page: the five-bot Grok roster, Manage's last
activity, the Cursor CLI card and the OpenCode GLM-5.4 labels.

    python3 test_roster_and_cursor.py

Works in temp folders with a temp HOME, a temp box, fake client replicas and a fake cursor-agent; reads no
real transcripts, receipts, logins or caches, writes no real file and calls no network.
test_no_outside_writes.py checks that.
"""
import base64
import contextlib
import io
import itertools
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

# the builder sits beside the tests where it is published, one folder up in a review copy
sys.path[:0] = [str(Path(__file__).resolve().parent), str(Path(__file__).resolve().parent.parent)]
import collect_and_build as cab  # noqa: E402
import collect_grok_box_activity as box  # noqa: E402

COLLECTION, GITHUB, MEDIUM, MANAGE, JEV = box.GROK_ORDER
REAL_COLLECT_GROK = cab.collect_grok  # another test file may stub it when both run in one process


def pt(epoch):
    return datetime.fromtimestamp(epoch, tz=timezone.utc).astimezone(box.PT).strftime("%Y-%m-%d %H:%M %Z")


def row(name, aid, user=0, assistant=0, tool=0, hours_ago=1.0, **extra):
    """One bot row as the box writes it to grok_box_activity.json."""
    epoch = time.time() - hours_ago * 3600
    return dict({
        "id": aid, "name": name, "title": name, "role": "role text from the box",
        "messages": {"user": user, "assistant": assistant, "tool": tool,
                     "total": user + assistant + tool, "assistant_tool": assistant + tool},
        "transcript_bytes": 1024, "transcript_mb": 0.5, "automation_runs": 7,
        "last_automation_started_pt": None, "last_transcript_activity_pt": pt(epoch),
        "activity_source": f"agents/{aid}/store.db", "source_mtime_epoch": epoch,
        "missing_transcript": False, "missing_agent_dir": False, "stale": False, "stale_reason": None,
    }, **extra)


def receipts(hours_ago):
    epoch = time.time() - hours_ago * 3600
    return {"source": "routine receipts", "total": 9, "newest_routine": "daily-mac-cli-update",
            "newest_outcome": "ok", "newest_epoch": epoch, "newest_pt": pt(epoch)}


def jev_calls(hours_ago, total):
    epoch = time.time() - hours_ago * 3600
    return {"source": "jev-route logs", "total": total, "last_24h": 1, "last_7d": 1, "by_gate": {},
            "newest_log": f"jev/logs/{total}.json", "newest_log_epoch": epoch, "newest_log_pt": pt(epoch)}


def bad_times():
    """What can stand where seconds since 1970 belong although nothing can have happened then."""
    now = time.time()
    return {
        "milliseconds": int(now * 1000), "microseconds": int(now * 1e6), "an hour ahead": now + 3600,
        "tomorrow": now + 86400, "year 2100": 4102444800, "NaN": float("nan"), "infinity": float("inf"),
        "minus infinity": float("-inf"), "true": True, "false": False, "a 401-digit number": 10 ** 400, "zero": 0,
        "before 1970": -now, "a small number": 1234, "a date as text": "2026-12-16T09:30",
        "a number as text": str(int(now)), "a list": [now],
    }


GONE = object()  # the field is not there at all
NO_COUNTS = {"missing": GONE, "null": None, "text": "7", "a list": [7], "true": True, "NaN": float("nan"),
             "infinity": float("inf"), "below zero": -7, "a fraction": 1.5, "a 401-digit number": 10 ** 400}


def damaged(b, field, value=GONE):
    """A copy of row b with one message count taken out, or with something else in its place."""
    left = {k: v for k, v in b["messages"].items() if k != field}
    return dict(b, messages=left if value is GONE else dict(left, **{field: value}))


def both_orders(*rows):
    return (list(rows), list(reversed(rows)))


def box_rows(manage_extra=None):
    """The shape of the 2026-12-16 box file: four roster bots renamed, plus a room and three other bots."""
    ids = box.NAME_TO_ID
    return [
        row("Jev", ids[JEV], role="Jev role from the box"),
        row("Agent Analytics Collection Bot · Research", ids[COLLECTION], 10, 40, 20),
        row("Agent Manage Bot · Chief of staff", ids[MANAGE], 1, 2, 0, hours_ago=5, **(manage_extra or {})),
        row("Coding Group", "room-1", hours_ago=90),
        row("Github Bot", ids[GITHUB], 5, 60, 30),
        row("Grok Bot", "other-1", 3, 100, 0),
        row("Gspace Bot", "other-2"),
        row("Medium Bot · Marketing", ids[MEDIUM], 2, 8, 2, hours_ago=90),
        row("dr eggbot", "other-3"),
    ]


class Sandbox(unittest.TestCase):
    """A temp HOME, a temp builder folder and a temp box: every path the builder or the collector reads or
    writes is redirected, so a mounted box or a real home is never touched."""

    FLEET = (70 + 95 + 12 + 3, 60 + 90 + 10 + 2)  # box_rows(): all messages, assistant and tool messages

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home, self.here, self.box = (Path(tmp.name) / n for n in ("home", "here", "box"))
        self.home.mkdir()
        self.here.mkdir()  # the box folder stays absent, like a Mac without the mount, unless a test makes it
        mirror = self.box / "agent-transcripts"
        for p in (mock.patch.dict(os.environ, {"HOME": str(self.home)}),
                  mock.patch.multiple(cab, HERE=self.here, GROK_CACHE=self.here / "grok_box_activity.json",
                                      BOX_TRANS=mirror),
                  mock.patch.multiple(box, BOX_AGENTS=self.box / "agents", BOX_TRANS=mirror,
                                      RECEIPTS_LOG=self.box / "receipts/routine-receipts.log",
                                      JEV_LOG_DIR=self.box / "jev/logs")):
            p.start()
            self.addCleanup(p.stop)

    def replica(self, aid, user, assistant, hours_ago):
        """A Grok Bot app transcript replica: `user` + `assistant` messages, the last one hours_ago."""
        root = self.home / "Library/Application Support/Grok Bot/sand-client-persistence"
        root.mkdir(parents=True, exist_ok=True)
        stamp = int((time.time() - hours_ago * 3600) * 1000)
        entries = [{"kind": "message", "role": r, "content": "x", "timestampMs": stamp}
                   for r in ["user"] * user + ["assistant"] * assistant]
        name = base64.b32encode(f"transcript.replicas.{aid}".encode()).decode().rstrip("=").lower()
        (root / f"{name}.blob").write_text(json.dumps({"value": {"entries": entries}}))
        return stamp / 1000.0

    def grok(self, rows, collected=None):
        """The fleet as the builder reads it from a box file with these rows. The totals in the file are wrong for the page
        on purpose: like the real ones they count bots outside the roster, so the builder has to add up its own five."""
        cab.GROK_CACHE.write_text(json.dumps(dict(box.build_payload([], "box file", collected), bots=rows,
                                                  fleet_messages_total=283, fleet_assistant_tool_total=262)))
        return REAL_COLLECT_GROK()

    def bot(self, grok, name):
        found = [b for b in grok["bots"] if b["name"] == name]
        self.assertEqual(len(found), 1, f"{name}: {len(found)} rows")
        return found[0]

    def build(self, name, rows, why):
        """box_rows() with `rows` standing in for the named bot; returns its row once the fleet is found whole."""
        g = self.grok([r for r in box_rows() if r["id"] != box.NAME_TO_ID[name]] + rows)
        self.assertEqual((g.get("error"), g["fleet_messages_total"], g["fleet_assistant_tool_total"]), (None, *self.FLEET), why)
        self.assertEqual([b["name"] for b in g["bots"] if (b.get("source_age_hours") or 0) < 0], [], why)
        self.page = cab.render_grok_body(g)
        return self.bot(g, name)

    def shown(self, name, rows, why=""):
        """(last activity, where it is from, stale) of the named bot."""
        b = self.build(name, rows, why)
        return b["last_transcript_activity_pt"], b["activity_source"], b["stale"]

    def agent(self, aid, name):
        folder = self.box / "agents" / aid
        folder.mkdir(parents=True)
        (folder / "profile.json").write_text(json.dumps({"name": name, "title": ""}))

    def transcript(self, aid, roles):
        path = box.BOX_TRANS / aid / f"{aid}.jsonl"
        path.parent.mkdir(parents=True)
        path.write_text("".join(json.dumps({"role": r}) + "\n" for r in roles))
        return path

    def run_collector(self):
        """(exit code, printed text, written rows) of the box collector on the temp box."""
        out, said = self.here / "out.json", io.StringIO()
        with contextlib.redirect_stdout(said), contextlib.redirect_stderr(said):
            code = box.main(["-o", str(out)])
        return code, said.getvalue(), json.loads(out.read_text())


class IsolationTests(Sandbox):
    """The paths below are the real ones of a mounted box; the sandbox must have moved all of them."""

    def test_a_build_with_a_mounted_box_copies_the_chat_into_the_temp_box_only(self):
        kept = self.transcript(box.NAME_TO_ID[MANAGE], ["user"])
        self.replica(box.NAME_TO_ID[MANAGE], 1, 1, hours_ago=1)
        self.grok(box_rows())
        self.assertEqual(len(kept.read_text().splitlines()), 2)  # the builder's mirror copy landed here

    def test_the_collector_reads_the_temp_receipts_and_router_logs(self):
        for aid, name in box.ROSTER_IDS.items():
            self.agent(aid, name)
        box.RECEIPTS_LOG.parent.mkdir(parents=True)
        box.RECEIPTS_LOG.write_text("2026-12-16T09:30 PT | daily-mac-cli-update | ok | temp\n")
        box.JEV_LOG_DIR.mkdir(parents=True)
        (box.JEV_LOG_DIR / "20261216T183719723Z-worth_running.json").write_text("{}")
        got = self.run_collector()[2]
        self.assertEqual(self.bot(got, MANAGE)["manage_receipts"]["total"], 1)
        self.assertEqual(self.bot(got, JEV)["jev_calls"]["total"], 1)


class RosterTests(Sandbox):
    def test_page_lists_the_five_roster_bots_once_each(self):
        g = self.grok(box_rows())
        self.assertEqual([b["name"] for b in g["bots"]], box.GROK_ORDER)
        page = cab.render_grok_body(g)
        self.assertEqual(re.findall(r"<td><strong>([^<]+)</strong>", page), box.GROK_ORDER)
        for other in ("Coding Group", "Grok Bot</strong>", "Gspace Bot", "dr eggbot", "· Research", "· Marketing"):
            self.assertNotIn(other, page)

    def test_renamed_bot_keeps_its_numbers_under_the_roster_name(self):
        gh = self.bot(self.grok(box_rows()), GITHUB)
        self.assertEqual((gh["id"], gh["messages"]["total"], gh["automation_runs"]), (box.NAME_TO_ID[GITHUB], 95, 7))
        self.assertEqual(gh["role"], box.GROK_ROLES[GITHUB])

    def test_bot_that_kept_its_name_keeps_the_role_from_the_box(self):
        self.assertEqual(self.bot(self.grok(box_rows()), JEV)["role"], "Jev role from the box")

    def test_totals_and_shares_count_the_roster_only(self):
        g = self.grok(box_rows())
        self.assertEqual(g["fleet_messages_total"], 70 + 95 + 12 + 3)
        self.assertEqual(g["fleet_assistant_tool_total"], 60 + 90 + 10 + 2)
        self.assertAlmostEqual(sum(b["share_assistant_tool_pct"] for b in g["bots"]), 100.0, delta=0.3)

    def test_two_rows_for_one_bot_become_one_without_adding_counts(self):
        ids = box.NAME_TO_ID
        stats = {"total": 4}
        rows = [row(GITHUB, ids[GITHUB], 1, 2, 0, hours_ago=1, automation_runs=0),
                row("Github Bot", ids[GITHUB], 5, 60, 30, hours_ago=9, receipts=stats)]
        gh = [b for b in box.normalize_bots(rows) if b["id"] == ids[GITHUB]]
        self.assertEqual(len(gh), 1)
        self.assertEqual(gh[0]["messages"]["total"], 95)  # the fuller view, not 98
        self.assertEqual(gh[0]["automation_runs"], 7)
        self.assertEqual(gh[0]["source_mtime_epoch"], rows[0]["source_mtime_epoch"])  # the newer clock
        self.assertEqual(gh[0]["last_transcript_activity_pt"], rows[0]["last_transcript_activity_pt"])
        self.assertEqual(gh[0]["receipts"], stats)

    def test_missing_roster_bot_still_gets_a_zero_row(self):
        g = self.grok([r for r in box_rows() if r["id"] != box.NAME_TO_ID[MEDIUM]])
        self.assertEqual(self.bot(g, MEDIUM)["messages"]["total"], 0)

    def test_box_collector_writes_the_roster_only(self):
        names = dict(box.ROSTER_IDS, **{box.NAME_TO_ID[GITHUB]: "Github Bot", "other-1": "Gspace Bot",
                                        "room-1": "Coding Group"})
        for aid, name in names.items():
            self.agent(aid, name)
        code, said, got = self.run_collector()
        self.assertEqual(code, 0, said)
        self.assertEqual([b["name"] for b in got["bots"]], box.GROK_ORDER)

    def test_another_bot_with_a_roster_name_never_stands_in_for_a_missing_roster_bot(self):
        for aid, name in box.ROSTER_IDS.items():
            if name != MEDIUM:
                self.agent(aid, name)
        self.agent("other-9", MEDIUM)
        self.transcript("other-9", ["user", "assistant", "assistant", "tool", "tool"])
        code, said, got = self.run_collector()
        self.assertEqual(code, 1)
        self.assertIn("Medium Bot(missing_dir)", said)
        m = self.bot(got, MEDIUM)
        self.assertEqual((m["id"], m["messages"]["total"]), (box.NAME_TO_ID[MEDIUM], 0))
        self.assertTrue(m["missing_agent_dir"] and m["stale"])

    def test_a_cached_row_is_matched_by_id_and_by_name_only_without_one(self):
        extra = {"another bot's id": (row(MEDIUM, "other-9", 100, 100, 0), 12), "no id": (row(MEDIUM, None, 100, 100, 0), 200)}
        for what, (other, total) in extra.items():
            for rows in both_orders(*box_rows(), other):
                self.assertEqual(self.bot(self.grok(rows), MEDIUM)["messages"]["total"], total, what)

    def test_a_row_with_an_empty_id_gets_the_roster_id(self):
        for empty in ("", None):
            fuller = row(GITHUB, empty, 5, 60, 30)
            for rows in ([fuller], *both_orders(fuller, row(GITHUB, box.NAME_TO_ID[GITHUB], 1, 2, 0))):
                gh = self.bot({"bots": box.normalize_bots(rows)}, GITHUB)
                self.assertEqual((gh["id"], gh["messages"]["total"]), (box.NAME_TO_ID[GITHUB], 95), (empty, len(rows)))

    def test_true_is_not_a_message_count(self):
        aid = box.NAME_TO_ID[GITHUB]
        real, broken = row(GITHUB, aid, title="real"), row(GITHUB, aid, title="broken")
        broken["messages"] = dict(broken["messages"], total=True)
        for rows in both_orders(real, broken):
            self.assertEqual(self.bot({"bots": box.normalize_bots(rows)}, GITHUB)["title"], "real")

    def test_a_run_count_that_is_no_number_costs_neither_the_counts_nor_the_good_run_count(self):
        aid = box.NAME_TO_ID[GITHUB]
        for wrong, good in itertools.product(("7", [7], True, float("nan"), float("inf")), (7, 0)):
            for rows in both_orders(row(GITHUB, aid, 5, 60, 30, automation_runs=good), row(GITHUB, aid, 1, 2, 0, automation_runs=wrong)):
                g = self.grok(rows)
                self.assertEqual(repr((g["fleet_messages_total"], self.bot(g, GITHUB)["automation_runs"])), repr((95, good)), wrong)

    def test_a_missing_agent_folder_stays_reported_when_rows_are_merged(self):
        gone = dict(box.empty_bot(MEDIUM), missing_agent_dir=True)
        for rows in both_orders(gone, row(MEDIUM, None, 1, 1, 1)):
            self.assertTrue(self.bot({"bots": box.normalize_bots(rows)}, MEDIUM)["missing_agent_dir"])


class MergeTests(Sandbox):
    """Two rows for one bot: the longer transcript decides the counts, and nothing else."""

    def test_the_newest_manage_receipt_wins_in_either_order(self):
        old, new = receipts(hours_ago=50), receipts(hours_ago=2)
        aid = box.NAME_TO_ID[MANAGE]
        for rows in both_orders(row(MANAGE, aid, 10, 30, 0, hours_ago=50, manage_receipts=old),
                                row("Agent Manage Bot · Chief of staff", aid, 1, 2, 0, hours_ago=2, manage_receipts=new)):
            m = self.bot(self.grok(rows), MANAGE)
            self.assertEqual(m["manage_receipts"], new)
            self.assertEqual((m["last_transcript_activity_pt"], m["messages"]["total"]), (new["newest_pt"], 40))

    def test_the_newest_router_log_summary_wins_in_either_order(self):
        old, new = jev_calls(hours_ago=3, total=3293), jev_calls(hours_ago=1, total=3294)
        aid = box.NAME_TO_ID[JEV]
        for rows in both_orders(row(JEV, aid, hours_ago=1, jev_calls=old), row(JEV, aid, hours_ago=1, jev_calls=new)):
            g = self.grok(rows)
            self.assertEqual(self.bot(g, JEV)["jev_calls"], new)
            self.assertIn("Total <strong>3294</strong>", cab.render_grok_body(g))

    def test_two_summaries_with_the_same_newest_call_show_the_fuller_count_in_either_order(self):
        more, aid = jev_calls(hours_ago=1, total=3294), box.NAME_TO_ID[JEV]
        for rows in both_orders(row(JEV, aid, jev_calls=more), row(JEV, aid, jev_calls=dict(more, total=3293))):
            self.assertEqual(self.bot(self.grok(rows), JEV)["jev_calls"]["total"], 3294)

    def test_a_newer_router_call_does_not_make_a_row_the_newer_chat(self):
        """Two whole rows with equally many messages: the newer chat supplies the row, whoever saw the newest call."""
        aid, new = box.NAME_TO_ID[JEV], jev_calls(hours_ago=1, total=3295)
        rows = (row(JEV, aid, hours_ago=3, role="newer chat", jev_calls=jev_calls(hours_ago=4, total=3294)),
                row(JEV, aid, hours_ago=5, role="older chat", jev_calls=new))
        for got in both_orders(*rows):
            j = self.build(JEV, got, "")
            self.assertEqual((j["role"], j["jev_calls"], j["last_transcript_activity_pt"], j["activity_source"]),
                             ("newer chat", new, new["newest_log_pt"], "jev-route logs"))

    def test_of_two_readings_of_the_same_calls_the_later_one_is_shown_in_either_order(self):
        """The newest call and the total are the same, so nothing was added in between: the counts over 24 hours and 7 days
        can only have fallen, and the smaller one is the later reading. The chat times have no say in it."""
        aid, calls = box.NAME_TO_ID[JEV], jev_calls(hours_ago=1, total=3294)
        for (field, label), chats in itertools.product((("last_24h", "last 24h"), ("last_7d", "last 7d")), ((1, 2), (2, 1), (1, 1))):
            rows = [row(JEV, aid, hours_ago=h, jev_calls=dict(calls, **{field: n})) for h, n in zip(chats, (96, 97))]
            for order, got in zip(("96 first", "97 first"), both_orders(*rows)):
                with self.subTest(count=label, order=order, chat_hours_ago=chats):
                    self.build(JEV, got, "")
                    self.assertIn(f"{label} <strong>96</strong>", self.page)
        for what, value in NO_COUNTS.items():
            bad = {k: v for k, v in dict(calls, last_24h=value).items() if v is not GONE}
            for rows in both_orders(row(JEV, aid, jev_calls=dict(calls, last_24h=97)), row(JEV, aid, jev_calls=bad)):
                self.build(JEV, rows, what)
                self.assertIn("last 24h <strong>97</strong>", self.page, what)

    def test_rows_that_differ_only_in_what_is_not_ranked_give_the_same_page_in_either_order(self):
        aid, calls, now = box.NAME_TO_ID[JEV], jev_calls(hours_ago=1, total=3294), time.time()
        for field, values in {
            "role": ("a", "b"), "title": ("a", "b"), "transcript_mb": (1.5, 2.5), "activity_source": ("a", "b"),
            "last_transcript_activity_pt": ("2026-12-16 10:37 PST", "2026-12-16 10:38 PST"), "automation_runs": (7, 7.0),
            "messages": [row(JEV, aid, *n)["messages"] for n in ((1, 2, 3), (3, 2, 1))],
            "jev_calls": [dict(calls, by_gate={gate: 3294}) for gate in "ab"],
        }.items():
            same = dict(source_mtime_epoch=now, last_transcript_activity_pt=pt(now), jev_calls=calls)
            fleets = [self.grok(rows, datetime.fromtimestamp(now, timezone.utc))  # one moment, or the pages differ by a second
                      for rows in both_orders(*(row(JEV, aid, **dict(same, **{field: v})) for v in values))]
            self.assertEqual(*(json.dumps(self.bot(g, JEV), sort_keys=True) for g in fleets), field)
            self.assertEqual(*(cab.render_grok_body(g) for g in fleets), field)

    def test_a_summary_without_a_usable_time_never_wins(self):
        good, aid = receipts(hours_ago=2), box.NAME_TO_ID[MANAGE]
        for stamp in (None, "2099-01-01", float("nan"), float("inf")):
            broken = dict(good, newest_epoch=stamp, total=99)
            for rows in both_orders(row(MANAGE, aid, 10, 30, 0, manage_receipts=broken),
                                    row(MANAGE, aid, 1, 2, 0, manage_receipts=good)):
                merged = self.bot({"bots": box.normalize_bots(rows)}, MANAGE)
                self.assertEqual(merged["manage_receipts"], good, stamp)

    def test_the_last_activity_fields_come_from_one_row(self):
        aid = box.NAME_TO_ID[GITHUB]
        rows = [row(GITHUB, aid, 5, 50, 0, hours_ago=9, activity_source_detail="detail of the old row",
                    chat_folder_source="chat of the old row"),
                row(GITHUB, aid, 1, 2, 0, hours_ago=1, activity_source="newest", chat_folder_last_pt="newest chat"),
                row(GITHUB, aid, 1, 1, 0, hours_ago=20, activity_source_detail="detail of the oldest row")]
        for order in itertools.permutations(rows):
            gh = self.bot({"bots": box.normalize_bots(list(order))}, GITHUB)
            self.assertEqual((gh["messages"]["total"], gh["activity_source"], gh["chat_folder_last_pt"]),
                             (55, "newest", "newest chat"))
            self.assertIsNone(gh.get("activity_source_detail"))
            self.assertIsNone(gh.get("chat_folder_source"))

    def test_behind_a_receipt_the_newest_chat_time_any_row_knows_is_kept(self):
        """No page shows chat_folder_*; the receipt is the last activity either way."""
        aid, now = box.NAME_TO_ID[MANAGE], time.time()
        old, new, ahead = (pt(now - hours * 3600) for hours in (12, 1, -48))

        def manage(hours_ago, chat, source="routine receipts"):
            if source != "routine receipts":
                return row(MANAGE, aid, 1, 2, 0, hours_ago=hours_ago, activity_source=source, last_transcript_activity_pt=chat)
            return row(MANAGE, aid, 1, 2, 0, hours_ago=hours_ago, activity_source=source, chat_folder_last_pt=chat,
                       chat_folder_source="chat behind the receipt")

        for what, newest, other, want in (
            ("a newer chat row", manage(2, old), manage(1, new, "chat row"), (new, "chat row")),
            ("an older chat row", manage(2, new), manage(12, old, "chat row"), (new, "chat behind the receipt")),
            ("a newer chat behind an older receipt", manage(2, old), manage(50, new), (new, "chat behind the receipt")),
            *((f"no usable chat time: {bad}", manage(2, old), manage(50, bad), (old, "chat behind the receipt"))
              for bad in (None, "", "bad", True, 7, [new], ahead)),
        ):
            for rows in both_orders(newest, other):
                m = self.bot(self.grok(rows), MANAGE)
                self.assertEqual((m["last_transcript_activity_pt"], m["activity_source"]),
                                 (newest["last_transcript_activity_pt"], "routine receipts"), what)
                self.assertEqual((m["chat_folder_last_pt"], m["chat_folder_source"]), want, what)

    def test_an_empty_placeholder_never_supplies_the_row(self):
        real = row(JEV, box.NAME_TO_ID[JEV], role="Jev role from the box")
        for rows in both_orders(dict(box.empty_bot(JEV), role=""), real):
            j = self.bot({"bots": box.normalize_bots(rows)}, JEV)
            self.assertEqual((j["role"], j["transcript_bytes"]), ("Jev role from the box", 1024))


class IncompleteRowTests(Sandbox):
    """A row in the box file can lack a message count, or hold something that is none. It never wins a tie against a
    whole row, and it costs neither its own bot nor the other four the counts that are known."""

    def test_an_incomplete_jev_row_with_a_newer_call_never_empties_the_table(self):
        """The reviewed case: an older chat, a call one minute newer, no messages, and the assistant_tool sum missing."""
        aid, new = box.NAME_TO_ID[JEV], jev_calls(hours_ago=1 - 1 / 60, total=3295)
        whole = row(JEV, aid, hours_ago=1, role="whole row", jev_calls=jev_calls(hours_ago=1, total=3294))
        for what, copy in {
            "older chat": row(JEV, aid, hours_ago=2), "newer chat": row(JEV, aid, hours_ago=0.5),
            "its own time is the call": row(JEV, aid, source_mtime_epoch=new["newest_log_epoch"],
                                            last_transcript_activity_pt=new["newest_log_pt"], activity_source="jev-route logs"),
        }.items():
            incomplete = damaged(dict(copy, role="incomplete row", jev_calls=new), "assistant_tool")
            newest = incomplete["last_transcript_activity_pt"] if what == "newer chat" else new["newest_log_pt"]
            for order, rows in zip(("whole row first", "incomplete row first"), both_orders(whole, incomplete)):
                with self.subTest(order=order, incomplete_row=what):
                    j = self.build(JEV, rows, "")
                    self.assertEqual((j["role"], j["messages"], j["jev_calls"]), ("whole row", whole["messages"], new))
                    self.assertEqual((j["last_transcript_activity_pt"], j["stale"]), (newest, False))
                    self.assertIn("Total <strong>3295</strong>", self.page)

    def test_a_count_that_is_missing_or_none_costs_no_bot_its_counts(self):
        for (name, *sent), (what, value) in itertools.product(((JEV, 0, 0, 0), (GITHUB, 5, 60, 30)), NO_COUNTS.items()):
            good = row(name, box.NAME_TO_ID[name], *sent, hours_ago=2)
            for field in good["messages"]:
                bad = damaged(dict(good, source_mtime_epoch=good["source_mtime_epoch"] + 3600), field, value)
                for which, rows in zip(("good row first", "bad row first", "bad row only"), (*both_orders(good, bad), [bad])):
                    with self.subTest(rows=which, bot=name, count=field, holds=what):
                        self.assertEqual(self.build(name, rows, "")["messages"], good["messages"])

    def test_a_row_without_any_counts_costs_no_other_bot_its_counts(self):
        good = row(GITHUB, box.NAME_TO_ID[GITHUB], 5, 60, 30, hours_ago=2)
        others = [r for r in box_rows() if r["id"] != good["id"]]
        for what, value in dict(NO_COUNTS, **{"nothing in it": {}, "a number": 95}).items():
            bad = {k: v for k, v in dict(good, messages=value).items() if v is not GONE}
            for rows in both_orders(good, bad):
                self.assertEqual(self.build(GITHUB, rows, what)["messages"], good["messages"], what)
            g = self.grok(others + [bad])
            self.assertEqual((g.get("error"), g["fleet_messages_total"], set(self.bot(g, GITHUB)["messages"].values())),
                             (None, self.FLEET[0] - 95, {0}), what)

    def test_a_fuller_row_that_only_lacks_the_sums_still_decides_the_counts(self):
        aid = box.NAME_TO_ID[GITHUB]
        less, full = row(GITHUB, aid, 1, 2, 0, hours_ago=1), row(GITHUB, aid, 5, 60, 30, hours_ago=9)
        for gone in (("assistant_tool",), ("total",), ("total", "assistant_tool")):
            fuller = dict(full, messages={k: v for k, v in full["messages"].items() if k not in gone})
            for rows in both_orders(less, fuller):
                self.assertEqual(self.build(GITHUB, rows, gone)["messages"], full["messages"], gone)

    def test_an_empty_or_tiny_replica_never_replaces_a_larger_row_that_lacks_counts(self):
        """The reviewed case: Github's row lacks a count, and beside it stands a complete replica with no messages, or three.
        What is missing is worked out from the counts that are there, so the table keeps all 95."""
        aid = box.NAME_TO_ID[GITHUB]
        real, tiny = row(GITHUB, aid, 5, 60, 30, hours_ago=9), row(GITHUB, aid, 1, 1, 1, hours_ago=1)
        told = [gone for n in (1, 2) for gone in itertools.combinations(real["messages"], n)
                if set(gone) not in ({"user", "total"}, {"assistant", "tool"})]  # of these two pairs nothing says how many
        for gone, small in itertools.product(told, (box.empty_bot(GITHUB), tiny)):
            larger = dict(real, messages={k: v for k, v in real["messages"].items() if k not in gone})
            for order, rows in zip(("larger row first", "replica first"), both_orders(larger, small)):
                with self.subTest(order=order, gone=gone, messages_in_replica=small["messages"]["total"]):
                    self.assertEqual(self.build(GITHUB, rows, "")["messages"], real["messages"])

    def test_the_row_with_more_known_messages_is_kept_even_when_a_kind_stays_unknown(self):
        """Nothing here says how many tool calls there were: 65 known messages still beat a complete replica with three."""
        aid = box.NAME_TO_ID[GITHUB]
        larger = dict(row(GITHUB, aid, hours_ago=9), messages={"user": 5, "assistant": 60})
        for rows in both_orders(larger, row(GITHUB, aid, 1, 1, 1, hours_ago=1)):
            self.assertEqual(self.bot(self.grok(rows), GITHUB)["messages"],
                             {"user": 5, "assistant": 60, "tool": 0, "total": 65, "assistant_tool": 60})

    def test_sums_that_contradict_the_parts_never_give_a_count_below_zero(self):
        b = dict(row(GITHUB, box.NAME_TO_ID[GITHUB]), messages={"user": 5, "assistant": 60, "assistant_tool": 10, "total": 15})
        self.assertEqual(self.bot(self.grok([b]), GITHUB)["messages"], dict(b["messages"], tool=0))

    def test_counts_written_with_a_decimal_point_keep_the_fleet_totals(self):
        """120.0 is 120: a program between the box and the page may write every number that way."""
        g = self.grok([dict(r, messages={k: float(n) for k, n in r["messages"].items()}) for r in box_rows()])
        self.assertEqual((g.get("error"), g["fleet_messages_total"], g["fleet_assistant_tool_total"]), (None, *self.FLEET))
        self.assertEqual({type(n) for b in g["bots"] for n in b["messages"].values()}, {int})
        self.assertIn("Fleet messages <strong>180</strong>", cab.render_grok_body(g))

    def test_what_is_a_count_and_what_is_not(self):
        for n in (0, 120, 10 ** 12 - 1):
            self.assertEqual([repr(box._count(v)) for v in (n, float(n))], [repr(n)] * 2)
        for v in (*NO_COUNTS.values(), False, "120", -1, -1.0, 120.5, float("-inf"), 10 ** 12, 1e12):
            self.assertIsNone(box._count(v), repr(v))


class IncompleteSummaryTests(Sandbox):
    """Two Jev rows carry the router's figures with the same newest call and total. One has them all; the other lacks one,
    or holds something that is none, and would win the tie with a smaller count beside it. It never does."""

    def setUp(self):
        super().setUp()
        self.whole = dict(jev_calls(hours_ago=1, total=3294), last_24h=97, last_7d=556, by_gate={"review": 3000, "untagged": 294})

    def whole_one_is_shown(self, what, **changed):
        damaged_one = {k: v for k, v in dict(self.whole, **changed).items() if v is not GONE}
        pair = (row(JEV, box.NAME_TO_ID[JEV], hours_ago=h, jev_calls=c) for h, c in ((2, self.whole), (0.5, damaged_one)))
        for order, rows in zip(("whole one first", "damaged one first"), both_orders(*pair)):
            with self.subTest(order=order, damaged=what):
                self.assertEqual(self.build(JEV, rows, "")["jev_calls"], self.whole)
                self.assertIn("last 24h <strong>97</strong> · last 7d <strong>556</strong>", self.page)
                self.assertIn("By gate: review <strong>3000</strong> · untagged <strong>294</strong>", self.page)

    def test_without_the_seven_day_count(self):
        self.whole_one_is_shown("no last_7d", last_24h=96, last_7d=GONE)

    def test_with_something_else_where_a_count_belongs(self):
        for what, value in NO_COUNTS.items():
            self.whole_one_is_shown(f"last_24h: {what}", last_24h=value, last_7d=555)
            self.whole_one_is_shown(f"last_7d: {what}", last_24h=96, last_7d=value)

    def test_with_something_else_where_the_gates_belong(self):
        for what, value in {"missing": GONE, "null": None, "a list": ["review", 3294], "an empty list": [], "text": "review",
                            "a number": 3294, "true": True}.items():
            self.whole_one_is_shown(f"by_gate: {what}", last_24h=96, by_gate=value)

    def test_a_newer_summary_keeps_its_call_and_takes_the_figures_it_lacks_from_the_other(self):
        aid = box.NAME_TO_ID[JEV]
        newer = dict(jev_calls(hours_ago=0.5, total=3295), last_24h=98, last_7d=None, by_gate=["review", 3295])
        for rows in both_orders(row(JEV, aid, hours_ago=2, jev_calls=self.whole), row(JEV, aid, hours_ago=2, jev_calls=newer)):
            j = self.build(JEV, rows, "")
            self.assertEqual(j["jev_calls"], dict(newer, last_7d=556, by_gate=self.whole["by_gate"]))
            self.assertEqual(j["last_transcript_activity_pt"], newer["newest_log_pt"])

    def test_gates_that_are_no_table_do_not_stop_the_page(self):
        for value in (["review", 3294], "review", 3294, True):
            self.build(JEV, [row(JEV, box.NAME_TO_ID[JEV], jev_calls=dict(self.whole, by_gate=value))], repr(value))
            self.assertIn("Total <strong>3294</strong>", self.page, repr(value))
            self.assertIn("By gate: —", self.page, repr(value))


class UnusableTimeTests(Sandbox):
    """A time in the box file can be wrong: milliseconds for seconds, a date ahead of the clock, NaN, true. It is
    never ranked, shown or counted as fresh, and it costs no bot its counts or the good time next to it. The newest
    good time is found wherever it stands."""

    def manage(self, total=3, hours_ago=5, **extra):
        return row(MANAGE, box.NAME_TO_ID[MANAGE], 1, total - 1, 0, hours_ago=hours_ago, **extra)

    def shows(self, newest, rows):
        """Manage shows the receipt summary `newest` and is not stale."""
        m = self.build(MANAGE, rows, "")
        self.assertEqual((m["last_transcript_activity_pt"], m["activity_source"], m["stale"], m.get("manage_receipts")),
                         (newest["newest_pt"], "routine receipts", False, newest))

    def test_a_bad_receipt_time_never_beats_a_valid_one_in_either_order(self):
        good = receipts(hours_ago=2)
        for (what, stamp), field, chat in itertools.product(bad_times().items(), ("manage_receipts", "receipts"), (1, 50)):
            bad = dict(good, newest_epoch=stamp, newest_pt="bad", total=99)
            for bad_in, (fuller, smaller) in {"smaller row": (good, bad), "fuller row": (bad, good)}.items():
                orders = both_orders(self.manage(3, chat, **{field: fuller}), self.manage(2, chat, **{field: smaller}))
                for order, rows in zip(("fuller row first", "smaller row first"), orders):
                    with self.subTest(order=order, time=what, field=field, bad_in=bad_in, chat_hours_ago=chat):
                        self.shows(good, rows)

    def test_the_newest_valid_receipt_wins_whichever_field_carries_it(self):
        old, new = receipts(hours_ago=50), receipts(hours_ago=2)
        fields = (("receipts", "manage_receipts"), ("manage_receipts", "receipts"))
        for (field, other), chat in itertools.product(fields, (1, 50)):
            orders = both_orders(self.manage(3, chat, receipts=old, manage_receipts=old), self.manage(2, 2, **{field: new}))
            for order, rows in zip(("older receipt first", "newer receipt first"), orders):
                with self.subTest(order=order, newest_in=field, chat_hours_ago=chat):
                    self.shows(new, rows)
            with self.subTest(order="one row with both fields", newest_in=field, chat_hours_ago=chat):
                self.shows(new, [self.manage(3, chat, **{field: new, other: old})])

    def test_a_bad_receipt_time_in_one_field_leaves_the_other_field_in_charge(self):
        good = receipts(hours_ago=2)
        for what, stamp in bad_times().items():
            bad = dict(good, newest_epoch=stamp, newest_pt="bad", total=99)
            for fields in ({"receipts": good, "manage_receipts": bad}, {"receipts": bad, "manage_receipts": good}):
                m = self.build(MANAGE, [self.manage(**fields)], what)
                self.assertEqual((m["last_transcript_activity_pt"], m["stale"]), (good["newest_pt"], False), what)

    def test_with_only_bad_receipt_times_the_chat_time_is_shown_and_the_run_counts_stay(self):
        for what, stamp in bad_times().items():
            bad = dict(receipts(hours_ago=2), newest_epoch=stamp, newest_pt="bad")
            chat = self.manage(manage_receipts=bad)
            for rows in ([chat], [dict(chat, receipts=bad)], *both_orders(chat, self.manage(2, hours_ago=9, receipts=bad))):
                m = self.build(MANAGE, rows, what)
                self.assertEqual((m["last_transcript_activity_pt"], m["activity_source"]),
                                 (chat["last_transcript_activity_pt"], chat["activity_source"]), what)
                self.assertEqual([m["manage_receipts"][k] for k in ("total", "newest_epoch", "newest_pt")], [9, None, None], what)

    def test_a_receipt_time_already_on_the_row_is_not_hidden_by_a_newer_chat_or_an_older_summary(self):
        """The row's own receipts summary is unusable, so only its last activity still tells of the newest receipt."""
        old = receipts(hours_ago=50)
        older = {"manage_receipts": {"manage_receipts": old}, "receipts": {"receipts": old}, "no field": {}}
        for (what, stamp), chat, (field, summary) in itertools.product(bad_times().items(), (1, 50), older.items()):
            new = self.manage(2, hours_ago=2, activity_source="routine receipts",
                              manage_receipts=dict(receipts(hours_ago=2), newest_epoch=stamp, newest_pt="bad"))
            orders = both_orders(self.manage(3, chat, **summary), new)
            for order, rows in zip(("chat row first", "receipt row first"), orders):
                with self.subTest(chat_hours_ago=chat, order=order, time=what, older_receipt_in=field):
                    self.assertEqual(self.shown(MANAGE, rows), (new["last_transcript_activity_pt"], "routine receipts", False))

    def test_the_newest_of_several_receipts_on_the_rows_wins_over_any_chat(self):
        for totals in itertools.permutations((1, 2, 3)):  # the fullest row has no say in it
            rows = [self.manage(n, hours, activity_source=source) for n, (hours, source) in
                    zip(totals, ((2, "routine receipts"), (50, "routine receipts"), (1, "chat")))]
            for order in itertools.permutations(rows):
                self.assertEqual(self.shown(MANAGE, list(order)),
                                 (rows[0]["last_transcript_activity_pt"], "routine receipts", False), totals)

    def test_a_receipt_mark_without_a_usable_time_never_hides_the_chat(self):
        marks = {what: self.manage(source_mtime_epoch=stamp, last_transcript_activity_pt=None, activity_source="routine receipts")
                 for what, stamp in dict(bad_times(), **{"no time": None}).items()}
        chat = self.manage(2, hours_ago=1)
        for what, marked in marks.items():
            for rows in both_orders(marked, chat):
                self.assertEqual(self.shown(MANAGE, rows, what),
                                 (chat["last_transcript_activity_pt"], chat["activity_source"], False), what)
        aid = box.NAME_TO_ID[MANAGE]
        said = self.replica(aid, 1, 1, hours_ago=1)
        for what, marked in marks.items():
            self.assertEqual(self.shown(MANAGE, [marked], what), (pt(said), f"mac-client-replica:{aid}", False), what)

    def test_a_live_log_without_a_newer_run_does_not_hide_the_receipt_in_the_box_file(self):
        got = receipts(hours_ago=2)
        box.RECEIPTS_LOG.parent.mkdir(parents=True)
        for what, ran in {"no run": None, "an older run": time.time() - 50 * 3600, "a newer run": time.time() - 3600}.items():
            line = ran and f"{pt(ran)[:16].replace(' ', 'T')} PT | daily-mac-cli-update | ok | x\n"
            box.RECEIPTS_LOG.write_text(line or "# nothing yet\n")
            newest = pt(ran) if what == "a newer run" else got["newest_pt"]
            for chat, field in itertools.product((1.5, 50), ("manage_receipts", "receipts")):
                self.assertEqual(self.shown(MANAGE, [self.manage(3, chat, **{field: got})], what),
                                 (newest, "routine receipts", False), (what, chat, field))

    def test_the_receipt_step_checks_rows_that_come_to_it_directly(self):
        good = receipts(hours_ago=2)
        for what, stamp in bad_times().items():
            for fields in ({"receipts": good}, {"receipts": good, "manage_receipts": dict(good, newest_epoch=stamp, total=99)}):
                m = self.manage(source_mtime_epoch=stamp, activity_source="routine receipts", **fields)
                box.apply_manage_receipts([m])
                self.assertEqual((m["source_mtime_epoch"], m.get("manage_receipts")), (good["newest_epoch"], good), what)

    def test_a_bad_source_time_never_beats_a_valid_one_in_either_order(self):
        aid = box.NAME_TO_ID[GITHUB]
        for what, stamp in bad_times().items():
            for good_total, bad_total in ((95, 1), (1, 95)):
                good = row(GITHUB, aid, 5, good_total - 5 if good_total > 5 else 0, 0, hours_ago=2)
                bad = row(GITHUB, aid, 5, bad_total - 5 if bad_total > 5 else 0, 0, source_mtime_epoch=stamp,
                          last_transcript_activity_pt="bad", activity_source="bad")
                for rows in both_orders(good, bad):
                    gh = self.build(GITHUB, rows, what)
                    self.assertEqual((gh["last_transcript_activity_pt"], gh["activity_source"], gh["stale"]),
                                     (good["last_transcript_activity_pt"], good["activity_source"], False), what)

    def test_a_lone_bad_source_time_is_reported_as_unknown_not_as_fresh(self):
        aid = box.NAME_TO_ID[GITHUB]
        for what, stamp in bad_times().items():
            gh = self.build(GITHUB, [row(GITHUB, aid, 5, 60, 30, source_mtime_epoch=stamp, source_age_hours=-24.0,
                                         last_transcript_activity_pt="bad")], what)
            self.assertEqual((gh["last_transcript_activity_pt"], gh["source_mtime_epoch"], gh["stale"]), (None, None, True), what)
            self.assertNotIn("source_age_hours", gh, what)

    def test_a_bad_time_is_no_fresh_peer_that_makes_the_others_stale(self):
        for what, stamp in bad_times().items():
            rows = [row(n, box.NAME_TO_ID[n], 1, 1, 1, hours_ago=40) for n in box.GROK_ORDER[1:]]
            rows.append(row(COLLECTION, box.NAME_TO_ID[COLLECTION], 1, 1, 1, source_mtime_epoch=stamp))
            problems = box.apply_source_freshness(rows)  # rows as they come, without normalize_bots()
            self.assertEqual((problems, [b["stale"] for b in rows]), ([f"{COLLECTION}(no_source)"], [False] * 4 + [True]), what)

    def test_a_bad_router_log_time_never_wins_or_shows_and_the_call_counts_stay(self):
        good, aid = jev_calls(hours_ago=3, total=3293), box.NAME_TO_ID[JEV]
        for what, stamp in bad_times().items():
            bad = dict(good, newest_log_epoch=stamp, newest_log_pt="bad", total=3294)
            for rows in both_orders(row(JEV, aid, hours_ago=3, jev_calls=good), row(JEV, aid, hours_ago=3, jev_calls=bad)):
                self.assertEqual(self.build(JEV, rows, what)["jev_calls"], good, what)
            self.build(JEV, [row(JEV, aid, hours_ago=3, jev_calls=bad)], what)
            self.assertIn("Total <strong>3294</strong>", self.page, what)
            self.assertIn("newest call <strong>—</strong>", self.page, what)

    def test_jev_shows_its_newest_valid_call_when_its_own_time_is_bad(self):
        calls, aid = jev_calls(hours_ago=3, total=3294), box.NAME_TO_ID[JEV]
        for what, stamp in dict(bad_times(), **{"null, which strict JSON makes of NaN": None}).items():
            bad = row(JEV, aid, source_mtime_epoch=stamp, last_transcript_activity_pt="bad", jev_calls=calls)
            older = row(JEV, aid, 0, 0, 0, hours_ago=200, jev_calls=jev_calls(hours_ago=200, total=3000))
            for rows in ([bad], *both_orders(bad, older)):
                j = self.build(JEV, rows, what)
                self.assertEqual((j["last_transcript_activity_pt"], j["activity_source"], j["stale"]),
                                 (calls["newest_log_pt"], "jev-route logs", False), what)

    def test_router_calls_on_another_bots_row_give_it_no_time_and_are_not_shown_as_jevs(self):
        stray = jev_calls(hours_ago=1, total=777)
        jev = row(JEV, box.NAME_TO_ID[JEV], hours_ago=3, jev_calls=jev_calls(hours_ago=3, total=3294))
        for name, (what, stamp) in itertools.product(box.GROK_ORDER[:-1], dict(bad_times(), **{"no time": None}).items()):
            good = dict(next(r for r in box_rows() if r["id"] == box.NAME_TO_ID[name]), jev_calls=stray)
            bad = dict(good, source_mtime_epoch=stamp, last_transcript_activity_pt=None, activity_source=None)
            with self.subTest(bot=name, time=what):
                self.assertEqual(self.shown(name, [bad, jev], what), (None, None, True))
                for rows in both_orders(bad, good):
                    self.assertEqual(self.shown(name, [*rows, jev], what)[:2], (good["last_transcript_activity_pt"], good["activity_source"]))
                self.assertIn("Total <strong>3294</strong>", self.page)

    def test_jev_shows_the_newer_of_its_calls_and_its_chat(self):
        aid = box.NAME_TO_ID[JEV]
        for chat, called in ((200, 3), (3, 200)):
            calls = jev_calls(hours_ago=called, total=3294)
            both = row(JEV, aid, hours_ago=chat, jev_calls=calls)
            want = ((calls["newest_log_pt"], "jev-route logs", False) if called < chat else
                    (both["last_transcript_activity_pt"], both["activity_source"], False))
            for rows in ([both], *both_orders(both, row(JEV, aid, hours_ago=250))):
                self.assertEqual(self.shown(JEV, rows), want, (chat, called))

    def test_a_clock_a_little_ahead_gives_age_zero(self):
        for name, extra in ((GITHUB, {}), (MANAGE, {"manage_receipts": receipts(hours_ago=-0.07)})):
            b = self.build(name, [dict(next(r for r in box_rows() if r["id"] == box.NAME_TO_ID[name]), **extra,
                                       source_mtime_epoch=time.time() + 250)], name)
            self.assertEqual((str(b["source_age_hours"]), b["stale"]), ("0.0", False), name)

    def test_a_bad_time_in_the_mac_app_replica_is_ignored(self):
        aid = box.NAME_TO_ID[GITHUB]
        shown = row(GITHUB, aid, 5, 60, 30, hours_ago=2)
        for what, stamp in {"microseconds": int(time.time() * 1e6), "tomorrow": int((time.time() + 86400) * 1000),
                            "infinity": float("inf"), "a 401-digit number": 10 ** 400}.items():
            self.replica(aid, 1, 1, hours_ago=1)
            blob = next(self.home.rglob("*.blob"))
            data = json.loads(blob.read_text())
            said = data["value"]["entries"][0]["timestampMs"] / 1000.0
            data["value"]["entries"][-1]["timestampMs"] = stamp
            blob.write_text(json.dumps(data))
            gh = self.build(GITHUB, [dict(shown)], what)
            self.assertEqual(gh["last_transcript_activity_pt"], pt(said), what)  # the entry before the bad one
            data["value"]["entries"][-1]["createdAt"] = int((said + 1200) * 1000)
            blob.write_text(json.dumps(data))
            gh = self.build(GITHUB, [dict(shown)], what)
            self.assertEqual(gh["last_transcript_activity_pt"], pt(said + 1200), what)  # its other, good time
        blob.write_text(json.dumps({"value": {"entries": []}}))
        os.utime(blob, (time.time() + 86400,) * 2)  # without entries the file's own time counts, unless it is ahead too
        gh = self.build(GITHUB, [dict(shown)], "file dated ahead")
        self.assertEqual(gh["last_transcript_activity_pt"], shown["last_transcript_activity_pt"])

    def test_the_box_collector_skips_files_receipts_and_router_logs_dated_ahead(self):
        for aid, name in box.ROSTER_IDS.items():
            self.agent(aid, name)
            ahead = self.box / "agents" / aid / "ahead.txt"
            ahead.write_text("x")
            os.utime(ahead, (time.time() + 86400,) * 2)
        box.JEV_LOG_DIR.mkdir(parents=True)
        for stamp in ("20261216T183719723Z", "20991231T000000000Z"):
            (box.JEV_LOG_DIR / f"{stamp}-worth_running.json").write_text("{}")
        ran = pt(time.time() - 7200)[:16].replace(" ", "T")
        box.RECEIPTS_LOG.parent.mkdir(parents=True)
        box.RECEIPTS_LOG.write_text(f"{ran} PT | daily-mac-cli-update | ok | x\n2099-12-31T09:30 PT | daily-mac-cli-update | ok | x\n")
        code, said, got = self.run_collector()
        self.assertEqual((code, {b["stale"] for b in got["bots"]}), (0, {False}), said)
        self.assertEqual({b["source_age_hours"] for b in got["bots"] if b["name"] != MANAGE}, {0.0})
        m = self.bot(got, MANAGE)
        self.assertEqual((m["manage_receipts"]["total"], m["last_transcript_activity_pt"][:16].replace(" ", "T")), (1, ran))
        calls = self.bot(got, JEV)["jev_calls"]
        self.assertEqual((calls["total"], calls["newest_log"]), (1, "jev/logs/20261216T183719723Z-worth_running.json"))
        later = box.jev_route_stats(now=datetime(2100, 1, 1, tzinfo=timezone.utc))  # the given clock decides, not the real one
        self.assertEqual((later["total"], later["newest_log"]), (2, "jev/logs/20991231T000000000Z-worth_running.json"))


class ManageActivityTests(Sandbox):
    def test_last_activity_is_the_newest_receipt_not_the_chat_or_the_build(self):
        got = receipts(hours_ago=3)
        self.replica(box.NAME_TO_ID[MANAGE], 1, 1, hours_ago=0.5)  # newer chat
        m = self.bot(self.grok(box_rows({"manage_receipts": got})), MANAGE)
        self.assertEqual(m["last_transcript_activity_pt"], got["newest_pt"])
        self.assertEqual(m["activity_source"], "routine receipts")
        self.assertFalse(m["stale"])

    def test_without_receipts_the_chat_clock_is_used_never_the_build_time(self):
        said = self.replica(box.NAME_TO_ID[MANAGE], 1, 1, hours_ago=2)
        m = self.bot(self.grok(box_rows()), MANAGE)
        self.assertEqual(m["last_transcript_activity_pt"], pt(said))

    def test_a_manage_row_without_its_own_time_gets_the_chat_time_not_the_build_time(self):
        said = self.replica(box.NAME_TO_ID[MANAGE], 1, 1, hours_ago=48)
        others = [r for r in box_rows() if r["id"] != box.NAME_TO_ID[MANAGE]]
        cases = {"row without a time": others + [box.empty_bot(MANAGE)], "no row": others}
        for what, rows in cases.items():
            m = self.bot(self.grok(rows), MANAGE)
            self.assertEqual((m["last_transcript_activity_pt"], m["stale"]), (pt(said), True), what)
            self.assertAlmostEqual(m["source_age_hours"], 48, delta=0.2, msg=what)

    def test_without_a_box_file_the_build_time_is_not_shown_as_manage_activity(self):
        said = self.replica(box.NAME_TO_ID[MANAGE], 1, 1, hours_ago=48)
        m = self.bot(REAL_COLLECT_GROK(), MANAGE)
        self.assertEqual(m["messages"]["total"], 2)
        self.assertIn(m["last_transcript_activity_pt"], (None, pt(said)))  # unknown or true, never "now"

    def test_counts_come_from_the_fuller_transcript(self):
        self.replica(box.NAME_TO_ID[MANAGE], 4, 9, hours_ago=2)
        m = self.bot(self.grok(box_rows()), MANAGE)
        self.assertEqual((m["messages"]["user"], m["messages"]["assistant"], m["messages"]["total"]), (4, 9, 13))

    def test_a_shorter_replica_does_not_replace_the_box_counts(self):
        self.replica(box.NAME_TO_ID[MANAGE], 0, 1, hours_ago=2)
        m = self.bot(self.grok(box_rows()), MANAGE)
        self.assertEqual(m["messages"]["total"], 3)

    def test_the_replica_replaces_the_box_counts_only_when_no_kind_of_message_is_lost(self):
        others = [r for r in box_rows() if r["id"] != box.NAME_TO_ID[MANAGE]]
        for on_box, in_app, shown in (  # (user, assistant, tool); the app never shows tool messages
            ((50, 80, 60), (37, 149, 0), (50, 80, 60)),  # fewer in all
            ((50, 80, 60), (60, 200, 0), (50, 80, 60)),  # more in all, but every tool message would go
            ((50, 80, 0), (49, 300, 0), (50, 80, 0)),
            ((50, 80, 0), (50, 80, 0), (50, 80, 0)),
            ((50, 80, 0), (50, 81, 0), (50, 81, 0)),
            ((0, 0, 0), (0, 1, 0), (0, 1, 0)),
        ):
            self.replica(box.NAME_TO_ID[MANAGE], *in_app[:2], hours_ago=2)
            b = self.bot(self.grok(others + [row(MANAGE, box.NAME_TO_ID[MANAGE], *on_box)]), MANAGE)
            m = b["messages"]
            self.assertEqual((m["user"], m["assistant"], m["tool"]), shown, (on_box, in_app))
            self.assertEqual((m["total"], m["assistant_tool"]), (sum(shown), sum(shown[1:])))
            self.assertEqual("source_note" in b, shown != on_box)  # only a replaced row says it is the replica's

    def test_receipts_of_other_bots_do_not_freeze_their_clock(self):
        rows = box_rows()
        gh = next(r for r in rows if r["id"] == box.NAME_TO_ID[GITHUB])
        gh["activity_source"] = "routine receipts"
        said = self.replica(gh["id"], 1, 1, hours_ago=0.2)
        self.assertEqual(self.bot(self.grok(rows), GITHUB)["last_transcript_activity_pt"], pt(said))


class PublishedNoteTests(Sandbox):
    def test_per_bot_usage_is_reported_as_a_gap(self):
        self.assertIn("gap: usage page not read", cab.render_grok_body(self.grok(box_rows())))

    def test_the_note_describes_this_builder_not_the_one_that_wrote_the_cache(self):
        cab.GROK_CACHE.write_text(json.dumps(dict(box.build_payload(box_rows(), "box file"), note="an older note")))
        self.assertEqual(REAL_COLLECT_GROK()["note"], box.GROK_NOTE)
        for rule in ("Manage from its routine receipts", "Jev", ">7 days"):
            self.assertIn(rule, box.GROK_NOTE)


class CursorTests(Sandbox):
    def setUp(self):
        super().setUp()
        self.cli = self.home / ".local/bin/cursor-agent"
        self.cli.parent.mkdir(parents=True)

    def install(self, body, mode=0o755):
        self.cli.write_text("#!/bin/sh\n" + body + "\n")
        self.cli.chmod(mode)

    def card(self):
        seat = cab.collect_cursor()
        return seat, cab.render_cursor_body(seat)

    def test_version_is_read_from_the_installed_cli(self):
        self.install("echo 2027.01.02-abc1234")
        seat, card = self.card()
        self.assertEqual((seat["ok"], seat["cli_version"]), (True, "2027.01.02-abc1234"))
        self.assertIn("CLI <strong>2027.01.02-abc1234</strong>", card)
        self.assertNotIn(cab.CURSOR_CHECKED_VERSION, card)
        self.assertNotIn("not read at this build", card)

    def test_unreadable_version_shows_the_last_checked_one_with_its_date(self):
        for what in ("missing", "failed"):
            if what == "failed":
                self.install("exit 3")
            seat, card = self.card()
            self.assertEqual((seat["ok"], seat["cli_version"]), (False, None), what)
            self.assertIn(f"CLI <strong>{cab.CURSOR_CHECKED_VERSION}</strong>", card, what)
            self.assertIn("not read at this build", card, what)
            self.assertIn(cab.CURSOR_CHECKED_AT, card, what)

    def test_a_named_or_longer_version_is_read_too(self):
        for said, version in (("cursor-agent 2027.01.02-abc1234", "2027.01.02-abc1234"),
                              ("v2027.01.02", "2027.01.02"), ("2027.01.02-beta-abc1234", "2027.01.02-beta-abc1234")):
            self.install(f"echo {said}")
            self.assertEqual(self.card()[0]["cli_version"], version)

    def test_unexpected_output_never_reaches_the_page(self):
        for said in ("please log in as someone@example.com", "2027.01.02-abc1234 for someone@example.com",
                     "someone@example.com 2027.01.02"):
            self.install(f"echo '{said}'")
            seat, card = self.card()
            self.assertIsNone(seat["cli_version"], said)
            self.assertNotIn("someone@example.com", card + json.dumps(seat))

    def test_a_cli_that_cannot_start_never_publishes_its_path(self):
        self.install("echo 2027.01.02-abc1234", mode=0o644)
        seat, card = self.card()
        self.assertFalse(seat["ok"])
        self.assertTrue(seat["error"])
        for private in (str(self.home), str(self.cli), "/.local/"):
            self.assertNotIn(private, card + json.dumps(seat))

    def test_a_hanging_cli_falls_back(self):
        self.install("echo 2027.01.02-abc1234")
        hang = subprocess.TimeoutExpired([str(self.cli), "--version"], 20)
        with mock.patch.object(cab.subprocess, "run", side_effect=hang):
            seat, card = self.card()
        self.assertIn("timed out", seat["error"])
        self.assertNotIn(str(self.home), seat["error"])
        self.assertIn("not read at this build", card)

    def test_login_line_carries_its_own_check_date(self):
        for installed in (False, True):
            if installed:
                self.install("echo 2027.01.02-abc1234")
            _, card = self.card()
            line = re.search(r'LOGGED IN</div>\s*<div class="metric-reset">([^<]+)</div>', card).group(1)
            self.assertIn(f"login last checked {cab.CURSOR_CHECKED_AT}", line)
            self.assertIn("not by this build", line)


class PageLabelTests(Sandbox):
    def page(self, **cards):
        snap = {"refreshed_at": "2026-12-16 12:00:00 PST", "claude": {}, "codex": {}, "kimi": {}, "agy": {},
                "grok": {"bots": []}}
        return cab.render_html(dict(snap, **cards))

    def test_opencode_labels_say_glm_5_4(self):
        page = self.page()
        self.assertIn("<h2>OpenCode · GLM-5.4</h2>", page)
        self.assertIn("opencode --version · OpenRouter GLM-5.4", page)
        self.assertEqual(cab.OPENROUTER_SEATS, ["DSH", "Qwen Code", "OpenCode (GLM-5.4)"])
        self.assertNotIn("GLM-5.3", page)  # the dated price note names the model id z-ai/glm-5.3 instead
        self.assertIn("Prior default z-ai/glm-5.3 on 10/24: $0.079/M input, $1.40/M output", page)

    def test_cursor_card_is_on_the_page_with_the_version_it_was_given(self):
        page = self.page(cursor={"ok": True, "cli_version": "2027.01.02-abc1234"})
        card = page.split('id="cursor"', 1)[1].split("</section>", 1)[0]
        self.assertIn("2027.01.02-abc1234", card)
        self.assertNotIn("2026.10.22", page)

    def test_build_collects_the_cursor_card(self):
        stubs = {n: (lambda: {}) for n in dir(cab) if n.startswith("collect_") and n != "collect_cursor"}
        stubs["collect_grok"] = lambda: {"bots": []}
        cli = self.home / ".local/bin/cursor-agent"
        cli.parent.mkdir(parents=True)
        cli.write_text("#!/bin/sh\necho 2027.01.02-abc1234\n")
        cli.chmod(0o755)
        with mock.patch.multiple(cab, **stubs), contextlib.redirect_stdout(io.StringIO()):
            cab.main()
        self.assertEqual(json.loads((self.here / "snapshot.json").read_text())["cursor"]["cli_version"],
                         "2027.01.02-abc1234")
        self.assertIn("2027.01.02-abc1234", (self.here / "index.html").read_text())


if __name__ == "__main__":
    unittest.main()

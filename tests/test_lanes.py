"""Tests for server/lanes. Run: python -m unittest discover -s tests"""
import gzip
import importlib.machinery
import io
import importlib.util
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
_loader = importlib.machinery.SourceFileLoader("lanes", str(ROOT / "server" / "lanes"))
_spec = importlib.util.spec_from_loader("lanes", _loader)
lanes = importlib.util.module_from_spec(_spec)
_loader.exec_module(lanes)

LOG = [
    "2026-11-08 10:00:00Z: Listening for Jobs",
    "2026-11-08 10:01:00Z: Running job: build",
    "2026-11-08 10:03:30Z: Job build completed with result: Succeeded",
    "2026-11-08 10:04:00Z: Running job: test",
    "2026-11-08 10:05:00Z: Job test completed with result: Failed",
    "2026-11-08 10:06:00Z: Running job: lint",
]


class RunnerLogs(unittest.TestCase):
    def test_events_read_starts_and_results(self):
        events = lanes.runner_events(LOG)
        self.assertEqual([(name, result) for _, name, result in events],
                         [("build", None), ("build", "success"), ("test", None), ("test", "failure"), ("lint", None)])
        self.assertEqual(events[0][0], lanes.stamp("2026-11-08 10:01:00Z"))

    def test_unknown_result_is_kept_lowercase(self):
        events = lanes.runner_events(["2026-11-08 10:05:00Z: Job x completed with result: Skipped"])
        self.assertEqual(events[0][2], "skipped")

    def test_finished_jobs_pair_with_their_start(self):
        done = lanes.finished_jobs(lanes.runner_events(LOG))
        self.assertEqual([(j, r, e - s) for s, e, j, r in done], [("build", "success", 150), ("test", "failure", 60)])

    def test_finished_job_without_start_has_none(self):
        done = lanes.finished_jobs(lanes.runner_events(["2026-11-08 10:05:00Z: Job x completed with result: Succeeded"]))
        self.assertIsNone(done[0][0])

    def test_running_job_is_the_last_unfinished_one(self):
        self.assertEqual(lanes.running_job(lanes.runner_events(LOG)), ("lint", lanes.stamp("2026-11-08 10:06:00Z")))
        self.assertEqual(lanes.running_job(lanes.runner_events(LOG[:5])), (None, None))
        self.assertEqual(lanes.running_job([]), (None, None))


class SystemdJournal(unittest.TestCase):
    """The agent runs every 5 seconds, so it must not read 7 hours of journal for every runner each time."""
    NOW = float(lanes.stamp("2026-11-08 12:00:00Z"))

    def setUp(self):
        state = tempfile.TemporaryDirectory()
        self.addCleanup(state.cleanup)
        for owner, name, value in ((lanes, "STATE_DIR", Path(state.name)), (lanes, "run", self.run_command), (sys, "platform", "linux")):
            patcher = mock.patch.object(owner, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.journal = []            # (unit, message) in the order they were logged
        self.units = [f"actions.runner.o-r.{n}.service" for n in "ab"]
        self.calls = []
        self.processes = ""
        self.busy = False

    def run_command(self, args, timeout=20, failed=""):
        self.calls.append(args)
        if args[0] == "ps":
            return self.processes
        if args[:2] == ["systemctl", "list-units"]:
            return "".join(f"{unit} loaded active running x\n" for unit in self.units)
        if args[:2] == ["systemctl", "show"]:
            asked = [a for a in args if a.endswith(".service")]
            return f"/srv/{asked[0]}\n" if "-P" in args else "\n\n".join(f"Id={u}\nWorkingDirectory=/srv/{u}" for u in asked) + "\n"
        if "--show-cursor" in args:
            return f"some line\n-- cursor: {len(self.journal)}\n"
        for flag in {"--cursor", "--after-cursor"} & set(args):
            at = int(args[args.index(flag) + 1])
            rows = [json.dumps({"_SYSTEMD_UNIT": u, "MESSAGE": m, "__CURSOR": str(i + 1)}) + "\n"
                    for i, (u, m) in enumerate(self.journal) if i + 1 >= at and f"_SYSTEMD_UNIT={u}" in args]
            return "".join(rows[flag == "--after-cursor":])        # systemd before 254 skips a row, whichever it is
        if self.busy:                   # journalctl was stopped at its time limit
            return failed
        return "".join(f"{m}\n" for u, m in self.journal if u == args[args.index("-u") + 1])

    def say(self, unit, ago, text):
        self.journal.append((self.units[unit], f"{time.strftime('%Y-%m-%d %H:%M:%SZ', time.gmtime(self.NOW - ago))}: {text}"))

    def read(self, later=0):
        """What each runner's log says now, and how many times 7 hours of journal were read for it."""
        self.calls.clear()
        with mock.patch.object(lanes.time, "time", return_value=self.NOW + later):
            jobs, recent = lanes.runner_services(self.NOW + later)
        return sorted((r["label"], r["job"], r["result"], r["finished"] - r["started"]) for r in recent), \
            sum("--since" in call for call in self.calls)

    def test_a_pass_reads_only_what_came_after_the_last(self):
        self.say(0, 600, "Running job: build")
        self.say(0, 500, "Job build completed with result: Succeeded")
        self.say(1, 400, "Running job: test")
        a, b = "o-r.a", "o-r.b"
        self.assertEqual(self.read(), ([(a, "build", "success", 100)], 2))
        self.say(1, 300, "sudo: pam_unix(sudo:session): session opened")
        self.say(1, 200, "Job test completed with result: Failed")
        self.say(0, 100, "Running job: lint")
        self.assertEqual(self.read(5), ([(a, "build", "success", 100), (b, "test", "failure", 200)], 0))
        self.say(0, 50, "Job lint completed with result: Succeeded")
        self.assertEqual(self.read(10), ([(a, "build", "success", 100), (a, "lint", "success", 50), (b, "test", "failure", 200)], 0))
        self.assertEqual(sum(call[:2] == ["systemctl", "show"] for call in self.calls), 1)

    def test_processes_are_listed_only_when_a_log_says_a_job_runs(self):
        def running(later):
            self.calls.clear()
            with mock.patch.object(lanes.time, "time", return_value=self.NOW + later):
                jobs, _ = lanes.runner_services(self.NOW + later)
            return [(j["label"], j["job"]) for j in jobs], sum(call[0] == "ps" for call in self.calls)
        self.say(0, 600, "Running job: build")
        self.say(0, 500, "Job build completed with result: Succeeded")
        self.assertEqual(running(0), ([], 0))
        self.say(0, 400, "Running job: test")
        self.say(1, 300, "Running job: lint")                      # and then its runner crashed
        self.processes = f"bash\n/srv/{self.units[0]}/bin/Runner.Worker spawnclient\n"
        self.assertEqual(running(5), ([("o-r.a", "test")], 1))

    def test_a_job_shows_for_a_runner_installed_through_a_link(self):
        with tempfile.TemporaryDirectory() as disk:
            real, link = Path(disk).resolve() / "real", Path(disk).resolve() / "link"
            real.mkdir()
            link.symlink_to(real)
            log = [f"{time.strftime('%Y-%m-%d %H:%M:%SZ', time.gmtime(self.NOW - 60))}: Running job: test"]
            for worker in (real, link):
                self.processes = f"{worker}/bin/Runner.Worker spawnclient\n"
                with self.subTest(worker=worker.name), mock.patch.object(lanes, "systemd_runners", return_value=[("r", f"{link}/", log)]):
                    self.assertEqual([j["job"] for j in lanes.runner_services(self.NOW)[0]], ["test"])

    def test_it_starts_over_for_a_new_runner_and_every_hour(self):
        self.read()
        self.say(1, 100, "Running job: test")
        self.say(1, 50, "Job test completed with result: Succeeded")
        self.units.append("actions.runner.o-r.c.service")
        self.assertEqual(self.read(5), ([("o-r.b", "test", "success", 50)], 3))
        self.assertEqual(self.read(10)[1], 0)
        self.assertEqual(self.read(3700), ([("o-r.b", "test", "success", 50)], 3))

    def test_a_failed_read_is_tried_again_on_the_next_pass(self):
        self.say(0, 600, "Running job: build")
        self.say(0, 500, "Job build completed with result: Succeeded")
        self.busy = True
        self.assertEqual(self.read()[0], [])
        self.busy = False
        self.assertEqual(self.read(5), ([("o-r.a", "build", "success", 100)], 2))
        self.assertEqual(self.read(10), ([("o-r.a", "build", "success", 100)], 0))

    def test_the_first_line_after_another_services_is_not_lost(self):
        self.journal.append(("cron.service", "a line of no runner"))
        self.read()
        self.say(0, 600, "Running job: build")
        self.say(0, 500, "Job build completed with result: Succeeded")
        self.assertEqual(self.read(5), ([("o-r.a", "build", "success", 100)], 0))

    def test_odd_messages_are_passed_over(self):
        self.read()
        for odd in (None, ["one", "two"], [[27, 91], "two"], [300], list(b"\x1b[31mred\xff"), "a\u2028b"):
            self.journal.append((self.units[0], odd))
        cursor = len(self.journal)
        self.read(5)
        self.assertEqual(json.loads((lanes.STATE_DIR / "journal.json").read_text())["cursor"], str(cursor))
        self.say(0, 600, "Running job: build")
        self.say(0, 500, "Job build completed with result: Succeeded")
        self.assertEqual(self.read(10), ([("o-r.a", "build", "success", 100)], 0))

    def test_a_damaged_state_file_means_reading_it_all_again(self):
        self.say(0, 600, "Running job: build")
        self.say(0, 500, "Job build completed with result: Succeeded")
        self.read()
        state = lanes.STATE_DIR / "journal.json"
        good = json.loads(state.read_text())
        lines = (None, self.units, {u: None for u in self.units}, {u: [1] for u in self.units}, {u: ["x"] for u in self.units})
        for damage in [{"lines": bad} for bad in lines] + [{"cursor": bad} for bad in (None, "", 1, ["1"])] + [{"since": "now"}]:
            with self.subTest(damage):
                state.write_text(json.dumps({**good, **damage}))
                self.assertEqual(self.read(5), ([("o-r.a", "build", "success", 100)], 2))

    def test_a_full_disk_does_not_collect_files(self):
        self.say(0, 600, "Running job: build")
        self.say(0, 500, "Job build completed with result: Succeeded")

        def full(handle, mode):
            os.close(handle)
            out = mock.MagicMock()
            out.__enter__.return_value.write.side_effect = OSError(28, "No space left on device")
            return out
        with mock.patch.object(lanes, "open", full, create=True):
            for later in range(3):
                self.assertEqual(self.read(later), ([("o-r.a", "build", "success", 100)], 2))
        self.assertEqual(list(lanes.STATE_DIR.iterdir()), [])

    def test_jobs_older_than_the_window_are_forgotten(self):
        self.say(0, 600, "Running job: build")
        self.say(0, 500, "Job build completed with result: Succeeded")
        state = lanes.STATE_DIR / "journal.json"
        self.read()
        self.say(0, -7 * 3600, "Running job: lint")
        state.write_text(json.dumps({**json.loads(state.read_text()), "since": self.NOW + 7 * 3600}))
        self.assertEqual(self.read(7 * 3600), ([], 0))
        self.assertEqual([line[22:] for line in json.loads(state.read_text())["lines"][self.units[0]]], ["Running job: lint"])


class Links(unittest.TestCase):
    def test_only_web_links_pass(self):
        self.assertEqual(lanes.web_url("https://github.com/a/b"), "https://github.com/a/b")
        self.assertEqual(lanes.web_url("http://x"), "http://x")
        self.assertIsNone(lanes.web_url("javascript:alert(1)"))
        self.assertIsNone(lanes.web_url("file:///etc/passwd"))
        self.assertIsNone(lanes.web_url(None))


class Sources(unittest.TestCase):
    def test_source_prints_an_object(self):
        self.assertEqual(lanes.run_source("echo '{\"note\": \"hi\"}'"), {"note": "hi"})

    def test_a_number_that_browsers_refuse_becomes_null(self):
        self.assertEqual(lanes.run_source("""echo '{"busy": NaN, "free": -Infinity}'"""), {"busy": None, "free": None})
        said = lanes.unpack(b'{"load": NaN, "cpu": 1e999, "jobs": 1%s, "memGiB": 31.5, "time": 1767225600, "cpuTemp": -3}' % (b"0" * 400))
        self.assertEqual(said, {"load": None, "cpu": None, "jobs": None, "memGiB": 31.5, "time": 1767225600, "cpuTemp": -3})
        self.assertIsInstance(said["time"], int)

    def test_a_tiny_total_does_not_make_an_endless_number(self):
        with tempfile.TemporaryDirectory() as state, mock.patch.object(lanes, "STATE_DIR", Path(state)):
            hub = lanes.Hub({"machines": []})
            hub.sample(0, [{"name": "a", "memFreeGiB": 9e14, "memGiB": 1e-300, "load": 1.0}])
        self.assertEqual(hub.samples, [{"t": 0, "a": {"load": 1.0}}])

    def test_a_source_that_fails_says_why(self):
        for command, why in (("echo '[1, 2]'", "it printed no JSON object"), ("echo not json", "it printed no JSON object"), ("true", "it printed no JSON object"),
                             ("/no/such/script 2>/dev/null", "command not found"), ("echo secret >&2; exit 3", "exit status 3"), ("sleep 5", "no answer in 0.1 seconds")):
            with self.subTest(command=command), mock.patch.object(lanes, "SOURCE_S", 0.1 if "sleep" in command else 30):
                self.assertEqual(self.agent(commands=[command])["errors"], [f"source {command!r} failed: {why}"])

    def test_a_source_that_prints_its_jobs_and_then_fails_shows_both(self):
        for said, why in (('{"jobs": [{"job": "a"}]}', "exit status 3"), ('{"jobs": [{"job": "a"}], "error": "half of it"}', "half of it")):
            command = f"echo '{said}'; exit 3"
            snap = self.agent(commands=[command])
            self.assertEqual((snap["jobs"], snap["errors"]), ([{"job": "a"}], [f"source {command!r} failed: {why}"]))

    def test_a_named_hub_file_that_is_missing_stops_the_hub(self):
        with tempfile.TemporaryDirectory() as folder, mock.patch.object(lanes, "CONFIG_DIR", Path(folder)), \
                mock.patch.object(lanes, "Hub", side_effect=RuntimeError("it started")):
            with self.assertRaisesRegex(RuntimeError, "it started"):         # no file at all: the hub shows its own machine
                lanes.hub(None)
            with self.assertRaisesRegex(SystemExit, "typo.toml is missing$"):
                lanes.hub(f"{folder}/typo.toml")
            Path(folder, "hub.toml").symlink_to("/gone/hub.toml")
            with self.assertRaisesRegex(SystemExit, "hub.toml is missing: it links to /gone/hub.toml$"):
                lanes.hub(None)

    def agent(self, *said, commands=()):
        """What the agent prints when its sources print these objects, or are these commands."""
        config = {"runner_services": False, "sources": [f"echo '{json.dumps(s)}'" for s in said] + list(commands)}
        with mock.patch.object(lanes, "read_toml", return_value=config), \
                mock.patch.object(lanes, "usage", return_value={}):
            return lanes.agent()

    def test_a_bad_list_only_adds_a_warning(self):
        good = {"jobs": [{"job": "a"}], "note": "hi"}
        for key in ("jobs", "recent", "machines"):
            for bad in (None, {"job": "b"}, "text"):
                snap = self.agent(good, {key: bad}, {"machines": [{"name": "cloud"}]})
                self.assertEqual((snap["jobs"], snap["recent"], snap["machines"], snap["note"]),
                                 ([{"job": "a"}], [], [{"name": "cloud"}], "hi"))
                self.assertEqual(len(snap["errors"]), 1)
                self.assertIn(f"skipped bad {key}", snap["errors"][0])

    def test_one_bad_entry_does_not_drop_the_good_ones(self):
        now = int(time.time())
        snap = self.agent({"jobs": [5, {"job": "a"}],
                           "recent": [{"job": "b", "finished": None}, {"job": "c", "finished": now}, {"job": "old", "finished": 1}]})
        self.assertEqual((snap["jobs"], snap["recent"]), ([{"job": "a"}], [{"job": "c", "finished": now}]))
        self.assertEqual([e.rsplit(": ", 1)[1] for e in snap["errors"]], ["skipped bad jobs", "skipped bad recent"])

    def test_a_source_adds_its_own_errors(self):
        snap = self.agent({"jobs": None}, {"errors": None}, {"errors": ["disk full"]}, {"error": "no login"})
        self.assertNotIn("error", snap)
        self.assertEqual(len(snap["errors"]), 3)
        self.assertEqual(snap["errors"][1], "disk full")
        self.assertIn("no login", snap["errors"][2])


class HubMerge(unittest.TestCase):
    def hub(self, snaps, machines):
        state = tempfile.TemporaryDirectory()
        self.addCleanup(state.cleanup)
        patcher = mock.patch.object(lanes, "STATE_DIR", Path(state.name))
        patcher.start()
        self.addCleanup(patcher.stop)
        hub = lanes.Hub({"machines": machines})
        hub.read = lambda m: snaps[m["name"]]
        hub.refresh()
        return json.loads(hub.body)

    def test_jobs_land_on_their_machine_and_count(self):
        now = int(time.time())
        body = self.hub({
            "a": {"load": 1.0, "jobs": [{"repo": "o/r", "job": "j", "since": now - 5, "url": "javascript:x"}],
                  "recent": [{"repo": "o/r", "job": "k", "started": now - 60, "finished": now - 30, "result": "success"}]},
            "b": {"error": "no answer in 25 seconds"},
        }, [{"name": "a"}, {"name": "b"}])
        a, b = body["machines"]
        self.assertTrue(a["ok"])
        self.assertEqual(a["jobs"][0]["machine"], "a")
        self.assertIsNone(a["jobs"][0]["url"])
        self.assertFalse(b["ok"])
        self.assertEqual(b["error"], "no answer in 25 seconds")
        self.assertEqual(body["running"], 1)
        self.assertEqual(body["history"][0]["machine"], "a")

    def test_odd_values_from_one_machine_do_not_stop_the_others(self):
        good = {"jobs": [{"job": "a", "since": 5}], "recent": [{"job": "c", "finished": 7}]}
        for odd in ({"jobs": [{"since": "2026-12-26"}, {"since": 5}]}, {"jobs": [{"machine": {"a": 1}}]}, {"jobs": [7]}, {"jobs": None},
                    {"recent": [{"finished": "x"}]}, {"recent": [7]}, {"recent": None},
                    {"machines": [{"name": ["x"]}]}, {"machines": None}, {"gpus": [7]}, {"gpus": 7}):
            with self.subTest(odd):
                body = self.hub({"a": good, "b": odd}, [{"name": "a"}, {"name": "b"}])
                self.assertEqual([m["ok"] for m in body["machines"][:2]], [True, True])
                self.assertEqual([j["job"] for j in body["machines"][0]["jobs"]], ["a"])
                self.assertEqual([r["job"] for r in body["history"]], ["c"])

    def test_one_odd_entry_does_not_drop_the_good_ones(self):
        body = self.hub({"a": {"jobs": [{"job": "a", "since": "noon"}, 7, {"job": "b", "since": 5}],
                               "recent": [{"job": "c", "started": "noon", "finished": 7}, 7, {"job": "d", "finished": "noon"}]}}, [{"name": "a"}])
        self.assertEqual([(j["job"], j["since"]) for j in body["machines"][0]["jobs"]], [("a", None), ("b", 5)])
        self.assertEqual([(r["job"], r["started"]) for r in body["history"]], [("c", None)])

    def test_the_hubs_own_broken_agent_shows_as_failed(self):
        with tempfile.TemporaryDirectory() as folder, mock.patch.object(lanes, "STATE_DIR", Path(folder)), \
                mock.patch.object(lanes, "CONFIG_DIR", Path(folder)), mock.patch.object(lanes, "usage", return_value={"cpu": 5.0}):
            hub = lanes.Hub({"machines": [{"name": "a"}]})
            config = Path(folder, "agent.toml")
            config.write_text("runner_services = false")
            hub.refresh()
            self.assertEqual(json.loads(hub.body)["machines"][0]["cpu"], 5.0)
            config.write_text("runner_services = ")
            hub.refresh()
        machine = json.loads(hub.body)["machines"][0]
        self.assertFalse(machine["ok"])
        self.assertIn("agent failed: TOMLDecodeError: Invalid value", machine["error"])
        self.assertNotIn("cpu", machine)

    def test_a_source_can_report_for_another_machine(self):
        body = self.hub({"a": {"jobs": [{"repo": "o/r", "job": "j", "state": "starting", "machine": "cloud"}],
                               "machines": [{"name": "cloud", "meter": {"value": 1, "max": 2}}]}},
                        [{"name": "a"}])
        names = [m["name"] for m in body["machines"]]
        self.assertEqual(names, ["a", "cloud"])
        self.assertEqual(body["machines"][1]["meter"], {"value": 1, "max": 2})
        self.assertEqual(body["starting"], 1)
        self.assertEqual(body["running"], 0)

    def test_recent_keeps_a_failure_for_30_minutes(self):
        now = int(time.time())
        jobs = [{"job": "old", "result": "failure", "finished": now - 1900}, {"job": "early", "result": "success", "finished": now - 1700},
                {"job": "bad", "result": "failure", "finished": now - 1700},
                *({"job": f"ok{i}", "result": "success", "finished": now - 60 + i} for i in range(12))]
        body = self.hub({"a": {"recent": jobs}}, [{"name": "a"}])
        self.assertEqual([r["job"] for r in body["recent"]], [f"ok{i}" for i in range(11, -1, -1)] + ["bad"])

    def test_machines_command_keeps_valid_unique_entries(self):
        hub = lanes.Hub({"machines_command": "x"})
        with mock.patch.object(lanes, "run_source", return_value={"machines": [
                {"name": "a", "ssh": "a-host", "extra": "dropped"}, {"name": "a"}, {"ssh": "nameless"}, "junk"]}):
            hub.list_machines(time.time())
        self.assertEqual(hub.machines, [{"name": "a", "ssh": "a-host"}])

    def test_machines_command_failure_keeps_the_last_list(self):
        hub = lanes.Hub({"machines": [{"name": "old"}], "machines_command": "x"})
        with mock.patch.object(lanes, "run_source", side_effect=ValueError), mock.patch("sys.stderr"):
            hub.list_machines(time.time())
        self.assertEqual(hub.machines, [{"name": "old"}])


class AgentOverSsh(unittest.TestCase):
    def read(self, stdout, stderr=b"", machine=None):
        with mock.patch.object(lanes.subprocess, "run", return_value=mock.Mock(stdout=stdout, stderr=stderr)) as ran:
            snap = lanes.Hub({"machines": []}).read({"name": "m", "ssh": "m", **(machine or {})})
        return snap, ran.call_args[0][0][-1]

    def test_the_hub_asks_for_a_packed_answer_and_reads_either_kind(self):
        said = json.dumps({"load": 1.5, "note": "café"}).encode()
        self.assertEqual(self.read(gzip.compress(said)), ({"load": 1.5, "note": "café"}, "~/.local/bin/lanes agent --gzip"))
        self.assertEqual(self.read(said)[0], {"load": 1.5, "note": "café"})            # an older agent
        self.assertEqual(self.read(said, machine={"command": "my-agent"})[1], "my-agent")
        huge = gzip.compress(b'{"note": "' + b" " * (70 << 20) + b'"}', 1)
        for broken in (b"", gzip.compress(said)[:20], b"\x1f\x8bnonsense", huge):
            self.assertEqual(self.read(broken, b"bash: lanes: not found\n")[0], {"error": "agent failed: bash: lanes: not found"})

    def test_a_machine_that_cannot_send_a_packed_answer_is_asked_for_plain_json(self):
        def ssh(args, **kwargs):
            asked.append(args[-1].endswith("--gzip"))
            if off:
                return mock.Mock(stdout=b"", stderr=b"timed out", returncode=255)
            packed = gzip.compress(b'{"load": 1.5}').replace(b"\x00", b"^@")          # what a forced terminal does to it
            return mock.Mock(stdout=packed if asked[-1] else b'{"load": 1.5}\r\n', stderr=b"", returncode=0)
        asked, off, hub = [], True, lanes.Hub({"machines": []})
        with mock.patch.object(lanes.subprocess, "run", side_effect=ssh):
            for off in (True, True, False, False, True, False):
                snap = hub.read({"name": "m", "ssh": "m"})
        self.assertEqual(asked, [True, True, True, False, False, False])
        self.assertEqual(snap, {"load": 1.5})

    def test_a_dead_connection_is_noticed_and_your_own_limits_win(self):
        with mock.patch.object(lanes.subprocess, "run", return_value=mock.Mock(stdout=b"{}", stderr=b"")) as ran:
            lanes.Hub({"machines": []}).read({"name": "m", "ssh": "m", "ssh_options": "-o ServerAliveInterval=60 -p 2222"})
        args = ran.call_args[0][0]
        options = args[:args.index("--")]
        self.assertEqual([o for o in options if o.startswith("ServerAlive")],          # ssh keeps the first of each
                         ["ServerAliveInterval=60", "ServerAliveInterval=5", "ServerAliveCountMax=3"])

    def test_the_agent_packs_only_when_asked(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = {**os.environ, "XDG_STATE_HOME": tmp, "XDG_CONFIG_HOME": tmp}
            plain, packed = (subprocess.run([sys.executable, str(ROOT / "server" / "lanes"), "agent", *more], capture_output=True,
                                            env=env, timeout=30).stdout for more in ([], ["--gzip"]))
        self.assertEqual(json.loads(plain)["version"], lanes.VERSION)
        self.assertEqual(json.loads(gzip.decompress(packed)).keys(), json.loads(plain).keys())
class SlowMachine(unittest.TestCase):
    """A machine that is off or asleep takes up to 25 seconds to fail. The others must not wait for it."""

    def setUp(self):
        state = tempfile.TemporaryDirectory()
        self.addCleanup(state.cleanup)
        for name, value in (("STATE_DIR", Path(state.name)), ("SLOW_S", 0.1)):
            patcher = mock.patch.object(lanes, name, value, create=True)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.wake = threading.Event()
        self.addCleanup(self.wake.set)
        self.asked = []
        self.hub = lanes.Hub({"machines": [{"name": "ok"}, {"name": "asleep"}]})
        self.hub.read = self.read

    def read(self, m):
        self.asked.append(m["name"])
        if m["name"] == "asleep":
            self.wake.wait(10)
        return {"load": float(self.asked.count(m["name"])), "jobs": []}

    def pass_once(self):
        thread = threading.Thread(target=self.hub.refresh, daemon=True)
        thread.start()
        thread.join(2)
        self.assertFalse(thread.is_alive(), "the pass waited for the machine that does not answer")
        return {m["name"]: m for m in json.loads(self.hub.body)["machines"]}

    def test_the_others_are_shown_and_it_is_asked_only_once(self):
        self.assertEqual(self.pass_once()["ok"]["load"], 1.0)
        seen = self.pass_once()
        self.assertEqual(seen["ok"]["load"], 2.0)
        self.assertEqual((seen["asleep"]["ok"], seen["asleep"]["error"]), (False, "not checked yet"))
        self.assertEqual(self.asked.count("asleep"), 1)

    def test_its_answer_shows_before_the_next_pass(self):
        self.pass_once()
        threading.Timer(0.1, self.wake.set).start()
        self.hub.pause(0.5)
        seen = {m["name"]: m for m in json.loads(self.hub.body)["machines"]}
        self.assertTrue(seen["asleep"]["ok"])
        self.assertEqual(self.asked.count("ok"), 1)

    def test_a_read_that_never_ends_stops_showing_the_last_reading(self):
        self.wake.set()
        self.assertTrue(self.pass_once()["asleep"]["ok"])
        self.wake.clear()
        self.assertTrue(self.pass_once()["asleep"]["ok"])
        later = time.monotonic() + 61
        with mock.patch.object(lanes.time, "monotonic", return_value=later):
            seen = self.pass_once()
        self.assertEqual((seen["asleep"]["ok"], seen["ok"]["ok"]), (False, True))
        self.wake.set()
        self.hub.pause(0.2)
        self.assertTrue(self.pass_once()["asleep"]["ok"])

    def test_its_finished_jobs_stay_while_it_is_off(self):
        now = time.time()
        said = {"a": {"jobs": [{"job": "runs"}], "recent": [{"job": "new", "result": "failure", "finished": now - 60},
                                                             {"job": "old", "finished": now - 5 * 3600}]}, "b": {}}
        self.hub.machines = [{"name": "a"}, {"name": "b"}]
        self.hub.read = lambda m: said[m["name"]]

        def shown(later=0):
            with mock.patch.object(lanes.time, "time", return_value=now + later):
                self.pass_once()
            body = json.loads(self.hub.body)
            return body["running"], [j["job"] for j in body["history"]], [j["job"] for j in body["recent"]]
        self.assertEqual(shown(), (1, ["old", "new"], ["new", "old"]))
        said["a"] = {"error": "no route to host"}
        self.assertEqual(shown(5), (0, ["old", "new"], ["new", "old"]))
        self.assertEqual(shown(2 * 3600)[1], ["new"])
        said["a"] = {"recent": [{"job": "next", "finished": now}]}
        self.assertEqual(shown(5)[1], ["next"])
        self.hub.machines = [{"name": "b"}]
        self.assertEqual(shown(5)[1], [])
        said["a"] = {"error": "no route to host"}
        self.hub.machines = [{"name": "a"}]
        self.assertEqual(shown(5)[1], [])

    def test_a_machine_added_back_does_not_show_its_old_reading(self):
        self.wake.set()
        both = self.hub.machines
        self.pass_once()
        self.hub.machines = both[:1]
        self.pass_once()
        self.wake.clear()
        self.hub.machines = both
        self.assertEqual(self.pass_once()["asleep"]["error"], "not checked yet")
class OverSSH(unittest.TestCase):
    def read(self, **run):
        """What the hub makes of a remote machine when ssh does this, and how ssh was run."""
        with mock.patch.object(lanes.subprocess, "run", **run) as ssh:
            return lanes.Hub({"machines": []}).read({"name": "a", "ssh": "a-host"}), ssh.call_args

    def test_a_login_greeting_before_the_answer_is_skipped(self):
        answer = b'{"jobs": [{"job": "a"}]}\n'
        for greeting in (b"", b"Welcome {you}\nto a-host 5\n", b"\x1b[0m"):
            for sent in (answer, lanes.gzip.compress(answer)):
                with self.subTest(greeting=greeting, sent=sent):
                    said, _ = self.read(return_value=mock.Mock(stdout=greeting + sent, stderr=b"", returncode=0))
                    self.assertEqual(said, {"jobs": [{"job": "a"}]})
        said, _ = self.read(return_value=mock.Mock(stdout=b"Welcome to a-host 5\n", stderr=b"Traceback\nOSError: no disk\n", returncode=1))
        self.assertEqual(said, {"error": "agent failed: OSError: no disk"})

    def test_a_slow_source_has_its_30_seconds(self):
        with mock.patch.object(lanes.subprocess, "Popen") as popen:
            popen.return_value.communicate.return_value = ("{}", None)
            lanes.run_source("x")
        source_s = popen.return_value.communicate.call_args.kwargs["timeout"]
        said, ssh = self.read(side_effect=lanes.subprocess.TimeoutExpired("ssh", 1))
        self.assertEqual(source_s, 30)
        self.assertGreaterEqual(ssh.kwargs["timeout"], source_s + 5)
        self.assertEqual(said, {"error": f"no answer in {ssh.kwargs['timeout']} seconds"})


class Server(unittest.TestCase):
    def test_host_header_must_be_expected(self):
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        threading.Thread(target=lanes.serve, args=(lambda: b'{"ok": 1}', "127.0.0.1", port), daemon=True).start()
        with mock.patch("sys.stdout"):
            for _ in range(50):
                try:
                    socket.create_connection(("127.0.0.1", port), 0.1).close()
                    break
                except OSError:
                    time.sleep(0.05)
        url = f"http://127.0.0.1:{port}/status.json"
        self.assertEqual(urllib.request.urlopen(url).read(), b'{"ok": 1}')
        rebound = urllib.request.Request(url, headers={"Host": f"evil.example:{port}"})
        with self.assertRaises(urllib.error.HTTPError) as caught:
            urllib.request.urlopen(rebound)
        self.assertEqual(caught.exception.code, 403)

    def test_listed_hosts_match_any_port_and_nothing_else_does(self):
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        with mock.patch("sys.stdout"):
            threading.Thread(target=lanes.serve, args=(lambda: b"{}", "127.0.0.1", port, ["Hub.example", "", "192.0.2.7"]), daemon=True).start()
            for _ in range(50):
                try:
                    socket.create_connection(("127.0.0.1", port), 0.1).close()
                    break
                except OSError:
                    time.sleep(0.05)

        def answer(name):
            try:
                with urllib.request.urlopen(urllib.request.Request(f"http://127.0.0.1:{port}/status.json", headers={"Host": name})) as said:
                    return said.status
            except urllib.error.HTTPError as error:
                error.close()
                return error.code
        for name in (f"127.0.0.1:{port}", f"localhost:{port}", f"[::1]:{port}", f"hub.example:{port}", "hub.example", "hub.example:443",
                     "HUB.example", "192.0.2.7:9000"):
            self.assertEqual(answer(name), 200, name)
        for name in ("", f":{port}", "127.0.0.1", "localhost", f"localhost:{port + 1}", f"127.0.0.1:{port + 1}", f"evil.example:{port}", "evil.example",
                     f"hub.example.evil.example:{port}", "hub.example:443.evil.example", "xhub.example", "hub.example:443:443", "hub.example:x",
                     "192.0.2.70"):
            self.assertEqual(answer(name), 403, name)


    def test_a_large_reply_is_packed_for_clients_that_ask(self):
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        body = json.dumps({"history": [{"repo": "acme/api", "job": "test", "finished": i} for i in range(500)]}).encode()
        threading.Thread(target=lanes.serve, args=(lambda: body, "127.0.0.1", port), daemon=True).start()
        with mock.patch("sys.stdout"):
            for _ in range(50):
                try:
                    socket.create_connection(("127.0.0.1", port), 0.1).close()
                    break
                except OSError:
                    time.sleep(0.05)
        url = f"http://127.0.0.1:{port}/status.json"
        with urllib.request.urlopen(urllib.request.Request(url, headers={"Accept-Encoding": "gzip, deflate, br"})) as reply:
            sent = reply.read()
            self.assertEqual(reply.headers.get("Content-Encoding"), "gzip")
            self.assertEqual(int(reply.headers["Content-Length"]), len(sent))
        self.assertEqual(gzip.decompress(sent), body)
        self.assertLess(len(sent), len(body) / 5)
        began = time.monotonic()                            # curl, a client that refuses gzip, and a hostile header
        for headers in ({}, {"Accept-Encoding": "gzip;q=0, identity"}, {"Accept-Encoding": "a" + " " * 60000 + "a"}):
            with urllib.request.urlopen(urllib.request.Request(url, headers=headers)) as reply:
                self.assertIsNone(reply.headers.get("Content-Encoding"))
                self.assertEqual(reply.read(), body)
        self.assertLess(time.monotonic() - began, 2)


class MachineUsage(unittest.TestCase):
    """What the whole machine is doing, CI or not, and when it runs hot."""

    def name(self, argv):
        return getattr(lanes, "process_name", lambda a: None)(argv)

    def test_interpreters_show_their_script(self):
        self.assertEqual(self.name(["/usr/bin/python3.12", "/home/x/tmp/probe/suite.py"]), "python3.12 suite.py")
        self.assertEqual(self.name(["node", "--max-old-space-size=4096", "/a/build.js"]), "node build.js")
        self.assertEqual(self.name(["python3", "-u", "-m", "http.server"]), "python3 -m http.server")
        self.assertEqual(self.name(["python3", "-c", "while 1: pass"]), "python3 -c")

    def test_other_programs_show_their_name(self):
        self.assertEqual(self.name(["/usr/lib/firefox/firefox", "-contentproc"]), "firefox")
        self.assertEqual(self.name([]), "?")

    def hub(self, snap):
        state = tempfile.TemporaryDirectory()
        self.addCleanup(state.cleanup)
        with mock.patch.object(lanes, "STATE_DIR", Path(state.name)):
            hub = lanes.Hub({"machines": [{"name": "m"}]})
            hub.read = lambda m: snap
            hub.refresh()
            return json.loads(hub.body), hub.samples

    def test_hot_cpu_is_flagged(self):
        body, _ = self.hub({"cpu": 20.0, "cpuTemp": 95, "gpus": []})
        self.assertEqual(body["machines"][0].get("hot"), "CPU 95°C")

    def test_hot_gpu_is_flagged_with_the_cpu(self):
        body, _ = self.hub({"cpuTemp": 91, "gpus": [{"name": "g", "busy": 99.0, "temp": 87.0}]})
        self.assertEqual(body["machines"][0].get("hot"), "CPU 91°C, GPU 87°C")

    def test_a_machine_named_t_does_not_replace_the_time(self):
        with tempfile.TemporaryDirectory() as state, mock.patch.object(lanes, "STATE_DIR", Path(state)), \
                mock.patch.object(lanes, "SAMPLE_EVERY_S", 0):
            now = int(time.time())
            saved = Path(state, "samples.json")
            saved.write_text(json.dumps([{"t": now - 60, "a": {"cpu": 1.0}}, {"t": {"cpu": 2.0}, "a": {"cpu": 2.0}}]))
            hub = lanes.Hub({"machines": [{"name": "t"}, {"name": "a"}]})
            hub.read = lambda m: {"cpu": 3.0}
            hub.refresh()
            hub.refresh()
            samples = json.loads(saved.read_text())
        self.assertEqual([s["a"]["cpu"] for s in samples], [1.0, 3.0, 3.0])
        self.assertTrue(all(isinstance(s["t"], int) for s in samples))
        self.assertEqual(json.loads(hub.body)["machines"][0]["cpu"], 3.0)

    def test_below_the_limits_is_not_hot(self):
        body, _ = self.hub({"cpuTemp": 89, "gpus": [{"name": "g", "busy": 1.0, "temp": 84.0}]})
        self.assertIsNone(body["machines"][0].get("hot"))

    def test_samples_keep_cpu_gpu_and_heat(self):
        _, samples = self.hub({"load": 2.5, "cpu": 40.0, "cpuTemp": 70, "gpus": [{"busy": 10.0}, {"busy": 60.0}]})
        self.assertEqual(samples[-1]["m"], {"load": 2.5, "cpu": 40.0, "gpu": 60.0, "temp": 70})

    def test_samples_keep_memory_used(self):
        _, samples = self.hub({"memFreeGiB": 24.0, "memGiB": 32.0})
        self.assertEqual(samples[-1]["m"], {"mem": 25.0})

    def test_program_with_empty_cmdline_uses_its_short_name(self):
        if not hasattr(lanes, "usage_linux"):
            self.fail("the agent reads no CPU")
        state = tempfile.TemporaryDirectory()
        self.addCleanup(state.cleanup)
        hz = os.sysconf("SC_CLK_TCK")
        first = (0, 0, 100.0, {"20": [0, 10]})
        later = (500, 1000, 101.0, {"20": [hz, 10]})
        comm = Path(state.name, "comm")
        comm.write_bytes(b"gvisor_\xffsentry\n")         # a name can hold any bytes

        def fake(*a):
            if "cmdline" in str(a[0]):
                return mock.Mock(read_bytes=lambda: b"")
            if str(a[0]).endswith("/comm"):
                return comm
            return Path(*a)
        with mock.patch.object(lanes, "STATE_DIR", Path(state.name)), \
                mock.patch.object(lanes, "linux_ticks", side_effect=[first, later]), \
                mock.patch.object(lanes.time, "sleep"), \
                mock.patch.object(lanes, "Path", side_effect=fake):
            _, top = lanes.usage_linux()
        self.assertEqual(top[0]["name"], "gvisor_\ufffdsentry")

    def test_cpu_share_since_the_last_reading(self):
        if not hasattr(lanes, "usage_linux"):
            self.fail("the agent reports no CPU %")
        state = tempfile.TemporaryDirectory()
        self.addCleanup(state.cleanup)
        now = time.time()
        Path(state.name, "cpu.json").write_text(json.dumps({
            "t": now - 5, "busy": 1000, "total": 5000, "uptime": 100.0,
            "procs": {"10": [100, 50], "11": [900, 60], "12": [7, 70]}}))
        hz = os.sysconf("SC_CLK_TCK")
        # 5 s later: 1000 more busy ticks of 4000. pid 10 used 2.5 s, pid 11 is a new process reusing a pid,
        # pid 13 started since the last reading, pid 12 barely moved.
        reading = (2000, 9000, 105.0, {"10": [100 + int(2.5 * hz), 50], "11": [int(1 * hz), int(104.5 * hz)],
                                       "12": [8, 70], "13": [int(4 * hz), int(104 * hz)]})
        with mock.patch.object(lanes, "STATE_DIR", Path(state.name)), \
                mock.patch.object(lanes, "linux_ticks", return_value=reading), \
                mock.patch.object(lanes.time, "time", return_value=now), \
                mock.patch.object(lanes, "Path", side_effect=lambda *a: Path(*a) if "cmdline" not in str(a[0]) else
                                  mock.Mock(read_bytes=lambda: f"python3\0job{a[0].split('/')[2]}.py\0".encode())):
            cpu, top = lanes.usage_linux()
        self.assertEqual(cpu, 25.0)
        self.assertEqual([(t["pid"], t["cpu"]) for t in top], [(13, 80), (10, 50), (11, 20)])
        self.assertEqual(top[0]["name"], "python3 job13.py")

    def test_two_agents_at_once_do_not_share_a_file(self):
        with tempfile.TemporaryDirectory() as state, mock.patch.object(lanes, "STATE_DIR", Path(state)), \
                mock.patch.object(lanes.time, "sleep"), \
                mock.patch.object(lanes, "linux_ticks", side_effect=[(0, 0, 1.0, {})] + [(n, 10, 1.0, {}) for n in range(1, 9)]):
            def busy():
                return json.loads(Path(state, "cpu.json").read_text())["busy"]
            lanes.usage_linux()
            real, during = os.replace, []

            def replace(*args):         # the other agent runs from start to end just before this one's file is put in place
                if not during:
                    during.append(True)
                    lanes.usage_linux()
                    during.append(busy())
                real(*args)
            with mock.patch.object(os, "replace", replace), mock.patch.object(Path, "replace", lambda *a: replace(*a)):
                lanes.usage_linux()
            self.assertEqual((during[1], busy()), (3, 2))
            with mock.patch.object(os, "replace", side_effect=OSError), mock.patch.object(Path, "replace", side_effect=OSError):
                lanes.usage_linux()
            self.assertEqual(os.listdir(state), ["cpu.json"])

    def test_nvidia_gpus_are_read(self):
        if not hasattr(lanes, "gpus"):
            self.fail("the agent reads no GPUs")
        out = "NVIDIA GeForce RTX 2080 Super with Max-Q Design, 7, 2403, 8192, 54\nNVIDIA X, [N/A], 0, 1024, [N/A]\n"
        with mock.patch.object(lanes, "run", return_value=out), \
                mock.patch.object(lanes.Path, "glob", return_value=iter([])):
            found = lanes.gpus()
        self.assertEqual(found[0], {"name": "RTX 2080 Super with Max-Q Design", "busy": 7.0, "memUsedGiB": 2.3,
                                    "memGiB": 8.0, "temp": 54.0})
        self.assertEqual((found[1]["busy"], found[1]["temp"]), (None, None))


class QueueIntegration(unittest.TestCase):
    def need(self, name):
        if not hasattr(lanes, name):
            self.fail(f"lanes lacks {name}")
        return getattr(lanes, name)

    def test_read_env_file_parses_quotes_comments_and_export(self):
        read_env_file = self.need("read_env_file")
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "wake.env"
            p.write_text("# comment\nexport CI_WAKE_URL='wss://q.example.com/listen'\nCI_WAKE_TOKEN=\"tok-123\"\nBADLINE\n")
            parsed = read_env_file(p)
        self.assertEqual(parsed, {"CI_WAKE_URL": "wss://q.example.com/listen", "CI_WAKE_TOKEN": "tok-123"})

    def test_normalize_queue_url_handles_ws_and_listen_suffix(self):
        normalize_queue_url = self.need("normalize_queue_url")
        self.assertEqual(normalize_queue_url("wss://q.example.com/listen"), "https://q.example.com")
        self.assertEqual(normalize_queue_url("ws://localhost:8787/listen/"), "http://localhost:8787")
        self.assertEqual(normalize_queue_url("https://q.example.com/api/"), "https://q.example.com/api")
        self.assertEqual(normalize_queue_url("ftp://evil.example"), "")

    def test_format_queue_snapshot_counts_states_and_builds_urls(self):
        format_queue_snapshot = self.need("format_queue_snapshot")
        now = 1000.0
        raw = {
            "now": 1000,
            "workers": [{"worker_id": "box-1", "lanes_json": '["fast","vm"]', "free_cpus": 12, "max_cpus": 16, "online": True}],
            "queued": [{"job_id": 11, "repo": "o/r", "run_id": 22, "job_name": "e2e", "state": "QUEUED",
                        "queued_at": 950, "is_release": 1, "wait_reason": "busy"}],
            "running": [{"job_id": 12, "repo": "o/r", "run_id": 22, "job_name": "lint", "state": "RUNNING",
                         "claimed_by": "box-1", "claimed_lane": "fast", "queued_at": 990, "started_at": 992}],
            "recent": [{"job_id": 10, "repo": "o/r", "run_id": 21, "job_name": "ok", "state": "DONE"}],
        }
        snap = format_queue_snapshot(raw, None, now)
        self.assertTrue(snap["ok"])
        self.assertEqual(snap["workers"][0]["lanes"], ["fast", "vm"])
        self.assertEqual(snap["queued"][0]["waited_s"], 50)
        self.assertTrue(snap["queued"][0]["is_release"])
        self.assertEqual(snap["queued"][0]["url"], "https://github.com/o/r/actions/runs/22/job/11")
        self.assertEqual(snap["counts"]["QUEUED"], 1)
        self.assertEqual(snap["counts"]["RUNNING"], 1)
        self.assertEqual(snap["counts"]["DONE"], 1)

    def test_queue_client_keeps_last_good_on_error(self):
        QueueClient = self.need("QueueClient")
        client = QueueClient({"url": "https://q.example.com"})
        good = {"now": 100, "workers": [], "queued": [], "running": [], "recent": []}
        with mock.patch.object(client, "_get_json", side_effect=[lanes.DEFAULT_STATE_MACHINE, good]):
            first = client.fetch(100.0)
        self.assertTrue(first["ok"])
        with mock.patch.object(client, "_get_json", side_effect=OSError("down")):
            second = client.fetch(105.0)
        self.assertFalse(second["ok"])
        self.assertIn("OSError", second["error"])
        self.assertEqual(second["updated"], 100)


class PullRequestsAndMedia(unittest.TestCase):
    def need(self, name):
        if not hasattr(lanes, name):
            self.fail(f"lanes lacks {name}")
        return getattr(lanes, name)

    def test_media_allowlist_rewrites_blob_and_blocks_ssrf(self):
        is_allowed_media_url = self.need("is_allowed_media_url")
        owners = ["AcmeOrg", "alice"]
        self.assertEqual(
            is_allowed_media_url("https://github.com/acmeorg/app/blob/main/proof/demo.mp4?raw=true", owners),
            "https://raw.githubusercontent.com/acmeorg/app/main/proof/demo.mp4",
        )
        self.assertEqual(
            is_allowed_media_url("https://github.com/alice/app/raw/feat/x/img.png", owners),
            "https://raw.githubusercontent.com/alice/app/feat/x/img.png",
        )
        self.assertEqual(
            is_allowed_media_url("https://raw.githubusercontent.com/alice/app/main/a.jpg", owners),
            "https://raw.githubusercontent.com/alice/app/main/a.jpg",
        )
        self.assertEqual(
            is_allowed_media_url("https://github.com/user-attachments/assets/489a4912-b184-4817-a6ba-1ca8603b167d", owners),
            "https://github.com/user-attachments/assets/489a4912-b184-4817-a6ba-1ca8603b167d",
        )
        # Blocked cases: unconfigured owner, non-https, internal IP, traversal, userinfo, non-443 port
        self.assertIsNone(is_allowed_media_url("https://github.com/other/app/raw/main/a.mp4", owners))
        self.assertIsNone(is_allowed_media_url("http://github.com/alice/app/raw/main/a.mp4", owners))
        self.assertIsNone(is_allowed_media_url("https://169.254.169.254/latest/meta-data/", owners))
        self.assertIsNone(is_allowed_media_url("https://github.com/alice/app/raw/main/../secret", owners))
        self.assertIsNone(is_allowed_media_url("https://user@github.com/alice/app/raw/main/a.mp4", owners))
        self.assertIsNone(is_allowed_media_url("https://github.com:8443/alice/app/raw/main/a.mp4", owners))

    def test_redirect_host_allowlist_and_content_type_sanitizer(self):
        is_allowed_redirect_host = self.need("is_allowed_redirect_host")
        sanitize_media_content_type = self.need("sanitize_media_content_type")
        self.assertTrue(is_allowed_redirect_host("github-production-user-asset-6210df.s3.amazonaws.com"))
        self.assertTrue(is_allowed_redirect_host("objects.githubusercontent.com"))
        self.assertFalse(is_allowed_redirect_host("127.0.0.1"))
        self.assertFalse(is_allowed_redirect_host("evil.example.com"))
        self.assertEqual(sanitize_media_content_type("video/mp4; charset=binary"), "video/mp4")
        self.assertEqual(sanitize_media_content_type("text/html; charset=utf-8"), "application/octet-stream")
        self.assertEqual(sanitize_media_content_type("image/svg+xml"), "application/octet-stream")

    def test_extract_pr_summary_reads_structured_headings(self):
        extract_pr_summary = self.need("extract_pr_summary")
        body = "## Why\nSafari lost focus.\n\n## What changed\n- Keeps focus on autocomplete\n- Adds unit tests\n"
        summary, why = extract_pr_summary(body)
        self.assertIn("Keeps focus on autocomplete", summary)
        self.assertEqual(why, "Safari lost focus.")

    def test_summary_keeps_the_underscore_in_a_name(self):
        self.assertEqual(lanes.extract_pr_summary("## Summary\n- Rename `user_id` to _exactly_ `account_id` in __all__ files\n")[0],
                         "Rename user_id to exactly account_id in all files")

    def test_summary_joins_a_sentence_wrapped_over_lines(self):
        for body, summary in (
                ("## Summary\nKeeps the focus on the\nsuggestion list.\n\nAlso\nfaster.\n\nMore.\n", "Keeps the focus on the suggestion list. · Also faster."),
                ("## Summary\n- Keeps the focus on\n  the list\n- Adds tests\n1. More\n", "Keeps the focus on the list · Adds tests"),
                ("## Summary\n| a | b |\n|---|---|\n| 1 | 2 |\nAfter\n---\n> quoted\n> twice\n", "After · > quoted"),
                ("Keeps the focus\non the\nlist.\n", "Keeps the focus on the list.")):
            with self.subTest(body):
                self.assertEqual(lanes.extract_pr_summary(body)[0], summary)

    def test_extract_pr_media_finds_videos_images_and_attachments(self):
        extract_pr_media = self.need("extract_pr_media")
        body = (
            "Proof:\n"
            "https://github.com/user-attachments/assets/489a4912-b184-4817-a6ba-1ca8603b167d\n"
            "![Before/After](https://github.com/alice/app/blob/main/proof/before-after.jpg?raw=true)\n"
            "![Blocked](https://evil.example/a.png)\n"
        )
        comments = [{"body": '<video src="https://github.com/alice/app/raw/main/clip.mp4"></video>'}]
        items = extract_pr_media(body, comments, ["alice"], probe_kind=lambda u: "video")
        self.assertEqual(len(items), 3)
        self.assertEqual([i["kind"] for i in items], ["video", "video", "image"])
        self.assertTrue(all(i["src"].startswith("/media?url=") for i in items))

    def test_a_long_description_is_read_once(self):
        for mark in ("<!--", "[", "![", "[a](", "![a](https://", "<", "<img ", "<video ", "_", "a\n"):
            body = "a" + mark * (65000 // len(mark))
            with self.subTest(mark):
                started = time.process_time()
                lanes.extract_pr_summary(body)
                lanes.extract_pr_media(body, [], ["alice"])
                self.assertLess(time.process_time() - started, 1)

    def test_summarize_ci_checks_counts_and_prioritizes_failures(self):
        summarize_ci_checks = self.need("summarize_ci_checks")
        rollup = {
            "state": "FAILURE",
            "contexts": {"nodes": [
                {"__typename": "CheckRun", "name": "lint", "status": "COMPLETED", "conclusion": "SUCCESS", "detailsUrl": "https://x/1"},
                {"__typename": "CheckRun", "name": "e2e", "status": "COMPLETED", "conclusion": "FAILURE", "detailsUrl": "https://x/2"},
                {"__typename": "CheckRun", "name": "build", "status": "IN_PROGRESS", "conclusion": None, "detailsUrl": "https://x/3"},
                {"__typename": "StatusContext", "context": "deploy", "state": "PENDING", "targetUrl": "https://x/4"},
            ]},
        }
        ci = summarize_ci_checks(rollup)
        self.assertEqual((ci["state"], ci["passed"], ci["failed"], ci["running"], ci["pending"], ci["total"]),
                         ("failing", 1, 1, 1, 1, 4))
        self.assertEqual([c["name"] for c in ci["checks"]], ["e2e", "build", "deploy", "lint"])

    def test_merge_ready_requires_passing_ci_and_no_pending_review(self):
        PullRequestPoller = self.need("PullRequestPoller")
        poller = PullRequestPoller({"owners": ["alice"], "token_command": ""})
        base = {
            "number": 7, "title": "Fix", "url": "https://github.com/alice/app/pull/7",
            "isDraft": False, "headRefName": "fix/x", "baseRefName": "main",
            "createdAt": "2026-11-25T10:00:00Z", "updatedAt": "2026-11-25T11:00:00Z",
            "additions": 10, "deletions": 2, "changedFiles": 1, "mergeable": "MERGEABLE",
            "body": "ok", "author": {"login": "alice"}, "repository": {"nameWithOwner": "alice/app"},
            "files": {"nodes": []}, "comments": {"nodes": []},
            "commits": {"nodes": [{"commit": {"statusCheckRollup": {"state": "SUCCESS", "contexts": {"nodes": [
                {"__typename": "CheckRun", "name": "ci", "status": "COMPLETED", "conclusion": "SUCCESS", "detailsUrl": None}
            ]}}}}]},
        }
        self.assertTrue(poller.normalize_pr({**base, "reviewDecision": "APPROVED"})["merge_ready"])
        self.assertTrue(poller.normalize_pr({**base, "reviewDecision": ""})["merge_ready"])
        self.assertFalse(poller.normalize_pr({**base, "reviewDecision": "REVIEW_REQUIRED"})["merge_ready"])
        self.assertFalse(poller.normalize_pr({**base, "reviewDecision": "CHANGES_REQUESTED"})["merge_ready"])
        self.assertFalse(poller.normalize_pr({**base, "reviewDecision": "APPROVED", "isDraft": True})["merge_ready"])

    def test_query_owner_paginates_in_bounded_batches(self):
        PullRequestPoller = self.need("PullRequestPoller")
        poller = PullRequestPoller({"owners": ["alice"], "page_size": 10, "token_command": ""})
        calls = []

        def fake_page(owner, limit, token, after=None):
            calls.append((owner, limit, after))
            if after is None:
                return [{"number": i, "repository": {"nameWithOwner": "alice/a"}} for i in range(10)], "cursor-1"
            return [{"number": 10 + i, "repository": {"nameWithOwner": "alice/a"}} for i in range(5)], None

        with mock.patch.object(poller, "_query_owner_page", side_effect=fake_page):
            nodes = poller._query_owner("alice", 15, "tok")
        self.assertEqual(len(nodes), 15)
        self.assertEqual(calls, [("alice", 10, None), ("alice", 5, "cursor-1")])

    def test_github_answers_travel_packed(self):
        poller = lanes.PullRequestPoller({"owners": ["alice"], "token_command": ""})
        node = {"number": 1, "body": "é" * 50, "repository": {"nameWithOwner": "alice/a"}}
        said = json.dumps({"data": {"search": {"nodes": [node], "pageInfo": {"hasNextPage": True, "endCursor": "c"}}}}).encode()
        for packed in (True, False):
            asked = []

            def github(req, timeout=20):
                asked.append(req.get_header("Accept-encoding"))
                reply = io.BytesIO(gzip.compress(said) if packed else said)
                reply.headers = {"Content-Encoding": "gzip"} if packed else {}
                return reply
            with mock.patch.object(lanes.urllib.request, "urlopen", side_effect=github):
                self.assertEqual(poller._query_owner_page("alice", 10, "tok"), ([node], "c"))
            self.assertEqual(asked, ["gzip"])

    def test_exclude_repos_filters_matching_patterns(self):
        PullRequestPoller = self.need("PullRequestPoller")
        poller = PullRequestPoller({"owners": ["alice"], "exclude_repos": ["*/bench-*", "scratch-*"], "token_command": ""})
        self.assertTrue(poller._is_excluded_repo("alice/bench-foo"))
        self.assertTrue(poller._is_excluded_repo("alice/scratch-1"))
        self.assertFalse(poller._is_excluded_repo("alice/real-app"))

    def test_media_proxy_strips_auth_on_s3_redirect_and_streams_range(self):
        PullRequestPoller = self.need("PullRequestPoller")
        poller = PullRequestPoller({"owners": ["alice"], "token_command": ""})
        poller._token = "secret-gh-token"
        poller._token_at = time.time()
        seen_headers = []

        class FakeResp:
            status = 206
            headers = {"Content-Type": "video/mp4", "Content-Range": "bytes 0-3/10", "Content-Length": "4"}
            def __init__(self):
                self._data = [b"MP4!", b""]
            def read(self, n=-1):
                return self._data.pop(0) if self._data else b""
            def close(self):
                pass

        def fake_open(req, timeout=15):
            seen_headers.append((req.full_url, dict(req.header_items())))
            if "github.com" in req.full_url:
                raise urllib.error.HTTPError(
                    req.full_url, 302, "Found",
                    {"Location": "https://github-production-user-asset-6210df.s3.amazonaws.com/signed-item"},
                    None,
                )
            return FakeResp()

        with mock.patch.object(lanes._NO_REDIRECT_OPENER, "open", side_effect=fake_open):
            status, hdrs, stream = poller.open_media_upstream(
                "https://github.com/user-attachments/assets/489a4912-b184-4817-a6ba-1ca8603b167d",
                range_header="bytes=0-3",
            )
        self.assertEqual(status, 206)
        self.assertEqual(stream.read(), b"MP4!")
        self.assertIn("Authorization", seen_headers[0][1])
        self.assertNotIn("Authorization", seen_headers[1][1])
        self.assertEqual(seen_headers[1][1].get("Range"), "bytes=0-3")

    def pr(self, number, body="ok", **more):
        return {"number": number, "title": f"PR {number}", "body": body, "repository": {"nameWithOwner": "alice/app"}, **more}

    def poll(self, poller, *said, at=None):
        """One pass of the poller with these answers from GitHub, one per page, and what the hub then serves."""
        poller._token, poller._token_at = "tok", time.time() + 86400
        answers = [io.BytesIO(json.dumps(s).encode()) if isinstance(s, dict) else s for s in said]
        for answer in answers:
            answer.headers = {}
        with mock.patch.object(lanes.urllib.request, "urlopen", side_effect=answers), mock.patch("sys.stderr"), \
                mock.patch.object(lanes.time, "time", return_value=at or time.time()):
            poller.refresh()
        return json.loads(poller.body)

    def answer(self, *nodes, **more):
        return {"data": {"search": {"nodes": nodes, "pageInfo": {}}}, **more}

    def test_an_error_in_place_of_the_list_keeps_the_last_one(self):
        limited = [{"type": "RATE_LIMITED", "message": "API rate limit exceeded. Please include the request ID 77."}]
        for said in ({"errors": limited}, {"data": None, "errors": limited}, {"data": {"search": None}, "errors": limited},
                     {"message": "API rate limit exceeded. Please wait."}, self.answer(None, None, errors=limited)):
            with self.subTest(said):
                poller = lanes.PullRequestPoller({"owners": ["alice"], "token_command": ""})
                self.assertEqual(self.poll(poller, said)["error"], "alice: API rate limit exceeded")
                self.assertEqual(self.poll(poller, self.answer(self.pr(1), self.pr(2)))["total"], 2)
                self.assertEqual(self.poll(poller, said)["total"], 2)

    def test_an_error_about_one_pr_keeps_the_others(self):
        poller = lanes.PullRequestPoller({"owners": ["alice"], "token_command": ""})
        blocked = [{"type": "FORBIDDEN", "path": ["search", "nodes", 0], "message": "Resource protected by organization SAML enforcement."}]
        body = self.poll(poller, self.answer(None, self.pr(2), self.pr(3), errors=blocked))
        self.assertEqual(([pr["number"] for pr in body["prs"]], body["ok"], body["error"]),
                         ([3, 2], False, "alice: some left out: Resource protected by organization SAML enforcement."))
        self.assertEqual(self.poll(poller, self.answer(None, errors=blocked))["total"], 0)

    def test_a_limit_on_the_second_page_keeps_the_last_list(self):
        limited = [{"type": "RATE_LIMITED", "message": "API rate limit exceeded."}]
        poller = lanes.PullRequestPoller({"owners": ["alice"], "token_command": ""})
        first = self.answer(self.pr(1))
        first["data"]["search"]["pageInfo"] = {"hasNextPage": True, "endCursor": "c"}
        self.assertEqual(self.poll(poller, first, self.answer(self.pr(2)), at=1000)["total"], 2)
        for said in (self.answer(None, None, errors=limited), {"errors": limited}):
            body = self.poll(poller, first, said, at=2000)
            self.assertEqual((body["total"], body["error"], body["updated"]), (2, "alice: API rate limit exceeded.", 1000))

    def test_a_failed_poll_says_so_and_how_old_the_list_is(self):
        def state(body):
            self.assertEqual((poller.summary["updated"], poller.summary["error"]), (body["updated"], body["error"]))
            return body["total"], body["ok"], body["error"], body["updated"]
        poller = lanes.PullRequestPoller({"owners": ["alice", "bob"], "token_command": ""})
        self.assertEqual(state(json.loads(poller.body)), (0, True, None, 0))
        alice, bob = self.answer(self.pr(1)), self.answer(self.pr(2, repository={"nameWithOwner": "bob/app"}))
        down = lambda: urllib.error.HTTPError("https://x", 502, "Bad Gateway", {}, None)
        self.assertEqual(state(self.poll(poller, down(), down(), at=500)), (0, False, "alice: HTTP 502; bob: HTTP 502", 0))
        self.assertEqual(state(self.poll(poller, alice, bob, at=1000)), (2, True, None, 1000))
        self.assertEqual(state(self.poll(poller, alice, down(), at=2000)), (2, False, "bob: HTTP 502", 1000))
        self.assertEqual(state(self.poll(poller, down(), OSError(), at=3000)), (2, False, "alice: HTTP 502; bob: OSError", 1000))
        self.assertEqual(state(self.poll(poller, alice, bob, at=4000)), (2, True, None, 4000))

    def test_max_prs_goes_up_to_200(self):
        for asked, fetched in ((None, 120), (10, 40), (200, 200), (900, 200)):
            poller = lanes.PullRequestPoller({"owners": ["alice"], "max_prs": asked, "token_command": ""})
            poller._token, poller._token_at = "tok", time.time()
            with mock.patch.object(poller, "_query_owner", return_value=[]) as query:
                poller.refresh()
            self.assertEqual(query.call_args.args[1], fetched)

    def test_a_malformed_link_is_skipped(self):
        poller = lanes.PullRequestPoller({"owners": ["alice"], "token_command": ""})
        for link in ("https://[your-domain]/logo.png", "https://github.com:port/a/b.png", "https://github.com:99999/a/b.png"):
            with self.subTest(link):
                said = f"{link} ![logo]({link}) [logo]({link}) <img src='{link}'> https://github.com/alice/app/raw/main/ok.png"
                prs = self.poll(poller, self.answer(self.pr(1), self.pr(2, said), self.pr(3, comments={"nodes": [{"body": said}]})))["prs"]
                self.assertEqual([(pr["number"], [m["label"] for m in pr["media"]]) for pr in prs], [(3, ["ok"]), (2, ["ok"]), (1, [])])

    def test_a_pr_that_cannot_be_read_does_not_drop_the_others(self):
        poller = lanes.PullRequestPoller({"owners": ["alice"], "token_command": ""})
        for odd in ({"commits": {"nodes": [{"commit": 5}]}}, {"comments": 5}):
            with self.subTest(odd):
                body = self.poll(poller, self.answer(self.pr(1), self.pr(2, **odd), self.pr(3)))
                self.assertEqual(([pr["number"] for pr in body["prs"]], body["error"]), ([3, 1], "alice/app#2: AttributeError"))

    def test_github_is_asked_rarely_until_a_page_asks_for_the_list(self):
        poller = lanes.PullRequestPoller({"owners": ["alice"], "token_command": ""})
        poller.refresh_s, polls = 0.01, threading.Semaphore(0)
        poller.refresh = polls.release
        with mock.patch.object(lanes, "PR_QUIET_S", 60):
            threading.Thread(target=poller.loop, daemon=True).start()
            self.assertTrue(polls.acquire(timeout=5))
            self.assertFalse(polls.acquire(timeout=0.1), "it asked again with nobody looking")
            self.assertEqual(poller.listed(), poller.body)
            for _ in range(3):
                self.assertTrue(polls.acquire(timeout=5), "a page shows the list, and it still waited")
            poller.refresh = mock.Mock(side_effect=SystemExit)      # ends the thread

    def test_bots_are_the_authors_github_calls_bots(self):
        self.assertIn("author { __typename login }", lanes.PR_GRAPHQL_QUERY)
        poller = lanes.PullRequestPoller({"owners": ["alice"], "token_command": ""})
        authors = ({"__typename": "Bot", "login": "dependabot"}, {"__typename": "Bot", "login": "some-app"}, {"__typename": "User", "login": "alice"}, None)
        self.assertEqual([poller.normalize_pr(self.pr(1, author=a))["is_bot"] for a in authors], [True, True, False, False])

    def poller_with(self, links, open_media):
        body = "\n".join(f"https://github.com/user-attachments/assets/{link}" for link in links)
        poller = lanes.PullRequestPoller({"owners": ["alice"], "token_command": ""})
        poller._token, poller._token_at = "tok", time.time()
        poller._query_owner = lambda *a: [{"number": 1, "body": body, "repository": {"nameWithOwner": "alice/app"}}]
        poller.open_media_upstream = open_media
        return poller

    def test_new_attachments_are_looked_up_together(self):
        together = threading.Barrier(4)

        def open_media(url, range_header=None, head=False):
            together.wait(2)            # one at a time, the first never gets past here
            return 206, {"Content-Type": "image/png" if "still" in url else "video/mp4"}, None
        poller = self.poller_with([f"still-{i}-abcdef" for i in range(2)] + [f"moving-{i}-abcdef" for i in range(2)], open_media)
        with mock.patch("sys.stderr"):
            poller.refresh()
        pr, = json.loads(poller.body)["prs"]
        self.assertEqual([m["kind"] for m in pr["media"]], ["video", "video", "image", "image"])

    def test_a_refused_attachment_is_not_asked_about_every_pass(self):
        asked = []

        def open_media(url, range_header=None, head=False):
            asked.append(url)
            return next(code for word, code in said.items() if word in url), {"Content-Type": "text/plain"}, None
        said = {"gone": 404, "hiccup": 502, "too-many": 429}
        poller = self.poller_with(["gone-abcdef", "hiccup-abcdef", "too-many-abcdef"], open_media)
        for _ in range(3):
            poller.refresh()
        self.assertEqual(sum("gone" in url for url in asked), 1)
        for passing in ("hiccup", "too-many"):                                  # GitHub's own trouble, a rate limit: retried
            self.assertGreaterEqual(sum(passing in url for url in asked), 3)
        now = time.time()
        with mock.patch.object(lanes.time, "time", return_value=now + 3600):
            poller._token_at = now + 3600
            poller.refresh()
        self.assertEqual(sum("gone" in url for url in asked), 2)

    def test_an_image_stays_an_image_when_github_does_not_answer(self):
        link = "https://github.com/user-attachments/assets/shot-abcdef"
        for body in (f"![Shot]({link})", f'<img alt="Shot" src="{link}">'):
            for status in (404, 429, 502):
                with self.subTest(body=body, status=status):
                    poller = self.poller_with([], lambda *a, **k: (status, {}, None))
                    poller._query_owner = lambda *a: [self.pr(1, body)]
                    poller.refresh()
                    pr, = json.loads(poller.body)["prs"]
                    self.assertEqual([(m["kind"], m["label"]) for m in pr["media"]], [("image", "Shot")])

    def test_an_attachment_is_asked_about_again_after_a_rate_limit(self):
        answers = [(429, {}, None), (401, {}, None), (206, {"Content-Type": "image/png"}, None)]
        poller = self.poller_with(["shot-abcdef"], lambda *a, **k: answers.pop(0) if len(answers) > 1 else answers[0])
        for _ in range(3):
            poller.refresh()
        pr, = json.loads(poller.body)["prs"]
        self.assertEqual([m["kind"] for m in pr["media"]], ["image"])

    def test_media_serves_only_proof_of_listed_pull_requests(self):
        shot, clip = "https://github.com/user-attachments/assets/shot-abcdef", "https://github.com/alice/app/blob/main/clip.mp4"
        types = {"shot-abcdef": "image/png", "clip.mp4": "application/octet-stream", "page.png": "text/plain; charset=utf-8", "draw.png": "image/svg+xml"}
        opened = []

        def upstream(req, timeout=15):
            opened.append(mock.Mock(status=200, headers={"Content-Type": types[req.full_url.rsplit("/", 1)[1]]}))
            return opened[-1]
        poller = lanes.PullRequestPoller({"owners": ["alice"], "token_command": ""})
        raw = "https://raw.githubusercontent.com/alice/app/main"
        with mock.patch.object(lanes._NO_REDIRECT_OPENER, "open", side_effect=upstream):
            self.assertEqual(poller.serve_media(shot)[0], 403)                          # nothing is listed yet
            body = self.poll(poller, self.answer(self.pr(1, f"![shot]({shot}) {clip} {raw}/page.png {raw}/draw.png")))
            for link, status in ((shot, 200), (clip, 200), (f"{raw}/clip.mp4", 200), (f"{raw}/page.png", 403), (f"{raw}/draw.png", 403)):
                self.assertEqual(poller.serve_media(link)[0], status, link)
            for item in body["prs"][0]["media"][:2]:
                link = urllib.parse.parse_qs(urllib.parse.urlsplit(item["src"]).query)["url"][0]
                self.assertEqual(poller.serve_media(link)[0], 200, link)
            opened.clear()
            for link in (f"{raw}/other.png", f"{raw}/clip.mp4/x.png", shot + "x", "https://example.com/a.png", ""):
                self.assertEqual(poller.serve_media(link)[0], 403, link)
            self.assertEqual(opened, [])
            self.poll(poller, urllib.error.HTTPError("https://x", 502, "Bad Gateway", {}, None))
            self.assertEqual(poller.serve_media(shot)[0], 200)                          # the last list still shows
            self.poll(poller, self.answer())
            self.assertEqual(poller.serve_media(shot)[0], 403)

    def test_the_agent_does_not_load_a_thread_pool(self):
        """The agent starts every 5 seconds on every machine, and concurrent.futures brings in logging."""
        code = "import runpy, sys; runpy.run_path(sys.argv[1]); print('logging' in sys.modules)"
        out = subprocess.run([sys.executable, "-c", code, str(ROOT / "server" / "lanes")], capture_output=True, text=True, timeout=30)
        self.assertEqual(out.stdout.strip(), "False", out.stderr)

    def test_server_serves_prs_and_media_with_sandbox_headers(self):
        self.need("PullRequestPoller")
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]

        class FakeStream:
            def __init__(self):
                self.done = False
            def read(self, n=-1):
                if self.done:
                    return b""
                self.done = True
                return b"<html>not-trusted</html>"
            def close(self):
                pass

        def fake_media(query, rng, head):
            return 200, {"Content-Type": "text/html", "Content-Length": "24"}, FakeStream()

        threading.Thread(
            target=lanes.serve,
            args=(lambda: b'{"ok": 1}', "127.0.0.1", port),
            kwargs={"prs_source": lambda: b'{"configured": true, "prs": []}', "media_handler": fake_media},
            daemon=True,
        ).start()
        with mock.patch("sys.stdout"):
            for _ in range(50):
                try:
                    socket.create_connection(("127.0.0.1", port), 0.1).close()
                    break
                except OSError:
                    time.sleep(0.05)

        prs_res = json.loads(urllib.request.urlopen(f"http://127.0.0.1:{port}/prs.json").read())
        self.assertTrue(prs_res["configured"])
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/media?url=https://x") as resp:
            self.assertEqual(resp.headers.get("Content-Type"), "application/octet-stream")
            self.assertEqual(resp.headers.get("Content-Security-Policy"), "sandbox")
            self.assertEqual(resp.read(), b"<html>not-trusted</html>")


@unittest.skipUnless(shutil.which("node") or os.environ.get("CI"), "needs node")       # CI must have it
class JobsAtOnceChart(unittest.TestCase):
    """The page redraws every 5 seconds, so the 6-hour chart must not ask every job about every minute."""

    def test_it_counts_like_a_look_every_minute_and_reads_each_job_once(self):
        script = (ROOT / "server" / "lanes.html").read_text()
        found = re.search(r"^  function atOnce\(.*?^  }$", script, re.S | re.M)
        self.assertIsNotNone(found, "the chart has no atOnce()")
        out = subprocess.run(["node", "-e", found[0] + """
            const machines = ['a', 'b', 'c'], t0 = 1767225600.437, columns = 36, jobs = [];
            let reads = 0, seed = 7;
            const rnd = () => (seed = (seed * 16807) % 2147483647) / 2147483647;
            for (let i = 0; i < 2000; i++) {
              const s = Math.floor(t0 - 900 + rnd() * 23400) + (i % 5 ? 0 : 0.437), e = s + Math.floor(rnd() * 1500);
              const machine = ['a', 'b', 'c', 'gone'][i % 4];
              jobs.push({ machine, e, get s() { reads += 1; return s; } });
            }
            const got = atOnce(machines, jobs, t0, columns), looked = reads;
            const want = Array.from({ length: columns }, (_, b) => machines.map((m) => {
              let per = 0;
              for (let t = t0 + b * 600; t < t0 + b * 600 + 600; t += 60) per += jobs.filter((j) => j.machine === m && j.s <= t && j.e > t).length / 10;
              return per;
            }));
            console.log(JSON.stringify({ same: JSON.stringify(got) === JSON.stringify(want), looked, busy: Math.max(...got.flat()) }));
            """], capture_output=True, text=True, timeout=30)
        said = json.loads(out.stdout or "{}")
        self.assertTrue(said.get("same"), out.stderr)
        self.assertGreater(said["busy"], 5)
        self.assertEqual(said["looked"], 2000)


if __name__ == "__main__":
    unittest.main()

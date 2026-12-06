import datetime
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from kandalf import remind, tiles
from kandalf.store import Store

D = datetime.datetime


class Remind(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)
        self.calls, self.logged, self.ctx = [], [], {}
        self.ok = True

    def board(self, build="", plan="", cfg=None):
        (self.dir / "build.md").write_text("# Build\n\n## To do\n\n" + build + "\n## Done\n\n" + "", encoding="utf-8")
        (self.dir / "plan.md").write_text("# Plan\n\n## Ideas\n\n" + plan, encoding="utf-8")
        (self.dir / "board.json").write_text(json.dumps({"name": "DinkedIn", **(cfg or {})}), encoding="utf-8")
        return Store(self.dir)

    def go(self, store, now, ctx=None):
        def fake(title, body):
            self.calls.append((title, body))
            return self.ok
        return remind.turn(store, self.ctx if ctx is None else ctx, now, notify=fake, log=self.logged.append)

    def test_nothing_is_reminded_before_nine(self):
        st = self.board("- [ ] PLN-1 **Pay.**\n  Due: 2026-12-05\n")
        self.go(st, D(2026, 12, 5, 8, 59))
        self.assertEqual(self.calls, [])

    def test_a_tile_due_today_is_reminded_once_at_nine(self):
        st = self.board("- [ ] PLN-1 **Pay.**\n  Due: 2026-12-05\n")
        self.go(st, D(2026, 12, 5, 9, 0))
        self.go(st, D(2026, 12, 5, 9, 5))
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.calls[0][0], "kandalf · DinkedIn")

    def test_the_boards_are_looked_at_once_a_minute(self):
        st = self.board("- [ ] PLN-1 **Pay.**\n  Due: 2026-12-05\n")
        self.go(st, D(2026, 12, 5, 9, 0, 0))
        (self.dir / "build.md").write_text("# Build\n\n## To do\n\n- [ ] PLN-2 **Late.**\n  Due: 2026-12-05\n", encoding="utf-8")
        self.go(st, D(2026, 12, 5, 9, 0, 30))
        self.assertEqual(len(self.calls), 1)
        self.go(st, D(2026, 12, 5, 9, 1, 0))
        self.assertEqual(len(self.calls), 2)

    def test_tiles_due_the_same_day_go_out_as_one_notification(self):
        st = self.board("- [ ] PLN-1 **Pay.**\n  Due: 2026-12-05\n- [ ] PLN-2 **Renew.**\n  Due: 2026-12-05\n")
        self.go(st, D(2026, 12, 5, 9, 0))
        self.assertEqual(len(self.calls), 1)
        self.assertIn("PLN-1", self.calls[0][1])
        self.assertIn("PLN-2", self.calls[0][1])
        self.assertTrue(self.calls[0][1].startswith("2 due:"))

    def test_an_overdue_tile_is_reminded_again_the_next_day(self):
        st = self.board("- [ ] PLN-1 **Pay.**\n  Due: 2026-12-04\n")
        self.go(st, D(2026, 12, 4, 9, 0))
        self.go(st, D(2026, 12, 5, 9, 0))
        self.assertEqual(len(self.calls), 2)
        self.assertIn("overdue, Dec 4", self.calls[1][1])
        self.assertNotIn("overdue", self.calls[0][1])

    def test_a_tile_not_yet_due_is_left_alone(self):
        st = self.board("- [ ] PLN-1 **Pay.**\n  Due: 2026-12-06\n")
        self.go(st, D(2026, 12, 5, 9, 0))
        self.assertEqual(self.calls, [])

    def test_a_tile_in_done_or_archived_is_not_reminded(self):
        st = self.board("", "")
        (self.dir / "build.md").write_text(
            "# Build\n\n## To do\n\n## Done\n\n- [x] PLN-1 **Paid.**\n  Due: 2026-12-01\n", encoding="utf-8")
        (self.dir / tiles.ARCHIVE_LOG).parent.mkdir(parents=True, exist_ok=True)
        (self.dir / tiles.ARCHIVE_LOG).write_text("# Archive\n\n- [x] PLN-2 **Old.**\n  Due: 2026-12-01\n", encoding="utf-8")
        self.go(st, D(2026, 12, 5, 9, 0))
        self.assertEqual(self.calls, [])

    def test_a_tile_on_the_plan_board_is_reminded_after_the_build_boards(self):
        st = self.board("- [ ] PLN-1 **Pay.**\n  Due: 2026-12-05\n", "- [ ] PLN-2 **Idea.**\n  Due: 2026-12-05\n")
        self.go(st, D(2026, 12, 5, 9, 0))
        body = self.calls[0][1]
        self.assertLess(body.index("PLN-1"), body.index("PLN-2"))

    def test_a_restart_the_same_day_does_not_remind_again(self):
        st = self.board("- [ ] PLN-1 **Pay.**\n  Due: 2026-12-05\n")
        self.go(st, D(2026, 12, 5, 9, 0))
        self.go(st, D(2026, 12, 5, 9, 30), ctx={})
        self.assertEqual(len(self.calls), 1)

    def test_a_state_file_that_cannot_be_written_does_not_repeat_the_reminder(self):
        st = self.board("- [ ] PLN-1 **Pay.**\n  Due: 2026-12-05\n")
        with mock.patch.object(remind, "_save", side_effect=OSError("read-only")):
            self.go(st, D(2026, 12, 5, 9, 0))
            self.go(st, D(2026, 12, 5, 9, 1))
            self.go(st, D(2026, 12, 5, 9, 5))
        self.assertEqual(len(self.calls), 1)

    def test_a_state_file_that_cannot_be_written_is_logged_once_per_error(self):
        st = self.board("- [ ] PLN-1 **Pay.**\n  Due: 2026-12-05\n")
        with mock.patch.object(remind, "_save", side_effect=OSError("read-only")):
            for minute in (0, 1, 2):
                self.go(st, D(2026, 12, 5, 9, minute))
        self.assertEqual([m for m in self.logged if "could not be written" in m], ["the reminders' state could not be written: read-only"])
        with mock.patch.object(remind, "_save", side_effect=OSError("disk full")):
            self.go(st, D(2026, 12, 5, 9, 3))
        self.assertEqual(len([m for m in self.logged if "could not be written" in m]), 2)

    def test_a_state_file_that_can_be_written_again_logs_the_next_failure(self):
        st = self.board("- [ ] PLN-1 **Pay.**\n  Due: 2026-12-05\n  - [ ] x\n")
        with mock.patch.object(remind, "_save", side_effect=OSError("read-only")):
            self.go(st, D(2026, 12, 5, 9, 0))
        self.go(st, D(2026, 12, 5, 9, 1))
        self.board("- [ ] PLN-1 **Pay.**\n  Due: 2026-12-05\n- [ ] PLN-2 **Rent.**\n  Due: 2026-12-05\n")
        with mock.patch.object(remind, "_save", side_effect=OSError("read-only")):
            self.go(st, D(2026, 12, 5, 9, 2))
        self.assertEqual(len([m for m in self.logged if "could not be written" in m]), 2)

    def test_the_build_board_comes_first_then_the_plan_board_each_by_due_date(self):
        st = self.board("- [ ] PLN-141 **Renew.**\n  Due: 2026-12-01\n- [ ] PLN-140 **File.**\n  Due: 2026-12-05\n"
                        "- [ ] PLN-139 **Early.**\n  Due: 2026-11-30\n",
                        "- [ ] PLN-150 **Idea.**\n  Due: 2026-11-01\n")
        self.go(st, D(2026, 12, 5, 9, 0))
        body = self.calls[0][1]
        order = [body.index(k) for k in ("PLN-139", "PLN-141", "PLN-140", "PLN-150")]
        self.assertEqual(order, sorted(order))

    def test_a_tile_that_leaves_and_returns_the_same_day_is_not_reminded_twice(self):
        text = "- [ ] PLN-1 **Pay.**\n  Due: 2026-12-05\n"
        st = self.board(text)
        self.go(st, D(2026, 12, 5, 9, 0))
        st = self.board("- [ ] PLN-1 **Pay.**\n")
        self.go(st, D(2026, 12, 5, 9, 1))
        st = self.board(text)
        self.go(st, D(2026, 12, 5, 9, 2))
        self.assertEqual(len(self.calls), 1)

    def test_a_tile_told_before_today_is_forgotten_once_it_is_no_longer_due(self):
        st = self.board("- [ ] PLN-1 **Pay.**\n  Due: 2026-12-05\n")
        self.go(st, D(2026, 12, 5, 9, 0))
        st = self.board("- [ ] PLN-1 **Pay.**\n")
        self.go(st, D(2026, 12, 6, 9, 0))
        self.assertEqual(json.loads(remind.state_path(st).read_text()), {})

    def test_the_first_look_in_the_afternoon_of_the_due_day_reminds(self):
        st = self.board("- [ ] PLN-1 **Pay.**\n  Due: 2026-12-05\n")
        self.go(st, D(2026, 12, 5, 15, 0))
        self.assertEqual(len(self.calls), 1)

    def test_a_tile_without_a_key_is_reminded_by_its_title(self):
        st = self.board("- [ ] **Call the bank.**\n  Due: 2026-12-05\n")
        items = self.go(st, D(2026, 12, 5, 9, 0))
        self.assertEqual(items[0]["id"], "Call the bank")
        self.assertIn("Call the bank", self.calls[0][1])

    def test_reminders_come_with_pickup_off(self):
        st = self.board("- [ ] PLN-1 **Pay.**\n  Due: 2026-12-05\n", cfg={"pickup": False})
        self.go(st, D(2026, 12, 5, 9, 0))
        self.assertEqual(len(self.calls), 1)

    def test_an_unreadable_state_file_reads_as_empty(self):
        st = self.board("- [ ] PLN-1 **Pay.**\n  Due: 2026-12-05\n")
        remind.state_path(st).write_text("{not json", encoding="utf-8")
        self.go(st, D(2026, 12, 5, 9, 0))
        self.assertEqual(len(self.calls), 1)

    def test_the_message_names_the_store(self):
        items = [{"id": "PLN-1", "key": "PLN-1", "title": "Pay", "due": "2026-12-05"}]
        self.assertEqual(remind.message("DinkedIn", items, datetime.date(2026, 12, 5)),
                         ("kandalf · DinkedIn", "1 due: PLN-1 Pay"))

    def test_the_message_marks_an_overdue_tile(self):
        items = [{"id": "PLN-140", "key": "PLN-140", "title": "File", "due": "2026-12-05"},
                 {"id": "PLN-141", "key": "PLN-141", "title": "Renew", "due": "2026-12-01"}]
        self.assertEqual(remind.message("X", items, datetime.date(2026, 12, 5))[1],
                         "2 due: PLN-140 File; PLN-141 Renew (overdue, Dec 1)")

    def test_a_notifier_that_is_missing_is_logged_not_raised(self):
        self.ok = False
        st = self.board("- [ ] PLN-1 **Pay.**\n  Due: 2026-12-05\n")
        self.go(st, D(2026, 12, 5, 9, 0))
        self.assertTrue(any("PLN-1" in line for line in self.logged))


class Notify(unittest.TestCase):
    def test_macos_runs_osascript_with_the_text_escaped(self):
        with mock.patch.object(remind.sys, "platform", "darwin"), \
                mock.patch.object(remind.subprocess, "run", return_value=mock.Mock(returncode=0)) as run:
            self.assertTrue(remind.notify('a "t"', 'b\\c "d"'))
        argv = run.call_args[0][0]
        self.assertEqual(argv[:2], ["osascript", "-e"])
        self.assertEqual(argv[2], r'display notification "b\\c \"d\"" with title "a \"t\""')

    def test_linux_runs_notify_send_when_it_is_installed(self):
        with mock.patch.object(remind.sys, "platform", "linux"), \
                mock.patch.object(remind.shutil, "which", return_value="/usr/bin/notify-send"), \
                mock.patch.object(remind.subprocess, "run", return_value=mock.Mock(returncode=0)) as run:
            self.assertTrue(remind.notify("t", "b"))
        self.assertEqual(run.call_args[0][0], ["notify-send", "t", "b"])

    def test_linux_without_notify_send_sends_nothing(self):
        with mock.patch.object(remind.sys, "platform", "linux"), \
                mock.patch.object(remind.shutil, "which", return_value=None), \
                mock.patch.object(remind.subprocess, "run") as run:
            self.assertFalse(remind.notify("t", "b"))
        run.assert_not_called()

    def test_a_failing_command_is_false_not_raised(self):
        for err in (OSError("gone"), subprocess.TimeoutExpired("x", 10)):
            with mock.patch.object(remind.sys, "platform", "darwin"), \
                    mock.patch.object(remind.subprocess, "run", side_effect=err):
                self.assertFalse(remind.notify("t", "b"))


if __name__ == "__main__":
    unittest.main()

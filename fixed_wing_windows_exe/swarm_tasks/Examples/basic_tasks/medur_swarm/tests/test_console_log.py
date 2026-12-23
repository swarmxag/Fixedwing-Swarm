"""The swarm's console log: every print() reaches the file, the console still
gets exactly what it got before, and nothing here can take down a flight.

P1: a crash or a wrapped scrollback must not lose the flight's diagnostics.
P2: the tee must not corrupt the console or interleave lines between threads.

Run:  python3 test_console_log.py
"""

import os
import sys
import tempfile
import threading
import unittest
from io import StringIO

HERE = os.path.dirname(os.path.abspath(__file__))
os.environ.setdefault("SWARM_CMD_PORT", "12918")
os.environ.setdefault("SWARM_CTL_PORT", "12912")
os.environ.setdefault("SWARM_STATE_DIR", tempfile.mkdtemp())
sys.path.insert(0, HERE)
import stubs  # noqa: E402

stubs.install()

from medur_swarm import config, console_log  # noqa: E402


class Base(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.mkdtemp()
        self._saved = (
            config.CONSOLE_LOG_ENABLED,
            config.CONSOLE_LOG_DIR,
            config.CONSOLE_LOG_MAX_BYTES,
            config.CONSOLE_LOG_BACKUPS,
        )
        config.CONSOLE_LOG_ENABLED = True
        config.CONSOLE_LOG_DIR = self.folder
        config.CONSOLE_LOG_MAX_BYTES = 0  # no rotation unless a test asks
        config.CONSOLE_LOG_BACKUPS = 0
        self.console = StringIO()
        self.real_stdout, self.real_stderr = sys.stdout, sys.stderr
        sys.stdout, sys.stderr = self.console, self.console

    def tearDown(self):
        console_log.stop()
        sys.stdout, sys.stderr = self.real_stdout, self.real_stderr
        (
            config.CONSOLE_LOG_ENABLED,
            config.CONSOLE_LOG_DIR,
            config.CONSOLE_LOG_MAX_BYTES,
            config.CONSOLE_LOG_BACKUPS,
        ) = self._saved

    def contents(self):
        path = console_log.path()
        self.assertIsNotNone(path, "no log file was opened")
        sys.stdout.flush()
        with open(path, encoding="utf-8") as f:
            return f.read()


class ConsoleLog(Base):
    def test_print_reaches_the_file_and_the_console(self):
        console_log.start()
        print("[bot-sync] label=goal bot=0 dis=100.7m")
        text = self.contents()
        self.assertIn("[bot-sync] label=goal bot=0 dis=100.7m", text)
        self.assertIn("[bot-sync] label=goal bot=0 dis=100.7m", self.console.getvalue())

    def test_console_text_is_unchanged_byte_for_byte(self):
        """The tee must not add its timestamp to what the operator sees."""
        console_log.start()
        start = len(self.console.getvalue())
        print("plain line")
        self.assertEqual(self.console.getvalue()[start:], "plain line\n")

    def test_file_lines_are_timestamped(self):
        console_log.start()
        print("marker")
        line = [x for x in self.contents().splitlines() if "marker" in x][0]
        # "HH:MM:SS,mmm marker"
        stamp = line.split()[0]
        self.assertRegex(stamp, r"^\d\d:\d\d:\d\d[.,]\d\d\d$")

    def test_stderr_is_captured_and_marked(self):
        console_log.start()
        print("boom", file=sys.stderr)
        text = self.contents()
        self.assertIn("[stderr] boom", text)
        # The console copy carries no marker.
        self.assertIn("boom", self.console.getvalue())
        self.assertNotIn("[stderr] boom", self.console.getvalue())

    def test_partial_writes_are_joined_into_one_line(self):
        """print() emits the text and the newline separately."""
        console_log.start()
        sys.stdout.write("half ")
        sys.stdout.write("a line")
        sys.stdout.write("\n")
        lines = [x for x in self.contents().splitlines() if "half" in x]
        self.assertEqual(len(lines), 1, lines)
        self.assertTrue(lines[0].endswith("half a line"))

    def test_disabled_leaves_the_streams_alone(self):
        config.CONSOLE_LOG_ENABLED = False
        before = sys.stdout
        console_log.start()
        self.assertIs(sys.stdout, before)
        self.assertIsNone(console_log.path())

    def test_stop_restores_the_original_streams(self):
        console_log.start()
        self.assertIsNot(sys.stdout, self.console)
        console_log.stop()
        self.assertIs(sys.stdout, self.console)
        self.assertIsNone(console_log.path())

    def test_start_twice_does_not_stack_tees(self):
        console_log.start()
        first = sys.stdout
        console_log.start()
        self.assertIs(sys.stdout, first)

    def test_a_dead_console_does_not_stop_the_log(self):
        """A closed terminal (release .exe, redirected pipe) must not lose it."""
        console_log.start()
        self.console.close()
        print("after the console died")
        self.assertIn("after the console died", self.contents())

    def test_no_console_at_all(self):
        """sys.stdout is None in a windowed PyInstaller build."""
        sys.stdout = None
        console_log.start()
        print("still logged")
        self.assertIn("still logged", self.contents())

    def test_concurrent_threads_do_not_interleave_lines(self):
        console_log.start()
        done = threading.Barrier(5)

        def worker(n):
            for k in range(40):
                print(f"thread{n}-line{k:02d}-END")
            done.wait(timeout=10)

        threads = [threading.Thread(target=worker, args=(n,)) for n in range(4)]
        for t in threads:
            t.start()
        done.wait(timeout=10)
        for t in threads:
            t.join(timeout=10)

        body = [x for x in self.contents().splitlines() if "thread" in x]
        self.assertEqual(len(body), 160, f"expected 160 lines, got {len(body)}")
        for line in body:
            # One whole line per record: no fragment of another thread's line.
            self.assertEqual(line.count("-END"), 1, line)
            self.assertTrue(line.endswith("-END"), line)

    def test_rotation_caps_the_file(self):
        config.CONSOLE_LOG_MAX_BYTES = 2000
        config.CONSOLE_LOG_BACKUPS = 2
        console_log.start()
        path = console_log.path()
        for k in range(400):
            print(f"filler line {k:04d} " + "x" * 60)
        sys.stdout.flush()
        self.assertLessEqual(os.path.getsize(path), 4000)
        self.assertTrue(os.path.exists(path + ".1"), os.listdir(self.folder))

    def test_a_logging_failure_is_survivable(self):
        """A broken handler must not raise into the caller or recurse."""
        console_log.start()
        import logging

        logger = logging.getLogger("medur_swarm.console")
        for handler in logger.handlers:
            handler.stream.close()  # emit() will now fail
        print("this must not raise")  # the assertion is that it returns

    def test_an_unwritable_folder_disables_cleanly(self):
        config.CONSOLE_LOG_DIR = os.path.join(self.folder, "a_file", "nested")
        open(os.path.join(self.folder, "a_file"), "w").close()
        console_log.start()
        self.assertIs(sys.stdout, self.console)  # streams untouched
        self.assertIn("[console-log] disabled", self.console.getvalue())


if __name__ == "__main__":
    unittest.main(verbosity=2)

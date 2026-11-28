#!/usr/bin/env python3
"""The graph page's server on the Linux VM: what it answers, its status line, and live-pcb routes."""
import io
import json
import os
import pathlib
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
FIXTURES = pathlib.Path(__file__).resolve().parent / "fixtures"
os.environ["BOARD_GRAPH_SITE"] = str(FIXTURES / "board_graph_site.json")
import board_graph_serve  # noqa: E402


def _open(target, timeout=5):
    return urllib.request.build_opener(urllib.request.ProxyHandler({})).open(target, timeout=timeout)


class ServerTests(unittest.TestCase):
    """The folder's files come back with no browser cache and no log line; answers() says what it found."""

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.folder = pathlib.Path(self.directory.name)
        (self.folder / "view.json").write_text(json.dumps({"where": {"tracks": []}}), encoding="utf-8")
        (self.folder / "index.html").write_text("<p>page</p>", encoding="utf-8")
        self.server = board_graph_serve.server("127.0.0.1", 0, self.folder)
        self.address = f"http://127.0.0.1:{self.server.server_address[1]}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(5)
        self.directory.cleanup()

    def test_view_json_comes_back_with_no_cache_and_no_log_line(self):
        err = io.StringIO()
        with redirect_stderr(err), _open(f"{self.address}/view.json", timeout=5) as reply:
            self.assertEqual(reply.headers["Cache-Control"], "no-cache")
            self.assertEqual(json.loads(reply.read()), {"where": {"tracks": []}})
        with redirect_stderr(err), _open(f"{self.address}/", timeout=5) as reply:
            self.assertIn(b"<p>page</p>", reply.read())
        self.assertEqual(err.getvalue(), "")

    def test_answers_says_yes_a_missing_file_and_a_server_that_is_gone(self):
        self.assertEqual(board_graph_serve.answers(self.address), "yes")
        self.remove(self.folder / "view.json")
        self.assertEqual(board_graph_serve.answers(self.address), "HTTP 404")
        (self.folder / "view.json").write_text("{half", encoding="utf-8")
        self.assertTrue(board_graph_serve.answers(self.address).startswith("no ("))
        self.server.shutdown()
        self.server.server_close()
        self.assertTrue(board_graph_serve.answers(self.address, timeout=2).startswith("no ("))

    @staticmethod
    def remove(path: pathlib.Path) -> None:
        """Unlink `path`, waiting up to a second for the server's thread to close it: the reply reaches this side
        before that thread lets go of the file, and Windows will not remove a file another handle holds open."""
        for _ in range(50):
            try:
                path.unlink()
                return
            except PermissionError:
                time.sleep(0.02)
        path.unlink()

    @staticmethod
    def event(stream) -> dict:
        """The next event on an open /events stream: its data line, then the blank line that ends it."""
        line = stream.readline()
        while line.startswith(b":"):  # a keepalive comment
            stream.readline()
            line = stream.readline()
        data = json.loads(line[len(b"data: "):])
        stream.readline()
        return data

    def test_an_open_page_is_told_the_stamps_when_localhost_says_the_folder_changed(self):
        os.utime(self.folder / "index.html", (1_700_000_000, 1_700_000_000))
        os.utime(self.folder / "view.json", (1_700_000_100, 1_700_000_100))
        stream = _open(f"{self.address}/events", timeout=5)
        self.addCleanup(stream.close)
        self.assertEqual(stream.headers["Content-Type"], "text/event-stream")
        self.assertEqual(self.event(stream), {"view": 1_700_000_100, "page": 1_700_000_000})
        self.assertEqual(board_graph_serve.listening(self.address), 1)
        os.utime(self.folder / "view.json", (1_700_000_200, 1_700_000_200))
        self.assertIsNone(board_graph_serve.notify(self.address))
        self.assertEqual(self.event(stream), {"view": 1_700_000_200, "page": 1_700_000_000})
        os.utime(self.folder / "index.html", (1_700_000_300, 1_700_000_300))
        self.assertIsNone(board_graph_serve.notify(self.address))
        self.assertEqual(self.event(stream), {"view": 1_700_000_200, "page": 1_700_000_300})

    def test_the_stamps_are_whole_seconds_and_zero_for_a_missing_file(self):
        os.utime(self.folder / "index.html", (1_700_000_000.7, 1_700_000_000.7))
        (self.folder / "view.json").unlink()
        self.assertEqual(board_graph_serve.stamps(self.folder), {"view": 0, "page": 1_700_000_000})

    def test_the_stamps_carry_the_newest_notes_file_when_the_graphs_keep_notes(self):
        os.utime(self.folder / "index.html", (1_700_000_000, 1_700_000_000))
        os.utime(self.folder / "view.json", (1_700_000_000, 1_700_000_000))
        notes = [self.folder / "one.md", self.folder / "absent.md"]
        notes[0].write_text("an idea\n", encoding="utf-8")
        os.utime(notes[0], (1_700_000_400, 1_700_000_400))
        self.assertEqual(board_graph_serve.stamps(self.folder, notes),
                         {"view": 1_700_000_000, "page": 1_700_000_000, "notes": 1_700_000_400})

    def test_only_localhost_may_say_the_folder_changed(self):
        self.assertTrue(board_graph_serve.local("127.0.0.1", "198.51.100.10"))
        self.assertTrue(board_graph_serve.local("198.51.100.10", "198.51.100.10"))
        self.assertFalse(board_graph_serve.local("198.51.100.20", "198.51.100.10"))
        with mock.patch.object(board_graph_serve, "local", return_value=False):
            self.assertEqual(board_graph_serve.notify(self.address), "HTTP 403")
        request = urllib.request.Request(f"{self.address}/view.json", data=b"", method="POST")
        with self.assertRaises(urllib.error.HTTPError) as refused:
            _open(request, timeout=5)
        self.assertEqual(refused.exception.code, 404)

    def test_notify_and_listening_say_when_the_server_is_gone(self):
        self.assertEqual(board_graph_serve.listening(self.address), 0)
        self.server.shutdown()
        self.server.server_close()
        self.assertTrue(board_graph_serve.notify(self.address, timeout=2).startswith("no ("))
        self.assertIsNone(board_graph_serve.listening(self.address, timeout=2))

    def test_files_route_serves_pdfs_rendered_docs_csv_tables_and_folders_and_refuses_private_paths(self):
        repo = self.folder / "repo"
        (repo / "board" / "exports").mkdir(parents=True)
        (repo / "hardware" / "reference").mkdir(parents=True)
        (repo / "docs").mkdir(parents=True)
        (repo / "logs").mkdir(parents=True)
        (repo / ".git").mkdir(parents=True)
        (repo / "board" / "exports" / "sch.pdf").write_bytes(b"%PDF-1.4\n")
        (repo / "board" / "exports" / "bom.csv").write_text("Refs,Qty,Supplier Part\nU1,1,C128666\n", encoding="utf-8")
        (repo / "docs" / "DECISIONS.md").write_text("# Decisions\n\n- Approved `U1`.\n", encoding="utf-8")
        (repo / "hardware" / "reference" / "part.pdf").write_bytes(b"%PDF-1.4\n")
        (repo / "logs" / "secret.txt").write_text("nope", encoding="utf-8")
        (repo / ".git" / "config").write_text("nope", encoding="utf-8")

        srv = board_graph_serve.server("127.0.0.1", 0, self.folder, repo_root=repo)
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        self.addCleanup(lambda: (srv.shutdown(), srv.server_close(), t.join(5)))
        addr = f"http://127.0.0.1:{srv.server_address[1]}"

        with _open(f"{addr}/files/board/exports/sch.pdf", timeout=5) as r:
            self.assertEqual(r.headers["Content-Type"], "application/pdf")
            self.assertIn("inline;", r.headers["Content-Disposition"])
            self.assertEqual(r.read(), b"%PDF-1.4\n")

        with _open(f"{addr}/files/docs/DECISIONS.md", timeout=5) as r:
            self.assertIn("text/html", r.headers["Content-Type"])
            body = r.read().decode("utf-8")
            self.assertIn("<h1>Decisions</h1>", body)
            self.assertIn("<code>U1</code>", body)

        with _open(f"{addr}/files/docs/DECISIONS.md?raw=1", timeout=5) as r:
            self.assertIn("text/plain", r.headers["Content-Type"])

        with _open(f"{addr}/files/board/exports/bom.csv", timeout=5) as r:
            body = r.read().decode("utf-8")
            self.assertIn("<table>", body)
            self.assertIn("jlcpcb.com/parts/componentSearch?searchTxt=C128666", body)

        with _open(f"{addr}/files/hardware/reference", timeout=5) as r:
            body = r.read().decode("utf-8")
            self.assertIn("part.pdf", body)
            self.assertIn("PDF", body)

        # A file's page leads back to the graph's page: a board graph here, and with ?board=<name> the graph the
        # file was opened from, carried on every link between files. A name that is not a name is dropped.
        with _open(f"{addr}/files/docs/DECISIONS.md", timeout=5) as r:
            self.assertIn('<a href="/">Board graph</a>', r.read().decode("utf-8"))
        with _open(f"{addr}/files/hardware/reference?board=driver", timeout=5) as r:
            body = r.read().decode("utf-8")
            self.assertIn('<a href="/?board=driver">Board graph</a>', body)
            self.assertIn('href="/files/hardware?board=driver"', body)
            self.assertIn('href="/files/hardware/reference/part.pdf?board=driver"', body)
        with _open(f"{addr}/files/docs/DECISIONS.md?board=../x", timeout=5) as r:
            self.assertIn('<a href="/">Board graph</a>', r.read().decode("utf-8"))
        # A project that is not a circuit board calls it a graph.
        (repo / "tools").mkdir()
        (repo / "tools" / "board_graph_pack.json").write_text('{"pack": "none", "reports": "reports"}',
                                                              encoding="utf-8")
        with _open(f"{addr}/files/docs/DECISIONS.md?board=talk", timeout=5) as r:
            body = r.read().decode("utf-8")
            self.assertIn('<a href="/?board=talk">Graph</a>', body)
            self.assertIn('href="/files/docs/DECISIONS.md?raw=1&board=talk"', body)
            self.assertNotIn("Board", body)

        for bad in ("/files/logs/secret.txt", "/files/.git/config", "/files/../view.json"):
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                _open(addr + bad, timeout=5)
            ctx.exception.close()
            self.assertEqual(ctx.exception.code, 403)


class ServerStatusTests(unittest.TestCase):
    """Status, notify, and live PCB screenshot routes."""

    def test_status_is_one_json_line(self):
        with mock.patch.object(board_graph_serve, "answers", lambda: "yes"), \
                mock.patch.object(board_graph_serve, "listening", lambda: 2), redirect_stdout(io.StringIO()) as out:
            self.assertEqual(board_graph_serve.main(["--status"]), 0)
        self.assertEqual(json.loads(out.getvalue()), {"address": "http://127.0.0.1:8000", "answers": "yes", "listening": 2})

    def test_notify_from_the_command_line_exits_0_or_1_with_why(self):
        with mock.patch.object(board_graph_serve, "notify", lambda: None), redirect_stdout(io.StringIO()) as out:
            self.assertEqual(board_graph_serve.main(["--notify"]), 0)
        self.assertEqual(out.getvalue(), "")
        with mock.patch.object(board_graph_serve, "notify", lambda: "HTTP 403"), redirect_stdout(io.StringIO()) as out:
            self.assertEqual(board_graph_serve.main(["--notify"]), 1)
        self.assertEqual(out.getvalue().strip(), "HTTP 403")

    def test_live_pcb_routes_serve_newest_board_report_png(self):
        with tempfile.TemporaryDirectory() as td:
            repo = pathlib.Path(td)
            view_dir = repo / "tools" / "board_graph_view"
            view_dir.mkdir(parents=True)
            (view_dir / "index.html").write_text("<p>ok</p>", encoding="utf-8")
            reports = repo / "board" / "reports"
            reports.mkdir(parents=True)
            png = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR"
            (reports / "front-copper.png").write_bytes(png)
            srv = board_graph_serve.server("127.0.0.1", 0, view_dir, repo_root=repo)
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            self.addCleanup(srv.server_close)
            self.addCleanup(srv.shutdown)
            base = f"http://127.0.0.1:{srv.server_port}"
            with mock.patch.object(board_graph_serve.SITE, "steps", str(repo / "no-steps")), \
                    _open(f"{base}/live-pcb.json", timeout=5) as meta_resp:
                meta = json.loads(meta_resp.read().decode("utf-8"))
            self.assertTrue(meta["available"])
            self.assertEqual(meta["kind"], "board_report")
            with mock.patch.object(board_graph_serve.SITE, "steps", str(repo / "no-steps")), \
                    _open(f"{base}/live-pcb.png", timeout=5) as img_resp:
                self.assertEqual(img_resp.read(), png)


if __name__ == "__main__":
    unittest.main()

"""The site settings: the default file loads, missing or unsupported keys are refused by name, and another
file named by BOARD_GRAPH_SITE overrides settings for scripts that read it."""
import copy
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import unittest

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import site_settings  # noqa: E402

ROOT = HERE.parent

OTHER = {
    "one_machine": True,
    "graph_page": {"address": "http://127.0.0.1:8100"},
    "state_database": "var/graph/state.sqlite3",
}

DERIVED = """
import json, sys
sys.path.insert(0, {scripts!r})
import board_graph, board_graph_serve, routing_run, tidy, site_settings
site = site_settings.load()
print(json.dumps({{
    "state": [board_graph.STATE_IN, str(board_graph.place(environ={{}})["path"])],
    "page": [board_graph_serve.ADDRESS, board_graph_serve.HOST, board_graph_serve.PORT],
    "routing": [routing_run.LOCK, routing_run.STEPS, site.worktree("board/route-keys")],
    "tidy": [site.disposable_copies],
}}))
"""


def derived(environ):
    done = subprocess.run([sys.executable, "-c", DERIVED.format(scripts=str(HERE))], capture_output=True, text=True,
                          env=environ, cwd=str(ROOT), check=False)
    if done.returncode:
        raise AssertionError(done.stderr[-2000:])
    return json.loads(done.stdout.strip().splitlines()[-1])


def clean_environment():
    """This process's environment without the site settings' variable."""
    names = {site_settings.ENV}
    return {key: value for key, value in os.environ.items() if key not in names}


class DefaultTests(unittest.TestCase):
    def test_the_default_file_loads(self):
        self.assertEqual(site_settings.load(environ={}).file, ROOT / "tools" / "board_graph_site.json")


class OneMachineTests(unittest.TestCase):
    """Single-machine Linux VM site settings."""

    def load(self, data):
        with tempfile.TemporaryDirectory() as temp:
            root = pathlib.Path(temp).resolve()
            (root / "tools").mkdir()
            (root / "tools/board_graph_site.json").write_text(json.dumps(data), encoding="utf-8")
            return root, site_settings.load(root, {})

    def test_the_file_needs_the_database_alone(self):
        root, found = self.load({"state_database": "logs/graph/state.sqlite3"})
        self.assertTrue(found.one_machine)
        self.assertEqual((found.checkout, found.state_database, found.page_address),
                         (root.as_posix(), "logs/graph/state.sqlite3", "http://127.0.0.1:8000"))

    def test_the_pages_address_may_be_given(self):
        _, found = self.load({"state_database": "s.sqlite3", "graph_page": {"address": "http://127.0.0.1:9000/"}})
        self.assertEqual(found.page_address, "http://127.0.0.1:9000")

    def test_wrong_shapes_and_legacy_kicad_machine_are_refused(self):
        legacy = {"kicad_machine": {"ssh_host": "kicad@other", "checkout": "~/other"}, "state_database": "s.sqlite3"}
        for data, said in (({}, "missing required key state_database"),
                           ({"one_machine": False, "state_database": "s"}, "one_machine must be true"),
                           ({"one_machine": "yes", "state_database": "s"}, "one_machine must be true"),
                           (legacy, "kicad_machine .* no longer supported"),
                           ({"state_database": "/abs/s"}, "relative to the repository's main"),
                           ({"state_database": "s", "graph_page": {"address": "nowhere"}},
                            "graph_page.address must be a URL")):
            with self.subTest(data=data), self.assertRaisesRegex(site_settings.SiteError, said):
                site_settings.validate(copy.deepcopy(data))

    def test_a_missing_file_is_a_plain_error(self):
        with self.assertRaisesRegex(site_settings.SiteError, "cannot be read"):
            site_settings.load(environ={site_settings.ENV: "no/such/site.json"})


class OtherSiteTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.file = pathlib.Path(self.folder.name) / "site.json"
        self.file.write_text(json.dumps(OTHER), encoding="utf-8")

    def test_the_environment_variable_names_the_file(self):
        self.assertEqual(site_settings.find(environ={site_settings.ENV: str(self.file)}), self.file)
        self.assertEqual(site_settings.find(environ={}), ROOT / "tools" / "board_graph_site.json")
        self.assertEqual(site_settings.load(environ={site_settings.ENV: str(self.file)}).page_address, "http://127.0.0.1:8100")

    def test_scripts_follow_the_file(self):
        got = derived(dict(clean_environment(), **{site_settings.ENV: str(self.file)}))
        self.assertEqual(got["state"][0], "var/graph/state.sqlite3")
        self.assertEqual(got["page"], ["http://127.0.0.1:8100", "127.0.0.1", 8100])
        self.assertEqual(got["routing"][2], "~/board-graph-route-keys")
        self.assertEqual(got["tidy"], ["/tmp/board-graph-copy-"])


class EnvHelperTests(unittest.TestCase):
    def test_neutral_env_helpers_resolve_variables(self):
        self.assertEqual(site_settings.env("BOARD_GRAPH_STATE", environ={"BOARD_GRAPH_STATE": "new.sqlite3"}),
                         "new.sqlite3")
        self.assertEqual(site_settings.env_name("BOARD_GRAPH_TEST_KICAD", environ={"BOARD_GRAPH_TEST_KICAD": "1"}),
                         "BOARD_GRAPH_TEST_KICAD")
        self.assertIsNone(site_settings.env("BOARD_GRAPH_STATE", environ={}))
        self.assertEqual(site_settings.both_names("BOARD_GRAPH_ATTEMPT_ID", "a1"),
                         {"BOARD_GRAPH_ATTEMPT_ID": "a1"})


if __name__ == "__main__":
    unittest.main()

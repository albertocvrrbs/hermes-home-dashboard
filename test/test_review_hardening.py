"""Hardening asked for in the catalog review of 1.10.3: confined attach/dir reads, same-origin
redirects for HTTP live actions, opt-in cross-profile Spend, explicit ffmpeg inputs."""
import http.server
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import types
import unittest
from pathlib import Path
from unittest.mock import patch

from dashboard import plugin_api
from dashboard.boardkit import actions as actions_mod
from dashboard.boardkit import agent as agent_mod
from dashboard.boardkit import importer as importer_mod
from dashboard.boardkit import posters
from dashboard.boardkit.fetch import Fetcher
from dashboard.boardkit.service import BoardService

GOOD = ("<html><body><div id=c></div><script>hb.onData(function(d){render(d)});"
        "hb.onResize(function(s){render(hb.data)});function render(d){}</script></body></html>")


def offline_fetcher():
    def resolver(host, port):
        raise OSError("offline")
    return Fetcher(resolver=resolver, transport=lambda *a: (_ for _ in ()).throw(OSError("offline")))


class ConfinedReadsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.home = root / "home"
        self.home.mkdir()
        self.outside = root / "outside"
        self.outside.mkdir()
        self.svc = BoardService(root / "boards", fetcher=offline_fetcher())
        self.agent = agent_mod.BoardAgent(self.svc)
        self._home = patch.object(importer_mod, "home_root", return_value=self.home.resolve())
        self._home.start()
        # isolate from the host's Hermes: a permissive read block list unless a test says otherwise
        self._safety = patch.dict(sys.modules, {
            "agent": types.ModuleType("agent"),
            "agent.file_safety": types.SimpleNamespace(raise_if_read_blocked=lambda path: None)})
        self._safety.start()
        self.call("board_component", {"action": "create", "name": "spark", "html": GOOD})
        self.call("board_read", {"board": "T", "create": True})
        self.iid = self.call("board_component", {"action": "place", "name": "spark"})["id"]

    def tearDown(self):
        self._safety.stop()
        self._home.stop()
        self.tmp.cleanup()

    def call(self, name, args, session="s1"):
        return json.loads(getattr(self.agent, name)(args, session_id=session))

    def attach(self, path):
        return self.call("board_component", {"action": "attach", "id": self.iid, "name": "d.json", "path": str(path)})

    def test_attach_inside_home_still_works(self):
        f = self.home / "data" / "trace.json"
        f.parent.mkdir()
        f.write_text('{"w": 1}')
        self.assertEqual(self.attach(f)["rev"], 1)

    def test_attach_refuses_hidden_secret_and_outside_paths(self):
        env = self.home / ".hermes" / ".env"
        env.parent.mkdir()
        env.write_text("OPENAI_API_KEY=sk-x")
        auth = self.home / "work" / "auth.json"
        auth.parent.mkdir()
        auth.write_text("{}")
        out = self.outside / "x.json"
        out.write_text("{}")
        for p in (env, auth, out):
            res = self.attach(p)
            self.assertIn("refused", res.get("error", ""), p)
        self.assertNotIn("files", self.svc.store.load(self.svc.store.list()[0]["id"])["items"][self.iid])

    def test_attach_refuses_a_symlink_into_a_hidden_folder(self):
        key = self.home / ".ssh" / "id_ed25519"
        key.parent.mkdir()
        key.write_text("PRIVATE")
        link = self.home / "innocent.txt"
        link.symlink_to(key)
        self.assertIn("refused", self.attach(link)["error"])

    def test_attach_honours_hermes_read_block_list(self):
        f = self.home / "notes.json"
        f.write_text("{}")

        def blocked(path):
            raise ValueError("Access denied: protected Hermes file")
        fake = {"agent": types.ModuleType("agent"),
                "agent.file_safety": types.SimpleNamespace(raise_if_read_blocked=blocked)}
        with patch.dict(sys.modules, fake):
            self.assertIn("protected Hermes file", self.attach(f)["error"])

    def test_attach_checks_size_before_reading(self):
        f = self.home / "big.bin"
        f.write_bytes(b"x" * 10)
        orig = Path.read_bytes

        def guarded(self_):
            if self_.name == "big.bin":
                raise AssertionError("read before the size check")
            return orig(self_)
        with patch.object(agent_mod.comp_mod, "MAX_DATA_FILE", 5), patch.object(Path, "read_bytes", guarded):
            self.assertIn("limit", self.attach(f)["error"])

    def test_component_dir_is_confined_too(self):
        good = self.home / "comp"
        good.mkdir()
        (good / "index.html").write_text(GOOD)
        r = self.call("board_component", {"action": "update", "name": "spark", "dir": str(good)})
        self.assertNotIn("error", r)
        for bad in (self.outside, self.home / ".cache" / "comp"):
            bad.mkdir(parents=True, exist_ok=True)
            (bad / "index.html").write_text(GOOD)
            res = self.call("board_component", {"action": "update", "name": "spark", "dir": str(bad)})
            self.assertIn("refused", res.get("error", ""), bad)
        leak = self.home / "comp2"
        leak.mkdir()
        (leak / "index.html").write_text(GOOD)
        secret = self.home / ".hermes" / "x.js"
        secret.parent.mkdir()
        secret.write_text("secret")
        (leak / "app.js").symlink_to(secret)
        self.assertIn("refused", self.call("board_component", {"action": "update", "name": "spark", "dir": str(leak)})["error"])


class _Handler(http.server.BaseHTTPRequestHandler):
    seen = []

    def do_GET(self):
        _Handler.seen.append((self.server.server_port, self.path, self.headers.get("Authorization")))
        if self.path == "/hop-away":
            self.send_response(302)
            self.send_header("Location", f"http://127.0.0.1:{self.server.other}/steal")
        elif self.path == "/hop-same":
            self.send_response(302)
            self.send_header("Location", "/ok")
        else:
            self.send_response(200)
        self.end_headers()
        self.wfile.write(b"done")

    def log_message(self, *a):
        pass


class SameOriginRedirectTest(unittest.TestCase):
    def setUp(self):
        _Handler.seen = []
        self.a = http.server.HTTPServer(("127.0.0.1", 0), _Handler)
        self.b = http.server.HTTPServer(("127.0.0.1", 0), _Handler)
        self.a.other, self.b.other = self.b.server_port, self.a.server_port
        for s in (self.a, self.b):
            threading.Thread(target=s.serve_forever, daemon=True).start()

    def tearDown(self):
        for s in (self.a, self.b):
            s.shutdown()
            s.server_close()

    def run_action(self, path):
        reg = actions_mod.Registry.__new__(actions_mod.Registry)
        a = {"id": "t", "timeout": 5, "http": {"url": f"http://127.0.0.1:{self.a.server_port}{path}",
                                                "method": "GET", "headers": {"Authorization": "Bearer s3cret"}}}
        return actions_mod.Registry._run(reg, a, {})

    def test_cross_host_redirect_is_refused_and_token_stays_home(self):
        ok, code, _ = self.run_action("/hop-away")
        self.assertFalse(ok)
        self.assertEqual(code, 302)
        self.assertEqual([s for s in _Handler.seen if s[0] == self.b.server_port], [])

    def test_same_origin_redirect_is_followed(self):
        ok, code, text = self.run_action("/hop-same")
        self.assertTrue(ok)
        self.assertEqual((code, text), (200, "done"))


class SpendProfilesOptInTest(unittest.TestCase):
    def resolve(self, profile):
        return "/x/state.db"

    def test_other_profile_is_refused_by_default(self):
        fake = {"hermes_cli.web_server_sessions": types.SimpleNamespace(_session_db_path_for_profile=self.resolve)}
        with patch.dict(sys.modules, fake), patch.object(plugin_api, "plugin_setting", return_value=False):
            with self.assertRaises(plugin_api.HTTPException) as caught:
                plugin_api.spend_db_path("work")
        self.assertEqual(caught.exception.status_code, 403)

    def test_other_profile_when_the_owner_opts_in(self):
        fake = {"hermes_cli.web_server_sessions": types.SimpleNamespace(_session_db_path_for_profile=self.resolve)}
        with patch.dict(sys.modules, fake), patch.object(plugin_api, "plugin_setting", return_value=True):
            self.assertEqual(plugin_api.spend_db_path("work"), Path("/x/state.db"))

    def test_setting_is_read_from_the_plugin_entry(self):
        cfg = {"plugins": {"entries": {"home-dashboard": {"settings": {"spend_other_profiles": True,
                                                                        "projects_dir": "/srv/p"}}}}}
        fake = {"hermes_cli.config": types.SimpleNamespace(load_config_readonly=lambda: cfg)}
        with patch.dict(sys.modules, fake):
            self.assertIs(plugin_api.plugin_setting("spend_other_profiles", False), True)
            self.assertEqual(plugin_api.projects_dir(), Path("/srv/p"))
        with patch.dict(sys.modules, {"hermes_cli.config": types.SimpleNamespace(load_config_readonly=lambda: {})}):
            self.assertIs(plugin_api.plugin_setting("spend_other_profiles", False), False)


class FfmpegInputTest(unittest.TestCase):
    def test_unknown_container_is_not_handed_to_ffmpeg(self):
        with tempfile.NamedTemporaryFile(suffix=".mp4", delete=False) as fh:
            fh.write(b"#EXTM3U\n#EXT-X-MEDIA-SEQUENCE:0\nfile:///etc/passwd\n")
        try:
            self.assertIsNone(posters.input_args(fh.name))
            p = posters.Posters(Path(tempfile.gettempdir()) / "hb-x", None, ffmpeg="ffmpeg", ffprobe="ffprobe")
            self.assertEqual(p.frame(fh.name)["reason"], "format")
        finally:
            os.unlink(fh.name)

    @unittest.skipUnless(shutil.which("ffmpeg"), "ffmpeg missing")
    def test_mp4_gets_an_explicit_demuxer_and_file_only_protocols(self):
        with tempfile.TemporaryDirectory() as tmp:
            clip = Path(tmp) / "c.mp4"
            subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc=size=64x36:rate=5:duration=1",
                            "-pix_fmt", "yuv420p", str(clip)], check=True)
            self.assertEqual(posters.input_args(str(clip)), ["-protocol_whitelist", "file", "-f", "mov", "-i", str(clip)])


if __name__ == "__main__":
    unittest.main()

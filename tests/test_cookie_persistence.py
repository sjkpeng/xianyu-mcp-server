from __future__ import annotations

import importlib
import json
import os
import stat
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))

from _fake_mtop import FakeMtop  # noqa: E402

from xianyu_mcp import cookie_store  # noqa: E402
from xianyu_mcp.tools import xianyu_api_tools  # noqa: E402
from xianyu_mcp.tools.xianyu_api_tools import XianYuApiTools, is_token_expired_ret  # noqa: E402


class TestEnvPathResolution(unittest.TestCase):
    def test_explicit_env_path_wins(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            repo = Path(d) / "repo"
            repo.mkdir()
            (repo / ".env").write_text("XIANYU_COOKIE=x\n", encoding="utf-8")
            explicit = Path(d) / "custom" / ".env"
            got = cookie_store.resolve_env_path(repo, environ={"XIANYU_ENV_PATH": str(explicit)})
            self.assertEqual(got, explicit.resolve())

    def test_explicit_env_path_expands_home(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            with patch.dict(os.environ, {"HOME": d}):
                got = cookie_store.resolve_env_path(None, environ={"XIANYU_ENV_PATH": "~/creds/.env"})
            self.assertEqual(got, (Path(d) / "creds" / ".env").resolve())

    def test_existing_repo_env_is_backwards_compatible(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            repo = Path(d) / "repo"
            repo.mkdir()
            (repo / ".env").write_text("", encoding="utf-8")
            got = cookie_store.resolve_env_path(repo, environ={})
            self.assertEqual(got, (repo / ".env").resolve())

    def test_falls_back_to_user_home(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            repo = Path(d) / "repo"
            repo.mkdir()
            home = Path(d) / "home"
            home.mkdir()
            with patch.object(Path, "home", return_value=home):
                got = cookie_store.resolve_env_path(repo, environ={})
            self.assertEqual(got, (home / ".xianyu" / ".env").resolve())


class TestEnvWriteBack(unittest.TestCase):
    def test_atomic_write_preserves_other_lines_and_mode(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            env = Path(d) / ".env"
            env.write_text(
                "# comment\nXIANYU_COOKIE_FILE=\nXIANYU_COOKIE=\"old=1\"\nOTHER=keep\n",
                encoding="utf-8",
            )
            cookie_store.write_env_cookie(env, "a=1; _m_h5_tk=new_1")
            text = env.read_text(encoding="utf-8")
            self.assertEqual(
                text,
                '# comment\nXIANYU_COOKIE_FILE=\nXIANYU_COOKIE="a=1; _m_h5_tk=new_1"\nOTHER=keep\n',
            )
            self.assertEqual(stat.S_IMODE(env.stat().st_mode), 0o600)
            self.assertEqual([p.name for p in Path(d).iterdir()], [".env"])

    def test_write_creates_missing_file(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            env = Path(d) / "nested" / ".env"
            cookie_store.write_env_cookie(env, "a=1")
            self.assertEqual(cookie_store.read_env_values(env)["XIANYU_COOKIE"], "a=1")
            self.assertEqual(stat.S_IMODE(env.stat().st_mode), 0o600)

    def test_write_follows_symlink(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            real = Path(d) / "real.env"
            real.write_text('XIANYU_COOKIE="a=1"\nKEEP=1\n', encoding="utf-8")
            link = Path(d) / ".env"
            link.symlink_to(real)
            cookie_store.write_env_cookie(link, "a=2")
            self.assertTrue(link.is_symlink())
            self.assertEqual(real.read_text(encoding="utf-8"), 'XIANYU_COOKIE="a=2"\nKEEP=1\n')

    def test_persist_merges_updates(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            env = Path(d) / ".env"
            env.write_text('XIANYU_COOKIE="unb=1; _m_h5_tk=old_1; cookie2=c"\nFOO=bar\n', encoding="utf-8")
            merged, changed = cookie_store.persist_cookie_updates(env, {"_m_h5_tk": "new_2", "_m_h5_tk_enc": "e2"})
            self.assertEqual(changed, ["_m_h5_tk", "_m_h5_tk_enc"])
            self.assertEqual(
                cookie_store.parse_cookie_str(merged),
                {"unb": "1", "_m_h5_tk": "new_2", "cookie2": "c", "_m_h5_tk_enc": "e2"},
            )
            self.assertIn("FOO=bar", env.read_text(encoding="utf-8"))

    def test_partitioned_set_cookie_parsing(self) -> None:
        headers = [
            "_m_h5_tk=abc_123; Path=/; Domain=.goofish.com; Max-Age=7200; SameSite=None; Secure; Partitioned",
            "_m_h5_tk_enc=enc_1; Path=/; Domain=.goofish.com; SameSite=None; Secure; Partitioned",
            "cookie2=deleted; Expires=Thu, 01 Jan 1970 00:00:00 GMT; Partitioned",
            "tfstk=tf_1; SameSite=None",
        ]
        self.assertEqual(
            cookie_store.parse_set_cookie_headers(headers),
            {"_m_h5_tk": "abc_123", "_m_h5_tk_enc": "enc_1", "tfstk": "tf_1"},
        )


class TestServerEnvReload(unittest.TestCase):
    def test_reload_picks_up_changed_dotenv_value(self) -> None:
        server = importlib.import_module("xianyu_mcp.server")
        with tempfile.TemporaryDirectory() as d:
            env = Path(d) / ".env"
            env.write_text('XIANYU_COOKIE="v1"\n', encoding="utf-8")
            with patch.dict(os.environ, {"XIANYU_ENV_PATH": str(env), "XIANYU_COOKIE": ""}, clear=False):
                os.environ.pop("XIANYU_COOKIE")
                with patch.dict(server._ENV_SYNCED, {}, clear=True):
                    server._sync_env_file(env)
                    self.assertEqual(server._load_cookie_str(), "v1")
                    env.write_text('XIANYU_COOKIE="v2"\n', encoding="utf-8")
                    self.assertEqual(server._load_cookie_str(), "v2")
                    self.assertEqual(os.environ.get("XIANYU_COOKIE"), "v2")


class TestTokenExpiredDetection(unittest.TestCase):
    def test_markers(self) -> None:
        for ret in (
            ["FAIL_SYS_TOKEN_EXOIRED::令牌过期"],
            ["FAIL_SYS_TOKEN_EXPIRED::token expired"],
            ["FAIL_SYS_TOKEN_EMPTY::令牌为空"],
            "FAIL_SYS_TOKEN_EXOIRED::令牌过期",
        ):
            self.assertTrue(is_token_expired_ret(ret), ret)
        self.assertFalse(is_token_expired_ret(["SUCCESS::调用成功"]))
        self.assertFalse(is_token_expired_ret(["FAIL_SYS_SESSION_EXPIRED::Session过期"]))
        self.assertFalse(is_token_expired_ret(None))


class _MtopTestBase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.env = Path(self.tmp.name) / ".env"
        self.fake = FakeMtop()
        self._patches = [
            patch.dict(os.environ, {"XIANYU_ENV_PATH": str(self.env)}, clear=False),
            patch.object(xianyu_api_tools.RequestGuardrails, "run_read", lambda self, fn: fn()),
        ]
        for p in self._patches:
            p.start()
        self._env_backup = dict(os.environ)

    def tearDown(self) -> None:
        for p in self._patches:
            p.stop()
        os.environ.clear()
        os.environ.update(self._env_backup)
        self.fake.close()
        self.tmp.cleanup()

    def make_tools(self, cookie: str) -> XianYuApiTools:
        self.env.write_text(f'XIANYU_COOKIE="{cookie}"\nOTHER=keep\n', encoding="utf-8")
        tools = XianYuApiTools(cookie)
        tools.env_path = self.env
        tools._bootstrap_token_url = self.fake.base_url + "/h5/mtop.taobao.idlemessage.pc.login.token/1.0/"
        tools._ensure_rest_apis()
        client = tools._client
        for attr in ("login_url", "refresh_token_url"):
            url = getattr(client, attr)
            setattr(client, attr, url.replace("https://h5api.m.goofish.com", self.fake.base_url))
        return tools

    def env_cookie(self) -> dict[str, str]:
        return cookie_store.parse_cookie_str(cookie_store.read_env_values(self.env).get("XIANYU_COOKIE", ""))


class TestExpiredTokenAutoRefresh(_MtopTestBase):
    def test_expired_token_in_env_is_refreshed_and_retried(self) -> None:
        tools = self.make_tools("unb=100; cookie2=c2; _m_h5_tk=stale_tk_1; _m_h5_tk_enc=stale_enc")
        result = json.loads(tools.refresh_login())

        self.assertTrue(result["success"], result)
        api_calls = [r for r in self.fake.requests if "_m_h5_tk" in r["cookies"]]
        self.assertEqual(len(api_calls), 2, self.fake.requests)
        self.assertEqual(api_calls[0]["cookies"].get("_m_h5_tk"), "stale_tk_1")
        self.assertTrue(api_calls[1]["cookies"].get("_m_h5_tk", "").startswith("freshtk"))

        saved = self.env_cookie()
        self.assertEqual(saved["_m_h5_tk"], "freshtk_1700000000000")
        self.assertEqual(saved["_m_h5_tk_enc"], "freshenc")
        self.assertEqual(saved["cookie2"], "c2")
        self.assertEqual(os.environ.get("XIANYU_COOKIE"), tools.cookie_str)
        self.assertIn("OTHER=keep", self.env.read_text(encoding="utf-8"))
        self.assertEqual(stat.S_IMODE(self.env.stat().st_mode), 0o600)

    def test_refresh_login_persists_rotated_cookies(self) -> None:
        self.fake.valid_tokens.add("curtk")
        self.fake.rotate_on_success = True
        tools = self.make_tools("unb=100; cookie2=c2; _m_h5_tk=curtk_1; _m_h5_tk_enc=cur_enc")
        result = json.loads(tools.refresh_login())
        self.assertTrue(result["success"], result)
        saved = self.env_cookie()
        self.assertEqual(saved["_m_h5_tk"], "freshtk_1700000000000")
        self.assertEqual(saved["_m_h5_tk_enc"], "freshenc")
        self.assertIn("OTHER=keep", self.env.read_text(encoding="utf-8"))

    def test_expired_without_set_cookie_bootstraps_via_cookie2(self) -> None:
        self.fake.issue_on_expired = False
        tools = self.make_tools("unb=100; cookie2=c2; _m_h5_tk=stale_tk_1; _m_h5_tk_enc=stale_enc")
        result = json.loads(tools.refresh_login())
        self.assertTrue(result["success"], result)
        bootstrap = [r for r in self.fake.requests if r["api"] == "mtop.taobao.idlemessage.pc.login.token" and r["cookies"].get("cookie2") == "c2" and "_m_h5_tk" not in r["cookies"]]
        self.assertTrue(bootstrap, self.fake.requests)
        self.assertEqual(self.env_cookie()["_m_h5_tk"], "freshtk_1700000000000")

    def test_retry_happens_only_once(self) -> None:
        self.fake.issued_token = "stillbad"
        tools = self.make_tools("unb=100; cookie2=c2; _m_h5_tk=stale_tk_1")
        with self.assertRaises(Exception):
            tools.refresh_login()
        api_calls = [r for r in self.fake.requests if "_m_h5_tk" in r["cookies"]]
        self.assertEqual(len(api_calls), 2, self.fake.requests)

    def test_missing_token_is_bootstrapped_and_persisted(self) -> None:
        tools = self.make_tools("unb=100; cookie2=c2")
        self.assertEqual(self.env_cookie().get("_m_h5_tk"), "freshtk_1700000000000")
        result = json.loads(tools.refresh_login())
        self.assertTrue(result["success"], result)


if __name__ == "__main__":
    unittest.main()

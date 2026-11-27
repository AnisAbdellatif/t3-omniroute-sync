import copy
import argparse, glob, json, os, sys, tempfile, threading, time, unittest, urllib.error, urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from t3_omniroute_sync import common, config, daemon, files, quota, tui


class FakeOmniRoute(BaseHTTPRequestHandler):
    routes = {}  # path -> (status, body)

    def do_GET(self):
        code, body = self.routes.get(self.path, (404, {}))
        raw = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(raw)

    def log_message(self, *a):
        pass


def serve(handler):
    srv = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, f"http://127.0.0.1:{srv.server_address[1]}"


def make_cfg(url, **models):
    cfg = copy.deepcopy(config.CONFIG_DEFAULTS)
    cfg["server"].update(url=url, key="k", quotaKey="k")
    cfg["models"].update(dict({"providers": ["a"], "include": ["*"]}, **models))
    cfg["naming"]["style"] = "none"
    return cfg


class ModelSync(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.path = os.path.join(self.tmp, "settings.json")
        self.settings = {"other": 1, "providerInstances": {"omniroute": {"driver": "claudeAgent",
                         "environment": [{"name": "X", "value": "y"}], "config": {"homePath": "~/c", "customModels": []}}}}
        with open(self.path, "w") as f:
            json.dump(self.settings, f)
        mock.patch.object(daemon, "T3_SETTINGS_PATH", self.path).start()
        self.addCleanup(mock.patch.stopall)
        FakeOmniRoute.routes = {"/v1/models": (200, {"data": [{"id": "a/m1"}, {"id": "a/m2"}]}),
                                "/api/provider-models": (200, {"models": {}})}
        self.srv, self.url = serve(FakeOmniRoute)
        self.addCleanup(self.srv.shutdown)

    def load(self):
        return files.read_json(self.path)

    def test_writes_only_on_change(self):
        self.assertEqual(daemon.sync_models(make_cfg(self.url)), ["+ a/m1", "+ a/m2"])
        got = self.load()
        self.assertEqual([e["slug"] for e in got["providerInstances"]["omniroute"]["config"]["customModels"]], ["a/m1", "a/m2"])
        self.assertEqual(got["other"], 1)  # untouched
        self.assertEqual(got["providerInstances"]["omniroute"]["environment"], [{"name": "X", "value": "y"}])
        mtime, backups = os.stat(self.path).st_mtime_ns, glob.glob(self.path + ".bak.*")
        self.assertEqual(len(backups), 1)
        self.assertEqual(daemon.sync_models(make_cfg(self.url)), [])
        self.assertEqual(os.stat(self.path).st_mtime_ns, mtime)
        self.assertEqual(glob.glob(self.path + ".bak.*"), backups)

    def test_dry_run_writes_nothing(self):
        self.assertEqual(daemon.sync_models(make_cfg(self.url), dry_run=True), ["+ a/m1", "+ a/m2"])
        self.assertEqual(self.load(), self.settings)

    def test_symlink_survives(self):
        real_dir = tempfile.mkdtemp()
        real = os.path.join(real_dir, "settings.json")
        os.rename(self.path, real)
        os.symlink(real, self.path)
        daemon.sync_models(make_cfg(self.url))
        self.assertTrue(os.path.islink(self.path))
        self.assertEqual(len(self.load()["providerInstances"]["omniroute"]["config"]["customModels"]), 2)
        self.assertEqual(os.listdir(real_dir), ["settings.json"])  # no temp/backup files in the symlink target's dir

    def test_unreachable_keeps_list(self):
        self.srv.shutdown()
        self.srv.server_close()
        with self.assertRaises(common.OmniRouteError):
            daemon.sync_models(make_cfg(self.url))
        self.assertEqual(self.load(), self.settings)

    def test_custom_models_5xx_keeps_list(self):  # a partial catalog must not drop hand-added models
        FakeOmniRoute.routes["/api/provider-models"] = (500, {})
        with self.assertRaises(common.OmniRouteError):
            daemon.sync_models(make_cfg(self.url))
        self.assertEqual(self.load(), self.settings)

    def test_empty_selection_keeps_list(self):
        with self.assertRaises(common.OmniRouteError):
            daemon.sync_models(make_cfg(self.url, include=["nomatch*"]))
        self.assertEqual(self.load(), self.settings)


class Rules(unittest.TestCase):
    IDS = ["a/claude-x", "a/claude-x-preview", "a/gpt-5", "b/claude-y", "b/gemini-4"]

    def sel(self, **rules):
        return config.select_models(self.IDS, dict({"providers": [], "include": [], "exclude": [], "pinned": []}, **rules))

    def test_include_exclude_providers_pinned(self):
        self.assertEqual(self.sel(include=["*claude*"]), ["a/claude-x", "a/claude-x-preview", "b/claude-y"])
        self.assertEqual(self.sel(include=["*CLAUDE*"], exclude=["*-preview*"], providers=["a"]), ["a/claude-x"])
        self.assertEqual(self.sel(include=["a/*"], pinned=["b/gemini-4"]), ["a/claude-x", "a/claude-x-preview", "a/gpt-5", "b/gemini-4"])
        self.assertEqual(self.sel(include=["claude"]), [])  # whole-id match, not substring


class Config(unittest.TestCase):
    def setUp(self):
        self.path = os.path.join(tempfile.mkdtemp(), "daemon.json")
        mock.patch.object(config, "DAEMON_CONFIG", self.path).start()
        mock.patch.object(config, "saved_connection", return_value=("http://saved:1", "savedkey")).start()
        self.addCleanup(mock.patch.stopall)
        self.args = argparse.Namespace(url=None, key=None, providers=None, models=None, all=False,
                                       source_tag=None, no_group=False)

    def write(self, text):
        with open(self.path, "w") as f:
            f.write(text)

    def test_defaults_and_fallbacks(self):
        cfg = config.daemon_config(self.args)
        self.assertEqual(cfg["models"]["include"], ["*claude*"])
        self.assertEqual((cfg["server"]["url"], cfg["server"]["key"], cfg["server"]["quotaKey"]),
                         ("http://saved:1", "savedkey", "savedkey"))

    def test_flags_override_in_memory_only(self):
        self.write(json.dumps({"models": {"include": ["a/*"]}, "server": {"quotaKey": "qk"}}))
        self.args.models, self.args.key = "b/*", "flagkey"
        cfg = config.daemon_config(self.args)
        self.assertEqual((cfg["models"]["include"], cfg["server"]["key"], cfg["server"]["quotaKey"]), (["b/*"], "flagkey", "qk"))
        self.assertEqual(files.read_json(self.path), {"models": {"include": ["a/*"]}, "server": {"quotaKey": "qk"}})

    def test_reload_keeps_previous_on_broken_file(self):
        self.write(json.dumps({"models": {"include": ["a/*"]}}))
        current = {"cfg": config.daemon_config(self.args)}
        good = current["cfg"]
        for broken in ('{"models": ', '{"models": {"include": "a/*"}}', '{"naming": {"style": "fancy"}}'):
            self.write(broken)
            self.assertIs(config.reload_config(self.args, current), good)
        self.write(json.dumps({"models": {"include": ["b/*"]}}))
        self.assertEqual(config.reload_config(self.args, current)["models"]["include"], ["b/*"])
        self.assertEqual(current["cfg"]["models"]["include"], ["b/*"])


class ConfigEditor(unittest.TestCase):
    F = {f[0]: f for f in tui.CONFIG_FIELDS}

    def test_set_and_display(self):
        cfg = copy.deepcopy(config.CONFIG_DEFAULTS)
        tui.set_field(cfg, self.F["url"], "192.168.1.20")
        tui.set_field(cfg, self.F["include"], " a/claude-* , *-pro ,")
        tui.set_field(cfg, self.F["port"], "20131")
        tui.set_field(cfg, self.F["intervalQuota"], "1.5")
        tui.set_field(cfg, self.F["key"], "sk-1234567890abcdef")
        self.assertEqual(cfg["server"]["url"], "http://192.168.1.20:20128")
        self.assertEqual(cfg["models"]["include"], ["a/claude-*", "*-pro"])
        self.assertEqual((cfg["daemon"]["port"], cfg["daemon"]["intervalQuota"]), (20131, 1.5))
        self.assertNotIn("1234567890", tui.field_display(cfg, self.F["key"]))  # masked
        self.assertEqual(tui.field_raw(cfg, self.F["key"]), "")  # keys never pre-filled
        self.assertEqual(tui.field_display(cfg, self.F["providers"]), "all")
        self.assertEqual(tui.field_display(cfg, self.F["port"]), "20131")
        for fid, bad in (("port", "70000"), ("port", "1.5"), ("intervalModels", "0"), ("intervalModels", "x")):
            with self.assertRaises(ValueError):
                tui.set_field(cfg, self.F[fid], bad)
        self.assertEqual(cfg["daemon"]["port"], 20131)  # unchanged after bad input

    def test_preview(self):
        cfg = copy.deepcopy(config.CONFIG_DEFAULTS)
        cfg["models"].update(include=["a/*"], pinned=["b/x"])
        names = [e["slug"] for e in tui.preview_entries(cfg, ["a/m", "a/m-high", "b/x", "b/y"])]
        self.assertEqual(names, ["a/m", "b/x"])  # a/m-high folded into a/m


class QuotaMapping(unittest.TestCase):
    def test_map(self):
        out = quota.map_quota({"providers": [
            {"name": "me@x", "provider": "claude", "connectionId": "c1", "percentRemaining": 25, "resetAt": "2026-01-01T00:00:00Z"},
            {"name": "gemini", "provider": "gemini", "connectionId": "c2", "percentRemaining": None, "resetAt": None},
            {"name": "openai", "provider": "openai", "connectionId": "c3", "percentRemaining": 120, "resetAt": None},
        ]})
        self.assertEqual(out["version"], 1)
        self.assertEqual([a["id"] for a in out["accounts"]], ["c1", "c3"])  # null = unknown, skipped
        a1, a3 = out["accounts"]
        self.assertEqual(a1["label"], "Anthropic · me@x")
        self.assertEqual(a1["providerInstanceId"], "omniroute")
        self.assertEqual(a1["windows"], [{"id": "quota", "kind": "other", "label": "Quota", "usedPercent": 75.0,
                                          "resetsAt": "2026-01-01T00:00:00Z"}])
        self.assertEqual(a3["label"], "OpenAI")
        self.assertEqual(a3["windows"][0]["usedPercent"], 0.0)  # clamped
        self.assertNotIn("resetsAt", a3["windows"][0])


class ProviderLimits(unittest.TestCase):
    def test_real_shapes(self):
        grp = lambda gid, used, unlimited=False: {"window": "x", "quotaGroupId": gid, "quotaAggregate": True,
                                                  "remainingPercentage": 100 - used, "resetAt": "2026-12-03T04:00:00Z", "unlimited": unlimited}
        data = {
            "providers": [
                {"name": "a@x", "provider": "agy", "connectionId": "c1", "percentRemaining": None},
                {"name": "b@x", "provider": "claude", "connectionId": "c2", "percentRemaining": None},
                {"name": "c@x", "provider": "codex", "connectionId": "c3", "percentRemaining": None},  # no limits cached
            ],
            "limits": {
                "c1": {"quotaGroups": [{"id": "claude_gpt", "displayName": "Claude & GPT Models",
                                        "windows": {"weekly": grp("claude_gpt", 86.1), "session": grp("claude_gpt", 0, unlimited=True)}}],
                       "quotas": {"claude-opus-5-5-high": {"remainingPercentage": 100, "quotaGroupId": "claude_gpt"}}},
                "c2": {"quotas": {"session (5h)": {"remainingPercentage": 78, "resetAt": "2026-11-27T15:30:00Z", "claudeQuota": {"kind": "session"}},
                                  "weekly (7d)": {"remainingPercentage": 47, "resetAt": None, "claudeQuota": {"kind": "weekly_all"}},
                                  "requests": {"used": 250, "total": 1000}}},
                "gone": {"quotas": {"weekly": {"remainingPercentage": 1}}},  # deleted connection: dropped
            },
        }
        out = quota.map_quota(data)
        self.assertEqual([a["id"] for a in out["accounts"]], ["c2", "c1"])  # sorted by provider: Anthropic < Antigravity
        cl, ag = out["accounts"]
        self.assertEqual(ag["label"], "Antigravity · a@x")
        self.assertEqual(ag["windows"], [{"id": "claude_gpt-weekly", "kind": "weekly", "label": "Claude & GPT Models · Weekly",
                                          "usedPercent": 86.1, "resetsAt": "2026-12-03T04:00:00Z"}])  # unlimited session skipped
        self.assertEqual([(w["kind"], w["label"], w["usedPercent"]) for w in cl["windows"]],
                         [("session", "Session (5h)", 22.0), ("weekly", "Weekly (7d)", 53.0), ("other", "Requests", 25.0)])  # session, weekly, then rest
        self.assertNotIn("resetsAt", cl["windows"][1])


class QuotaEndpoint(unittest.TestCase):
    def setUp(self):
        self.cache = SimpleNamespace(data={"version": 1, "accounts": []}, raw={}, hub_seen=-1e9, at=time.monotonic(), error=None)
        self.srv, self.url = serve(quota.make_quota_handler(self.cache, "tok", stale_after=60))
        self.addCleanup(self.srv.shutdown)

    def get(self, auth=None, path="/quota"):
        req = urllib.request.Request(self.url + path, headers={"Authorization": auth} if auth else {})
        try:
            with urllib.request.urlopen(req) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, None

    def test_bearer_auth(self):
        self.assertEqual(self.get()[0], 401)
        self.assertEqual(self.get("Bearer nope")[0], 401)
        self.assertEqual(self.get("Bearer tok"), (200, {"version": 1, "accounts": []}))
        self.assertEqual(self.get("Bearer tok", "/other")[0], 404)

    def test_hub_emulation(self):
        raw = {"providers": [{"name": "me@x", "provider": "claude", "connectionId": "c1"},
                             {"name": "gpt@x", "provider": "codex", "connectionId": "c2"},
                             {"name": "ag@x", "provider": "agy", "connectionId": "c3"}],
               "limits": {"c1": {"quotas": {"session (5h)": {"remainingPercentage": 78, "resetAt": "2026-11-27T15:30:00Z"},
                                            "weekly (7d)": {"remainingPercentage": 47}}},
                          "c2": {"quotas": {"session": {"remainingPercentage": 100, "resetAt": "2026-11-27T15:30:00Z"}}},
                          "c3": {"quotas": {"weekly": {"remainingPercentage": 10}}}}}
        self.cache.raw, self.cache.data = raw, quota.map_quota(raw)
        self.assertEqual(len(self.get("Bearer tok")[1]["accounts"]), 3)
        files = self.get("Bearer tok", "/v0/management/auth-files")[1]["files"]
        self.assertEqual([(f["id"], f["provider"], f["email"]) for f in files], [("c1", "claude", "me@x"), ("c2", "codex", "gpt@x")])
        self.assertEqual([a["id"] for a in self.get("Bearer tok")[1]["accounts"]], ["c3"])  # hub now shows the others

        def call(idx, url):
            req = urllib.request.Request(self.url + "/v0/management/api-call", method="POST", headers={"Authorization": "Bearer tok"},
                                         data=json.dumps({"auth_index": idx, "method": "GET", "url": url}).encode())
            return json.loads(urllib.request.urlopen(req).read())
        r = call("c1", quota.CLAUDE_USAGE_URL)
        self.assertEqual(json.loads(r["body"])["five_hour"], {"utilization": 22.0, "resets_at": "2026-11-27T15:30:00Z"})
        self.assertEqual(json.loads(r["body"])["seven_day"]["utilization"], 53.0)
        r = json.loads(call("c2", quota.CODEX_USAGE_URL)["body"])["rate_limit"]
        self.assertEqual((r["primary_window"]["used_percent"], r["primary_window"]["limit_window_seconds"], r["secondary_window"]), (0.0, 18000, None))
        self.assertEqual(call("c2", "https://chatgpt.com/backend-api/wham/rate-limit-reset-credits")["status_code"], 404)

    def test_stale_is_503(self):
        self.cache.at = time.monotonic() - 61
        self.assertEqual(self.get("Bearer tok")[0], 503)
        self.cache.data = None
        self.cache.at = time.monotonic()
        self.assertEqual(self.get("Bearer tok")[0], 503)

    def test_refresh_keeps_last_good_data_on_failure(self):
        good = self.cache.data
        quota.refresh_quota(self.cache, "http://127.0.0.1:9", "k")  # nothing listens on port 9
        self.assertIs(self.cache.data, good)
        self.assertIn("quota", self.cache.error)


class Token(unittest.TestCase):
    def test_created_private_and_reused(self):
        path = os.path.join(tempfile.mkdtemp(), "d", "tok")
        tok, created = quota.load_or_create_token(path)
        self.assertTrue(created)
        self.assertEqual(os.stat(path).st_mode & 0o777, 0o600)
        self.assertEqual(quota.load_or_create_token(path), (tok, False))


if __name__ == "__main__":
    unittest.main()

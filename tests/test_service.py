import contextlib, datetime, io, json, os, sys, tempfile, time, unittest
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from t3_omniroute_sync import doctor, files, quota, service
from tests.test_daemon import serve


class ServicePlan(unittest.TestCase):
    def test_per_os(self):
        mac = service.service_plan("darwin")
        self.assertTrue(mac["path"].endswith(".plist"))
        self.assertIn("<key>KeepAlive</key><true/>", mac["body"])
        self.assertEqual(mac["start"][0][:2], ["launchctl", "bootout"])  # optional: may not be loaded
        self.assertEqual(mac["optional"], 0)

        linux = service.service_plan("linux")
        self.assertTrue(linux["path"].endswith("t3-omniroute-sync.service"))
        self.assertIn("ExecStart=", linux["body"])
        self.assertEqual(linux["start"][-1], ["systemctl", "--user", "restart", "t3-omniroute-sync"])

        win = service.service_plan("win32")
        self.assertIsNone(win["path"])
        create = win["start"][0]
        self.assertEqual(create[:3], ["schtasks", "/Create", "/TN"])
        self.assertIn("ONLOGON", create)
        self.assertIn("--log-file", create[-1])  # pythonw has no stderr
        self.assertEqual(win["start"][win["optional"]][1], "/End")  # stopping a stopped task may fail

    def test_start_tolerates_only_the_optional_step(self):
        plan = {"start": [["a"], ["b"], ["c"]], "optional": 1}
        with mock.patch.object(service, "_run", side_effect=[(0, ""), (1, "not running"), (0, "")]):
            self.assertEqual(service.start_service(plan), (True, ""))
        with mock.patch.object(service, "_run", side_effect=[(0, ""), (0, ""), (5, "busy"), (0, "")]), mock.patch.object(service.time, "sleep"):
            self.assertEqual(service.start_service(plan), (True, ""))  # retried
        with mock.patch.object(service, "_run", side_effect=[(0, ""), (0, ""), (5, "boom"), (5, "boom")]), mock.patch.object(service.time, "sleep"):
            ok, err = service.start_service(plan, retries=2)
            self.assertFalse(ok)
            self.assertIn("boom", err)

    def test_no_systemd_writes_nothing(self):
        args = SimpleNamespace(dry_run=False, start=True)
        with mock.patch.object(service.sys, "platform", "linux"), mock.patch.object(service, "has_systemd", return_value=False), \
                mock.patch.object(service, "start_service") as start, mock.patch("builtins.open") as op, \
                contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(service.cmd_install_service(args), 1)
            start.assert_not_called()
            op.assert_not_called()


class Probe(unittest.TestCase):
    def test_probe_endpoint(self):
        cache = SimpleNamespace(data={"version": 1, "accounts": [{"id": "a", "label": "A", "windows": [{}, {}]}]}, raw={}, hub_seen=-1e9, at=time.monotonic(), error=None)
        srv, url = serve(quota.make_quota_handler(cache, "tok"))
        self.addCleanup(srv.shutdown)
        cfg = {"daemon": {"bind": "127.0.0.1", "port": srv.server_address[1]}}
        tok = os.path.join(tempfile.mkdtemp(), "t")
        self.assertFalse(doctor.probe_endpoint(cfg, tok)[0])  # no token file
        with open(tok, "w") as f:
            f.write("tok\n")
        self.assertEqual(doctor.probe_endpoint(cfg, tok), (True, "answering: 1 account, 2 windows"))
        with open(tok, "w") as f:
            f.write("wrong")
        ok, msg = doctor.probe_endpoint(cfg, tok)
        self.assertFalse(ok)
        self.assertIn("401", msg)
        cache.data = None
        with open(tok, "w") as f:
            f.write("tok")
        self.assertIn("503", doctor.probe_endpoint(cfg, tok)[1])


class QuotaPage(unittest.TestCase):
    def test_lines(self):
        now = datetime.datetime(2026, 11, 27, 12, 0, tzinfo=datetime.timezone.utc)
        data = {"accounts": [{"label": "Anthropic · me", "windows": [
            {"label": "Session (5h)", "usedPercent": 22, "resetsAt": "2026-11-27T13:30:00.051Z"},
            {"label": "Weekly (7d)", "usedPercent": 91.5, "resetsAt": "2026-12-02T04:00:00Z"},
            {"label": "Requests", "usedPercent": 80}]}]}
        lines = quota.quota_lines(data, now, bar=10)
        self.assertEqual(lines[0], ("Anthropic · me", "title"))
        self.assertEqual(lines[1], ("  Session (5h)  ██░░░░░░░░  22.0%  resets in 1h 30m", "ok"))
        self.assertTrue(lines[2][0].endswith("resets in 4d 16h"))
        self.assertEqual([lvl for _, lvl in lines[1:4]], ["ok", "high", "warn"])
        self.assertEqual(quota.quota_lines({"accounts": []}), [("OmniRoute reports no quota windows yet.", "ok")])


class GitFilter(unittest.TestCase):
    def test_strips_only_generated_models(self):
        d = {"providerInstances": {"omniroute": {"config": {"homePath": "~/c", "customModels": [{"slug": "a/m"}]}},
                                   "claudeAgent": {"config": {"customModels": [{"slug": "ag/x"}]}}}, "ui": "é"}
        out = json.loads(files.strip_generated_models(json.dumps(d)))
        self.assertEqual(out["providerInstances"]["omniroute"]["config"], {"homePath": "~/c", "customModels": []})
        self.assertEqual(out["providerInstances"]["claudeAgent"], d["providerInstances"]["claudeAgent"])
        clean = files.strip_generated_models(json.dumps(d))
        self.assertEqual(files.strip_generated_models(clean), clean)  # idempotent
        self.assertTrue(clean.endswith("}\n") and "é" in clean)  # T3's format: indent 2, UTF-8, newline
        for passthrough in ("not json", '{"x": 1}', ""):
            self.assertEqual(files.strip_generated_models(passthrough), passthrough)


class GitFilterConfig(unittest.TestCase):
    def test_sets_when_missing_or_broken_keeps_working(self):
        for current, expect_write in [((1, ""), True), ((0, "/gone/t3-omniroute-sync git-filter\n"), True),
                                      ((0, "git git-filter\n"), False), ((127, "no git"), False)]:
            with mock.patch.object(service, "_run", return_value=current) as run:
                service.ensure_git_filter()
                writes = [c for c in run.call_args_list if "--get" not in c.args[0]]
                self.assertEqual(bool(writes), expect_write, current)
                if writes:
                    self.assertTrue(writes[0].args[0][-1].endswith("git-filter"))


if __name__ == "__main__":
    unittest.main()

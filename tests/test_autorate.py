# SPDX-License-Identifier: MIT-0
"""Unit tests with fake clients, fake reflectors and a fake clock: no network access."""

import io
import json
import os
import sys
import tempfile
import unittest
import urllib.error
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))
import download_autorate as da  # noqa: E402

M = da.MBIT
da.log = lambda *a, **k: None  # keep test output quiet


class FakeClient:
    def __init__(self, name="qbittorrent", uploads=True, dl=0.0, ul=0.0):
        self.name, self.uploads = name, uploads
        self.dl, self.ul = dl, ul
        self.dl_limit = self.ul_limit = 0.0
        self.override = False
        self.fail = False
        self.sets, self.restored = [], []

    def read(self):
        if self.fail:
            raise da.ClientError("down")
        return da.Sample(self.dl, self.ul, self.dl_limit, self.ul_limit, self.override, restore="orig")

    def set(self, dl=None, ul=None):
        self.sets.append((dl, ul))
        if dl is not None:
            self.dl_limit = dl
        if ul is not None:
            self.ul_limit = ul

    def restore(self, token):
        self.restored.append(token)


class FakeReflectors:
    targets = ["a:1", "b:1", "c:1"]

    def __init__(self, rtt=20.0):
        self.rtt = rtt
        self.status = "ok"

    def measure(self):
        return {t: (self.status, self.rtt) for t in self.targets}


def make(clients=None, **cfg_kw):
    kw = dict(dl_min_mbit=10, dl_max_mbit=200, dl_start_mbit=200, ul_min_mbit=1, ul_max_mbit=20,
              ul_start_mbit=20, dry_run=False, log_every=0)
    kw.update(cfg_kw)
    cfg = da.Config(**kw)
    clients = clients if clients is not None else [FakeClient()]
    refl = FakeReflectors()
    now = [0.0]
    ctl = da.Controller(cfg, clients, refl, clock=lambda: now[0], sleep=lambda s: None)
    return ctl, clients, refl, now


def step(ctl, now, n=1):
    state = None
    for _ in range(n):
        state = ctl.tick()
        now[0] += 1.0
    return state


class ControllerTests(unittest.TestCase):
    def test_first_tick_sends_start_limits(self):
        ctl, (c,), _, now = make(dl_start_mbit=0, ul_start_mbit=0)
        step(ctl, now)
        self.assertEqual(c.sets, [(100 * M, 10 * M)])

    def test_bloat_cuts_to_below_achieved_rate(self):
        ctl, (c,), refl, now = make()
        c.dl, c.ul = 150 * M, 0
        step(ctl, now, 3)                      # learn the 20 ms baseline
        refl.rtt = 90.0
        self.assertEqual(step(ctl, now), "steady")    # 1 of 4 bloated: not yet
        self.assertEqual(step(ctl, now), "decrease")  # 2 of 4
        self.assertAlmostEqual(ctl.dl.limit, 150 * M * 0.8)
        self.assertEqual(ctl.dl.ceiling, 150 * M)
        self.assertEqual(ctl.ul.limit, 20 * M)        # upload idle: untouched
        self.assertAlmostEqual(c.sets[-1][0], 120 * M)

    def test_trickle_upload_keeps_its_limit(self):
        ctl, (c,), refl, now = make()
        c.dl, c.ul = 63 * M, 1.8 * M           # the case from the live log: seeding trickle next to a download
        step(ctl, now, 3)
        refl.rtt = 90.0
        step(ctl, now, 2)
        self.assertLess(ctl.dl.limit, 63 * M)
        self.assertEqual(ctl.ul.limit, 20 * M)

    def test_upload_alone_or_heavy_is_cut(self):
        ctl, (c,), refl, now = make()
        c.dl, c.ul = 0, 12 * M                 # only upload active: it is the cause
        step(ctl, now, 3)
        refl.rtt = 90.0
        step(ctl, now, 2)
        self.assertAlmostEqual(ctl.ul.limit, 12 * M * 0.8)
        ctl2, (c2,), refl2, now2 = make()
        c2.dl, c2.ul = 150 * M, 8 * M          # both heavy (upload >= 25 % of its 20 Mbit max): both cut
        step(ctl2, now2, 3)
        refl2.rtt = 90.0
        step(ctl2, now2, 2)
        self.assertAlmostEqual(ctl2.ul.limit, 8 * M * 0.8)
        self.assertAlmostEqual(ctl2.dl.limit, 120 * M)

    def test_decrease_hold_and_floor(self):
        ctl, (c,), refl, now = make()
        c.dl = 15 * M
        step(ctl, now, 3)
        refl.rtt = 90.0
        step(ctl, now, 2)
        self.assertAlmostEqual(ctl.dl.limit, 12 * M)
        step(ctl, now, 2)                      # within DECREASE_HOLD (3 s): no second cut
        self.assertAlmostEqual(ctl.dl.limit, 12 * M)
        step(ctl, now, 1)                      # hold over, still bloated: cut again, but not below DL_MIN
        self.assertEqual(ctl.dl.limit, 10 * M)

    def test_increase_only_when_clean_binding_and_after_delay(self):
        ctl, (c,), refl, now = make(dl_start_mbit=100)
        c.dl = 95 * M                          # uses 95 % of its limit
        step(ctl, now, 1)
        self.assertAlmostEqual(ctl.dl.limit, 104 * M)
        c.dl = 30 * M                          # demand-limited: no reason to raise
        step(ctl, now, 3)
        self.assertAlmostEqual(ctl.dl.limit, 104 * M)

    def test_no_increase_right_after_decrease(self):
        ctl, (c,), refl, now = make()
        c.dl = 150 * M
        step(ctl, now, 3)
        refl.rtt = 90.0
        step(ctl, now, 2)
        refl.rtt = 20.0
        c.dl = 119 * M
        step(ctl, now, 9)                      # INCREASE_DELAY 10 s after the cut
        self.assertAlmostEqual(ctl.dl.limit, 120 * M)
        step(ctl, now, 2)
        self.assertGreater(ctl.dl.limit, 120 * M)

    def test_slow_increase_near_ceiling_and_reset(self):
        d = da.Direction("download", 10 * M, 200 * M, 100 * M, ceiling=105 * M)
        d.increase(1.04, 1.005)
        self.assertAlmostEqual(d.limit, 100.5 * M)
        d.limit = 120 * M                      # 1.1 x ceiling passed: line got better, fast again
        d.increase(1.04, 1.005)
        self.assertIsNone(d.ceiling)
        self.assertAlmostEqual(d.limit, 124.8 * M)
        d.limit = 199 * M
        d.increase(1.04, 1.005)
        self.assertEqual(d.limit, 200 * M)     # capped at DL_MAX

    def test_bloat_from_other_traffic_while_idle(self):
        ctl, (c,), refl, now = make()
        step(ctl, now, 3)
        refl.rtt = 90.0
        step(ctl, now, 1)
        self.assertEqual(step(ctl, now), "bloat_not_ours")
        self.assertEqual(ctl.dl.limit, 200 * M)

    def test_override_hands_off(self):
        ctl, (c,), refl, now = make()
        c.override = True
        c.dl = 150 * M
        self.assertEqual(step(ctl, now), "override")
        self.assertEqual(c.sets, [])
        self.assertNotIn("qbittorrent", ctl.originals)  # alt-mode limits are not the originals

    def test_dry_run_never_sets(self):
        ctl, (c,), refl, now = make(dry_run=True)
        c.dl = 150 * M
        step(ctl, now, 3)
        refl.rtt = 90.0
        step(ctl, now, 2)
        self.assertEqual(c.sets, [])
        self.assertAlmostEqual(ctl.dl.limit, 120 * M)
        ctl.restore()
        self.assertEqual(c.restored, [])

    def test_no_measurement_holds(self):
        ctl, (c,), refl, now = make()
        refl.status = "error"
        self.assertEqual(step(ctl, now), "no_measurement")
        self.assertEqual(c.sets, [])

    def test_failing_client_is_skipped(self):
        good, bad = FakeClient("qbittorrent"), FakeClient("sabnzbd", uploads=False)
        bad.fail = True
        ctl, _, _, now = make([good, bad])
        step(ctl, now)
        self.assertEqual(len(good.sets), 1)
        self.assertEqual(ctl.client_state["sabnzbd"], "down")

    def test_refused_credentials_back_off(self):
        class Refusing(FakeClient):
            calls = 0

            def read(self):
                Refusing.calls += 1
                raise da.ClientAuthError("HTTP 403")

        ctl, _, _, now = make([Refusing()])
        step(ctl, now, 30)                     # ticks at t = 0 … 29
        self.assertEqual(Refusing.calls, 1)    # not every second: that would get the IP banned
        step(ctl, now, 1)
        self.assertEqual(Refusing.calls, 2)    # after 30 s, then 60 s
        step(ctl, now, 59)
        self.assertEqual(Refusing.calls, 2)
        step(ctl, now, 1)
        self.assertEqual(Refusing.calls, 3)

    def test_small_changes_are_not_sent(self):
        ctl, (c,), _, now = make(dl_start_mbit=100, increase_fast=1.01)
        c.dl = 99 * M
        step(ctl, now, 1)                      # first send: 101 Mbit
        step(ctl, now, 1)                      # 102: only +1 % -> not sent
        self.assertEqual(len(c.sets), 1)
        step(ctl, now, 2)                      # 104.06: > 3 % above 101 -> sent
        self.assertEqual(len(c.sets), 2)

    def test_external_change_is_set_again(self):
        ctl, (c,), _, now = make()
        step(ctl, now, 3)
        self.assertEqual(c.sets, [(200 * M, 20 * M)])
        c.dl_limit = 40 * M                    # the client's own scheduler: "speedlimit 5m" at 06:00
        step(ctl, now)
        self.assertEqual(c.sets[-1], (200 * M, None))   # ours again; upload was not touched
        c.ul_limit = 0                         # someone lifts the upload limit in the UI
        step(ctl, now)
        self.assertEqual(c.sets[-1], (None, 20 * M))
        step(ctl, now, 5)
        self.assertEqual(len(c.sets), 3)
        self.assertEqual(ctl.stats["external"], 2)

    def test_client_rounding_is_no_resend_loop(self):
        class Rounding(FakeClient):            # always reports 10 % less than it was given
            def set(self, dl=None, ul=None):
                super().set(dl, ul)
                if dl is not None:
                    self.dl_limit = dl * 0.9

        ctl, (c,), _, now = make([Rounding()])
        step(ctl, now, 20)
        self.assertLessEqual(len(c.sets), 2)   # at most one extra send, then quiet

    def test_rounding_within_tolerance_is_ignored(self):
        self.assertTrue(da.same_limit(37.5 * M, 37.5 * M + 500))   # SABnzbd: KiB rounding
        self.assertTrue(da.same_limit(0, 0))
        self.assertFalse(da.same_limit(0, 2 * M))
        self.assertFalse(da.same_limit(300 * M, 40 * M))

    def test_restore_and_state_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            ctl, (c,), _, now = make(state_dir=tmp)
            step(ctl, now)
            path = os.path.join(tmp, da.STATE_FILE_NAME)
            with open(path) as fh:
                self.assertTrue(json.load(fh)["dirty"])
            ctl.restore()
            self.assertEqual(c.restored, ["orig"])
            with open(path) as fh:
                self.assertFalse(json.load(fh)["dirty"])

    def test_dirty_state_wins_over_live_limits(self):
        with tempfile.TemporaryDirectory() as tmp:
            with open(os.path.join(tmp, da.STATE_FILE_NAME), "w") as fh:
                json.dump({"dirty": True, "originals": {"qbittorrent": "from-last-run"}}, fh)
            ctl, (c,), _, now = make(state_dir=tmp)
            step(ctl, now)
            ctl.restore()
            self.assertEqual(c.restored, ["from-last-run"])


class AllocateTests(unittest.TestCase):
    def test_single_active_and_idle_get_everything(self):
        out = da.allocate(100.0, {"q": 50.0, "s": 0.0}, idle=1.0, mix=0.2)
        self.assertEqual(out, {"q": 100.0, "s": 100.0})

    def test_two_active_blend(self):
        out = da.allocate(100.0, {"q": 75.0, "s": 25.0}, idle=1.0, mix=0.2)
        self.assertAlmostEqual(out["q"], 70.0)
        self.assertAlmostEqual(out["s"], 30.0)
        self.assertAlmostEqual(sum(out.values()), 100.0)


class DelayMonitorTests(unittest.TestCase):
    def setUp(self):
        self.mon = da.DelayMonitor(da.Config(dl_max_mbit=100))

    def test_baseline_follows_down_fast_up_slow(self):
        self.mon.update({"a": ("ok", 30.0)}, idle=False)
        self.mon.update({"a": ("ok", 20.0)}, idle=False)
        self.assertAlmostEqual(self.mon.base["a"], 21.0)
        delta = self.mon.update({"a": ("ok", 51.0)}, idle=False)
        self.assertAlmostEqual(delta, 30.0)
        self.assertAlmostEqual(self.mon.base["a"], 21.03)

    def test_spikes_cannot_drag_the_baseline_up(self):
        self.mon.update({"a": ("ok", 13.0)}, idle=True)
        for _ in range(60):                    # a minute of 450 ms spikes while our clients are idle
            self.mon.update({"a": ("ok", 463.0)}, idle=True)
        self.assertLess(self.mon.base["a"], 13.0 + 60 * 0.01 * 30 + 0.001)  # at most 0.3 ms per tick
        self.assertGreater(self.mon.base["a"], 13.0)

    def test_timeouts_count_errors_do_not(self):
        for t in "abc":
            self.mon.update({t: ("ok", 20.0)}, idle=True)
        delta = self.mon.update({"a": ("timeout", 1500.0), "b": ("timeout", 1500.0), "c": ("ok", 20.0)}, idle=True)
        self.assertEqual(delta, 1500.0)
        self.assertIsNone(self.mon.update({"a": ("error", "x"), "b": ("timeout", 1500.0)}, idle=True))


class ConfigTests(unittest.TestCase):
    def patched_environ(self, **kw):
        return mock.patch.dict(os.environ, kw, clear=True)

    def test_requires_dl_max_and_client_settings(self):
        with self.patched_environ(QBIT_URL="http://q:8080"):
            with self.assertRaisesRegex(da.ConfigError, "DL_MAX_MBIT"):
                da.Config.from_env()
        with self.patched_environ(DL_MAX_MBIT="100", CLIENTS="qbittorrent,sabnzbd", QBIT_URL="http://q:8080"):
            with self.assertRaisesRegex(da.ConfigError, "SAB_API_KEY"):
                da.Config.from_env()

    def test_value_from_file_and_redaction(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "value.txt")
            with open(path, "w") as fh:
                fh.write("qbt_abc\n")
            with self.patched_environ(DL_MAX_MBIT="100", QBIT_URL="http://q:8080", QBIT_API_KEY_FILE=path):
                cfg = da.Config.from_env()
        self.assertEqual(cfg.qbit_api_key, "qbt_abc")
        self.assertEqual(da.redacted_config(cfg)["qbit_api_key"], "set")


class FakeResponse(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *a):
        self.close()


class FakeOpener:
    def __init__(self, answers):
        self.answers = answers      # path suffix -> bytes or HTTP status int
        self.requests = []

    def open(self, req, timeout=None):
        self.requests.append(req)
        for suffix, answer in self.answers.items():
            if req.full_url.split("?")[0].endswith(suffix):
                if isinstance(answer, int):
                    raise urllib.error.HTTPError(req.full_url, answer, "x", {}, None)
                return FakeResponse(answer)
        raise AssertionError(f"unexpected request {req.full_url}")


class ClientTests(unittest.TestCase):
    def test_qbittorrent_read_and_set_with_api_key(self):
        info = {"dl_info_speed": 1000, "up_info_speed": 200, "dl_rate_limit": 0, "up_rate_limit": 2560000}
        op = FakeOpener({"transfer/info": json.dumps(info).encode(), "transfer/speedLimitsMode": b"0",
                         "transfer/setDownloadLimit": b"", "transfer/setUploadLimit": b""})
        q = da.QBittorrent("http://q:8080/", api_key="qbt_x", opener=op)
        s = q.read()
        self.assertEqual((s.dl, s.ul_limit, s.override, s.restore), (1000, 2560000, False, "0,2560000"))
        q.set(dl=12_500_000.7)
        req = op.requests[-1]
        self.assertEqual(req.get_method(), "POST")
        self.assertEqual(req.data, b"limit=12500000")
        self.assertEqual(req.headers["Authorization"], "Bearer qbt_x")
        self.assertEqual(req.headers["Referer"], "http://q:8080")

    def test_qbittorrent_wrong_password(self):
        op = FakeOpener({"auth/login": b"Fails."})
        q = da.QBittorrent("http://q:8080", username="u", password="p", opener=op)
        with self.assertRaises(da.ClientAuthError):
            q.read()

    def test_qbittorrent_forbidden_without_credentials(self):
        q = da.QBittorrent("http://q:8080", opener=FakeOpener({"transfer/info": 403}))
        with self.assertRaisesRegex(da.ClientAuthError, "QBIT_API_KEY"):
            q.read()

    def test_sabnzbd_read_set_restore(self):
        sab = da.Sabnzbd("http://s:8080", "abc")
        calls = []
        answers = {"queue": {"queue": {"kbpersec": "1000.0", "speedlimit": "100", "speedlimit_abs": "52428800"}}}
        sab._call = lambda p: calls.append(p) or answers.get(p["mode"], {"status": True})
        s = sab.read()
        self.assertEqual((s.dl, s.dl_limit, s.restore), (1024000.0, 0.0, "0"))
        sab.set(dl=10 * M)
        self.assertEqual(calls[-1]["value"], "1221K")
        answers["queue"]["queue"].update(speedlimit="40", speedlimit_abs="20971520")
        self.assertEqual(sab.read().restore, "20480K")

    def test_http_error_text_is_shown(self):
        class BodyOpener(FakeOpener):
            def open(self, req, timeout=None):
                raise urllib.error.HTTPError(req.full_url, 403, "Forbidden", {},
                                             io.BytesIO(b"<html><body>Your IP address has been banned</body></html>"))

        q = da.QBittorrent("http://q:8080", api_key="qbt_x", opener=BodyOpener({}))
        with self.assertRaisesRegex(da.ClientAuthError, r"HTTP 403 \(Your IP address has been banned\)"):
            q.read()
        sab = da.Sabnzbd("http://s:8080", "abc", opener=BodyOpener({}))
        with self.assertRaisesRegex(da.ClientAuthError, "banned"):
            sab.read()

    def test_credential_hints_never_show_the_value(self):
        self.assertEqual(da.credential_hint(""), "not set")
        self.assertIn("placeholder", da.credential_hint("<qbittorrent api key>", prefix="qbt_", length=32))
        self.assertEqual(da.credential_hint("qbt_" + "a" * 28, prefix="qbt_", length=32), "set, format looks right")
        hint = da.credential_hint("XYZ123secretvalue", length=32, hexdigits=True)
        self.assertIn("17 characters", hint)
        self.assertNotIn("XYZ", hint)

    def test_sabnzbd_wrong_api_key(self):
        op = FakeOpener({"/api": b'{"status": false, "error": "API Key Incorrect"}'})
        with self.assertRaises(da.ClientAuthError):
            da.Sabnzbd("http://s:8080", "nzb-only", opener=op).read()


if __name__ == "__main__":
    unittest.main()

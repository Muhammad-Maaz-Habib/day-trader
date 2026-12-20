"""Portable offline tests. All profiles, mounts and broker responses are synthetic."""

import datetime as dt
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent))

import authorization
import main
import northflank as nf
import policy
import strategy
from journal import Journal, stamp


def offline(event, args):
    if event in ("socket.connect", "socket.getaddrinfo", "socket.sendto", "subprocess.Popen"):
        raise AssertionError("External action blocked")


class NorthflankTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.folder = Path(tmp.name)
        self.addCleanup(tmp.cleanup)
        self.db = self.folder / "state.sqlite3"
        self.j = Journal(self.db, "forward")
        self.addCleanup(self.j.close)

    def test_risk_and_skills(self):
        self.assertEqual(len(vars(strategy.load_tools())), 11)
        c = policy.config()
        self.assertEqual(
            [
                c[k]
                for k in (
                    "budget",
                    "max_loss_per_trade_usd",
                    "max_daily_loss_usd",
                    "max_trades_per_day",
                )
            ],
            [5000, 50, 150, 3],
        )
        self.assertFalse(
            c["allow_margin"] or c["allow_short"] or c["allow_options"] or c["fractional"]
        )
        self.assertTrue(c["paper"] and c["require_stop"])

    def test_mode_is_off_even_with_runtime_variables(self):
        with (
            patch.dict(nf.os.environ, {"DAYTRADER_MODE": "observe"}),
            patch.object(nf, "observe") as obs,
        ):
            self.assertEqual(nf.execute(["enable"]), 2)
            self.assertEqual(nf.execute(["trade"]), 2)
            obs.assert_not_called()
        with patch.dict(nf.os.environ, {}, clear=True), self.assertRaises(policy.SafetyError):
            nf.observe()

    def test_empty_credentials_rejected(self):
        with self.assertRaises(policy.SafetyError):
            nf.RuntimeSecrets({})
        with self.assertRaises(policy.SafetyError):
            nf.RuntimeSecrets(
                dict(DAYTRADER_PAPER_KEY_ID="two words", DAYTRADER_PAPER_SECRET="fixture")
            )

    def test_private_runtime_provider(self):
        env = {
            "DAYTRADER_PAPER_KEY_ID": "marker-one",
            "DAYTRADER_PAPER_SECRET": "marker-two",
            "unrelated": "unchanged",
        }
        with patch.object(nf, "paper_binding", return_value="a" * 64):
            source = nf.RuntimeSecrets(env)
            profile = source()
            self.assertEqual(env, {"unrelated": "unchanged"})
            self.assertNotIn("marker", repr(source) + repr(profile))
            profile.clear()
            source.close()
            self.assertFalse(profile.key or profile.secret or source._key or source._secret)

    def test_paper_read_uses_fixed_origin(self):
        conn = MagicMock()
        response = conn.getresponse.return_value.__enter__.return_value
        response.status = 200
        response.read.return_value = json.dumps(
            {
                "status": "ACTIVE",
                "currency": "USD",
                "account_blocked": False,
                "id": "00000000-0000-4000-8000-000000000001",
            }
        ).encode()
        with patch.object(nf.http.client, "HTTPSConnection", return_value=conn) as wire:
            self.assertEqual(len(nf.paper_binding("fixture", "fixture")), 64)
            self.assertEqual(wire.call_args.args, ("paper-api.alpaca.markets", 443))
            self.assertTrue(wire.call_args.kwargs["context"].check_hostname)
            self.assertEqual(conn.request.call_args.args, ("GET", "/v2/account"))
            conn.close.assert_called_once()

    def test_redirect_never_followed(self):
        conn = MagicMock()
        conn.getresponse.return_value.__enter__.return_value.status = 302
        with (
            patch.object(nf.http.client, "HTTPSConnection", return_value=conn),
            self.assertRaises(policy.SafetyError),
        ):
            nf.paper_binding("fixture", "fixture")
        conn.request.assert_called_once()

    def test_ephemeral_and_network_filesystems_refused(self):
        for fs in ("tmpfs", "overlay", "nfs4", "cifs", "fuse", "ceph"):
            self.assertFalse(nf.mounted(nf.MOUNT, f"1 2 0:3 / /data rw - {fs} /dev/d rw"))
        self.assertFalse(nf.mounted(nf.MOUNT, "1 2 0:3 / /data ro - ext4 /dev/d ro"))
        self.assertFalse(nf.mounted(nf.MOUNT, "1 2 0:3 / /data-other rw - ext4 /dev/d rw"))
        self.assertTrue(nf.mounted(nf.MOUNT, "1 2 0:3 / /data rw,relatime - ext4 /dev/d rw"))

    def test_probe_survives_reopen_and_refuses_reset(self):
        with self.assertRaises(policy.SafetyError):
            nf.probe(self.folder)
        marker = nf.probe(self.folder, True)
        self.assertEqual(nf.probe(self.folder), marker)
        with self.assertRaises(FileExistsError):
            nf.probe(self.folder, True)

    def test_live_and_ready_are_different(self):
        now = policy.utcnow()
        self.assertFalse(nf.healthy(self.folder / "absent"))
        self.assertFalse(nf.healthy(self.db))
        for k, v in dict(observer="1", worker="running", heartbeat=stamp(now)).items():
            self.j.set(k, v)
        self.assertTrue(nf.healthy(self.db))
        self.assertFalse(nf.healthy(self.db, True))
        for k, v in dict(validated="1", data_ready="1", verified_at=stamp(now)).items():
            self.j.set(k, v)
        self.assertTrue(nf.healthy(self.db, True))
        main.operator(self.j, "emergency")
        self.assertFalse(nf.healthy(self.db, True))
        self.assertTrue(nf.healthy(self.db))
        self.j.set("heartbeat", stamp(now - dt.timedelta(minutes=3)))
        self.assertFalse(nf.healthy(self.db))

    def test_hard_container_lock(self):
        with patch.object(policy, "ROOT", self.folder):
            (self.folder / ".observer-only").touch()
            self.assertTrue(policy.observer_only(self.j))
            with self.assertRaisesRegex(policy.SafetyError, "Cloud observation"):
                authorization.permit(self.j, True)

    def test_second_writer_rejected(self):
        with main.singleton(self.folder):
            with (
                self.assertRaises((BlockingIOError, policy.SafetyError)),
                main.singleton(self.folder),
            ):
                pass


if __name__ == "__main__":
    sys.addaudithook(offline)
    unittest.main(verbosity=2)

import asyncio
import json
import tempfile
import unittest
from contextlib import asynccontextmanager
from pathlib import Path
from unittest.mock import AsyncMock, patch

from app.backend import telegram_worker as worker
from app.backend.telegram_vpn import VPN, Profile, Settings, profiles
from app.backend.vpn_transport import openvpn_config, wireguard_config, xray_config


class FakeTunnel:
    opened = []
    closed = []

    def __init__(self, path, token):
        self.name = path.name
        self.bot = None

    def alive(self):
        return self.name not in self.closed

    @asynccontextmanager
    async def open(self):
        self.opened.append(self.name)
        self.bot = AsyncMock()
        if self.name.startswith("bad"):
            self.bot.get_me.side_effect = ConnectionError("secret")
        try:
            yield self
        finally:
            self.closed.append(self.name)


class VPNTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        FakeTunnel.opened = []
        FakeTunnel.closed = []
        self.enterContext(patch("app.backend.telegram_vpn.Tunnel", FakeTunnel))
        self.vpn = VPN(Settings(idle=.04), [Profile(Path("good"), 10), Profile(Path("bad"), 1)], "123:test")
        self.addAsyncCleanup(self.vpn.close)

    async def test_health_failover_and_reuse(self):
        with self.assertLogs("app.backend.telegram_vpn", level="WARNING") as logs:
            async with self.vpn.lease() as bot:
                self.assertIsNotNone(bot)
        self.assertNotIn("secret", str(logs.output))
        self.assertEqual(FakeTunnel.opened, ["bad", "good"])
        self.assertEqual(FakeTunnel.closed, ["bad"])
        self.assertGreater(self.vpn.candidates[1].retry_at, 0)
        async with self.vpn.lease() as reused:
            self.assertIs(reused, bot)
            bot.get_me.assert_awaited_once()
        self.vpn.checked -= 31
        async with self.vpn.lease():
            self.assertEqual(bot.get_me.await_count, 2)
        await asyncio.wait_for(self.vpn.idle_task, 1)
        self.assertEqual(FakeTunnel.closed, ["bad", "good"])

    async def test_concurrent_sends_and_shutdown_wait(self):
        self.vpn.candidates.pop()
        async with self.vpn.lease():
            pass

        async def send():
            async with self.vpn.lease():
                await asyncio.sleep(.06)
                self.assertEqual(FakeTunnel.closed, [])

        await asyncio.gather(send(), send())
        self.assertEqual(FakeTunnel.opened, ["good"])
        async with self.vpn.lease():
            closing = asyncio.create_task(self.vpn.close())
            await asyncio.sleep(.01)
            self.assertFalse(closing.done())
        await closing
        self.assertEqual(FakeTunnel.closed, ["good"])

    @patch.object(worker, "claim")
    @patch.object(worker, "has_pending")
    async def test_no_claim_until_verified(self, pending, claim):
        pending.return_value = False
        await worker.publish_via_vpn(None, self.vpn, "@channel")
        self.assertEqual(FakeTunnel.opened, [])
        pending.return_value = True
        self.vpn.candidates = [Profile(Path(f"bad{i}"), i) for i in range(4)]
        with self.assertLogs("app.backend.telegram_vpn", level="WARNING"):
            await worker.publish_via_vpn(None, self.vpn, "@channel")
            self.assertEqual(len(FakeTunnel.opened), 3)
            await worker.publish_via_vpn(None, self.vpn, "@channel")
            self.assertEqual(len(FakeTunnel.opened), 4)
        self.assertIsNone(self.vpn.active)
        claim.assert_not_awaited()

    async def test_interrupted_transport_cannot_be_reused(self):
        self.vpn.candidates.pop()
        async with self.vpn.lease():
            self.vpn.invalidate()
        async with self.vpn.lease() as bot:
            self.assertIsNone(bot)
        self.assertEqual(FakeTunnel.closed, ["good"])

    async def test_connection_timeout_cleans_up(self):
        self.vpn.settings = Settings(connect=.01, retries=1)
        self.vpn.candidates.pop()

        @asynccontextmanager
        async def stalled(tunnel):
            try:
                await asyncio.sleep(10)
                yield
            finally:
                FakeTunnel.closed.append(tunnel.name)

        with patch.object(FakeTunnel, "open", stalled), self.assertLogs("app.backend.telegram_vpn"):
            async with self.vpn.lease() as bot:
                self.assertIsNone(bot)
        self.assertEqual(FakeTunnel.closed, ["good"])


class ConfigurationTests(unittest.TestCase):
    def test_manifest(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder)
            manifest = path / "profiles.json"
            manifest.write_text(json.dumps([{"file": "one.vless"}, {"file": "two.conf", "priority": 1}]))
            self.assertEqual([p.priority for p in profiles(path)], [100, 1])
            manifest.write_text('[{"file": "../secret"}]')
            with self.assertRaises(SystemExit):
                profiles(path)

    def test_provider_routes_and_scripts(self):
        wg, address, mtu = wireguard_config("[Interface]\nAddress=10.0.0.2/32,fd00::1/128\nPostUp=bad\nDNS=8.8.8.8")
        self.assertEqual((address, mtu), ("10.0.0.2/32", "1380"))
        self.assertEqual(wg, "[Interface]\n")
        ovpn = openvpn_config("client\ndev tun\nredirect-gateway def1\n<ca>\ndata\n</ca>")
        self.assertNotIn("redirect-gateway", ovpn)
        self.assertIn("remote-cert-tls server", ovpn)
        with self.assertRaises(ValueError):
            openvpn_config("client\nup /tmp/evil")

    def test_xray_keeps_only_vless(self):
        outbound = xray_config("vless://id@test.example:443?security=reality&pbk=key")["outbounds"][0]
        config = xray_config(json.dumps({"outbounds": [{"protocol": "freedom"}, outbound]}))
        self.assertEqual(config["outbounds"], [outbound])
        self.assertEqual(config["inbounds"][0]["listen"], "127.0.0.1")
        with self.assertRaises(ValueError):
            xray_config("vless://id@test.example:443?security=none")

    @patch.dict("os.environ", TELEGRAM_VPN_FAIL_CLOSED="false")
    def test_no_fail_open(self):
        with self.assertRaises(SystemExit):
            Settings.from_env()


class DeliveryTests(unittest.IsolatedAsyncioTestCase):
    @patch.object(worker, "format_post", return_value="test")
    @patch.object(worker, "claim", return_value={"id": 9, "text": "Открылась новая площадка", "keywords": []})
    async def test_retry_only_before_request_started(self, claim, format_post):
        from unittest.mock import Mock

        for started in (False, True):
            with self.subTest(started=started):
                db, bot, vpn = AsyncMock(), AsyncMock(), Mock()
                bot.session.started = started
                bot.send_message.side_effect = worker.TelegramNetworkError(method=Mock(), message="timeout")
                with self.assertLogs(worker.logger, level="WARNING"):
                    await worker.publish_next(db, bot, "@test", vpn)
                vpn.invalidate.assert_called_once()
                if started:
                    db.execute.assert_not_awaited()
                else:
                    self.assertEqual(db.execute.await_args.args[1], (worker.POLL_SECONDS, 9))


class TunnelDNSTests(unittest.IsolatedAsyncioTestCase):
    async def test_retry_uses_wireguard_dns(self):
        from app.backend.vpn_transport import TunnelDNS, profile_dns

        fallback = profile_dns("[Interface]\nDNS = fd00::1, 10.0.0.1 # private")
        resolver = TunnelDNS("1.1.1.1", fallback)
        resolver.query = AsyncMock(side_effect=[TimeoutError(), ["ok"]])
        self.assertEqual(await resolver.resolve("api.telegram.org", 443), ["ok"])
        self.assertEqual([call.args[0] for call in resolver.query.await_args_list], ["1.1.1.1", "10.0.0.1"])

    async def test_dns_failure_stays_in_tunnel(self):
        from app.backend.vpn_transport import TunnelDNS, TunnelDNSError
        from app.backend.telegram_vpn import error_chain

        resolver = TunnelDNS("1.1.1.1")
        resolver.query = AsyncMock(side_effect=TimeoutError("secret"))
        with self.assertRaises(TunnelDNSError) as caught:
            await resolver.resolve("api.telegram.org")
        self.assertEqual(resolver.query.await_count, 2)
        self.assertEqual(error_chain(caught.exception), "TunnelDNSError -> TimeoutError")

    async def test_check_defaults_to_proxy_without_profiles(self):
        from app.backend.telegram_vpn import check_connection

        with patch.dict("os.environ", {}, clear=True), patch("config.TELEGRAM_BOT_TOKEN", "123:test"), \
                patch("app.backend.telegram_vpn.profiles") as profiles_mock, \
                patch("app.backend.telegram_worker.create_bot") as create:
            await check_connection()
            profiles_mock.assert_not_called()
            create.return_value.__aenter__.return_value.get_me.assert_awaited_once()

    @patch.dict("os.environ", TELEGRAM_VPN_MODE="on_demand")
    async def test_check_only_gets_bot_identity(self):
        from app.backend.telegram_vpn import check_connection

        with patch("app.backend.telegram_vpn.Tunnel", FakeTunnel), patch("config.TELEGRAM_BOT_TOKEN", "123:test"), \
                patch("app.backend.telegram_vpn.profiles", return_value=[Profile(Path("check"), 1)]), \
                patch("app.backend.telegram_worker.claim") as claim:
            await check_connection()
            claim.assert_not_called()
            self.assertIn("check", FakeTunnel.closed)

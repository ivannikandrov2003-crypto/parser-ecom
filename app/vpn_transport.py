"""Linux transports owned by the isolated telegram container."""

import asyncio
import fcntl
import json
import os
import socket
import ssl
import tempfile
from contextlib import asynccontextmanager
from ipaddress import IPv4Address, ip_interface
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit

import dns.message
import dns.rdatatype
from aiogram import Bot
from aiogram.client.session.aiohttp import AiohttpSession
from aiohttp import ClientSession, TCPConnector, TraceConfig
from aiohttp.abc import AbstractResolver
from aiohttp_socks import ProxyConnector

DEVICE = "tg0"
TABLE = "51820"
SOCKS_PORT = 10808
DEVNULL = asyncio.subprocess.DEVNULL


def bound_socket(info):
    family, kind, proto, *_ = info
    sock = socket.socket(family, kind, proto)
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_BINDTODEVICE, DEVICE.encode() + b"\0")
        sock.setblocking(False)
        return sock
    except BaseException:
        sock.close()
        raise


class TunnelDNSError(OSError):
    """DNS through the tunnel failed before a Telegram request could start."""


class TunnelDNS(AbstractResolver):
    def __init__(self, server, fallback=None):
        self.servers = (str(IPv4Address(server)), str(IPv4Address(fallback or server)))

    async def resolve(self, host, port=0, family=socket.AF_INET):
        if host != "api.telegram.org":
            raise OSError("Unexpected Telegram destination")
        # A cold WireGuard handshake can outlast the first UDP query.
        for server in self.servers:
            try:
                return await self.query(server, host, port)
            except OSError as error:
                last_error = error
        raise TunnelDNSError("Tunnel DNS failed") from last_error

    async def query(self, server, host, port):
        loop = asyncio.get_running_loop()
        query = dns.message.make_query(host, "A")
        with bound_socket((socket.AF_INET, socket.SOCK_DGRAM, 0)) as sock:
            await loop.sock_connect(sock, (server, 53))
            await loop.sock_sendall(sock, query.to_wire())
            data = await asyncio.wait_for(loop.sock_recv(sock, 4096), 4)
        answer = dns.message.from_wire(data)
        if not query.is_response(answer):
            raise OSError("Invalid tunnel DNS response")
        addresses = [rr.address for section in answer.answer if section.rdtype == dns.rdatatype.A
                     for rr in section if IPv4Address(rr.address).is_global]
        if not addresses:
            raise OSError("No Telegram address")
        return [dict(hostname=host, host=ip, port=port, family=socket.AF_INET,
                     proto=socket.IPPROTO_TCP, flags=socket.AI_NUMERICHOST) for ip in addresses]

    async def close(self):
        pass


class TunnelSession(AiohttpSession):
    """Use only the selected connector. A lease serializes getMe and sendMessage."""

    def __init__(self, *, via_xray, fallback_dns=None):
        super().__init__(timeout=15)
        self.via_xray = via_xray
        self.fallback_dns = fallback_dns
        self.started = False

    async def create_session(self):
        if self._session is not None and not self._session.closed:
            return self._session
        context = ssl.create_default_context()
        if self.via_xray:
            connector = ProxyConnector.from_url(f"socks5://127.0.0.1:{SOCKS_PORT}", rdns=True, ssl=context)
        else:
            connector = TCPConnector(socket_factory=bound_socket, family=socket.AF_INET, ssl=context,
                                     resolver=TunnelDNS(os.getenv("TELEGRAM_VPN_DNS", "1.1.1.1"), self.fallback_dns))
        trace = TraceConfig()
        trace.on_request_start.append(self.request_start)
        trace.on_request_headers_sent.append(self.headers_sent)
        self._session = ClientSession(connector=connector, trace_configs=[trace])
        return self._session

    async def request_start(self, session, context, params):
        self.started = False

    async def headers_sent(self, session, context, params):
        # After this point an interruption could mean Telegram already received the post.
        self.started = True


def xray_config(data):
    if data.startswith("vless://"):
        uri = urlsplit(data)
        options = {k: v[0] for k, v in parse_qs(uri.query).items()}
        security = options.get("security", "tls")
        network = options.get("type", "tcp")
        if uri.scheme != "vless" or not uri.hostname or not uri.username or network not in ("tcp", "raw", "ws", "grpc"):
            raise ValueError
        tls = {"serverName": options.get("sni", uri.hostname), "fingerprint": options.get("fp", "chrome")}
        if security == "reality":
            tls.update(publicKey=options["pbk"], shortId=options.get("sid", ""))
        if "alpn" in options:
            tls["alpn"] = options["alpn"].split(",")
        stream = {"network": network, "security": security, security + "Settings": tls}
        if network == "ws":
            stream["wsSettings"] = {"path": options.get("path", "/"), "host": options.get("host", uri.hostname)}
        if network == "grpc":
            stream["grpcSettings"] = {"serviceName": options.get("serviceName", "")}
        user = {"id": unquote(uri.username), "encryption": options.get("encryption", "none"),
                "flow": options.get("flow", "")}
        outbound = {"protocol": "vless", "streamSettings": stream, "settings": {"vnext": [
            {"address": uri.hostname, "port": uri.port or 443, "users": [user]}]}}
    else:
        config = json.loads(data)
        outbound = next(o for o in config.get("outbounds", [config]) if o["protocol"] == "vless")
    stream = outbound["streamSettings"]
    if (stream.get("security") not in ("tls", "reality")
            or stream.get("tlsSettings", {}).get("allowInsecure")
            or "proxySettings" in outbound or "sockopt" in stream and "dialerProxy" in stream["sockopt"]):
        raise ValueError
    # Never inherit provider routing, direct fallback, listeners or management endpoints.
    return {"log": {"loglevel": "none"},
            "inbounds": [{"listen": "127.0.0.1", "port": SOCKS_PORT, "protocol": "socks",
                          "settings": {"auth": "noauth", "udp": False}}],
            "outbounds": [outbound]}


def profile_dns(data):
    for line in data.splitlines():
        key, _, value = line.partition("=")
        if key.strip().lower() == "dns":
            for item in value.split("#")[0].split(","):
                try:
                    return str(IPv4Address(item.strip()))
                except ValueError:
                    continue
    return None


def wireguard_config(data):
    lines, addresses, mtu = [], [], 1380
    for line in data.splitlines():
        key, _, value = line.partition("=")
        key, value = key.strip().lower(), value.split("#")[0].strip()
        if key == "address":
            addresses.extend(ip_interface(item.strip()) for item in value.split(","))
        elif key == "mtu":
            mtu = int(value)
        elif key not in ("dns", "table", "saveconfig", "preup", "postup", "predown", "postdown"):
            lines.append(line)
    address = next(ip for ip in addresses if ip.version == 4)
    return "\n".join(lines) + "\n", str(address), str(mtu)


# Only data and client options. Never run provider hooks, plugins, nested configs or scripts.
OVPN_OPTIONS = set("""
client tls-client proto remote remote-random remote-random-hostname resolv-retry nobind
persist-key persist-tun remote-cert-tls verify-x509-name cipher data-ciphers data-ciphers-fallback
auth auth-nocache auth-retry auth-user-pass ca cert key tls-auth tls-crypt tls-crypt-v2 key-direction
tls-version-min tls-version-max tls-cipher tls-ciphersuites reneg-sec tun-mtu mssfix fragment
keepalive ping ping-restart explicit-exit-notify sndbuf rcvbuf fast-io pull server-poll-timeout
connect-retry connect-timeout connect-retry-max verb mute mute-replay-warnings replay-window
compress comp-lzo allow-compression block-outside-dns setenv ignore-unknown-option
""".split())


def openvpn_config(data):
    result, block = [], None
    for raw in data.splitlines():
        line = raw.strip()
        if block:
            result.append(raw)
            if line == f"</{block}>":
                block = None
            continue
        if not line or line.startswith(("#", ";")):
            continue
        if line in ("<ca>", "<cert>", "<key>", "<tls-auth>", "<tls-crypt>", "<tls-crypt-v2>", "<auth-user-pass>"):
            block = line[1:-1]
            result.append(line)
            continue
        option = line.split()[0]
        if option in ("dev", "dev-type", "route", "route-ipv6", "redirect-gateway", "redirect-private",
                      "dhcp-option", "block-outside-dns", "verb", "setenv", "ignore-unknown-option"):
            continue
        if line == "auth-user-pass":
            line = "auth-user-pass credentials.txt"
        if option not in OVPN_OPTIONS or "\x00" in line:
            raise ValueError
        result.append(line)
    if block:
        raise ValueError
    return "\n".join(result) + "\nremote-cert-tls server\n"


async def terminate(process):
    if process.returncode is None:
        try:
            process.terminate()
            await asyncio.wait_for(process.wait(), 2)
        except TimeoutError:
            process.kill()
        except ProcessLookupError:
            pass
    await process.wait()


async def spawn(*args):
    return await asyncio.create_subprocess_exec(*args, stdin=DEVNULL, stdout=DEVNULL, stderr=DEVNULL,
                                                env={"PATH": "/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"})


async def command(*args, check=True):
    proc = await spawn(*args)
    try:
        if await proc.wait() and check:
            raise RuntimeError(f"{args[0]} failed")
    finally:
        await terminate(proc)


class Tunnel:
    def __init__(self, path, token):
        self.path = path
        self.token = token
        self.proc = self.bot = None
        self.device = self.rule = False

    def alive(self):
        if self.proc and self.proc.returncode is not None:
            return False
        if not self.device:
            return True
        try:
            state = Path("/sys/class/net", DEVICE, "operstate").read_text().strip()
            return state in ("up", "unknown")
        except OSError:
            return False

    async def handshake_status(self):
        if not self.device or self.path.suffix != ".conf":
            return ""
        try:
            proc = await asyncio.create_subprocess_exec(
                "wg", "show", DEVICE, "latest-handshakes",
                stdout=asyncio.subprocess.PIPE, stderr=DEVNULL,
            )
            try:
                output, _ = await asyncio.wait_for(proc.communicate(), 1)
            finally:
                await terminate(proc)
            if not proc.returncode:
                # Only report whether a handshake occurred. Never log peer keys.
                if any(int(line.split()[-1]) for line in output.splitlines() if line.strip()):
                    return ", WireGuard handshake был"
                return ", WireGuard handshake отсутствует"
        except (OSError, ValueError):
            pass
        return ""

    async def start(self, data, tmp):
        fallback_dns = None
        config = tmp / "client.conf"
        if self.path.suffix in (".json", ".vless"):
            config = tmp / "client.json"
            config.write_text(json.dumps(xray_config(data)))
            self.proc = await spawn("xray", "run", "-format", "json", "-config", str(config))
            while self.alive():
                try:
                    _, writer = await asyncio.open_connection("127.0.0.1", SOCKS_PORT)
                    writer.close()
                    await writer.wait_closed()
                    return TunnelSession(via_xray=True)
                except OSError:
                    await asyncio.sleep(.1)
            raise ConnectionError
        if self.path.suffix == ".conf":
            fallback_dns = profile_dns(data)
            content, address, mtu = wireguard_config(data)
            config.write_text(content)
            await command("ip", "link", "add", DEVICE, "type", "wireguard")
            self.device = True
            await command("wg", "setconf", DEVICE, str(config))
            await command("ip", "addr", "add", address, "dev", DEVICE, "noprefixroute")
            await command("ip", "link", "set", DEVICE, "mtu", mtu, "up")
        elif self.path.suffix == ".ovpn":
            config.write_text(openvpn_config(data))
            log = tmp / "openvpn.log"
            self.proc = await spawn("openvpn", "--cd", str(self.path.parent), "--config", str(config),
                                    "--dev", DEVICE, "--dev-type", "tun", "--route-noexec", "--route-nopull",
                                    "--script-security", "1", "--verb", "3", "--log", str(log))
            while self.proc.returncode is None:
                if log.exists() and b"Initialization Sequence Completed" in log.read_bytes():
                    self.device = True
                    break
                await asyncio.sleep(.15)
            if not self.device:
                raise ConnectionError
        else:
            raise ValueError
        await command("ip", "route", "add", "default", "dev", DEVICE, "table", TABLE)
        await command("ip", "rule", "add", "priority", TABLE, "oif", DEVICE, "lookup", TABLE)
        self.rule = True
        return TunnelSession(via_xray=False, fallback_dns=fallback_dns)

    @asynccontextmanager
    async def open(self):
        with self.path.open() as source, tempfile.TemporaryDirectory() as temp:
            fcntl.flock(source, fcntl.LOCK_EX | fcntl.LOCK_NB)
            try:
                session = await self.start(source.read().strip(), Path(temp))
                self.bot = Bot(self.token, session=session)
                async with self.bot:
                    yield self
            finally:
                if self.rule:
                    await command("ip", "rule", "del", "priority", TABLE, "oif", DEVICE, "lookup", TABLE, check=False)
                if self.proc:
                    await terminate(self.proc)
                if self.device:
                    await command("ip", "link", "delete", DEVICE, check=False)

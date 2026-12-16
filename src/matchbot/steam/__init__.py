import asyncio
import base64
import functools
import logging
import struct
import time
import zlib
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor

import gevent.socket
import gevent.ssl
import requests
import websocket
import zstandard
from Cryptodome.Cipher import PKCS1_v1_5
from Cryptodome.PublicKey import RSA
from steam.client import EResult, SteamClient
from steam.client.cdn import CDNClient
from steam.core.cm import CMServerList
from steam.core.connection import Connection
from steam.core.crypto import symmetric_decrypt
from steam.core.msg import MsgProto
from steam.enums import EOSType
from steam.enums.emsg import EMsg
from steam.protobufs import steammessages_auth_pb2 as auth_pb2
from steam.protobufs.steammessages_clientserver_login_pb2 import CMsgClientHello
from steam.steamid import SteamID
from steam.utils import ip4_to_int

# Results that say Steam cannot handle the login right now (maintenance, outage,
# overloaded server), not that the credentials or the token are bad.
UNAVAILABLE_RESULTS = frozenset(
    {
        EResult.NoConnection,
        EResult.Busy,
        EResult.Timeout,
        EResult.ServiceUnavailable,
        EResult.TryAnotherCM,
    }
)


class SteamAuthError(Exception):
    pass


class SteamUnavailableError(SteamAuthError):
    """Steam cannot be reached or turns logins away without judging the
    credentials. Usually an outage, worth retrying later; if it persists while
    Steam works elsewhere, Steam may have changed its login protocol."""

    def __init__(self, result: EResult):
        self.result = result
        super().__init__(f"Steam login currently not possible ({result.name})")


class SteamAuthenticationService:
    """Steam's credential login (IAuthenticationService) that issues refresh tokens.

    Plain password logons to the CM servers (what `SteamClient.login` sends) are
    rejected with `InvalidPassword` even for correct credentials, so a refresh
    token has to be obtained here and used for the CM logon instead.
    """

    API_URL = "https://api.steampowered.com/IAuthenticationService/"
    PLATFORM_TYPE_STEAM_CLIENT = 1
    OS_TYPE_WINDOWS_10 = -500
    CONFIRMATION_NONE = 1
    POLL_ATTEMPTS = 10

    @classmethod
    def _call(cls, method: str, request, response_cls, http_get=False):
        data = {
            "input_protobuf_encoded": base64.b64encode(
                request.SerializeToString()
            ).decode()
        }
        url = f"{cls.API_URL}{method}/v1"
        try:
            if http_get:
                response = requests.get(url, params=data, timeout=20)
            else:
                response = requests.post(url, data=data, timeout=20)
        except (requests.ConnectionError, requests.Timeout) as e:
            raise SteamUnavailableError(EResult.NoConnection) from e
        if response.status_code >= 500:
            raise SteamUnavailableError(EResult.ServiceUnavailable)
        response.raise_for_status()
        eresult = int(response.headers.get("x-eresult", EResult.OK))
        if eresult in UNAVAILABLE_RESULTS:
            raise SteamUnavailableError(EResult(eresult))
        if eresult != EResult.OK:
            raise SteamAuthError(f"{method} failed: {repr(EResult(eresult))}")
        result = response_cls()
        result.ParseFromString(response.content)
        return result

    @classmethod
    def get_refresh_token(cls, username: str, password: str) -> str:
        key = cls._call(
            "GetPasswordRSAPublicKey",
            auth_pb2.CAuthentication_GetPasswordRSAPublicKey_Request(
                account_name=username
            ),
            auth_pb2.CAuthentication_GetPasswordRSAPublicKey_Response,
            http_get=True,
        )
        rsa_key = RSA.construct(
            (int(key.publickey_mod, 16), int(key.publickey_exp, 16))
        )
        encrypted_password = base64.b64encode(
            PKCS1_v1_5.new(rsa_key).encrypt(password.encode())
        ).decode()

        request = auth_pb2.CAuthentication_BeginAuthSessionViaCredentials_Request(
            account_name=username,
            encrypted_password=encrypted_password,
            encryption_timestamp=key.timestamp,
            persistence=1,
            website_id="Client",
        )
        request.device_details.device_friendly_name = "discord-aoe2-matchbot"
        request.device_details.platform_type = cls.PLATFORM_TYPE_STEAM_CLIENT
        request.device_details.os_type = cls.OS_TYPE_WINDOWS_10
        session = cls._call(
            "BeginAuthSessionViaCredentials",
            request,
            auth_pb2.CAuthentication_BeginAuthSessionViaCredentials_Response,
        )
        confirmations = [c.confirmation_type for c in session.allowed_confirmations]
        if confirmations and cls.CONFIRMATION_NONE not in confirmations:
            raise SteamAuthError(
                "Two-factor authentication not supported. "
                "Please deactivate both email 2FA and steam guard!"
            )

        for _ in range(cls.POLL_ATTEMPTS):
            status = cls._call(
                "PollAuthSessionStatus",
                auth_pb2.CAuthentication_PollAuthSessionStatus_Request(
                    client_id=session.client_id,
                    request_id=session.request_id,
                ),
                auth_pb2.CAuthentication_PollAuthSessionStatus_Response,
            )
            if status.refresh_token:
                return status.refresh_token
            time.sleep(max(1, session.interval))
        raise SteamAuthError("No refresh token received.")


class DepotClient(CDNClient):
    """Downloads single files of an app's depots from the Steam CDN.

    Works around two incompatibilities of the `steam` library with the
    current Steam backend: depot manifests are listed as {"gid": ...} dicts
    and need a manifest request code (`get_manifests` breaks on both), and
    chunks are compressed with zstd ("VSZa"), which `get_chunk` cannot read.
    """

    def get_chunk(self, app_id, depot_id, chunk_id):
        if (depot_id, chunk_id) in self._chunk_cache:
            return self._chunk_cache[(depot_id, chunk_id)]
        resp = self.cdn_cmd("depot", f"{depot_id}/chunk/{chunk_id}")
        data = symmetric_decrypt(resp.content, self.get_depot_key(app_id, depot_id))
        if data[:4] != b"VSZa":
            return super().get_chunk(app_id, depot_id, chunk_id)
        # "VSZa", CRC32 of the decompressed data, zstd frame, footer.
        (checksum,) = struct.unpack_from("<I", data, 4)
        data = zstandard.ZstdDecompressor().decompressobj().decompress(data[8:])
        if zlib.crc32(data) != checksum:
            raise ValueError(f"VSZa: CRC32 mismatch in chunk {chunk_id}")
        self._chunk_cache[(depot_id, chunk_id)] = data
        return data

    def read_file(self, app_id: int, path: str, branch: str = "public") -> bytes:
        """Contents of the file at `path` (relative to the install dir) from
        the first depot of the app that contains it."""
        path = path.replace("\\", "/").lower()
        for depot_id, info in self.get_app_depot_info(app_id).items():
            if not str(depot_id).isdigit() or not isinstance(info, dict):
                continue
            manifest = info.get("manifests", {}).get(branch)
            if not manifest:
                continue
            gid = int(manifest["gid"] if isinstance(manifest, dict) else manifest)
            try:
                code = self.get_manifest_request_code(app_id, int(depot_id), gid)
                depot = self.get_manifest(
                    app_id, int(depot_id), gid, manifest_request_code=code
                )
            except Exception:
                # Depots of DLCs or platforms the account does not own.
                continue
            for file in depot.iter_files():
                if file.filename.replace("\\", "/").lower() == path:
                    return file.read()
        raise FileNotFoundError(f"{path} not found in the depots of app {app_id}.")


class WebSocketConnection(Connection):
    """CM connection over a TLS WebSocket, one binary frame per message.

    The `steam` library only has TCP, on which the CMs stopped accepting
    logons in December 2026. TLS replaces the library's own channel encryption.
    The sockets are gevent's, so that waiting does not block other greenlets.
    """

    # For the TCP, TLS and WebSocket handshakes, each.
    CONNECT_TIMEOUT_SECONDS = 10

    _websocket: websocket.WebSocket

    def _new_socket(self):
        # IPv4 only: the logon message contains the local address as IPv4.
        self.socket = gevent.socket.socket(
            gevent.socket.AF_INET, gevent.socket.SOCK_STREAM
        )

    def _connect(self, server_addr):
        host, port = server_addr
        try:
            self.socket.settimeout(self.CONNECT_TIMEOUT_SECONDS)
            self.socket.connect(server_addr)
            context = gevent.ssl.SSLContext(gevent.ssl.PROTOCOL_TLS_CLIENT)
            context.load_default_certs()
            self.socket = context.wrap_socket(self.socket, server_hostname=host)
            self._websocket = websocket.create_connection(
                f"wss://{host}:{port}/cmsocket/",
                timeout=self.CONNECT_TIMEOUT_SECONDS,
                socket=self.socket,
            )
            self._websocket.settimeout(None)
        except (OSError, websocket.WebSocketException) as e:
            self.socket.close()
            # The only exception `Connection.connect` expects.
            raise OSError(f"WebSocket connection failed: {e}") from e

    def _reader_loop(self):
        while True:
            try:
                opcode, data = self._websocket.recv_data()
            except (OSError, websocket.WebSocketException):
                opcode, data = websocket.ABNF.OPCODE_CLOSE, b""
            if opcode == websocket.ABNF.OPCODE_CLOSE:
                self.disconnect()
                return
            self.recv_queue.put(data)

    def _writer_loop(self):
        while True:
            message = self.send_queue.get()
            try:
                self._websocket.send_binary(message)
            except (OSError, websocket.WebSocketException):
                self.disconnect()
                return


class WebSocketServerList(CMServerList):
    """CM servers that accept WebSocket connections, as (host, port)."""

    URL = "https://api.steampowered.com/ISteamDirectory/GetCMListForConnect/v1/"
    MAX_AGE_SECONDS = 60 * 60
    # Steam lists the best servers for the caller's location first.
    MAX_SERVERS = 20

    def bootstrap_from_webapi(self, cell_id=0):
        params = {"cellid": cell_id, "cmtype": "websockets"}
        try:
            response = requests.get(self.URL, params=params, timeout=10)
            response.raise_for_status()
            servers = [
                (host, int(port))
                for host, _, port in (
                    server["endpoint"].rpartition(":")
                    for server in response.json()["response"]["serverlist"]
                    if server["type"] == "websockets"
                    and server["realm"] == "steamglobal"
                )
            ]
        except (requests.RequestException, KeyError, ValueError) as e:
            self._LOG.warning(f"Failed to get the Steam server list: {e!r}")
            return False
        if not servers:
            return False
        self.clear()
        self.merge_list(servers[: self.MAX_SERVERS])
        return True

    def bootstrap_from_dns(self):
        # Only knows TCP servers.
        return False

    def refresh(self):
        """Gets a new list when the current one is old or used up. Keeps the
        servers when that fails."""
        usable = any(s["quality"] == self.Good for s in self.list.values())
        if usable and time.time() - self.last_updated < self.MAX_AGE_SECONDS:
            return
        if not self.bootstrap_from_webapi() and not usable:
            self.reset_all()


class SteamClientWithout2FA(SteamClient):
    # CM servers tried per login (5-10 s each) before giving up.
    CONNECT_RETRIES = 3
    PROTOCOL_VERSION = 65580
    EMSG_CLIENT_HELLO = 9805

    logger: logging.Logger
    username: str = ""
    password: str = ""

    def __init__(
        self,
        username: str,
        password: str,
        logger: logging.Logger | None = None,
    ):
        super().__init__()
        self.connection = WebSocketConnection()
        self.cm_servers = WebSocketServerList()
        self.username = username
        self.password = password
        self._refresh_token = None
        self.logger = logger or logging.getLogger()
        self._register_event_handlers()

    def login(self):  # pyright: ignore[reportIncompatibleMethodOverride]
        """Result of the login. UNAVAILABLE_RESULTS are left to the caller to
        report, other failures are logged here."""
        self.logger.debug(f"Logging in as {self.username}...")
        result = EResult.Fail
        for _ in range(2):
            if not self._refresh_token:
                try:
                    self._refresh_token = SteamAuthenticationService.get_refresh_token(
                        self.username, self.password
                    )
                except SteamUnavailableError as e:
                    return e.result
                except Exception as e:
                    self.logger.error(f"Steam authentication failed: {e}")
                    return EResult.Fail
            result = self._login_with_refresh_token()
            if result == EResult.OK:
                return result
            if result in UNAVAILABLE_RESULTS:
                # Says nothing about the token: keep it, so that retries during
                # an outage do not each make new password logins.
                self.logger.debug(f"Steam login: {result!r}")
                continue
            # Token may have expired or been revoked, fetch a new one once.
            self._refresh_token = None
        if result in UNAVAILABLE_RESULTS:
            return result
        self.logger.error(f"Login failed: {repr(result)}")
        return result

    def ensure_login(self):
        """`login` that raises SteamUnavailableError or SteamAuthError."""
        result = self.login()
        if result in UNAVAILABLE_RESULTS:
            raise SteamUnavailableError(result)
        if result != EResult.OK:
            raise SteamAuthError("Steam login failed.")

    def read_depot_file(self, app_id: int, path: str) -> bytes:
        """Downloads one file of an owned app from the Steam CDN, without
        installing the app. Logs in if needed and out again afterwards."""
        logged_in_here = not self.logged_on
        if logged_in_here:
            self.ensure_login()
        try:
            return DepotClient(self).read_file(app_id, path)
        finally:
            if logged_in_here:
                self.logout()

    def connect(self, *args, **kwargs):
        self.cm_servers.refresh()
        if not super().connect(*args, **kwargs):
            return False
        hello = CMsgClientHello(protocol_version=self.PROTOCOL_VERSION)
        # The library does not know this message, hence the manual framing:
        # message id with the protobuf flag, header length (no header), body.
        self.connection.put_message(
            struct.pack("<II", self.EMSG_CLIENT_HELLO | 0x80000000, 0)
            + hello.SerializeToString()
        )
        # Encrypted by TLS, there is no handshake to wait for.
        self.channel_secured = True
        return True

    def _handle_cm_list(self, msg):
        """Ignores the servers sent after a logon, they are TCP servers."""

    def _pre_login(self) -> EResult:
        """`SteamClient._pre_login` without its unbounded waits (`connect()`
        retries forever by default)."""
        if self.logged_on:
            raise RuntimeError("Already logged on")
        connecting = self.connected or self._connecting
        if not connecting and not self.connect(retry=self.CONNECT_RETRIES):
            return EResult.NoConnection
        return EResult.OK

    def _login_with_refresh_token(self) -> EResult:
        """Same logon message as `SteamClient.login`, authenticated by the refresh token."""
        eresult = self._pre_login()
        if eresult != EResult.OK:
            return eresult

        message = MsgProto(EMsg.ClientLogon)
        message.header.steamid = SteamID(type="Individual", universe="Public")
        message.body.protocol_version = self.PROTOCOL_VERSION
        message.body.client_package_version = 1561159470
        message.body.client_os_type = EOSType.Windows10
        message.body.client_language = "english"
        message.body.should_remember_password = True
        message.body.supports_rate_limit_response = True
        message.body.chat_mode = self.chat_mode
        message.body.obfuscated_private_ip.v4 = (
            ip4_to_int(self.connection.local_address) ^ 0xF00DBAAD
        )
        message.body.account_name = self.username
        message.body.access_token = self._refresh_token
        self.send(message)

        response = self.wait_msg(EMsg.ClientLogOnResponse, timeout=30)
        if response is None:
            self.disconnect()
            return EResult.Timeout
        if response.body.eresult == EResult.OK:
            self.sleep(0.5)
        return EResult(response.body.eresult)

    def _register_event_handlers(self):
        def event_handler(event: str):
            def decorator(func):
                @functools.wraps(func)
                def wrapper(*args, **kwargs):
                    self.logger.debug(f"Event: {event}")
                    return func(*args, **kwargs)

                self.on(event, wrapper)
                return wrapper

            return decorator

        @event_handler(self.EVENT_ERROR)
        def _handle_error(result):
            self.logger.error(f"Error: {repr(result)}")

        @event_handler(self.EVENT_CHANNEL_SECURED)
        def _handle_channel_secured():
            if self.relogin_available:
                self.logger.info("Session expired. Re-login...")
                self.relogin()

        @event_handler(self.EVENT_AUTH_CODE_REQUIRED)
        def _handle_auth_code_required(is_2fa, code_mismatch):
            msg = (
                "Two-factor authentication not supported. "
                "Please deactivate both email 2FA and steam guard!"
            )
            self.logger.error(msg)

        @event_handler(self.EVENT_LOGGED_ON)
        def _handle_logged_on():
            msg = (
                "Logged in to Steam account successfully.\n"
                f"SteamID: {self.steam_id.as_64}\n"
                f"Community Profile: {self.steam_id.community_url}"
            )
            self.logger.debug(msg)

        @event_handler(self.EVENT_RECONNECT)
        def _handle_reconnect(delay):
            self.logger.debug(f"Reconnecting in {delay} seconds...")

        @event_handler(self.EVENT_CONNECTED)
        def _handle_connected():
            self.logger.debug(f"Connected to {self.current_server_addr}")

        @event_handler(self.EVENT_DISCONNECTED)
        def _handle_disconnected():
            self.logger.debug("Disconnected.")


class SteamThread:
    """A `SteamClientWithout2FA` that lives in a thread of its own.

    The steam library is built on gevent: its blocking calls run gevent's hub
    in the calling thread, so made from the asyncio event loop they stall it
    (and Discord's heartbeat) for as long as Steam takes. gevent objects are
    bound to the thread that created them, so the client is created in the
    worker thread too and must only be used through `run`.
    """

    # Upper bound for one call; the thread itself cannot be interrupted, but
    # the client's own timeouts end every call well before this.
    CALL_TIMEOUT_SECONDS = 5 * 60

    client: SteamClientWithout2FA

    def __init__(
        self,
        username: str,
        password: str,
        logger: logging.Logger | None = None,
    ):
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="steam")
        self.client = self._executor.submit(
            SteamClientWithout2FA, username, password, logger
        ).result()

    async def run[T](self, func: Callable[..., T], *args) -> T:
        """`func(client, *args)` in the Steam thread."""
        future = asyncio.get_running_loop().run_in_executor(
            self._executor, func, self.client, *args
        )
        return await asyncio.wait_for(future, self.CALL_TIMEOUT_SECONDS)

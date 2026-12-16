"""Steam login and its handling of refresh tokens, without network."""

import struct

import gevent
import pytest
import requests
from steam.enums import EResult
from steam.enums.emsg import EMsg

from matchbot import steam
from matchbot.steam import (
    SteamAuthenticationService,
    SteamAuthError,
    SteamClientWithout2FA,
    SteamUnavailableError,
    WebSocketConnection,
    WebSocketServerList,
)


@pytest.fixture
def login(monkeypatch):
    """A client whose CM logons return `results` in order, and the refresh
    tokens that were requested and used."""

    class Login:
        results: list[EResult] = []
        requested = 0
        used: list[str] = []

    state = Login()
    state.used = []

    def get_refresh_token(username, password):
        state.requested += 1
        return f"token{state.requested}"

    def logon(client):
        state.used.append(client._refresh_token)
        return state.results.pop(0)

    monkeypatch.setattr(
        SteamAuthenticationService, "get_refresh_token", get_refresh_token
    )
    monkeypatch.setattr(SteamClientWithout2FA, "_login_with_refresh_token", logon)
    state.client = SteamClientWithout2FA("user", "password")
    return state


def test_outage_keeps_the_refresh_token(login, caplog):
    login.results = [EResult.ServiceUnavailable, EResult.TryAnotherCM] * 2
    for _ in range(2):
        with pytest.raises(SteamUnavailableError):
            login.client.ensure_login()
    assert login.requested == 1
    assert login.used == ["token1"] * 4
    assert not [r for r in caplog.records if r.levelname == "ERROR"]


def test_rejected_token_is_replaced_once(login):
    login.results = [EResult.AccessDenied, EResult.OK]
    login.client.ensure_login()
    assert login.used == ["token1", "token2"]


def test_rejected_login_is_an_error(login, caplog):
    login.results = [EResult.AccessDenied] * 2
    with pytest.raises(SteamAuthError) as error:
        login.client.ensure_login()
    assert not isinstance(error.value, SteamUnavailableError)
    assert "Login failed" in caplog.text


def test_unreachable_web_api_is_an_outage(monkeypatch):
    def get(*args, **kwargs):
        raise requests.ConnectionError("down")

    monkeypatch.setattr(steam.requests, "get", get)
    client = SteamClientWithout2FA("user", "password")
    assert client.login() == EResult.NoConnection


class FakeWebSocket:
    """Delivers `frames`, then a close frame, and records what is sent."""

    def __init__(self, frames=()):
        self.frames = [(steam.websocket.ABNF.OPCODE_BINARY, f) for f in frames]
        self.frames.append((steam.websocket.ABNF.OPCODE_CLOSE, b""))
        self.sent = []

    def recv_data(self):
        gevent.sleep(0.01)
        return self.frames.pop(0)

    def send_binary(self, data):
        self.sent.append(data)


class FakeSocket:
    closed = False

    def close(self):
        self.closed = True


def connect_fake(monkeypatch, connection, fake):
    def new_socket():
        connection.socket = FakeSocket()

    def connect(server_addr):
        connection._websocket = fake

    monkeypatch.setattr(connection, "_new_socket", new_socket)
    monkeypatch.setattr(connection, "_connect", connect)


def test_websocket_frames_are_messages(monkeypatch):
    fake = FakeWebSocket([b"one", b"two"])
    connection = WebSocketConnection()
    connect_fake(monkeypatch, connection, fake)
    assert connection.connect(("cm", 443))
    connection.put_message(b"hello")
    messages = iter(connection)
    assert [next(messages), next(messages)] == [b"one", b"two"]
    # The close frame ends the connection and the message iterator.
    assert list(messages) == []
    assert connection.socket.closed
    assert fake.sent == [b"hello"]


def test_failed_websocket_handshake_is_a_failed_connect(monkeypatch):
    connection = WebSocketConnection()

    class Socket(FakeSocket):
        def settimeout(self, timeout):
            pass

        def connect(self, server_addr):
            raise steam.websocket.WebSocketException("bad handshake")

    sock = Socket()
    monkeypatch.setattr(connection, "_new_socket", lambda: None)
    connection.socket = sock
    assert connection.connect(("cm", 443)) is False
    assert sock.closed


def test_connect_says_hello(monkeypatch):
    client = SteamClientWithout2FA("user", "password")
    client.cm_servers.merge_list([("cm", 443)])
    fake = FakeWebSocket()
    connect_fake(monkeypatch, client.connection, fake)
    assert client.connect(retry=1)
    assert client.channel_secured
    gevent.sleep(0)
    (hello,) = fake.sent
    assert hello[:8] == struct.pack("<II", 9805 | 0x80000000, 0)
    client.disconnect()


def server(endpoint, type="websockets", realm="steamglobal"):
    return {"endpoint": endpoint, "type": type, "realm": realm}


@pytest.fixture
def directory(monkeypatch):
    """The server list Steam returns; None = unreachable."""
    state = {"servers": [], "requests": 0}

    class Response:
        def raise_for_status(self):
            pass

        def json(self):
            return {"response": {"serverlist": state["servers"]}}

    def get(*args, **kwargs):
        state["requests"] += 1
        if state["servers"] is None:
            raise requests.ConnectionError("down")
        return Response()

    monkeypatch.setattr(steam.requests, "get", get)
    return state


def test_server_list_keeps_websocket_servers(directory):
    directory["servers"] = [
        server("a.example:443"),
        server("1.2.3.4:27017", type="netfilter"),
        server("b.example:27018", realm="steamchina"),
    ]
    servers = WebSocketServerList()
    servers.refresh()
    assert list(servers) == [("a.example", 443)]
    servers.refresh()
    assert directory["requests"] == 1


def test_used_up_server_list_survives_an_outage(directory):
    directory["servers"] = [server("a.example:443")]
    servers = WebSocketServerList()
    servers.refresh()
    servers.mark_bad(("a.example", 443))
    directory["servers"] = None
    servers.refresh()
    assert directory["requests"] == 2
    assert list(servers) == [("a.example", 443)]


def test_tcp_servers_sent_by_steam_are_ignored():
    client = SteamClientWithout2FA("user", "password")
    client.cm_servers.merge_list([("a.example", 443)])
    client.emit(EMsg.ClientCMList, object())
    gevent.sleep(0)
    assert list(client.cm_servers) == [("a.example", 443)]

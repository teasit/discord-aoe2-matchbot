"""Steam login and its handling of refresh tokens, without network."""

import pytest
import requests
from steam.enums import EResult

from matchbot import steam
from matchbot.steam import (
    SteamAuthenticationService,
    SteamAuthError,
    SteamClientWithout2FA,
    SteamUnavailableError,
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

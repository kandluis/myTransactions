from datetime import date
import subprocess
import empower
import pytest


def test_api_request_non_ok_status(mocker):
    session = mocker.MagicMock()
    response = mocker.MagicMock()
    response.status_code = 404
    response.headers = {}
    session.request.return_value = response
    pc = empower.PersonalCapital()
    pc.session = session

    with pytest.raises(RuntimeError):
        pc._api_request("get", "/test")

    assert session.request.call_args.kwargs["timeout"] == (
        empower.DEFAULT_HTTP_TIMEOUT_SECONDS
    )


def test_api_request_non_json_response(mocker):
    session = mocker.MagicMock()
    response = mocker.MagicMock()
    response.status_code = 200
    response.headers = {"content-type": "text/html"}
    session.request.return_value = response
    pc = empower.PersonalCapital()
    pc.session = session

    with pytest.raises(RuntimeError):
        pc._api_request("get", "/test")


def test_api_request_cloudflare_challenge_has_concise_error(mocker, caplog):
    session = mocker.MagicMock()
    response = mocker.MagicMock()
    response.status_code = 403
    response.headers = {
        "cf-mitigated": "challenge",
        "cf-ray": "test-ray-SJC",
        "content-type": "text/html",
    }
    response.text = "<html>large challenge response that must not be logged</html>"
    session.request.return_value = response
    pc = empower.PersonalCapital()
    pc.session = session

    with pytest.raises(
        empower.PersonalCapitalCloudflareChallengeException,
        match="Ray test-ray-SJC",
    ):
        pc._api_request("post", "/api/newaccount/getAccounts2")

    assert "large challenge response" not in caplog.text
    assert "test-ray-SJC" in caplog.text


def test_api_request_success_false_sanitizes_tokens(mocker):
    session = mocker.MagicMock()
    response = mocker.MagicMock()
    response.status_code = 200
    response.headers = {"content-type": "application/json"}
    response.text = (
        '{"spHeader": {"success": false, "csrf": "secret-csrf", '
        '"userGuid": "secret-guid", "errors": [{"code": 500, "message": "oops"}]}}'
    )
    session.request.return_value = response
    pc = empower.PersonalCapital()
    pc.session = session

    with pytest.raises(RuntimeError) as exc:
        pc._api_request("get", "/test")
    assert "secret-csrf" not in str(exc.value)
    assert "secret-guid" not in str(exc.value)


def test_api_request_expired_session(mocker):
    session = mocker.MagicMock()
    response = mocker.MagicMock()
    response.status_code = 200
    response.headers = {"content-type": "application/json"}
    response.text = '{"spHeader": {"success": false, "errors": [{"code": 201}]}}'
    session.request.return_value = response
    pc = empower.PersonalCapital()
    pc.session = session

    with pytest.raises(empower.PersonalCapitalSessionExpiredException):
        pc._api_request("get", "/test")


def test_login(mocker):
    pc = empower.PersonalCapital()
    mock_session = mocker.MagicMock()
    pc.session = mock_session

    mock_auth_response = mocker.MagicMock()
    mock_auth_response.json.return_value = {"success": True, "idToken": "test_token"}
    mock_session.post.return_value = mock_auth_response

    mock_token_response = {
        "spHeader": {
            "success": False,
            "errors": [{"code": 200, "message": "Authorization required."}],
            "csrf": "test_csrf",
        }
    }
    mocker.patch.object(pc, "_api_request", return_value=mock_token_response)

    mocker.patch("empower.sys.stdin.isatty", return_value=True)
    mocker.patch("empower.input", return_value="123456")

    pc.login("test_email", "test_password")

    mock_session.post.assert_called_once()
    assert mock_session.post.call_args.kwargs["timeout"] == (
        empower.DEFAULT_HTTP_TIMEOUT_SECONDS
    )
    pc._api_request.assert_any_call(
        "post",
        "/api/credential/authenticateToken",
        data={"idToken": "test_token"},
        check_success=False,
    )
    pc._api_request.assert_any_call(
        "post", "/api/credential/challengeSmsFreemium", mocker.ANY
    )
    pc._api_request.assert_any_call(
        "post", "/api/credential/authenticateSmsFreemium", mocker.ANY
    )
    assert pc._email == "test_email"
    assert pc._csrf == "test_csrf"


def test_sms_command_runs_without_shell_and_with_timeout(mocker, monkeypatch):
    pc = empower.PersonalCapital()
    monkeypatch.delenv("SMS_CODE", raising=False)
    monkeypatch.setenv("SMS_COMMAND", "echo 654321")
    check_output = mocker.patch.object(
        subprocess, "check_output", return_value=b"654321\n"
    )
    assert pc._read_sms_code() == "654321"
    check_output.assert_called_once_with(
        ["echo", "654321"],
        shell=False,
        timeout=empower.SMS_COMMAND_TIMEOUT_SECONDS,
    )


def test_get_transaction_data_computes_end_date_at_call_time(mocker):
    pc = empower.PersonalCapital()
    req = mocker.patch.object(
        pc, "_api_request", return_value={"spData": {"transactions": []}}
    )
    pc.get_transaction_data(start_date=date(2026, 1, 1))
    assert req.call_args.kwargs["data"]["startDate"] == "2026-01-01"
    assert req.call_args.kwargs["data"]["endDate"]


def test_login_preserves_cloudflare_challenge(mocker):
    pc = empower.PersonalCapital()
    mock_response = mocker.MagicMock()
    mock_response.status_code = 403
    mock_response.headers = {
        "cf-mitigated": "challenge",
        "cf-ray": "login-ray-SJC",
    }
    pc.session = mocker.MagicMock()
    pc.session.post.return_value = mock_response

    with pytest.raises(
        empower.PersonalCapitalCloudflareChallengeException,
        match="login-ray-SJC",
    ):
        pc.login("test_email", "test_password")

    mock_response.raise_for_status.assert_not_called()


def test_login_requires_noninteractive_sms_source_when_headless(mocker, monkeypatch):
    pc = empower.PersonalCapital()
    mock_session = mocker.MagicMock()
    pc.session = mock_session

    mock_auth_response = mocker.MagicMock()
    mock_auth_response.json.return_value = {"success": True, "idToken": "test_token"}
    mock_session.post.return_value = mock_auth_response

    mock_token_response = {
        "spHeader": {
            "success": False,
            "errors": [{"code": 200, "message": "Authorization required."}],
            "csrf": "test_csrf",
        }
    }
    mocker.patch.object(pc, "_api_request", return_value=mock_token_response)
    monkeypatch.delenv("SMS_CODE", raising=False)
    monkeypatch.delenv("SMS_COMMAND", raising=False)
    mocker.patch("empower.sys.stdin.isatty", return_value=False)

    with pytest.raises(RuntimeError, match="SMS authentication required"):
        pc.login("test_email", "test_password")


def test_is_logged_in_false():
    pc = empower.PersonalCapital()
    assert not pc.is_logged_in()


def test_is_logged_in_true(mocker):
    pc = empower.PersonalCapital()
    pc._email = "test@test.com"
    mocker.patch.object(pc, "get_account_data")
    assert pc.is_logged_in()
    pc.get_account_data.assert_called_once()


def test_is_logged_in_session_expired(mocker):
    pc = empower.PersonalCapital()
    pc._email = "test@test.com"
    mocker.patch.object(
        pc,
        "get_account_data",
        side_effect=empower.PersonalCapitalSessionExpiredException,
    )
    assert not pc.is_logged_in()
    pc.get_account_data.assert_called_once()


def test_is_logged_in_does_not_treat_cloudflare_challenge_as_expired(mocker):
    pc = empower.PersonalCapital()
    pc._email = "test@test.com"
    mocker.patch.object(
        pc,
        "get_account_data",
        side_effect=empower.PersonalCapitalCloudflareChallengeException,
    )

    with pytest.raises(empower.PersonalCapitalCloudflareChallengeException):
        pc.is_logged_in()

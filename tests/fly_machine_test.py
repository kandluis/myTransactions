from unittest.mock import MagicMock

import pytest
import requests

import fly_machine


def test_start_scraper_machine_requires_runtime_configuration(monkeypatch) -> None:
    monkeypatch.delenv("FLY_API_TOKEN", raising=False)
    monkeypatch.delenv("SCRAPER_MACHINE_ID", raising=False)

    assert not fly_machine.is_configured()
    with pytest.raises(fly_machine.FlyMachineError, match="not configured"):
        fly_machine.start_scraper_machine()


def test_start_scraper_machine_posts_to_the_configured_machine(monkeypatch) -> None:
    response = MagicMock(status_code=200)
    post = MagicMock(return_value=response)
    monkeypatch.setenv("FLY_API_TOKEN", "runtime-token")
    monkeypatch.setenv("SCRAPER_MACHINE_ID", "scraper-machine")
    monkeypatch.setenv("FLY_APP_NAME", "test-app")
    monkeypatch.setattr(fly_machine.requests, "post", post)

    fly_machine.start_scraper_machine()

    assert post.call_args.args[0].endswith(
        "/v1/apps/test-app/machines/scraper-machine/start"
    )
    assert post.call_args.kwargs["headers"]["Authorization"] == "Bearer runtime-token"


def test_start_scraper_machine_accepts_an_already_starting_worker(monkeypatch) -> None:
    monkeypatch.setenv("FLY_API_TOKEN", "runtime-token")
    monkeypatch.setenv("SCRAPER_MACHINE_ID", "scraper-machine")
    monkeypatch.setattr(
        fly_machine.requests, "post", MagicMock(return_value=MagicMock(status_code=409))
    )

    fly_machine.start_scraper_machine()


def test_scraper_machine_state_reads_the_machine_api(monkeypatch) -> None:
    response = MagicMock(ok=True, status_code=200)
    response.json.return_value = {"state": "stopped"}
    get = MagicMock(return_value=response)
    monkeypatch.setenv("FLY_API_TOKEN", "runtime-token")
    monkeypatch.setenv("SCRAPER_MACHINE_ID", "scraper-machine")
    monkeypatch.setattr(fly_machine.requests, "get", get)

    assert fly_machine.scraper_machine_state() == "stopped"
    assert get.call_args.args[0].endswith("/machines/scraper-machine")


@pytest.mark.parametrize("transient_status", [429, 503, 412])
def test_start_scraper_machine_retries_transient_statuses(
    monkeypatch, transient_status: int
) -> None:
    sleeps: list[float] = []
    post = MagicMock(
        side_effect=[
            MagicMock(status_code=transient_status, text="machine stopping"),
            MagicMock(status_code=200, text="{}"),
        ]
    )
    monkeypatch.setenv("FLY_API_TOKEN", "runtime-token")
    monkeypatch.setenv("SCRAPER_MACHINE_ID", "scraper-machine")
    monkeypatch.setattr(fly_machine.requests, "post", post)
    monkeypatch.setattr(fly_machine.time, "sleep", sleeps.append)

    fly_machine.start_scraper_machine()

    assert post.call_count == 2
    assert len(sleeps) == 1


def test_start_scraper_machine_retries_network_errors(monkeypatch) -> None:
    sleeps: list[float] = []
    post = MagicMock(
        side_effect=[
            requests.ConnectionError("temporary reset"),
            MagicMock(status_code=200, text="{}"),
        ]
    )
    monkeypatch.setenv("FLY_API_TOKEN", "runtime-token")
    monkeypatch.setenv("SCRAPER_MACHINE_ID", "scraper-machine")
    monkeypatch.setattr(fly_machine.requests, "post", post)
    monkeypatch.setattr(fly_machine.time, "sleep", sleeps.append)

    fly_machine.start_scraper_machine()

    assert post.call_count == 2
    assert len(sleeps) == 1


def test_start_scraper_machine_logs_sanitized_diagnostics_without_token(
    monkeypatch, caplog
) -> None:
    secret = "super-secret-fly-token"
    response = MagicMock(status_code=401, text=f"unauthorized for {secret}")
    monkeypatch.setenv("FLY_API_TOKEN", secret)
    monkeypatch.setenv("SCRAPER_MACHINE_ID", "scraper-machine")
    monkeypatch.setattr(fly_machine.requests, "post", MagicMock(return_value=response))

    with pytest.raises(fly_machine.FlyMachineError, match="HTTP 401"):
        fly_machine.start_scraper_machine()

    assert "status=401" in caplog.text
    assert "[redacted]" in caplog.text
    assert secret not in caplog.text


def test_start_scraper_machine_discovers_machine_on_404(monkeypatch) -> None:
    post = MagicMock(
        side_effect=[
            MagicMock(status_code=404, text="machine not found"),
            MagicMock(status_code=200, text="{}"),
        ]
    )
    list_response = MagicMock(ok=True, status_code=200)
    list_response.json.return_value = [
        {
            "id": "web-id",
            "state": "started",
            "config": {"metadata": {"fly_process_group": "web"}},
        },
        {
            "id": "destroyed-scraper",
            "state": "destroyed",
            "config": {"metadata": {"fly_process_group": "scraper"}},
        },
        {
            "id": "new-scraper-id",
            "state": "stopped",
            "config": {"metadata": {"fly_process_group": "scraper"}},
        },
    ]
    get = MagicMock(return_value=list_response)
    monkeypatch.setenv("FLY_API_TOKEN", "runtime-token")
    monkeypatch.setenv("SCRAPER_MACHINE_ID", "stale-id")
    monkeypatch.setenv("FLY_APP_NAME", "test-app")
    monkeypatch.setattr(fly_machine.requests, "post", post)
    monkeypatch.setattr(fly_machine.requests, "get", get)

    fly_machine.start_scraper_machine()

    assert post.call_count == 2
    assert (
        post.call_args_list[1]
        .args[0]
        .endswith("/v1/apps/test-app/machines/new-scraper-id/start")
    )


def test_scraper_machine_state_discovers_machine_on_404(monkeypatch) -> None:
    not_found = MagicMock(ok=False, status_code=404, text="not found")
    list_response = MagicMock(ok=True, status_code=200)
    list_response.json.return_value = [
        {
            "id": "discovered-scraper",
            "state": "started",
            "metadata": {"fly_process_group": "scraper"},
        }
    ]
    found = MagicMock(ok=True, status_code=200)
    found.json.return_value = {"state": "started"}
    get = MagicMock(side_effect=[not_found, list_response, found])
    monkeypatch.setenv("FLY_API_TOKEN", "runtime-token")
    monkeypatch.setenv("SCRAPER_MACHINE_ID", "stale-id")
    monkeypatch.setattr(fly_machine.requests, "get", get)

    assert fly_machine.scraper_machine_state() == "started"
    assert get.call_args_list[2].args[0].endswith("/machines/discovered-scraper")


def test_scraper_machine_state_raises_with_status_on_failure(
    monkeypatch, caplog
) -> None:
    bad = MagicMock(ok=False, status_code=403, text="forbidden")
    monkeypatch.setenv("FLY_API_TOKEN", "runtime-token")
    monkeypatch.setenv("SCRAPER_MACHINE_ID", "scraper-machine")
    monkeypatch.setattr(fly_machine.requests, "get", MagicMock(return_value=bad))

    with pytest.raises(fly_machine.FlyMachineError, match="HTTP 403"):
        fly_machine.scraper_machine_state()
    assert "status=403" in caplog.text

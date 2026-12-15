"""Exercise Shortcut routing without sending commands to a real vehicle."""
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from hyundai_kia_connect_api.const import ORDER_STATUS

from main import create_app
from tests.test_commands import SETTINGS, HEADERS


@pytest.fixture
def bridge():
    vehicle = SimpleNamespace(is_locked=False, engine_is_running=False, fuel_level=0,
        fuel_driving_range=161, _fuel_driving_range_unit="km", last_updated_at=datetime.now(UTC),
        location_latitude=40.0, location_longitude=-105.0, location_last_updated_at=None,
        tire_pressure_all_warning_is_on=False, next_service_distance=8000)
    manager = Mock(vehicles={"sirius": vehicle})
    manager.lock.return_value = "id"
    return create_app(SETTINGS, lambda **kwargs: manager).test_client(), manager


@pytest.mark.parametrize("text,expected", [
    ("Is Sirius locked?", "unlocked"), ("Is Sirius running?", "engine is off"),
    ("How much gas do I have?", "0 percent"), ("How many miles until empty?", "100 miles"),
    ("What's my tire pressure?", "warning is off"), ("When is my next service?", "8000"),
    ("Are any doors or windows open?", "hasn't confirmed"),
    ("Where did I park?", "Opening"), ("Check Sirius", "unlocked"),
])
def test_question(bridge, text, expected):
    client, manager = bridge
    response = client.post("/siri", headers=HEADERS, json={"text": text})
    assert response.status_code == 200 and expected in response.json["message"]
    assert set(response.json) == {"open_url", "message"}
    assert bool(response.json["open_url"]) == (text == "Where did I park?")
    assert response.headers["Cache-Control"] == "no-store"
    manager.update_vehicle_with_cached_state.assert_called_once_with("sirius")
    for action in ("lock", "unlock", "start_climate", "stop_climate"):
        getattr(manager, action).assert_not_called()


@pytest.mark.parametrize("outcome, fresh, locked, expected", [
    (ORDER_STATUS.SUCCESS, True, True, "Sirius is locked"),
    (ORDER_STATUS.SUCCESS, False, True, "couldn't confirm"),
    (ORDER_STATUS.SUCCESS, True, False, "couldn't confirm"),
    (ORDER_STATUS.FAILED, True, True, "rejected"),
    (ORDER_STATUS.TIMEOUT, True, True, "couldn't confirm"),
    (OSError(), True, True, "couldn't confirm"),
])
def test_confirmation(bridge, outcome, fresh, locked, expected):
    client, manager = bridge
    manager.check_action_status.side_effect = [outcome]
    def refresh(key):
        vehicle = manager.vehicles[key]
        vehicle.last_updated_at = datetime.now(UTC) - timedelta(minutes=0 if fresh else 10)
        vehicle.is_locked = locked
    manager.update_vehicle_with_cached_state.side_effect = refresh
    response = client.post("/siri", headers=HEADERS, json={"text": "lock"})
    assert expected in response.json["message"]
    manager.lock.assert_called_once_with("sirius")


def test_rotated_key_and_ambiguous_requests(bridge):
    client, manager = bridge
    for auth in ({}, {"Authorization": "Bearer " + "x" * 45}):
        assert client.post("/siri", headers=auth, json={"text": "status"}).status_code == 401
    assert client.post("/siri", headers=HEADERS, json={"text": "status and unlock"}).status_code == 400
    assert not manager.mock_calls

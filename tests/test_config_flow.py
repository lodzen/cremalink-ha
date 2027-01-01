"""Tests for the cloud-assisted onboarding config flow (config_flow.py).

Covers spec US1 (cloud login replaces manual device-map/DSN entry), US2
(automatic model detection + manual fallback), US3 (automatic LAN
discovery -> local connection), and US4 (graceful cloud-only fallback).
"""

import json
import os
import threading

import pytest
from custom_components.cremalink_ha import config_flow as cf_mod
from custom_components.cremalink_ha.config_flow import (
    CremalinkConfigFlow,
    CremalinkOptionsFlow,
)
from custom_components.cremalink_ha.const import (
    CONF_ADVERTISED_IP,
    CONF_CONNECTION_TYPE,
    CONF_DEVICE_MAP,
    CONF_DSN,
    CONF_EMAIL,
    CONF_LAN_KEY,
    CONF_PASSWORD,
    CONF_REFRESH_TOKEN,
    CONF_TOKEN_FILE,
    CONNECTION_CLOUD,
    CONNECTION_LOCAL,
    DEVICE_NAME,
    DOMAIN,
    TOKEN_DIR,
)
from homeassistant.helpers.selector import TextSelector, TextSelectorType

from tests.helpers import make_entry


def _make_flow(hass) -> CremalinkConfigFlow:
    """A directly-driven flow on a real hass (steps are invoked by tests)."""
    flow = CremalinkConfigFlow()
    flow.hass = hass
    flow.handler = DOMAIN
    flow.context = {}
    return flow


def _assert_password_selector(result, field):
    """Assert that a form field renders as a password input."""
    validator = next(
        validator
        for key, validator in result["data_schema"].schema.items()
        if key.schema == field
    )
    assert isinstance(validator, TextSelector)
    assert validator.config["type"] == TextSelectorType.PASSWORD.value


class _FakeToken:
    def save(self, path):
        with open(path, "w") as f:
            f.write("{}")
        return path


class _FakeClient:
    """Configurable fake cremalink.Client, controlled via class attrs."""

    raw_devices: list = []
    coffee_devices: list = []
    serial = None
    lan_config = {
        "lan_enabled": False,
        "lanip_key": None,
        "lan_ip": None,
        "status": None,
    }

    def __init__(self, token_path, logger=None):
        self.token_path = token_path
        self.logger = logger

    def get_devices(self):
        return _FakeClient.raw_devices

    def list_account_devices(self):
        return _FakeClient.coffee_devices

    def get_serial_number(self, dsn):
        return _FakeClient.serial

    def get_lan_config(self, dsn):
        return _FakeClient.lan_config


@pytest.fixture(autouse=True)
def _patch_cloud(monkeypatch):
    monkeypatch.setattr(
        cf_mod, "authenticate_cloud", lambda email, password: _FakeToken()
    )
    monkeypatch.setattr(cf_mod, "Client", _FakeClient)
    monkeypatch.setattr(
        cf_mod, "get_available_maps", lambda hass: ["ECAM452", "ECAM612"]
    )
    monkeypatch.setattr(
        cf_mod,
        "get_map_data",
        lambda hass, name: {"support": {"local": True, "cloud": True}},
    )
    _FakeClient.raw_devices = []
    _FakeClient.coffee_devices = []
    _FakeClient.serial = None
    _FakeClient.lan_config = {
        "lan_enabled": False,
        "lanip_key": None,
        "lan_ip": None,
        "status": None,
    }
    yield


def _record_token_file_io(monkeypatch):
    """Record the thread of each token-file operation."""
    calls = []
    loop_thread = threading.get_ident()

    def recording(func_name, func):
        def wrapper(*args, **kwargs):
            paths = [
                os.fspath(arg) for arg in args if isinstance(arg, (str, os.PathLike))
            ]
            if any(TOKEN_DIR in path for path in paths):
                calls.append((func_name, threading.get_ident()))
            return func(*args, **kwargs)

        return wrapper

    monkeypatch.setattr(os, "makedirs", recording("makedirs", os.makedirs))
    monkeypatch.setattr(os, "rename", recording("rename", os.rename))
    monkeypatch.setattr(os, "remove", recording("remove", os.remove))
    monkeypatch.setattr(os.path, "exists", recording("exists", os.path.exists))
    return calls, loop_thread


def _assert_token_file_io_off_event_loop(calls, loop_thread):
    assert calls
    assert all(thread != loop_thread for _name, thread in calls)


class TestPasswordSelectors:
    """Secrets and keys must render as password inputs in every flow."""

    async def test_user_password_uses_password_selector(self, hass):
        result = await _make_flow(hass).async_step_user()

        assert result["step_id"] == "user"
        _assert_password_selector(result, CONF_PASSWORD)

    async def test_manual_lan_key_uses_password_selector(self, hass):
        result = await _make_flow(hass).async_step_device()

        assert result["step_id"] == "device"
        _assert_password_selector(result, CONF_LAN_KEY)

    async def test_cloud_refresh_token_uses_password_selector(self, hass):
        result = await _make_flow(hass).async_step_cloud_auth()

        assert result["step_id"] == "cloud_auth"
        _assert_password_selector(result, CONF_REFRESH_TOKEN)

    async def test_options_password_uses_password_selector(self, hass):
        entry = make_entry(data={CONF_CONNECTION_TYPE: CONNECTION_LOCAL})
        entry.add_to_hass(hass)
        flow = CremalinkOptionsFlow()
        flow.hass = hass
        flow.handler = entry.entry_id

        result = await flow.async_step_init()

        assert result["step_id"] == "init"
        _assert_password_selector(result, CONF_PASSWORD)


class TestCloudTokenFileIO:
    @pytest.mark.parametrize("lan_enabled", [False, True])
    async def test_cloud_completion_token_file_io_runs_off_event_loop(
        self, hass, monkeypatch, lan_enabled
    ):
        """Cloud-assisted completion never does token-file I/O on the loop."""
        calls, loop_thread = _record_token_file_io(monkeypatch)
        _FakeClient.raw_devices = ["DSN1"]
        _FakeClient.coffee_devices = [
            {"dsn": "DSN1", "product_name": "PrimaDonna", "oem_model": "DL-pd-soul"}
        ]
        _FakeClient.lan_config = {
            "lan_enabled": lan_enabled,
            "lanip_key": "KEY123" if lan_enabled else None,
            "lan_ip": "192.168.1.5" if lan_enabled else None,
            "status": "Online" if lan_enabled else None,
        }
        monkeypatch.setattr(cf_mod, "detect_model_id", lambda *a, **k: "ECAM452")

        flow = _make_flow(hass)
        result = await flow.async_step_user(
            {"email": "a@b.com", "password": "pw", "manual_setup": False}
        )

        observed = list(calls)
        assert result["type"] == "create_entry"
        _assert_token_file_io_off_event_loop(observed, loop_thread)
        token_file = result["data"][CONF_TOKEN_FILE]
        if os.path.exists(token_file):
            os.remove(token_file)

    async def test_manual_cloud_token_file_io_runs_off_event_loop(
        self, hass, monkeypatch
    ):
        """Manual cloud setup moves the token outside the event loop."""
        calls, loop_thread = _record_token_file_io(monkeypatch)
        _FakeClient.raw_devices = ["DSN1"]

        flow = _make_flow(hass)
        await flow.async_step_manual({CONF_DEVICE_MAP: "ECAM452"})
        result = await flow.async_step_cloud_auth({CONF_REFRESH_TOKEN: "refresh"})
        assert result["step_id"] == "cloud_device"
        result = await flow.async_step_cloud_device(
            {CONF_DSN: "DSN1", DEVICE_NAME: "DSN1"}
        )

        observed = list(calls)
        assert result["type"] == "create_entry"
        _assert_token_file_io_off_event_loop(observed, loop_thread)
        token_file = result["data"][CONF_TOKEN_FILE]
        if os.path.exists(token_file):
            os.remove(token_file)

    async def test_cloud_auth_failure_cleanup_runs_off_event_loop(
        self, hass, monkeypatch
    ):
        """Failed cloud authentication removes the token outside the loop."""
        calls, loop_thread = _record_token_file_io(monkeypatch)

        def _raise_os_error(self):
            raise OSError("cloud unavailable")

        monkeypatch.setattr(_FakeClient, "get_devices", _raise_os_error)
        flow = _make_flow(hass)
        result = await flow.async_step_cloud_auth({CONF_REFRESH_TOKEN: "refresh"})

        observed = list(calls)
        assert result["errors"]["base"] == "auth_failed"
        _assert_token_file_io_off_event_loop(observed, loop_thread)


class TestCloudLoginStep:
    async def test_single_coffee_device_creates_entry_without_prompt(
        self, hass, monkeypatch
    ):
        _FakeClient.raw_devices = ["DSN1"]
        _FakeClient.coffee_devices = [
            {
                "dsn": "DSN1",
                "product_name": "PrimaDonna",
                "oem_model": "DL-pd-soul",
                "lan_enabled": False,
            }
        ]
        monkeypatch.setattr(cf_mod, "detect_model_id", lambda *a, **k: "ECAM452")

        flow = _make_flow(hass)
        result = await flow.async_step_user(
            {"email": "a@b.com", "password": "pw", "manual_setup": False}
        )

        assert result["type"] == "create_entry"
        assert result["data"][CONF_DSN] == "DSN1"
        assert result["data"][CONF_DEVICE_MAP] == "ECAM452"

    async def test_multi_device_account_shows_device_select(self, hass):
        _FakeClient.raw_devices = ["DSN1", "DSN2"]
        _FakeClient.coffee_devices = [
            {"dsn": "DSN1", "product_name": "PrimaDonna", "oem_model": "DL-pd-soul"},
            {
                "dsn": "DSN2",
                "product_name": "Dinamica",
                "oem_model": "DL-dinamica-plus",
            },
        ]

        flow = _make_flow(hass)
        result = await flow.async_step_user(
            {"email": "a@b.com", "password": "pw", "manual_setup": False}
        )

        assert result["type"] == "form"
        assert result["step_id"] == "device_select"

    async def test_invalid_credentials_show_auth_failed(self, hass, monkeypatch):
        monkeypatch.setattr(
            cf_mod,
            "authenticate_cloud",
            lambda email, password: (_ for _ in ()).throw(ValueError("bad creds")),
        )

        flow = _make_flow(hass)
        result = await flow.async_step_user(
            {"email": "a@b.com", "password": "wrong", "manual_setup": False}
        )

        assert result["type"] == "form"
        assert result["step_id"] == "user"
        assert result["errors"]["base"] == "auth_failed"

    async def test_zero_coffee_devices_shows_no_coffee_machine_error(self, hass):
        _FakeClient.raw_devices = ["DSN1"]
        _FakeClient.coffee_devices = []

        flow = _make_flow(hass)
        result = await flow.async_step_user(
            {"email": "a@b.com", "password": "pw", "manual_setup": False}
        )

        assert result["errors"]["base"] == "no_coffee_machine"

    async def test_zero_devices_shows_no_devices_error(self, hass):
        _FakeClient.raw_devices = []
        _FakeClient.coffee_devices = []

        flow = _make_flow(hass)
        result = await flow.async_step_user(
            {"email": "a@b.com", "password": "pw", "manual_setup": False}
        )

        assert result["errors"]["base"] == "no_devices"

    async def test_advanced_setup_checkbox_routes_to_manual_step_unchanged(self, hass):
        flow = _make_flow(hass)
        result = await flow.async_step_user(
            {"email": "", "password": "", "manual_setup": True}
        )

        assert result["type"] == "form"
        assert result["step_id"] == "manual"


class TestAdvertisedIPOptionsFlow:
    def _make_options_flow(
        self, hass, connection_type=CONNECTION_LOCAL, options=None, data=None
    ):
        # config_entry resolves via flow.handler + the real entries manager.
        entry = make_entry(
            data={CONF_CONNECTION_TYPE: connection_type, **(data or {})},
            options=options or {},
        )
        entry.add_to_hass(hass)
        flow = CremalinkOptionsFlow()
        flow.hass = hass
        flow.handler = entry.entry_id
        return flow

    async def test_local_options_form_has_no_polling_control(self, hass):
        flow = self._make_options_flow(hass)

        result = await flow.async_step_init()

        assert result["type"] == "form"
        assert result["step_id"] == "init"
        schema = result["data_schema"].schema
        schema_keys = {key.schema for key in schema}
        assert CONF_ADVERTISED_IP in schema_keys
        assert "monitor_poll_interval" not in schema_keys

    async def test_local_options_form_defaults_advertised_ip_from_entry(self, hass):
        flow = self._make_options_flow(
            hass, data={CONF_ADVERTISED_IP: "192.168.178.96"}
        )

        result = await flow.async_step_init()

        schema = result["data_schema"].schema
        advertised_ip_key = next(
            key for key in schema if key.schema == CONF_ADVERTISED_IP
        )
        assert advertised_ip_key.default() == "192.168.178.96"

    async def test_save_drops_legacy_polling_option_and_preserves_advertised_ip(
        self, hass
    ):
        flow = self._make_options_flow(
            hass,
            options={"monitor_poll_interval": 12, CONF_ADVERTISED_IP: "10.0.0.2"},
        )

        result = await flow.async_step_init(
            {
                CONF_ADVERTISED_IP: " 192.168.178.96 ",
            }
        )

        assert result["data"] == {
            CONF_ADVERTISED_IP: "192.168.178.96",
        }

    async def test_local_options_reject_invalid_advertised_ip(self, hass):
        flow = self._make_options_flow(hass)

        result = await flow.async_step_init(
            {
                CONF_ADVERTISED_IP: "192.168.178.999",
            }
        )

        assert result["type"] == "form"
        assert result["errors"]["base"] == "invalid_advertised_ip"

    async def test_options_login_stores_token_file_never_password(self, hass):
        flow = self._make_options_flow(hass, data={CONF_DSN: "DSN1"})

        result = await flow.async_step_init(
            {CONF_ADVERTISED_IP: "", CONF_EMAIL: "a@b.com", CONF_PASSWORD: "pw"}
        )

        assert result["type"] == "create_entry"
        token_file = result["data"][CONF_TOKEN_FILE]
        assert token_file.endswith("DSN1.json") and os.path.exists(token_file)
        assert "pw" not in json.dumps(result["data"])
        os.remove(token_file)

    async def test_options_login_failure_shows_error(self, hass, monkeypatch):
        def _boom(email, password):
            raise ValueError("bad credentials")

        monkeypatch.setattr(cf_mod, "authenticate_cloud", _boom)
        flow = self._make_options_flow(hass, data={CONF_DSN: "DSN1"})

        result = await flow.async_step_init(
            {CONF_EMAIL: "a@b.com", CONF_PASSWORD: "wrong"}
        )

        assert result["type"] == "form"
        assert result["errors"]["base"] == "auth_failed"

    async def test_options_keep_existing_token_without_credentials(self, hass):
        flow = self._make_options_flow(
            hass,
            data={CONF_DSN: "DSN1"},
            options={CONF_TOKEN_FILE: "/config/cremalink_tokens/DSN1.json"},
        )

        result = await flow.async_step_init({CONF_ADVERTISED_IP: "192.168.178.96"})

        assert result["data"][CONF_TOKEN_FILE] == "/config/cremalink_tokens/DSN1.json"

    async def test_cloud_options_are_not_supported(self, hass):
        flow = self._make_options_flow(hass, connection_type=CONNECTION_CLOUD)

        result = await flow.async_step_init()

        assert result["type"] == "abort"
        assert result["reason"] == "local_only"


class TestModelDetectionFallback:
    async def test_unresolved_model_routes_to_manual_map_prefilled(
        self, hass, monkeypatch
    ):
        _FakeClient.raw_devices = ["DSN1"]
        _FakeClient.coffee_devices = [
            {
                "dsn": "DSN1",
                "product_name": "Mystery Machine",
                "oem_model": "DL-unknown",
            }
        ]
        monkeypatch.setattr(cf_mod, "detect_model_id", lambda *a, **k: None)

        flow = _make_flow(hass)
        result = await flow.async_step_user(
            {"email": "a@b.com", "password": "pw", "manual_setup": False}
        )

        assert result["type"] == "form"
        assert result["step_id"] == "manual_map"
        assert result["description_placeholders"]["dsn"] == "DSN1"
        assert result["description_placeholders"]["device_name"] == "Mystery Machine"

        result2 = await flow.async_step_manual_map({CONF_DEVICE_MAP: "ECAM612"})
        assert result2["type"] == "create_entry"
        assert result2["data"][CONF_DEVICE_MAP] == "ECAM612"


class TestLocalConnectionCompletion:
    async def test_lan_enabled_and_local_supported_creates_local_entry(
        self, hass, monkeypatch
    ):
        _FakeClient.raw_devices = ["DSN1"]
        _FakeClient.coffee_devices = [
            {"dsn": "DSN1", "product_name": "PrimaDonna", "oem_model": "DL-pd-soul"}
        ]
        _FakeClient.lan_config = {
            "lan_enabled": True,
            "lanip_key": "KEY123",
            "lan_ip": "192.168.1.5",
            "status": "Online",
        }
        monkeypatch.setattr(cf_mod, "detect_model_id", lambda *a, **k: "ECAM452")

        flow = _make_flow(hass)
        result = await flow.async_step_user(
            {"email": "a@b.com", "password": "pw", "manual_setup": False}
        )

        assert result["type"] == "create_entry"
        assert result["data"][CONF_CONNECTION_TYPE] == CONNECTION_LOCAL
        assert result["data"]["lan_key"] == "KEY123"
        assert result["data"]["device_ip"] == "192.168.1.5"
        # No add-on required (spec 002-embedded-local-server, FR-003/FR-004)
        assert "addon_url" not in result["data"]
        assert result["data"]["connection_mode"] == "embedded"
        # The refresh token (not the password) is kept for the cloud
        # catalogue seed (research.md R11).
        token_file = result["data"][CONF_TOKEN_FILE]
        assert token_file.endswith("DSN1.json") and os.path.exists(token_file)
        assert "pw" not in json.dumps(result["data"])
        os.remove(token_file)


class TestManualLocalSetup:
    """Manual/advanced local setup no longer offers an add-on URL step."""

    async def test_device_step_never_shows_or_collects_addon_url(self, hass):
        flow = _make_flow(hass)

        # Home Assistant's menu jumps straight to async_step_device() on
        # selection -- it never calls back through async_step_choose_connection.
        result = await flow.async_step_device()

        assert result["type"] == "form"
        assert result["step_id"] == "device"
        assert "addon_url" not in str(result["data_schema"])

    async def test_device_step_creates_embedded_mode_entry(self, hass):
        flow = _make_flow(hass)
        await flow.async_step_device()

        result = await flow.async_step_device(
            {
                "device_name": "My Machine",
                "dsn": "DSN9",
                "lan_key": "key9",
                "device_ip": "192.168.1.9",
                "advertised_ip": "192.168.178.96",
                "device_map": "ECAM452",
            }
        )

        assert result["type"] == "create_entry"
        assert "addon_url" not in result["data"]
        assert result["data"]["connection_mode"] == "embedded"
        assert result["data"]["advertised_ip"] == "192.168.178.96"

    async def test_device_step_rejects_invalid_advertised_ip(self, hass):
        flow = _make_flow(hass)
        await flow.async_step_device()

        result = await flow.async_step_device(
            {
                "device_name": "My Machine",
                "dsn": "DSN9",
                "lan_key": "key9",
                "device_ip": "192.168.1.9",
                "advertised_ip": "192.168.178.999",
                "device_map": "ECAM452",
            }
        )

        assert result["type"] == "form"
        assert result["errors"]["base"] == "invalid_advertised_ip"

    async def test_choose_connection_menu_step_exists_and_matches_option_keys(
        self, hass
    ):
        """Regression test: Home Assistant requires a menu's own step_id to
        be a real async_step_* method (raises UnknownStep otherwise), even
        though selecting an option never calls back into it -- it jumps
        straight to async_step_<chosen>. Every menu_options key must also
        be a real async_step_* method for the same reason.
        """
        flow = _make_flow(hass)

        result = await flow.async_step_choose_connection()

        assert result["type"] == "menu"
        assert result["step_id"] == "choose_connection"
        assert hasattr(flow, "async_step_choose_connection")
        for option_key in result["menu_options"]:
            assert hasattr(flow, f"async_step_{option_key}")


class TestCloudFallbackCompletion:
    async def test_lan_disabled_completes_as_cloud_automatically(
        self, hass, monkeypatch
    ):
        _FakeClient.raw_devices = ["DSN1"]
        _FakeClient.coffee_devices = [
            {"dsn": "DSN1", "product_name": "PrimaDonna", "oem_model": "DL-pd-soul"}
        ]
        _FakeClient.lan_config = {
            "lan_enabled": False,
            "lanip_key": None,
            "lan_ip": None,
            "status": None,
        }
        monkeypatch.setattr(cf_mod, "detect_model_id", lambda *a, **k: "ECAM452")

        flow = _make_flow(hass)
        result = await flow.async_step_user(
            {"email": "a@b.com", "password": "pw", "manual_setup": False}
        )

        assert result["type"] == "create_entry"
        assert result["data"][CONF_CONNECTION_TYPE] == CONNECTION_CLOUD
        assert "token_file" in result["data"]

from __future__ import annotations

import pytest

from fusion_channel import __version__
from fusion_channel.cli import main


def test_version_flag():
    assert main(["version"]) == 0


def test_version_metadata_matches_pyproject():
    # single source of truth: importlib.metadata resolves the installed dist
    from importlib.metadata import version

    assert __version__ == version("fusion-channel")


def test_check_config_ok(tmp_path, monkeypatch):
    # env: refs keep the fixture off push-protection's Twilio SID pattern
    monkeypatch.setenv("FUSION_CHANNEL_TEST_SID", "AC" + "a1" * 16)
    config = tmp_path / "channels.yaml"
    config.write_text(
        """
channels:
  - id: ops_twilio
    adapter: twilio_sms
    credentials:
      account_sid: env:FUSION_CHANNEL_TEST_SID
      auth_token: plain-dev-token
      from_number: "+15550000000"
"""
    )
    assert main(["check-config", str(config)]) == 0


def test_check_config_missing_credentials_fails(tmp_path):
    config = tmp_path / "channels.yaml"
    config.write_text(
        """
channels:
  - id: ops_twilio
    adapter: twilio_sms
    credentials:
      account_sid: env:MISSING_SID
      auth_token: env:MISSING_TOKEN
      from_number: "+15550000000"
"""
    )
    assert main(["check-config", str(config)]) == 1


def test_check_config_bad_path_fails(tmp_path):
    assert main(["check-config", str(tmp_path / "nope.yaml")]) == 1


def test_test_connection_unknown_channel_fails(tmp_path, monkeypatch):
    monkeypatch.setenv("FUSION_CHANNEL_TEST_SID", "AC" + "a1" * 16)
    config = tmp_path / "channels.yaml"
    config.write_text(
        """
channels:
  - id: ops_twilio
    adapter: twilio_sms
    credentials:
      account_sid: env:FUSION_CHANNEL_TEST_SID
      auth_token: plain-dev-token
      from_number: "+15550000000"
"""
    )
    assert main(["test-connection", str(config), "nope"]) == 1


def test_test_connection_reports_adapter_result(tmp_path, capsys):
    # dingtalk_robot's test_connection is static (a robot send always lands
    # in a real group) — keeps the test off the network.
    config = tmp_path / "channels.yaml"
    config.write_text(
        """
channels:
  - id: ops_dingtalk
    adapter: dingtalk_robot
    credentials:
      access_token: test-token
      secret: SEC-test-secret
"""
    )
    assert main(["test-connection", str(config), "ops_dingtalk"]) == 0
    assert "OK" in capsys.readouterr().out


@pytest.mark.parametrize("argv", [[], ["bogus"], ["check-config"]])
def test_invalid_usage_exits_nonzero(argv, capsys):
    with pytest.raises(SystemExit) as exc:
        main(argv)
    assert exc.value.code != 0

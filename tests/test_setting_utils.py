import pytest
from pydantic import ValidationError

from maica.maica_utils.setting_utils import MaicaSettings
from maica.maica_utils.maica_utils import MaicaPermissionError


def test_session_round_limit_defaults_and_updates() -> None:
    settings = MaicaSettings()
    assert settings.basic.model_dump()["session_rnds_limit"] == 24

    for limit in (10, 60, -1):
        assert settings.update_settings(session_rnds_limit=limit) == 1
        assert settings.basic.session_rnds_limit == limit

    for limit in (-2, 0, 9, 61, 10.5):
        with pytest.raises(ValidationError):
            settings.update_settings(session_rnds_limit=limit)
        assert settings.basic.session_rnds_limit == -1

    settings.soft_reset()
    assert settings.basic.session_rnds_limit == 24


def test_verification_properties_are_backed_by_none_private_values() -> None:
    verification = MaicaSettings.Verification()

    assert verification._user_id is None
    assert verification._username is None
    assert verification._nickname is None
    assert verification._email is None
    assert verification.nickname is None
    assert not MaicaSettings.Verification.model_fields
    assert not MaicaSettings.Verification.__annotations__.keys() & {
        "user_id",
        "username",
        "nickname",
        "email",
    }

    for name in ("user_id", "username", "email"):
        with pytest.raises(MaicaPermissionError, match=f"{name} must be assigned before access"):
            getattr(verification, name)


def test_verification_properties_validate_and_lock_assignments() -> None:
    verification = MaicaSettings.Verification()

    with pytest.raises(MaicaPermissionError):
        verification.user_id = "1"

    verification.user_id = 1
    verification.username = "tester"
    verification.nickname = None
    verification.email = "tester@example.com"

    assert verification.user_id == 1
    assert verification.username == "tester"
    assert verification.nickname is None
    assert verification.email == "tester@example.com"

    with pytest.raises(MaicaPermissionError, match="user_id is locked"):
        verification.user_id = 2

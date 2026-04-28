"""Tests for BusinessError exception class."""

import pytest

from core._exceptions import BusinessError


class TestBusinessError:
    """Test suite for BusinessError."""

    def test_basic_creation(self):
        """Test creating a BusinessError with a valid code."""
        err = BusinessError(4010001)
        assert err.code == 4010001
        assert err.http_status == 401
        assert err.module == "AUTH"

    def test_creation_with_params(self):
        """Test creating a BusinessError with extra params."""
        err = BusinessError(4010001, params={"tier": "免费版"})
        assert err.params == {"tier": "免费版"}

    def test_message_rendering_zh(self):
        """Test Chinese message rendering."""
        err = BusinessError(4010001)
        msg = err.get_message("zh")
        assert "过期" in msg or "登录" in msg

    def test_message_rendering_en(self):
        """Test English message rendering."""
        err = BusinessError(4010001)
        msg = err.get_message("en")
        assert "expired" in msg.lower() or "log in" in msg.lower()

    def test_unknown_code_raises(self):
        """Test that an unknown code raises ValueError."""
        with pytest.raises(ValueError, match="Unknown error code"):
            BusinessError(9999999)

    def test_to_response_dict(self):
        """Test to_response_dict returns proper structure."""
        err = BusinessError(4010001)
        d = err.to_response_dict("zh")
        assert d["code"] == 4010001
        assert "message" in d
        assert "params" in d

    def test_str_representation(self):
        """Test __str__ includes code and module."""
        err = BusinessError(4010005)
        s = str(err)
        assert "4010005" in s
        assert "AUTH" in s

    def test_repr_representation(self):
        """Test __repr__ includes code and params."""
        err = BusinessError(4010001, params={"k": "v"})
        r = repr(err)
        assert "4010001" in r
        assert "params" in r

    def test_status_code_set_on_instance(self):
        """Test that status_code is set for DRF compatibility."""
        err = BusinessError(4010001)
        assert err.status_code == 401

    def test_detail_set_as_zh_message(self):
        """Test that detail defaults to the Chinese message."""
        err = BusinessError(4010001)
        assert "过期" in str(err.detail) or "登录" in str(err.detail)

    def test_detail_override(self):
        """Test that a custom detail string is used when provided."""
        err = BusinessError(4010001, detail="custom msg")
        assert err.detail == "custom msg"

    def test_should_alert_false(self):
        """Test should_alert for a non-alerting code."""
        err = BusinessError(4010001)
        assert err.should_alert is False

    def test_should_alert_true(self):
        """Test should_alert for an alerting code."""
        err = BusinessError(4010002)
        assert err.should_alert is True

    def test_level(self):
        """Test level property."""
        err = BusinessError(4010005)
        assert err.level == "WARN"

    def test_http_status_fallback(self):
        """Test that http_status falls back to the definition value."""
        err = BusinessError(4010005)
        assert err.http_status == 400
        assert err.status_code == 400

    def test_invitation_code_invalid_registered(self):
        """4020007 should be registered with the expected attributes."""
        err = BusinessError(4020007)
        assert err.module == "REG"
        assert err.http_status == 400
        assert "邀请码无效" in err.get_message("zh")
        assert "Invalid invitation code" in err.get_message("en")

    def test_invitation_code_exhausted_registered(self):
        """4020008 should be registered with the expected attributes."""
        err = BusinessError(4020008)
        assert err.module == "REG"
        assert err.http_status == 400
        assert "邀请码已失效" in err.get_message("zh")
        assert "usage limit" in err.get_message("en")

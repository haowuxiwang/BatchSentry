"""core.secret_store — DPAPI 落盘加密（P3）。

覆盖：前缀感知/幂等、Windows 真 DPAPI 往返、损坏密文 fail-visible、
非 Windows 不假加密、DPAPI 失败回退、JSON 密钥迁移（migrate_json_secret）。
"""
import json
import os
import sys
from pathlib import Path
from unittest import mock

import pytest

from core.secret_store import is_protected, migrate_json_secret, protect, unprotect


class TestPrefixAndPassthrough:
    def test_is_protected(self):
        assert is_protected("enc:dpapi:AAAA") is True
        assert is_protected("plain") is False
        assert is_protected("") is False

    def test_empty_protect(self):
        assert protect("") == ""

    def test_plaintext_unprotect_passthrough(self):
        """存量明文兼容：无前缀原样返回。"""
        assert unprotect("legacy-plain") == "legacy-plain"
        assert unprotect("") == ""

    def test_protect_idempotent_on_ciphertext(self):
        assert protect("enc:dpapi:AAAA") == "enc:dpapi:AAAA"


@pytest.mark.skipif(sys.platform != "win32", reason="DPAPI 仅 Windows")
class TestDpapiRoundtrip:
    def test_roundtrip(self):
        enc = protect("s3cret")
        assert enc.startswith("enc:dpapi:")
        assert enc != "s3cret"
        assert unprotect(enc) == "s3cret"

    def test_unicode_roundtrip(self):
        secret = "密钥-abc-123"
        assert unprotect(protect(secret)) == secret

    def test_corrupted_ciphertext_fail_visible(self):
        """损坏密文：原样返回（fail-visible），不抛异常不置空。"""
        enc = protect("s3cret")
        corrupted = enc[:-4] + ("AAAA" if not enc.endswith("AAAA") else "BBBB")
        assert unprotect(corrupted) == corrupted


class TestNonWindows:
    def test_protect_returns_plaintext(self):
        with mock.patch("core.secret_store.sys.platform", "linux"):
            assert protect("s3cret") == "s3cret"

    def test_unprotect_ciphertext_returns_as_is(self):
        with mock.patch("core.secret_store.sys.platform", "linux"):
            assert unprotect("enc:dpapi:AAAA") == "enc:dpapi:AAAA"


class TestDpapiFailure:
    def test_protect_failure_falls_back_plaintext(self):
        with mock.patch("core.secret_store._dpapi", side_effect=OSError("boom")):
            assert protect("s3cret") == "s3cret"

    def test_unprotect_failure_returns_ciphertext(self):
        with mock.patch("core.secret_store._dpapi", side_effect=OSError("boom")):
            assert unprotect("enc:dpapi:AAAA") == "enc:dpapi:AAAA"


class TestMigrateJsonSecret:
    """JSON 配置密钥迁移（config.migrate_feishu_app_secret 的叶子实现）。"""

    def test_invalid_json_returns_false(self, tmp_path):
        path = tmp_path / "config.json"
        path.write_text("{not json", encoding="utf-8")
        assert migrate_json_secret(path, "k") is False

    def test_non_dict_returns_false(self, tmp_path):
        path = tmp_path / "config.json"
        path.write_text("[1, 2]", encoding="utf-8")
        assert migrate_json_secret(path, "k") is False

    def test_env_key_updated(self, tmp_path):
        path = tmp_path / "config.json"
        path.write_text(json.dumps({"k": "plain"}), encoding="utf-8")
        try:
            with mock.patch("core.secret_store.protect",
                            return_value="enc:dpapi:TEST"):
                assert migrate_json_secret(path, "k", env_key="PBC_TEST_SEC") is True
            assert os.environ["PBC_TEST_SEC"] == "enc:dpapi:TEST"
        finally:
            os.environ.pop("PBC_TEST_SEC", None)

    def test_write_failure_raises_and_cleans_tmp(self, tmp_path):
        path = tmp_path / "config.json"
        path.write_text(json.dumps({"k": "plain"}), encoding="utf-8")
        with mock.patch("core.secret_store.protect",
                        return_value="enc:dpapi:TEST"), \
             mock.patch.object(Path, "replace", side_effect=OSError("disk full")):
            with pytest.raises(OSError):
                migrate_json_secret(path, "k")
        # 原文件不损坏、临时文件不残留
        assert json.loads(path.read_text(encoding="utf-8"))["k"] == "plain"
        assert not list(tmp_path.glob("*.tmp.*"))
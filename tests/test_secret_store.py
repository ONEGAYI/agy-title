from __future__ import annotations

import base64
import json
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import secret_store  # noqa: E402


class TestSecretStore(unittest.TestCase):
    def test_encrypt_decrypt_roundtrip_and_disk_has_no_plaintext(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "data"
            raw_key = "oc_sk_303208f7145f_example_secret_token_CiRN"

            secret_store.set_secret(root, "opencode", raw_key)
            secret_file = root / "secrets.json"
            self.assertTrue(secret_file.is_file())

            on_disk = secret_file.read_text(encoding="utf-8")
            self.assertNotIn(raw_key, on_disk)
            self.assertNotIn("example_secret_token", on_disk)

            data = json.loads(on_disk)
            ciphertext = data["entries"]["opencode"]
            if sys.platform == "win32":
                self.assertTrue(ciphertext.startswith("enc:dpapi:"))
            else:
                self.assertTrue(ciphertext.startswith("enc:v1:"))

            self.assertEqual(secret_store.get_secret(root, "opencode"), raw_key)

            # 再次写入相同明文，密文应随机化不同
            secret_store.set_secret(root, "opencode", raw_key)
            ciphertext2 = json.loads(secret_file.read_text(encoding="utf-8"))["entries"]["opencode"]
            self.assertNotEqual(ciphertext, ciphertext2)
            self.assertEqual(secret_store.get_secret(root, "opencode"), raw_key)

    def test_portable_v1_cipher_roundtrip_and_tamper_detection(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "data"
            plain = "sk-portable-cipher-test-9876543210"

            c1 = secret_store.encrypt_text(root, plain, force_scheme="v1")
            c2 = secret_store.encrypt_text(root, plain, force_scheme="v1")
            self.assertTrue(c1.startswith("enc:v1:"))
            self.assertNotEqual(c1, c2)
            self.assertNotIn(plain, c1)
            self.assertEqual(secret_store.decrypt_text(root, c1), plain)
            self.assertEqual(secret_store.decrypt_text(root, c2), plain)

            # 篡改密文任意字节必须校验 MAC 失败
            raw_blob = bytearray(base64.b64decode(c1[len("enc:v1:"):]))
            raw_blob[-1] ^= 0x01
            tampered = "enc:v1:" + base64.b64encode(bytes(raw_blob)).decode("ascii")
            with self.assertRaises(secret_store.SecretStoreError):
                secret_store.decrypt_text(root, tampered)

    def test_slot_isolation_delete_and_redacted_descriptions(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "data"
            long_key = "oc_sk_1234567890abcdef_ZZ99"
            short_key = "tiny-key"

            secret_store.set_secret(root, "opencode", long_key)
            secret_store.set_secret(root, "gemini", short_key)

            desc = secret_store.describe_secrets(root)
            self.assertTrue(desc["opencode"]["configured"])
            self.assertEqual(desc["opencode"]["hint"], "oc_s••••ZZ99")
            self.assertTrue(desc["gemini"]["configured"])
            self.assertEqual(desc["gemini"]["hint"], "••••")
            self.assertFalse(desc["openai_compat"]["configured"])

            serialized = json.dumps(desc, ensure_ascii=False)
            self.assertNotIn(long_key, serialized)
            self.assertNotIn(short_key, serialized)
            self.assertNotIn("enc:", serialized)

            self.assertTrue(secret_store.delete_secret(root, "opencode"))
            self.assertEqual(secret_store.get_secret(root, "opencode"), "")
            self.assertEqual(secret_store.get_secret(root, "gemini"), short_key)
            self.assertFalse(secret_store.delete_secret(root, "opencode"))

    def test_corrupted_store_refuses_overwrite_and_decrypt_never_creates_master_key(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "data"
            secret_store.set_secret(root, "gemini", "AIza-keep-safe-123456")

            # 模拟 secrets.json 损坏：读/写都必须显式报错，绝不静默返回空或覆盖清空
            (root / "secrets.json").write_text("{corrupted json", encoding="utf-8")
            with self.assertRaises(secret_store.SecretStoreError):
                secret_store.get_secret(root, "gemini")
            with self.assertRaises(secret_store.SecretStoreError):
                secret_store.set_secret(root, "opencode", "oc_sk_new_value_999999")
            # describe_secrets 为只读展示，应安全降级并带 error 说明而不崩溃
            desc = secret_store.describe_secrets(root)
            self.assertIn("error", desc["opencode"])

            # 缺失 .secret.key 时解密 v1 密文必须报错，且读路径绝不能新建 .secret.key
            root2 = Path(tmp) / "data2"
            token = secret_store.encrypt_text(root2, "sk-read-only-check-123456", force_scheme="v1")
            key_path = root2 / ".secret.key"
            self.assertTrue(key_path.is_file())
            key_path.unlink()
            with self.assertRaises(secret_store.SecretStoreError):
                secret_store.decrypt_text(root2, token)
            self.assertFalse(key_path.exists())


if __name__ == "__main__":
    unittest.main()

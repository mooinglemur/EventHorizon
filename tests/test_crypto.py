from cryptography.fernet import Fernet

from eventhorizon.crypto import SecretBox


def test_encrypt_decrypt_roundtrip():
    box = SecretBox(Fernet.generate_key().decode())
    token = box.encrypt("hunter2")
    assert token != "hunter2"
    assert box.decrypt(token) == "hunter2"


def test_decrypt_none_and_garbage():
    box = SecretBox(Fernet.generate_key().decode())
    assert box.decrypt(None) is None
    assert box.decrypt("not-a-valid-token") is None  # wrong key/corrupt -> None, no raise

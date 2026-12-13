from sqlalchemy.types import Text, TypeDecorator

from app.services.crypto import decrypt_secret, encrypt_secret


class EncryptedText(TypeDecorator):
    """TEXT column whose value is transparently encrypted at rest (see services/crypto.py).

    The database column type is unchanged (TEXT), so no schema migration is needed; legacy
    plaintext rows are read as-is and get encrypted the next time they are written.
    """

    impl = Text
    cache_ok = True

    def process_bind_param(self, value, dialect):
        return encrypt_secret(value)

    def process_result_value(self, value, dialect):
        return decrypt_secret(value)

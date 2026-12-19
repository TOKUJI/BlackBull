"""RS256/ES256 keys and signatures for BearerAuth, imported only when one is built."""
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec, padding, rsa
from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature


def rsa_key(n: int, e: int):
    return rsa.RSAPublicNumbers(e, n).public_key()


def p256_key(x: int, y: int):
    return ec.EllipticCurvePublicNumbers(x, y, ec.SECP256R1()).public_key()


def verifies(alg: str, key, signature: bytes, signed: bytes) -> bool:
    try:
        if alg == 'RS256':
            key.verify(signature, signed, padding.PKCS1v15(), hashes.SHA256())
            return True
        if len(signature) != 64:
            return False
        der = encode_dss_signature(int.from_bytes(signature[:32]), int.from_bytes(signature[32:]))
        key.verify(der, signed, ec.ECDSA(hashes.SHA256()))
        return True
    except InvalidSignature:
        return False

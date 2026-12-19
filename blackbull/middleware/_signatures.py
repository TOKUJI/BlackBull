"""RS256/ES256 keys and signatures for BearerAuth, imported only when one is built."""
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec, padding, rsa
from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature

from .bearer import _b64, _Invalid


def public_key(jwk: dict):
    """``(alg, key)`` for a usable RS256 or ES256 signing key, else ``None``."""
    if not isinstance(jwk.get('kid'), str) or jwk.get('use', 'sig') != 'sig':
        return None
    try:
        if jwk.get('kty') == 'RSA' and jwk.get('alg', 'RS256') == 'RS256':
            n = int.from_bytes(_b64(jwk['n']))
            if n.bit_length() < 2048:
                return None
            return 'RS256', rsa.RSAPublicNumbers(int.from_bytes(_b64(jwk['e'])), n).public_key()
        if jwk.get('kty') == 'EC' and jwk.get('crv') == 'P-256' and jwk.get('alg', 'ES256') == 'ES256':
            x, y = int.from_bytes(_b64(jwk['x'])), int.from_bytes(_b64(jwk['y']))
            return 'ES256', ec.EllipticCurvePublicNumbers(x, y, ec.SECP256R1()).public_key()
    except (KeyError, TypeError, ValueError, _Invalid):
        return None
    return None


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

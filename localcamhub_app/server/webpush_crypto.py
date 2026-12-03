# Copyright (C) 2026 LocalCamHub contributors; SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Web Push standard senza librerie aggiuntive: RFC 8188, RFC 8291 e VAPID (RFC 8292).

Solo ``cryptography``, gia' dipendenza del progetto. Nessuna rete: il modulo
cifra, firma e decifra; l'invio HTTP sta in ``push_sender``.
"""
import base64
import json
import os
import struct
import time
from urllib.parse import urlsplit

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature, encode_dss_signature
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.hmac import HMAC

RECORD_SIZE = 4096
# Limite dei servizi push sul corpo cifrato (RFC 8030 sez. 7.2: almeno 4096 ottetti).
MAX_PAYLOAD = RECORD_SIZE - 86 - 16 - 1
VAPID_TTL = 12 * 3600


class PushCryptoError(ValueError):
    pass


def b64u(data):
    return base64.urlsafe_b64encode(data).rstrip(b'=').decode('ascii')


def unb64u(text):
    if not isinstance(text, str) or len(text) > 4096 or any(c not in
            'ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_=' for c in text):
        raise PushCryptoError('Valore base64url non valido.')
    text = text.rstrip('=')
    try:
        return base64.urlsafe_b64decode(text + '=' * (-len(text) % 4))
    except (ValueError, TypeError):
        raise PushCryptoError('Valore base64url non valido.') from None


def _hmac(key, data):
    mac = HMAC(key, hashes.SHA256())
    mac.update(data)
    return mac.finalize()


def hkdf(salt, ikm, info, length):
    """HKDF-SHA256 (RFC 5869) con un solo blocco di espansione: length <= 32."""
    if not 0 < length <= 32:
        raise PushCryptoError('Lunghezza HKDF non valida.')
    prk = _hmac(salt, ikm)
    return _hmac(prk, info + b'\x01')[:length]


def public_bytes(key):
    return key.public_key().public_bytes(serialization.Encoding.X962,
                                         serialization.PublicFormat.UncompressedPoint)


def load_public(raw):
    if not isinstance(raw, (bytes, bytearray)) or len(raw) != 65 or raw[0] != 4:
        raise PushCryptoError('Chiave pubblica P-256 non valida.')
    try:
        return ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), bytes(raw))
    except ValueError:
        raise PushCryptoError('Chiave pubblica P-256 non valida.') from None


def load_private(raw):
    if not isinstance(raw, (bytes, bytearray)) or len(raw) != 32:
        raise PushCryptoError('Chiave privata P-256 non valida.')
    try:
        return ec.derive_private_key(int.from_bytes(raw, 'big'), ec.SECP256R1())
    except ValueError:
        raise PushCryptoError('Chiave privata P-256 non valida.') from None


def private_bytes(key):
    return key.private_numbers().private_value.to_bytes(32, 'big')


def _nonce(base, sequence):
    return base[:4] + struct.pack('>Q', int.from_bytes(base[4:], 'big') ^ sequence)


def encrypt_records(plaintext, ikm, salt, keyid=b'', record_size=RECORD_SIZE, padding=0):
    """Content-Encoding aes128gcm (RFC 8188) in un solo record finale."""
    if not 18 <= record_size <= 2 ** 32 - 1 or len(salt) != 16 or len(keyid) > 255:
        raise PushCryptoError('Parametri aes128gcm non validi.')
    if len(plaintext) + padding + 1 + 16 > record_size:
        raise PushCryptoError('Contenuto oltre la dimensione del record.')
    prk_cek = hkdf(salt, ikm, b'Content-Encoding: aes128gcm\x00', 16)
    nonce = hkdf(salt, ikm, b'Content-Encoding: nonce\x00', 12)
    record = AESGCM(prk_cek).encrypt(_nonce(nonce, 0), plaintext + b'\x02' + b'\x00' * padding, None)
    return salt + struct.pack('>I', record_size) + bytes([len(keyid)]) + keyid + record


def decrypt_records(body, ikm):
    """Decifra aes128gcm (tutti i record): usato dai test e dal servizio push finto."""
    if len(body) < 21:
        raise PushCryptoError('Intestazione aes128gcm troncata.')
    salt = body[:16]
    record_size = struct.unpack('>I', body[16:20])[0]
    idlen = body[20]
    keyid = body[21:21 + idlen]
    data = body[21 + idlen:]
    if record_size < 18 or not data:
        raise PushCryptoError('Record aes128gcm non valido.')
    key = hkdf(salt, ikm, b'Content-Encoding: aes128gcm\x00', 16)
    nonce = hkdf(salt, ikm, b'Content-Encoding: nonce\x00', 12)
    out = []
    chunks = [data[i:i + record_size] for i in range(0, len(data), record_size)]
    for sequence, chunk in enumerate(chunks):
        try:
            plain = AESGCM(key).decrypt(_nonce(nonce, sequence), chunk, None)
        except Exception:
            raise PushCryptoError('Autenticazione aes128gcm fallita.') from None
        plain = plain.rstrip(b'\x00')
        last = sequence == len(chunks) - 1
        if not plain or plain[-1] != (2 if last else 1):
            raise PushCryptoError('Delimitatore di padding non valido.')
        out.append(plain[:-1])
    return keyid, b''.join(out)


def webpush_ikm(ecdh_secret, auth_secret, ua_public, as_public):
    key_info = b'WebPush: info\x00' + ua_public + as_public
    prk = _hmac(auth_secret, ecdh_secret)
    return _hmac(prk, key_info + b'\x01')


def encrypt(plaintext, ua_public, auth_secret, *, salt=None, as_private=None, padding=0):
    """Cifratura del messaggio push (RFC 8291) per un'iscrizione del browser."""
    if not isinstance(plaintext, (bytes, bytearray)) or len(plaintext) + padding > MAX_PAYLOAD:
        raise PushCryptoError('Notifica troppo grande per Web Push.')
    if not isinstance(auth_secret, (bytes, bytearray)) or len(auth_secret) != 16:
        raise PushCryptoError('Segreto di autenticazione non valido.')
    receiver = load_public(ua_public)
    sender = as_private or ec.generate_private_key(ec.SECP256R1())
    as_public = public_bytes(sender)
    secret = sender.exchange(ec.ECDH(), receiver)
    ikm = webpush_ikm(secret, bytes(auth_secret), bytes(ua_public), as_public)
    return encrypt_records(bytes(plaintext), ikm, salt or os.urandom(16), as_public, RECORD_SIZE, padding)


def decrypt(body, ua_private, auth_secret):
    """Lato browser (solo test e servizio finto): ricava IKM dalla chiave del mittente."""
    if len(body) < 21 or body[20] != 65:
        raise PushCryptoError('Chiave del mittente assente.')
    as_public = body[21:86]
    secret = ua_private.exchange(ec.ECDH(), load_public(as_public))
    ikm = webpush_ikm(secret, auth_secret, public_bytes(ua_private), as_public)
    return decrypt_records(body, ikm)[1]


def audience(endpoint):
    parts = urlsplit(endpoint)
    if parts.scheme not in ('https', 'http') or not parts.hostname:
        raise PushCryptoError('Endpoint push non valido.')
    default = 443 if parts.scheme == 'https' else 80
    port = '' if parts.port in (None, default) else ':' + str(parts.port)
    return parts.scheme + '://' + parts.hostname + port


def vapid_jwt(endpoint, private_key, subject, *, now=None, ttl=VAPID_TTL):
    """JWT ES256 (RFC 7515/7518) con aud/exp/sub come chiede RFC 8292."""
    if not isinstance(subject, str) or not subject.startswith(('mailto:', 'https://')) or len(subject) > 200:
        raise PushCryptoError('Contatto VAPID non valido: serve mailto: o https://.')
    if not 60 <= ttl <= 24 * 3600:
        raise PushCryptoError('Scadenza VAPID non valida.')
    issued = int(time.time() if now is None else now)
    header = b64u(json.dumps({'typ': 'JWT', 'alg': 'ES256'}, separators=(',', ':')).encode())
    claims = b64u(json.dumps({'aud': audience(endpoint), 'exp': issued + ttl, 'sub': subject},
                             separators=(',', ':')).encode())
    signing_input = (header + '.' + claims).encode('ascii')
    der = private_key.sign(signing_input, ec.ECDSA(hashes.SHA256()))
    r, s = decode_dss_signature(der)
    return header + '.' + claims + '.' + b64u(r.to_bytes(32, 'big') + s.to_bytes(32, 'big'))


def vapid_authorization(endpoint, private_key, subject, *, now=None, ttl=VAPID_TTL):
    return 'vapid t=' + vapid_jwt(endpoint, private_key, subject, now=now, ttl=ttl) + ', k=' + b64u(public_bytes(private_key))


def verify_vapid(header, endpoint, *, now=None):
    """Verifica lato servizio push (test e servizio finto). Restituisce le claims."""
    if not isinstance(header, str) or not header.startswith('vapid '):
        raise PushCryptoError('Schema VAPID assente.')
    fields = dict(part.strip().split('=', 1) for part in header[6:].split(',') if '=' in part)
    token, key = fields.get('t', ''), fields.get('k', '')
    pieces = token.split('.')
    if len(pieces) != 3:
        raise PushCryptoError('JWT VAPID non valido.')
    public = load_public(unb64u(key))
    signature = unb64u(pieces[2])
    if len(signature) != 64:
        raise PushCryptoError('Firma VAPID non valida.')
    try:
        public.verify(encode_dss_signature(int.from_bytes(signature[:32], 'big'), int.from_bytes(signature[32:], 'big')),
                      (pieces[0] + '.' + pieces[1]).encode('ascii'), ec.ECDSA(hashes.SHA256()))
    except Exception:
        raise PushCryptoError('Firma VAPID non valida.') from None
    if json.loads(unb64u(pieces[0])) != {'typ': 'JWT', 'alg': 'ES256'}:
        raise PushCryptoError('Intestazione JWT non valida.')
    claims = json.loads(unb64u(pieces[1]))
    current = time.time() if now is None else now
    if claims.get('aud') != audience(endpoint) or not current < claims.get('exp', 0) <= current + 24 * 3600:
        raise PushCryptoError('Claims VAPID non valide.')
    return claims, key


class VapidKeys:
    """Coppia VAPID in un file protetto fuori dal repository (DACL come server.key)."""

    def __init__(self, private_key):
        self.private_key = private_key
        self.public_b64 = b64u(public_bytes(private_key))

    @classmethod
    def load_or_create(cls, path, protect):
        if path.exists():
            if path.is_symlink() or path.stat().st_size > 4096:
                raise PushCryptoError('File chiavi VAPID non valido.')
            protect(path)
            data = json.loads(path.read_text('utf-8-sig'))
            if not isinstance(data, dict) or set(data) != {'version', 'private', 'public'} or data['version'] != 1:
                raise PushCryptoError('File chiavi VAPID non valido.')
            keys = cls(load_private(unb64u(data['private'])))
            if keys.public_b64 != data['public']:
                raise PushCryptoError('File chiavi VAPID incoerente.')
            return keys
        path.parent.mkdir(parents=True, exist_ok=True)
        temp = path.with_name(path.name + '.' + os.urandom(8).hex() + '.tmp')
        keys = cls(ec.generate_private_key(ec.SECP256R1()))
        try:
            # Il file nasce vuoto e si protegge PRIMA di scrivere materiale privato.
            temp.touch(exist_ok=False)
            protect(temp)
            temp.write_text(json.dumps({'version': 1, 'private': b64u(private_bytes(keys.private_key)),
                                        'public': keys.public_b64}), encoding='utf-8')
            os.replace(temp, path)
        finally:
            temp.unlink(missing_ok=True)
        return keys

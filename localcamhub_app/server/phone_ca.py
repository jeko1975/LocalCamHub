# Copyright (C) 2026 LocalCamHub contributors; SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""CA locale per i telefoni e certificato del gateway su una porta HTTPS dedicata.

Il certificato attuale (``server.crt``, autofirmato) resta invariato sulla porta principale:
i PC Windows lo riconoscono dall'impronta esatta (``avvia_vid``, ``client_updates``) e
cambiarlo li scollegherebbe. I telefoni usano invece ``phone_port`` (server.json) con un
certificato firmato da questa CA, che sul telefono si installa una volta sola.

La CA:

- e' una radice ECDSA P-256 valida 10 anni, ``CA:TRUE`` con ``pathlen:0``;
- ha vincoli di nome critici (RFC 5280 §4.2.1.10): firma solo indirizzi IP della
  ``lan_network`` e nomi sotto ``.invalid``, cioe' nessun nome DNS reale. Se la chiave
  uscisse dal server non servirebbe a impersonare siti Internet sui telefoni;
- ha la chiave privata in ``phone-ca.key``, protetta come ``server.key``.

Il certificato del gateway per i telefoni dura 397 giorni (sotto gli 825 richiesti da
Apple per le radici installate a mano) e si rinnova da solo 45 giorni prima della scadenza,
senza toccare i telefoni.
"""
from __future__ import annotations

import hashlib
import ipaddress
import json
import logging
import os
import secrets
import ssl
from datetime import datetime, timedelta, timezone
from pathlib import Path

from aiohttp import web
from cryptography import x509
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

LOG = logging.getLogger('localcamhub.phone_ca')

CA_KEY = 'phone-ca.key'
CA_CERT = 'phone-ca.crt'
LEAF_KEY = 'phone.key'
LEAF_CERT = 'phone.crt'
DEFAULT_PORT = 9444
CA_DAYS = 3650
LEAF_DAYS = 397
RENEW_DAYS = 45
# Unico nome DNS ammesso dai vincoli: il dominio riservato .invalid (RFC 6761) non
# risolve mai, quindi la CA non puo' firmare nomi reali.
RESERVED_DNS = 'invalid'
DOWNLOAD = '/phone-ca.crt'


class CAError(ValueError):
    pass


def _now():
    return datetime.now(timezone.utc)


def lan(config):
    """IP e rete LAN del server; la CA non ha senso su un'installazione solo loopback."""
    try:
        address = ipaddress.IPv4Address(config['ip'])
        network = ipaddress.IPv4Network(config['lan_network'], strict=False)
    except (KeyError, TypeError, ValueError):
        raise CAError('Configurazione server senza IP e rete LAN validi.') from None
    if address.is_loopback or network.is_loopback or not network.is_private or address not in network:
        raise CAError('La CA per i telefoni richiede l IP LAN privato del server e la sua rete (non loopback).')
    return address, network


def check_port(config, port):
    from localcamhub_app.server import video_engine
    if type(port) is not int or not 1024 <= port <= 65535:
        raise CAError('Porta per i telefoni non valida: usare 1024-65535.')
    if port in video_engine.ports(config).values() or port == config.get('port', 9443):
        raise CAError('La porta per i telefoni deve essere diversa dalle altre porte del server.')
    return port


def _pem(cert):
    return cert.public_bytes(serialization.Encoding.PEM)


def _key_pem(key):
    return key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())


def _write_private(path, data, protect):
    """Chiave privata: il file temporaneo nasce vuoto e si protegge PRIMA di scriverci."""
    temp = path.with_name(path.name + '.tmp')
    temp.unlink(missing_ok=True)
    temp.touch(exist_ok=False)
    protect(temp)
    temp.write_bytes(data)
    os.replace(temp, path)


def _write_public(path, data):
    temp = path.with_name(path.name + '.tmp')
    temp.write_bytes(data)
    os.replace(temp, path)


def load_ca(base):
    base = Path(base)
    cert = x509.load_pem_x509_certificate((base / CA_CERT).read_bytes())
    key = serialization.load_pem_private_key((base / CA_KEY).read_bytes(), None)
    if key.public_key().public_bytes(serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo) != \
            cert.public_key().public_bytes(serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo):
        raise CAError('Chiave e certificato della CA non corrispondono.')
    return cert, key


def fingerprint(cert):
    """SHA-256 del DER in esadecimale maiuscolo a coppie, come lo mostrano iPhone e Android."""
    digest = hashlib.sha256(cert.public_bytes(serialization.Encoding.DER)).hexdigest().upper()
    return ':'.join(digest[i:i + 2] for i in range(0, len(digest), 2))


def permitted_network(ca_cert):
    try:
        constraints = ca_cert.extensions.get_extension_for_class(x509.NameConstraints).value
    except x509.ExtensionNotFound:
        return None
    for name in constraints.permitted_subtrees or []:
        if isinstance(name, x509.IPAddress) and isinstance(name.value, ipaddress.IPv4Network):
            return name.value
    return None


def create(base, config, protect, *, now=None):
    """Crea CA e primo certificato del gateway. Non sovrascrive mai una CA esistente."""
    base = Path(base)
    address, network = lan(config)
    if (base / CA_KEY).exists() or (base / CA_CERT).exists():
        raise CAError('CA locale gia presente: nessuna sovrascrittura.')
    now = now or _now()
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([
        x509.NameAttribute(NameOID.ORGANIZATION_NAME, 'LocalCamHub'),
        # Suffisso casuale: due installazioni hanno CA distinguibili sul telefono.
        x509.NameAttribute(NameOID.COMMON_NAME, 'LocalCamHub CA telefoni ' + str(address) + ' ' + secrets.token_hex(3)),
    ])
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name)
            .public_key(key.public_key()).serial_number(x509.random_serial_number())
            .not_valid_before(now - timedelta(minutes=5)).not_valid_after(now + timedelta(days=CA_DAYS))
            .add_extension(x509.BasicConstraints(ca=True, path_length=0), True)
            .add_extension(x509.KeyUsage(digital_signature=False, content_commitment=False, key_encipherment=False,
                                         data_encipherment=False, key_agreement=False, key_cert_sign=True, crl_sign=True,
                                         encipher_only=False, decipher_only=False), True)
            .add_extension(x509.NameConstraints(permitted_subtrees=[x509.IPAddress(network), x509.DNSName(RESERVED_DNS)],
                                                excluded_subtrees=None), True)
            .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), False)
            .sign(key, hashes.SHA256()))
    key_path = base / CA_KEY
    key_path.touch(exist_ok=False)
    protect(key_path)
    key_path.write_bytes(_key_pem(key))
    (base / CA_CERT).write_bytes(_pem(cert))
    issue_leaf(base, config, protect, now=now)
    return cert


def issue_leaf(base, config, protect, *, now=None):
    base = Path(base)
    ca_cert, ca_key = load_ca(base)
    address, _ = lan(config)
    network = permitted_network(ca_cert)
    if network is None or address not in network:
        raise CAError('IP del server fuori dalla rete firmabile dalla CA: serve una nuova CA sui telefoni.')
    now = now or _now()
    if ca_cert.not_valid_after_utc <= now + timedelta(days=RENEW_DAYS):
        raise CAError('CA locale in scadenza: crearne una nuova e reinstallarla sui telefoni.')
    key = ec.generate_private_key(ec.SECP256R1())
    cert = (x509.CertificateBuilder()
            .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, 'LocalCamHub ' + str(address))]))
            .issuer_name(ca_cert.subject).public_key(key.public_key()).serial_number(x509.random_serial_number())
            .not_valid_before(now - timedelta(minutes=5))
            .not_valid_after(min(now + timedelta(days=LEAF_DAYS), ca_cert.not_valid_after_utc))
            .add_extension(x509.SubjectAlternativeName([x509.IPAddress(address)]), False)
            .add_extension(x509.BasicConstraints(ca=False, path_length=None), True)
            .add_extension(x509.KeyUsage(digital_signature=True, content_commitment=False, key_encipherment=False,
                                         data_encipherment=False, key_agreement=False, key_cert_sign=False, crl_sign=False,
                                         encipher_only=False, decipher_only=False), True)
            .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), False)
            .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), False)
            .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()), False)
            .sign(ca_key, hashes.SHA256()))
    # Prima la chiave, poi il certificato: un'interruzione a meta' lascia una coppia
    # che leaf_problem() riconosce come non corrispondente e che si riemette.
    _write_private(base / LEAF_KEY, _key_pem(key), protect)
    _write_public(base / LEAF_CERT, _pem(cert))
    LOG.info('phone_certificate_issued not_after=%s', cert.not_valid_after_utc.date().isoformat())
    return cert


def leaf_problem(base, config, *, now=None):
    """Motivo per riemettere il certificato dei telefoni, oppure ''."""
    base = Path(base)
    now = now or _now()
    try:
        ca_cert = x509.load_pem_x509_certificate((base / CA_CERT).read_bytes())
        cert = x509.load_pem_x509_certificate((base / LEAF_CERT).read_bytes())
        key = serialization.load_pem_private_key((base / LEAF_KEY).read_bytes(), None)
    except FileNotFoundError:
        return 'missing'
    except ValueError:
        return 'unreadable'
    spki = serialization.PublicFormat.SubjectPublicKeyInfo
    if key.public_key().public_bytes(serialization.Encoding.DER, spki) != cert.public_key().public_bytes(serialization.Encoding.DER, spki):
        return 'key_mismatch'
    try:
        cert.verify_directly_issued_by(ca_cert)
    except (ValueError, TypeError, InvalidSignature):
        return 'other_ca'
    try:
        names = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value.get_values_for_type(x509.IPAddress)
    except x509.ExtensionNotFound:
        names = []
    if names != [ipaddress.IPv4Address(config['ip'])]:
        return 'address_changed'
    if cert.not_valid_after_utc - now < timedelta(days=RENEW_DAYS):
        return 'expiring'
    return ''


def ensure_leaf(base, config, protect, *, now=None):
    """Riemette il certificato dei telefoni se serve. True se e' cambiato."""
    problem = leaf_problem(base, config, now=now)
    if not problem:
        return False
    LOG.info('phone_certificate_renew reason=%s', problem)
    issue_leaf(base, config, protect, now=now)
    return True


def available(base):
    base = Path(base)
    return all((base / name).is_file() for name in (CA_KEY, CA_CERT))


def server_context(base):
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    load_chain(context, base)
    return context


def load_chain(context, base):
    # Su un contesto gia' in uso vale per le connessioni nuove: rinnovo senza riavvio.
    context.load_cert_chain(Path(base) / LEAF_CERT, Path(base) / LEAF_KEY)


def info(base, config):
    """Dati pubblici per la pagina: nessun segreto, solo certificato pubblico e indirizzo."""
    base = Path(base)
    port = config.get('phone_port')
    try:
        cert = x509.load_pem_x509_certificate((base / CA_CERT).read_bytes())
    except (OSError, ValueError):
        return {'available': False}
    if type(port) is not int:
        return {'available': False}
    return {'available': True, 'port': port, 'url': 'https://' + str(config['ip']) + ':' + str(port) + '/video.html',
            'download': DOWNLOAD, 'sha256': fingerprint(cert), 'name': cert.subject.rfc4514_string(),
            'not_after': cert.not_valid_after_utc.date().isoformat()}


def enable(base, port, protect):
    """Comando ``localcamhub.py phone-ca``: crea la CA se manca e registra la porta."""
    base = Path(base)
    path = base / 'server.json'
    config = json.loads(path.read_text('utf-8-sig'))
    check_port(config, port)
    created = False
    if not (base / CA_KEY).exists() and not (base / CA_CERT).exists():
        create(base, config, protect)
        created = True
    elif not available(base):
        raise CAError('CA locale incompleta (manca phone-ca.key o phone-ca.crt): controllare a mano, nessuna sovrascrittura.')
    else:
        ensure_leaf(base, config, protect)
    if config.get('phone_port') != port:
        config['phone_port'] = port
        temp = path.with_name(path.name + '.tmp')
        temp.write_text(json.dumps(config, indent=2), encoding='utf-8')
        os.replace(temp, path)
    return created, info(base, config)


def install(app, base, config):
    base = Path(base)

    async def download(request):
        try:
            cert = x509.load_pem_x509_certificate((base / CA_CERT).read_bytes())
        except (OSError, ValueError):
            raise web.HTTPNotFound(text='CA locale per i telefoni non preparata.') from None
        # DER con il tipo delle CA: iPhone lo apre come profilo, Android lo salva per
        # l'installazione da Impostazioni. Solo il certificato pubblico, mai la chiave.
        return web.Response(body=cert.public_bytes(serialization.Encoding.DER), content_type='application/x-x509-ca-cert',
                            headers={'Content-Disposition': 'attachment; filename="LocalCamHub-CA.crt"'})

    async def details(request):
        return web.json_response(info(base, config))

    app.router.add_get(DOWNLOAD, download)
    app.router.add_get('/api/phone-ca', details)

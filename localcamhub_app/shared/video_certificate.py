# Copyright (C) 2026 LocalCamHub contributors; SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Singolo certificato verificato nell'archivio Windows del solo utente."""
import pywintypes
import win32crypt
import win32cryptcon as constants


# Chrome consulta esplicitamente questo archivio. Il Root utente ordinario
# protegge le aggiunte: un Blob scritto a mano non e' una radice autorizzata.
STORE_LOCATION = constants.CERT_SYSTEM_STORE_CURRENT_USER_GROUP_POLICY


def _contains_certificate(der, provider, location):
    try:
        store = win32crypt.CertOpenStore(
            provider, 0, None, location | constants.CERT_STORE_READONLY_FLAG, 'ROOT')
    except pywintypes.error as exc:
        if exc.winerror in (2, 3):
            return False
        raise
    contexts = []
    try:
        store.CertControlStore(0, constants.CERT_STORE_CTRL_RESYNC, None)
        contexts = store.CertEnumCertificatesInStore()
        return any(context.CertEncoded == der for context in contexts)
    finally:
        for context in contexts:
            context.CertFreeCertificateContext()
        store.CertCloseStore()


def user_has_certificate(der):
    try:
        if _contains_certificate(der, constants.CERT_STORE_PROV_SYSTEM_REGISTRY, STORE_LOCATION):
            return True
    except pywintypes.error as exc:
        if exc.winerror != 5:
            raise
    # Il provider Root ordinario esclude i Blob non autorizzati: presenza nativa,
    # non sola presenza nel registro, anche quando l'archivio gestito e' vietato.
    return _contains_certificate(der, constants.CERT_STORE_PROV_SYSTEM,
                                 constants.CERT_SYSTEM_STORE_CURRENT_USER)


def _register_certificate(der, provider, location):
    store = win32crypt.CertOpenStore(
        provider, 0, None, location, 'ROOT')
    try:
        context = store.CertAddEncodedCertificateToStore(
            constants.X509_ASN_ENCODING, der, constants.CERT_STORE_ADD_REPLACE_EXISTING)
        context.CertFreeCertificateContext()
    finally:
        store.CertCloseStore()


def register_user_certificate(der):
    # API nativa: un solo leaf, nessuna policy globale o privilegi amministrativi.
    try:
        _register_certificate(der, constants.CERT_STORE_PROV_SYSTEM_REGISTRY, STORE_LOCATION)
    except pywintypes.error as exc:
        if exc.winerror != 5:
            raise
        # Utenti standard possono non scrivere Policies. Il provider ordinario
        # richiede la conferma Windows prevista, senza aggirare ProtectedRoots.
        _register_certificate(der, constants.CERT_STORE_PROV_SYSTEM,
                               constants.CERT_SYSTEM_STORE_CURRENT_USER)
    if not user_has_certificate(der):
        raise RuntimeError('Certificato non persistente nell’archivio Windows dell’utente.')

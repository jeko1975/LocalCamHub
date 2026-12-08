# Copyright (C) 2026 LocalCamHub contributors; SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Account Tapo comune da terminale, sul server LocalCamHub già avviato.

Usa la stessa API del pannello (/api/ip-cameras/shared-account): il server prova una
telecamera alla volta, si ferma al primo rifiuto e salva solo dove la telecamera accetta.
Va eseguito sul PC server (l'API accetta solo il browser o i programmi del server).

La password si scrive due volte in un prompt nascosto: mai come argomento, mai stampata,
mai scritta su disco. La connessione verifica il certificato data/server.crt.

    python tools/tapo_shared_account.py --data-dir data
"""
import argparse
import getpass
import http.client
import json
import ssl
import sys
from pathlib import Path

MARKS = {'ok': '✓', 'ok_enabled': '✓', 'paths': '•'}


def tapo_targets(items, requested=None):
    """Configured Tapo cameras with an address, optionally limited to the requested ids."""
    tapo = [item for item in items if item.get('provider') == 'tapo' and item.get('host')]
    if requested:
        known = {item['id'] for item in tapo}
        unknown = [key for key in requested if key not in known]
        if unknown:
            raise ValueError('Telecamere Tapo non trovate: ' + ', '.join(unknown))
        tapo = [item for item in tapo if item['id'] in requested]
    return tapo


def report_lines(report):
    lines = [report.get('message', '')]
    for item in report.get('items', []):
        lines.append(f"  {MARKS.get(item.get('status'), '✗')} {item.get('label')}: {item.get('message')}")
    return lines


def read_credentials(path):
    """First line user, second line password; only line endings are removed, never printed."""
    lines = Path(path).read_text(encoding='utf-8-sig').splitlines()
    if len(lines) < 2 or not lines[0].strip() or not lines[1]:
        raise ValueError('servono utente sulla prima riga e password sulla seconda')
    return lines[0].strip(), lines[1]


class Server:
    def __init__(self, data, timeout):
        config = json.loads((data / 'server.json').read_text('utf-8-sig'))
        self.host, self.port = config['ip'], int(config['port'])
        context = ssl.create_default_context(cafile=str(data / 'server.crt'))  # The server's own self-signed certificate.
        self.connection = http.client.HTTPSConnection(self.host, self.port, context=context, timeout=timeout)
        self.origin = f'https://{self.host}:{self.port}'

    def call(self, method, path, body=None):
        headers = {'Origin': self.origin, 'Content-Type': 'application/json'} if body is not None else {}
        self.connection.request(method, path, body=json.dumps(body) if body is not None else None, headers=headers)
        response = self.connection.getresponse(); text = response.read().decode('utf-8', 'replace')
        if response.status != 200:
            raise RuntimeError(f'Il server ha risposto {response.status}: {text.strip()}')
        return json.loads(text)


def main(argv=None):
    parser = argparse.ArgumentParser(description='Applica lo stesso Account telecamera Tapo a più telecamere.')
    parser.add_argument('--data-dir', type=Path, default=Path('data'))
    parser.add_argument('--ids', nargs='*', help='Solo queste telecamere (id); predefinito: tutte le Tapo')
    parser.add_argument('--no-enable', action='store_true', help='Non attivare la visualizzazione')
    parser.add_argument('--credentials-file', type=Path,
                        help='File con utente sulla prima riga e password sulla seconda (tenerlo in data/, escluso da git)')
    args = parser.parse_args(argv)
    try:
        # One camera at a time, up to ~12 s each: one generous timeout for the whole run.
        server = Server(args.data_dir.resolve(), timeout=900)
        targets = tapo_targets(server.call('GET', '/api/ip-cameras')['items'], args.ids)
    except (OSError, ValueError, KeyError, RuntimeError, ssl.SSLError) as error:
        print('Server LocalCamHub non raggiungibile o elenco non valido:', error); return 1
    if not targets:
        print('Nessuna telecamera Tapo configurata.'); return 1
    print('Telecamere:', ', '.join(item['label'] for item in targets))
    if args.credentials_file:
        try:
            username, password = read_credentials(args.credentials_file)
        except (OSError, ValueError) as error:
            print('File delle credenziali non valido:', error); return 2
    else:
        username = input('Utente dell’Account telecamera (non l’email TP-Link): ').strip()
        if not username or '@' in username:
            print('Utente non valido: serve il nome dell’Account telecamera creato nell’app, non l’email.'); return 2
        password = getpass.getpass('Password (non viene mostrata): ')
        if password and password != getpass.getpass('Ripeti la password: '):
            password = ''; print('Le due password non coincidono: nessuna telecamera contattata.'); return 2
    if not username or '@' in username or not password:
        print('Utente o password non validi: serve l’Account telecamera creato nell’app, non l’email TP-Link.'); return 2
    try:
        report = server.call('POST', '/api/ip-cameras/shared-account',
                             {'username': username, 'password': password, 'ids': [item['id'] for item in targets],
                              'enable': not args.no_enable})
    except (OSError, ValueError, RuntimeError, ssl.SSLError) as error:
        print('Applicazione non riuscita:', error); return 1
    finally:
        password = ''
    print('\n'.join(report_lines(report)))
    return 0 if report.get('saved') else 3


if __name__ == '__main__':
    raise SystemExit(main())

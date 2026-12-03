# Copyright (C) 2026 LocalCamHub contributors; SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Open a browser client without installing certificates or bypassing TLS checks."""
import argparse,socket,webbrowser
from urllib.parse import urlencode,urlsplit,urlunsplit
def client_url(server,name,viewer=False):
    parts=urlsplit(server)
    if parts.scheme!='https' or not parts.hostname or parts.username or parts.password or parts.query or parts.fragment or parts.path not in ('','/'):
        raise ValueError('Use an HTTPS server origin without a path, credentials, query or fragment.')
    name=name.strip()
    if not name or len(name)>100 or any(ord(c)<32 for c in name):raise ValueError('Invalid station name.')
    query={'name':name}
    if not viewer:query['mode']='camera'
    return urlunsplit((parts.scheme,parts.netloc,'/video.html',urlencode(query),''))
def main(argv=None):
    p=argparse.ArgumentParser(description='Open a LocalCamHub browser client')
    p.add_argument('--server',required=True);p.add_argument('--name',default=socket.gethostname());p.add_argument('--viewer',action='store_true');p.add_argument('--print-url',action='store_true')
    a=p.parse_args(argv)
    try:url=client_url(a.server,a.name,a.viewer)
    except ValueError as e:p.error(str(e))
    if a.print_url:print(url)
    else:webbrowser.open(url)
    return 0
if __name__=='__main__':raise SystemExit(main())

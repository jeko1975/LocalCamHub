# Copyright (C) 2026 LocalCamHub contributors; SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Identita' del client desktop sul medesimo server HTTPS verificato."""
import json
import re
import ssl
import time
from urllib.request import Request,HTTPSHandler,HTTPRedirectHandler,build_opener

PC_COOKIE='__Host-localcamhub_pc'
SESSION_COOKIE='__Host-localcamhub_session'
DESKTOP_COOKIE='__Host-localcamhub_desktop'


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self,*args,**kwargs):raise ValueError('Redirect aggiornamento rifiutato.')


def request(url,cert,path,body=None,limit=16384):
    opener=build_opener(HTTPSHandler(context=ssl.create_default_context(cafile=str(cert))),NoRedirect())
    data=json.dumps(body).encode() if body is not None else None
    req=Request(url+path,data=data,headers={'Content-Type':'application/json'} if data else {})
    with opener.open(req,timeout=20) as response:
        raw=response.read(limit+1)
    if len(raw)>limit:raise ValueError('Risposta oltre il limite.')
    return raw


def enroll(driver,url,cert,name):
    cookies={item['name']:item['value'] for item in driver.get_cookies()}
    data=json.loads(request(url,cert,'/api/client/enroll',{'name':name,'pc':cookies.get(PC_COOKIE),'session':cookies.get(SESSION_COOKIE)}))
    if data.get('cookies')!={'pc':PC_COOKIE,'session':SESSION_COOKIE}:raise ValueError('Identita client non valida.')
    values=[(PC_COOKIE,data.get('pc')),(SESSION_COOKIE,data.get('session'))]
    if 'desktop' in data:values.append((DESKTOP_COOKIE,data['desktop']))
    if any(not isinstance(value,str) or not re.fullmatch('[A-Za-z0-9_-]{43}',value) for _,value in values):raise ValueError('Identita client non valida.')
    for key,value in values:
        cookie={'name':key,'value':value,'path':'/','secure':True,'httpOnly':True,'sameSite':'Strict'}
        if key in (PC_COOKIE,DESKTOP_COOKIE):cookie['expiry']=int(time.time())+365*24*3600
        driver.add_cookie(cookie)
    return data['status']

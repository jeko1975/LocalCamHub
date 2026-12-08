# Copyright (C) 2026 LocalCamHub contributors; SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Synthetic LAN discovery and administrator routes; no real sockets or cameras."""
import asyncio
import json
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch
from aiohttp import web
from aiohttp.test_utils import TestClient,TestServer
from localcamhub_app.cameras import camera_discovery as discovery
from localcamhub_app.server import camera_routes
from localcamhub_app.cameras import sd_recordings as sd

CONFIG={'ip':'192.0.2.1','lan_network':'192.0.2.0/29'}
MESSAGE='urn:uuid:owner-test'

def reply(host='192.0.2.2',endpoint=None,related=MESSAGE,model='Tapo_C200',manufacturer='TP-Link'):
    endpoint=endpoint or 'http://'+host+':2020/onvif/device_service'
    return (f'<s:Envelope xmlns:s="{discovery.SOAP}" xmlns:a="{discovery.ADDRESS}" xmlns:d="{discovery.DISCOVERY}">'
            f'<s:Header><a:RelatesTo>{related}</a:RelatesTo></s:Header><s:Body><d:ProbeMatches><d:ProbeMatch>'
            '<d:Types>dn:NetworkVideoTransmitter</d:Types>'
            f'<d:Scopes>onvif://www.onvif.org/hardware/{model} onvif://www.onvif.org/manufacturer/{manufacturer}</d:Scopes>'
            f'<d:XAddrs>{endpoint}</d:XAddrs></d:ProbeMatch></d:ProbeMatches></s:Body></s:Envelope>').encode()

class Parsing(unittest.TestCase):
    def test_onvif_result_contains_identity_suggestions_without_credentials_or_save(self):
        items=discovery.parse_reply(reply(),'192.0.2.2',CONFIG,{MESSAGE})
        self.assertEqual(len(items),1);row=items[0]
        self.assertEqual((row['host'],row['onvif_port'],row['provider']),('192.0.2.2','2020','tapo'))
        self.assertEqual((row['paths'],row['low_quality_path']),('/stream1','/stream2'))
        self.assertTrue(row['authentication_required']);self.assertFalse(row['configured'])
        for key in ('password','username','xaddr','url'):self.assertNotIn(key,row)
    def test_wrong_source_network_server_and_unrelated_messages_are_ignored(self):
        for peer in ('192.0.2.1','192.0.2.0','192.0.2.7','198.51.100.2','127.0.0.1','example.invalid'):
            self.assertEqual(discovery.parse_reply(reply(),peer,CONFIG,{MESSAGE}),[])
        self.assertEqual(discovery.parse_reply(reply(related='urn:uuid:foreign'),'192.0.2.2',CONFIG,{MESSAGE}),[])
    def test_xaddr_cannot_redirect_to_other_host_protocol_or_credentials(self):
        urls=['http://192.0.2.3:2020/onvif/device_service','http://198.51.100.2/onvif/device_service',
              'http://example.invalid/onvif/device_service','https://192.0.2.2/onvif/device_service',
              'http://u:p@192.0.2.2/onvif/device_service','http://192.0.2.2/private',
              'http://192.0.2.2/onvif/../private','http://192.0.2.2/onvif/%2e%2e',
              'http://192.0.2.2/onvif/device_service?redirect=1','http://192.0.2.2:0/onvif/device_service']
        for endpoint in urls:
            with self.subTest(endpoint=endpoint):self.assertEqual(discovery.parse_reply(reply(endpoint=endpoint),'192.0.2.2',CONFIG,{MESSAGE}),[])
    def test_xml_limits_entities_utf16_and_unexpected_types_are_rejected(self):
        variants=[b'',b'<broken',b'x'*32769,b'<!DOCTYPE x>'+reply(),reply().decode().encode('utf-16'),
                  reply().replace(b'NetworkVideoTransmitter',b'Printer'),
                  reply().replace(b'<d:Scopes>',b'<extra/>'*513+b'<d:Scopes>')]
        for data in variants:self.assertEqual(discovery.parse_reply(data,'192.0.2.2',CONFIG,{MESSAGE}),[])
    def test_ambiguous_hardware_does_not_become_hikvision_and_vendor_scopes_are_sanitized(self):
        row=discovery.parse_reply(reply(model='Unknown%0Acamera',manufacturer='Unknown'),'192.0.2.2',CONFIG,{MESSAGE})[0]
        self.assertEqual(row['provider'],'generic');self.assertNotIn('\n',row['model'])
        row=discovery.parse_reply(reply(model='EZVIZ_C6N',manufacturer='Hikvision'),'192.0.2.2',CONFIG,{MESSAGE})[0]
        self.assertEqual(row['provider'],'hikvision')
    def test_generic_hardware_uses_name_scope_without_inventing_vendor(self):
        for name,provider in [('Tapo_C200','tapo'),('Ingresso','generic')]:
            raw=reply(model='IPC',manufacturer='Unknown').replace(b'<d:Scopes>',b'<d:Scopes>onvif://www.onvif.org/name/'+name.encode()+b' ')
            value=discovery.parse_reply(raw,'192.0.2.2',CONFIG,{MESSAGE})[0]
            self.assertEqual(value['model'],name);self.assertEqual(value['label'],name);self.assertEqual(value['provider'],provider)
    def test_tapo_brand_only_in_name_scope_is_recognized_but_never_overrides_hardware(self):
        # Field reply of a Tapo C310/C200: bare hardware, no manufacturer, brand in the name scope.
        raw=reply(model='C310',manufacturer='').replace(b'<d:Scopes>',b'<d:Scopes>onvif://www.onvif.org/name/Tapo%20C310 ')
        value=discovery.parse_reply(raw,'192.0.2.2',CONFIG,{MESSAGE})[0]
        self.assertEqual((value['provider'],value['model'],value['label']),('tapo','C310','Tapo C310'))
        self.assertEqual((value['onvif_port'],value['paths'],value['low_quality_path']),('2020','/stream1','/stream2'))
        raw=reply(model='EZVIZ_C6N',manufacturer='Hikvision').replace(b'<d:Scopes>',b'<d:Scopes>onvif://www.onvif.org/name/Tapo%20vecchia ')
        self.assertEqual(discovery.parse_reply(raw,'192.0.2.2',CONFIG,{MESSAGE})[0]['provider'],'hikvision')

    def test_qr_hints_ignore_password_urls_and_foreign_hosts(self):
        data={'model':'Tapo C200','host':'192.0.2.2','mac':'02-00-00-00-00-01','device_id':'FAKE-ID',
              'password':'not-imported','username':'not-imported','url':'http://example.invalid/'}
        value=discovery.identify_hint(data,CONFIG)
        self.assertEqual(value['mac'],'02:00:00:00:00:01');self.assertEqual(value['device_id'],'FAKE-ID')
        self.assertNotIn('not-imported',json.dumps(value));self.assertNotIn('url',value)
        for host in ('192.0.2.1','198.51.100.2','localhost'):self.assertNotIn('host',discovery.identify_hint({'host':host},CONFIG))
        with self.assertRaises(discovery.DiscoveryError):discovery.identify_hint('raw-qr',CONFIG)

FAKE_SERIAL='CS-X0-TEST-00000000000000AAAATE0000001'  # Synthetic: model + digits + letters + 9-char short serial.

def sadp_reply(host='192.0.2.3',related='SADP-TEST',**changes):
    """Synthetic SADP ProbeMatch with the tag set seen on owner cameras; no real identifiers."""
    fields={'Uuid':related,'Types':'inquiry','DeviceType':'000001','DeviceDescription':'CS-X0-TEST','DeviceSN':FAKE_SERIAL,
            'CommandPort':'8000','HttpPort':'80','MAC':'02-00-00-00-00-03','IPv4Address':host,'IPv4SubnetMask':'255.255.255.248',
            'IPv4Gateway':'192.0.2.6','DHCP':'false','AnalogChannelNum':'0','DigitalChannelNum':'2',
            'SoftwareVersion':'V5.3.8build 260101','DSPVersion':'V7.0 build 260101','OEMInfo':'N/A','EZVIZCode':'true',
            'SDKServerStatus':'true','SDKOverTLSServerStatus':'true','SDKOverTLSPort':'8443','Activated':'true',
            'Salt':'fixture-salt','PasswordResetAbility':'true'}
    fields.update(changes)
    body=''.join(f'<{key}>{value}</{key}>' for key,value in fields.items() if value is not None)
    return ('<?xml version="1.0" encoding="UTF-8"?><ProbeMatch>'+body+'</ProbeMatch>').encode()

class Sadp(unittest.TestCase):
    def test_probe_is_the_read_only_inquiry(self):
        text=discovery.sadp_probe('SADP-TEST').decode()
        self.assertIn('<Types>inquiry</Types>',text);self.assertIn('<Uuid>SADP-TEST</Uuid>',text)
        for word in ('activate','reset','update','Password','MAC'):self.assertNotIn(word,text)
    def test_reply_yields_identity_ports_and_lenses_without_secrets(self):
        item=discovery.parse_sadp(sadp_reply(),'192.0.2.3',CONFIG,{'SADP-TEST'})
        self.assertEqual((item['host'],item['model'],item['manufacturer'],item['provider']),('192.0.2.3','CS-X0-TEST','EZVIZ','hikvision'))
        self.assertEqual((item['mac'],item['serial'],item['lenses']),('02:00:00:00:00:03',FAKE_SERIAL,2))
        self.assertEqual(item['ports'],{'command':8000,'http':80,'sdk_tls':8443});self.assertTrue(item['activated'])
        self.assertEqual(item['firmware'],'V5.3.8build 260101');self.assertEqual(item['protocols'],['sadp'])
        self.assertNotIn('fixture-salt',json.dumps(item))
        for key in ('password','username','salt'):self.assertNotIn(key,item)
    def test_tag_case_and_unknown_tags_are_tolerated(self):
        raw=sadp_reply().replace(b'IPv4Address',b'Ipv4Address').replace(b'</ProbeMatch>',b'<FutureTag>x</FutureTag></ProbeMatch>')
        self.assertEqual(discovery.parse_sadp(raw,'192.0.2.3',CONFIG,{'SADP-TEST'})['host'],'192.0.2.3')
    def test_foreign_source_identifier_or_address_is_ignored(self):
        cases=[(sadp_reply(),'198.51.100.3'),(sadp_reply(),'192.0.2.1'),(sadp_reply(),'192.0.2.7'),
               (sadp_reply(related='OTHER-SCAN'),'192.0.2.3'),(sadp_reply(host='192.0.2.4'),'192.0.2.3'),
               (sadp_reply(Types='activate'),'192.0.2.3'),(sadp_reply(IPv4Address=None),'192.0.2.3')]
        for data,peer in cases:
            with self.subTest(peer=peer,data=data[-60:]):self.assertIsNone(discovery.parse_sadp(data,peer,CONFIG,{'SADP-TEST'}))
    def test_malformed_oversized_entities_and_duplicates_are_rejected(self):
        variants=[b'',b'<broken',b'x'*8193,b'<!DOCTYPE x>'+sadp_reply(),sadp_reply().decode().encode('utf-16'),
                  sadp_reply(DeviceDescription='a&amp;b'),sadp_reply().replace(b'</ProbeMatch>',b'<MAC>02-00-00-00-00-09</MAC></ProbeMatch>'),
                  sadp_reply().replace(b'<Types>',b'<Nested><x/></Nested><Types>'),sadp_reply(DeviceSN='S'*129),
                  b'<Probe><Uuid>SADP-TEST</Uuid><Types>inquiry</Types></Probe>']
        for data in variants:
            with self.subTest(data=data[:40]):self.assertIsNone(discovery.parse_sadp(data,'192.0.2.3',CONFIG,{'SADP-TEST'}))
    def test_untrusted_values_are_dropped_not_reflected(self):
        item=discovery.parse_sadp(sadp_reply(DeviceDescription='[b]x[/b]',MAC='zz',DeviceSN='bad sn',
                                             CommandPort='70000',DigitalChannelNum='9',Activated='maybe'),'192.0.2.3',CONFIG,{'SADP-TEST'})
        for key in ('mac','serial','lenses','activated'):self.assertNotIn(key,item)
        self.assertNotIn('command',item.get('ports',{}))
    def test_merge_keeps_one_row_with_sadp_identity_and_onvif_name_and_port(self):
        onvif=discovery.parse_reply(reply(host='192.0.2.3',endpoint='http://192.0.2.3:8080/onvif/device_service',model='IPC',manufacturer='EZVIZ').replace(b'<d:Scopes>',b'<d:Scopes>onvif://www.onvif.org/name/Ingresso '),'192.0.2.3',CONFIG,{MESSAGE})[0]
        sadp=discovery.parse_sadp(sadp_reply(),'192.0.2.3',CONFIG,{'SADP-TEST'})
        tcp=discovery.suggestion('192.0.2.3',protocols=['rtsp_candidate'])
        for order in ((onvif,sadp,tcp),(tcp,sadp,onvif),(sadp,tcp,onvif)):
            item=order[0]
            for other in order[1:]:item=discovery.merge(item,other)
            item=discovery.public_item(item)
            self.assertEqual((item['model'],item['provider'],item['label'],item['onvif_port']),('CS-X0-TEST','hikvision','Ingresso','8080'))
            self.assertEqual(item['protocols'],['onvif','rtsp_candidate','sadp']);self.assertEqual(item['serial'],FAKE_SERIAL)
            self.assertFalse(any(key.startswith('_') for key in item))

class FakeSocket:
    created=[]
    def __init__(self,*args):self.args=args;self.closed=False;self.bound=None;self.options=[];self.created.append(self)
    def setsockopt(self,*args):self.options.append(args)
    def setblocking(self,value):pass
    def bind(self,value):self.bound=value
    def close(self):self.closed=True

class FakeLoop:
    """Answers each UDP socket once with the reply its probe deserves; TCP connects are recorded."""
    def __init__(self):self.sent=[];self.connected=[];self.replied=set()
    async def sock_sendto(self,sock,data,target):self.sent.append((data,target,sock))
    async def sock_recvfrom(self,sock,length):
        await asyncio.sleep(0)  # Real sockets suspend: let the other listeners run.
        if sock in self.replied:raise TimeoutError()
        self.replied.add(sock)
        onvif=[data.decode() for data,target,owner in self.sent if target[1]==3702]
        sadp=[data.decode() for data,target,owner in self.sent if target[1]==37020]
        if sock.bound==('',37020) and sadp:
            return sadp_reply(host='192.0.2.3',related=sadp[0].split('<Uuid>',1)[1].split('</Uuid>',1)[0]),('192.0.2.3',37020)
        if any(owner is sock for _,target,owner in self.sent if target[1]==3702):
            message=onvif[0].split('<a:MessageID>',1)[1].split('</a:MessageID>',1)[0]
            return reply(related=message),('192.0.2.2',3702)
        raise TimeoutError()
    async def sock_connect(self,sock,target):
        self.connected.append(target)
        if target[1]==554:await asyncio.sleep(0)  # The 2020 result may arrive first.

class Scanning(unittest.IsolatedAsyncioTestCase):
    async def test_bounded_discovery_merges_known_rows_and_only_configured_lan_targets(self):
        fake=FakeLoop();clock=[0]
        def now():clock[0]+=.025;return clock[0]
        FakeSocket.created=[]
        with patch.object(discovery.socket,'socket',FakeSocket),patch.object(discovery.asyncio,'get_running_loop',return_value=fake),patch.object(discovery,'time',SimpleNamespace(monotonic=now)):
            value=await discovery.discover(CONFIG,{'test':{'host':'192.0.2.2'}},tcp_scan=True)
        self.assertEqual(value['state'],'ready');self.assertTrue(value['items'][0]['configured'])
        targets=[target for _,target,_ in fake.sent if target[0]=='239.255.255.250']
        self.assertEqual(set(targets),{('239.255.255.250',3702),('239.255.255.250',37020)})
        self.assertEqual(targets[:3],[('239.255.255.250',3702)]*2+[('239.255.255.250',37020)]);self.assertIn(len(targets),(3,6,9))  # Identical repeats only, timing permitting.
        # Unicast WS-Discovery only to LAN hosts that just accepted TCP 2020, on UDP 3702.
        unicast=[target for _,target,_ in fake.sent if target[0]!='239.255.255.250']
        self.assertTrue(unicast and all(port==3702 and (host,2020) in fake.connected and host!='192.0.2.1' for host,port in unicast))
        self.assertTrue(all(host.startswith('192.0.2.') and host!='192.0.2.1' and port in (554,2020) for host,port in fake.connected))
        self.assertTrue(all(sock.closed for sock in FakeSocket.created))
        # Senders and TCP checks use the server address; only the SADP group listener
        # binds the shared port, joined to the group on the server interface alone.
        listeners=[sock for sock in FakeSocket.created if sock.bound==('',37020)]
        self.assertEqual(len(listeners),1)
        self.assertIn((discovery.socket.IPPROTO_IP,discovery.socket.IP_ADD_MEMBERSHIP,discovery.socket.inet_aton('239.255.255.250')+discovery.socket.inet_aton('192.0.2.1')),listeners[0].options)
        self.assertTrue(all(sock.bound[0]=='192.0.2.1' for sock in FakeSocket.created if sock not in listeners))
        rows={row['host']:row for row in value['items']}
        self.assertEqual(rows['192.0.2.2']['provider'],'tapo')
        self.assertEqual(rows['192.0.2.2']['onvif_port'],'2020')
        sadp=rows['192.0.2.3'];self.assertIn('sadp',sadp['protocols']);self.assertEqual((sadp['serial'],sadp['lenses'],sadp['provider']),(FAKE_SERIAL,2,'hikvision'))
        self.assertTrue(all(not key.startswith('_') for row in value['items'] for key in row))
    async def test_camera_silent_on_multicast_is_identified_by_unicast_probe(self):
        # Field case Tapo C100: no reply to the multicast probe, normal reply to the
        # same probe sent by unicast after TCP 2020 accepted the connection.
        class Silent(FakeLoop):
            async def sock_recvfrom(self,sock,length):
                await asyncio.sleep(0)
                sent=[(data.decode(),target) for data,target,owner in self.sent if owner is sock and target[0]=='192.0.2.4']
                if sock in self.replied or not sent:raise TimeoutError()
                self.replied.add(sock)
                message=sent[0][0].split('<a:MessageID>',1)[1].split('</a:MessageID>',1)[0]
                raw=reply(host='192.0.2.4',related=message,model='C100',manufacturer='').replace(b'<d:Scopes>',b'<d:Scopes>onvif://www.onvif.org/name/Tapo%20C100 ')
                return raw,('192.0.2.4',3702)
        fake=Silent();clock=[0]
        def now():clock[0]+=.025;return clock[0]
        FakeSocket.created=[]
        with patch.object(discovery.socket,'socket',FakeSocket),patch.object(discovery.asyncio,'get_running_loop',return_value=fake),patch.object(discovery,'time',SimpleNamespace(monotonic=now)):
            value=await discovery.discover(CONFIG,{},tcp_scan=True)
        row={row['host']:row for row in value['items']}['192.0.2.4']
        self.assertEqual((row['provider'],row['label'],row['paths']),('tapo','Tapo C100','/stream1'))
        self.assertEqual(row['protocols'],['onvif','onvif_candidate','rtsp_candidate'])
        self.assertTrue(all(sock.closed for sock in FakeSocket.created))
    async def test_sadp_port_in_use_still_reads_sender_replies(self):
        class Busy(FakeSocket):
            def bind(self,value):
                if value==('',37020):raise OSError('in use')
                super().bind(value)
        fake=FakeLoop();clock=[0]
        def now():clock[0]+=.05;return clock[0]
        Busy.created=FakeSocket.created=[]
        with patch.object(discovery.socket,'socket',Busy),patch.object(discovery.asyncio,'get_running_loop',return_value=fake),patch.object(discovery,'time',SimpleNamespace(monotonic=now)):
            value=await discovery.discover(CONFIG,{})
        self.assertEqual(value['state'],'ready');self.assertTrue(all(sock.closed for sock in Busy.created))
        self.assertIn(('239.255.255.250',37020),[target for _,target,_ in fake.sent])
    async def test_large_tcp_network_invalid_type_and_configuration_fail_before_socket(self):
        with patch.object(discovery.socket,'socket') as sock:
            for config,tcp in [({'ip':'192.0.2.1','lan_network':'192.0.0.0/16'},True),(CONFIG,1),({},False)]:
                with self.assertRaises(discovery.DiscoveryError):await discovery.discover(config,{},tcp_scan=tcp)
            sock.assert_not_called()
    async def test_single_flight_cooldown_and_cancel_are_cooperative(self):
        started=asyncio.Event()
        async def wait(config,rows,*,tcp_scan=False,stop=None):
            started.set();await stop.wait();return {'state':'cancelled','items':[]}
        controller=discovery.Controller()
        with patch.object(discovery,'discover',side_effect=wait):
            task=asyncio.create_task(controller.scan(CONFIG,{}));await started.wait()
            with self.assertRaises(discovery.DiscoveryBusy):await controller.scan(CONFIG,{})
            controller.cancel();self.assertEqual((await task)['state'],'cancelled')
            with self.assertRaises(discovery.DiscoveryBusy):await controller.scan(CONFIG,{})

class Routes(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.manager=True
        access=SimpleNamespace(require=lambda request:None,can_manage=lambda request:self.manager)
        app=web.Application();app['config']=CONFIG
        def local_admin(request,write=False):raise web.HTTPForbidden(text='local admin unavailable')
        camera_routes.install(app,lambda:{},local_admin,access)
        self.client=TestClient(TestServer(app));await self.client.start_server();self.origin={'Origin':'https://'+self.client.make_url('/').authority}
    async def asyncTearDown(self):await self.client.close()
    async def test_discovery_requires_global_manager_and_origin_before_any_scan(self):
        with patch.object(discovery,'discover',new=AsyncMock()) as scan:
            response=await self.client.post('/api/ip-cameras/discover',json={});self.assertEqual(response.status,403)
            self.manager=False;response=await self.client.post('/api/ip-cameras/discover',json={},headers=self.origin);self.assertEqual(response.status,403)
            scan.assert_not_called()
    async def test_remote_manager_can_scan_and_results_are_checked_again_after_scan(self):
        result={'state':'ready','items':[],'truncated':False}
        with patch.object(discovery,'discover',new=AsyncMock(return_value=result)) as scan:
            response=await self.client.post('/api/ip-cameras/discover',json={},headers=self.origin)
            self.assertEqual(response.status,200);self.assertEqual(await response.json(),result)
            response=await self.client.post('/api/ip-cameras/discover',json={},headers=self.origin);self.assertEqual(response.status,429)
            self.assertEqual(scan.call_count,1)
    async def test_revoked_administrator_does_not_receive_discovery_results(self):
        async def revoked(*args,**kwargs):self.manager=False;return {'state':'ready','items':[{'host':'192.0.2.2'}]}
        with patch.object(discovery,'discover',side_effect=revoked):
            response=await self.client.post('/api/ip-cameras/discover',json={},headers=self.origin)
        self.assertEqual(response.status,403);self.assertNotIn('192.0.2.2',await response.text())
    async def test_unknown_destinations_bad_types_and_qr_secrets_never_start_scan(self):
        with patch.object(discovery,'discover',new=AsyncMock()) as scan:
            for body in ({'host':'198.51.100.2'},{'network':'0.0.0.0/0'},{'tcp_scan':1},[],{'action':'pair'}):
                response=await self.client.post('/api/ip-cameras/discover',json=body,headers=self.origin);self.assertEqual(response.status,400)
            scan.assert_not_called()
        response=await self.client.post('/api/ip-cameras/identify',json={'hint':{'host':'192.0.2.2','model':'Tapo C200','password':'not-imported'}},headers=self.origin)
        self.assertEqual(response.status,200);self.assertNotIn('not-imported',await response.text())
        response=await self.client.post('/api/ip-cameras/discover',json={'action':'cancel'},headers=self.origin)
        self.assertEqual(response.status,200);self.assertEqual((await response.json())['state'],'cancelled')

if __name__=='__main__':unittest.main()

import http.client
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from addon import DEFAULTS, make_server, view, supported_origin, read_summaries
from monitor import connect, import_file

class FakeController:
    def __init__(self,path):
        self.store=path;self.inbox=path/'reports';self.inbox.mkdir()
        self.auth_file=path/'session.json';self.state_file=path/'status.json';self.opts=DEFAULTS.copy();self.actions=[]
    def snapshot(self): return {'phase':'login_required','message':'Connect your own account.','busy':False}
    def submit(self,action,payload=()): self.actions.append((action,payload));return True

class AddonTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.path=Path(self.temp.name);self.ctrl=FakeController(self.path)
        self.server=make_server({'controller':self.ctrl,'mqtt':True,'csrf':'fakecsrf'},('127.0.0.1',0),{'127.0.0.1'})
        self.thread=threading.Thread(target=self.server.serve_forever,daemon=True);self.thread.start()
    def tearDown(self):
        self.server.shutdown();self.server.server_close();self.thread.join();self.temp.cleanup()
    def request(self,method,path,body=None,headers=None):
        c=http.client.HTTPConnection('127.0.0.1',self.server.server_port,timeout=3)
        c.request(method,path,body=body,headers=headers or {})
        r=c.getresponse();data=r.read();out=(r.status,dict(r.headers),data);c.close();return out
    def test_ui_and_security(self):
        status,headers,body=self.request('GET','/')
        self.assertEqual(status,200);self.assertIn(b'BPU Utilities',body);self.assertIn(b'Connect BPU account',body)
        self.assertIn(b'fakecsrf',body);self.assertEqual(headers['Cache-Control'],'no-store');self.assertIn('form-action',headers['Content-Security-Policy'])
        self.server.allowed_ips={'172.30.32.2'}
        self.assertEqual(self.request('GET','/')[0],403)
    def test_csrf_and_login(self):
        headers={'Content-Type':'application/x-www-form-urlencoded'}
        self.assertEqual(self.request('POST','/login','csrf=bad&email=demo%40example.test&password=test',headers)[0],403)
        self.assertEqual(self.ctrl.actions,[])
        status,h,body=self.request('POST','/login','csrf=fakecsrf&email=demo%40example.test&password=test',headers)
        self.assertEqual(status,303);self.assertEqual(h['Location'],'./');self.assertEqual(self.ctrl.actions[0][0],'login')
    def test_manual_upload(self):
        boundary='testBoundary'
        b=(f'--{boundary}\r\nContent-Disposition: form-data; name="csrf"\r\n\r\nfakecsrf\r\n--{boundary}\r\nContent-Disposition: form-data; name="report"; filename="example.csv"\r\nContent-Type: text/csv\r\n\r\nDevice Name,Reading Time,Consumption,Consumption Unit\r\nexample,2026-01-01,0.5,CCF\r\n--{boundary}--\r\n').encode()
        status,h,body=self.request('POST','/upload',b,{'Content-Type':f'multipart/form-data; boundary={boundary}'})
        self.assertEqual(status,200);report=list(self.ctrl.inbox.glob('*.csv'))[0]
        with connect(self.path/'bpu.sqlite3') as db:self.assertEqual(import_file(db,report),1)
        self.assertEqual(read_summaries(self.path)[1]['imported_total_gallons'],374)
        self.assertIn(b'374.00 gal',self.request('GET','/')[2])
    def test_portal_origin(self):
        self.assertTrue(supported_origin('https://account.jamestownnybpu.gov/login'))
        self.assertFalse(supported_origin('https://account.jamestownnybpu.gov.evil.example/login'))
        self.assertFalse(supported_origin('http://account.jamestownnybpu.gov/login'))
if __name__=='__main__':unittest.main()

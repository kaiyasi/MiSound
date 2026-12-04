"""Gateway failover regression tests without Home Assistant or speech models."""
import ast
from pathlib import Path
from types import SimpleNamespace
import unittest

source=Path(__file__).parent/'custom_components/mipod_voice/__init__.py'
setup=next(n for n in ast.parse(source.read_text()).body if isinstance(n,ast.AsyncFunctionDef) and n.name=='async_setup')
handler=next(n for n in setup.body if isinstance(n,ast.ClassDef) and n.name=='Transcribe')
post=next(n for n in handler.body if isinstance(n,ast.AsyncFunctionDef) and n.name=='post')
class Unavailable(Exception):
    def __init__(self, **kwargs): super().__init__(kwargs.get("text"))
class Response:
    def __init__(self,result,status=200): self.result=result;self.status=status
    async def __aenter__(self):return self
    async def __aexit__(self,*args):pass
    async def json(self):return self.result
class Session:
    def __init__(self,responses):self.responses=iter(responses);self.urls=[]
    def post(self,url,**kwargs):self.urls.append(url);return next(self.responses)
class Request:
    content_length=10
    headers={'Content-Type':'multipart/form-data'}
    async def read(self):return b'audio'
class GatewayTests(unittest.IsolatedAsyncioTestCase):
    async def run_case(self,responses):
        session=Session(responses)
        ns={'settings':{'asr_fallback_url':'http://backup'},'asr_url':'http://primary','hass':object(),'async_get_clientsession':lambda _:session,'ClientTimeout':lambda **_:None,'ClientError':ConnectionError,'web':SimpleNamespace(json_response=lambda d:d,HTTPServiceUnavailable=Unavailable)}
        exec(compile(ast.Module(body=[post],type_ignores=[]),str(source),'exec'),ns)
        result=await ns['post'](SimpleNamespace(permitted=lambda _:True),Request())
        return result,session.urls
    async def test_valid_primary_avoids_second_recognizer(self):
        result,urls=await self.run_case([Response({'text':'講個笑話'})]);self.assertEqual(result,{'text':'講個笑話'});self.assertEqual(len(urls),1)
    async def test_empty_and_punctuation_reach_backup(self):
        for value in ['', '  ', '……！？', None]:
            result,urls=await self.run_case([Response({'text':value}),Response({'text':' 講個笑話 '})]);self.assertEqual(result,{'text':'講個笑話'});self.assertEqual(len(urls),2)
    async def test_both_silent_stay_silent(self):
        result,_=await self.run_case([Response({'text':''}),Response({'text':''})]);self.assertEqual(result,{'text':''})
    async def test_outages_are_not_misreported_as_silence(self):
        with self.assertRaises(Unavailable):await self.run_case([Response({},503),Response({},503)])
if __name__=='__main__':unittest.main()

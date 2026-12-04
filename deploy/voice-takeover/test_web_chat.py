"""Test web chat boundaries and model turns without HA or real credentials."""
import ast,json,unittest
from pathlib import Path
from types import SimpleNamespace
source=Path(__file__).parent/'custom_components/mipod_voice/web_chat.py'
nodes=[n for n in ast.parse(source.read_text()).body if isinstance(n,(ast.FunctionDef,ast.AsyncFunctionDef))and n.name in ('normalize_message','complete')or isinstance(n,ast.Assign)and any(isinstance(t,ast.Name)and t.id=='PROMPT'for t in n.targets)]
ns={'json':json,'ClientTimeout':lambda **kw:kw}
exec(compile(ast.Module(body=nodes,type_ignores=[]),str(source),'exec'),ns)
class Response:
 def __init__(self,d,status=200):self.d=d;self.status=status
 async def __aenter__(self):return self
 async def __aexit__(self,*args):pass
 async def json(self):return self.d
 def raise_for_status(self):
  if self.status!=200:raise RuntimeError()
class Session:
 def __init__(self,responses):self.responses=iter(responses);self.calls=[]
 def post(self,url,**kw):self.calls.append((url,kw));return next(self.responses)
 def get(self,url,**kw):self.calls.append((url,kw));return Response({'results':[{'title':'資料來源','url':'https://example.org','content':'查證內容'}]})
def answer(text):return {'choices':[{'message':{'role':'assistant','content':text}}]}
class ChatTests(unittest.IsolatedAsyncioTestCase):
 def test_rejects_client_history_and_arbitrary_fields(self):
  for d in [[],{}, {'message':' '},{'message':'x'*4001},{'message':'hi','api_key':'bad'},{'message':'hi','history':[]}]:
   with self.assertRaises(ValueError):ns['normalize_message'](d)
  self.assertEqual(ns['normalize_message']({'message':'  你好  '}),'你好')
 async def test_context_and_no_audio_requests(self):
  s=Session([Response(answer('你剛才說累。'))]);messages=[{'role':'user','content':'我好累'},{'role':'assistant','content':'休息一下'},{'role':'user','content':'我剛說什麼？'}]
  self.assertEqual(await ns['complete'](s,{'base_url':'https://provider/v1','api_key':'SECRET','model':'test'},messages),'你剛才說累。')
  self.assertEqual(s.calls[0][1]['json']['messages'][1:],messages);self.assertEqual(len(s.calls),1)
  self.assertNotIn('SECRET',json.dumps(s.calls[0][1]['json']))
 async def test_search_gets_grounded_results_and_final_response(self):
  first={'choices':[{'message':{'role':'assistant','content':None,'tool_calls':[{'id':'search1','type':'function','function':{'name':'web_search','arguments':'{"query":"今日新聞"}'}}]}}]}
  s=Session([Response(first),Response(answer('依來源提供的資料…'))]);reply=await ns['complete'](s,{'base_url':'https://provider/v1','api_key':'SECRET','model':'test'},[{'role':'user','content':'查新聞'}],'http://searx')
  self.assertIn('來源',reply);self.assertEqual(s.calls[1][0],'http://searx/search');self.assertEqual(s.calls[2][1]['json']['messages'][-1]['role'],'tool')
 async def test_provider_errors_do_not_leak_body(self):
  s=Session([Response({'error':'SECRET credential'},401)])
  with self.assertRaises(RuntimeError)as e:await ns['complete'](s,{'base_url':'https://provider/v1','api_key':'SECRET','model':'test'},[])
  self.assertNotIn('SECRET',str(e.exception));self.assertIn('401',str(e.exception))
if __name__=='__main__':unittest.main()

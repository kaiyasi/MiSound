"""Data boundaries and caching without HA, external requests, or model usage."""
import ast,asyncio,math,time,unittest
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urlsplit
source=Path(__file__).parent/'custom_components/mipod_voice/intelligence.py'
tree=ast.parse(source.read_text());nodes=[n for n in tree.body if isinstance(n,(ast.FunctionDef,ast.ClassDef,ast.Assign))]
ns={'HTMLParser':HTMLParser,'asyncio':asyncio,'math':math,'time':time,'urlsplit':urlsplit}
exec(compile(ast.Module(body=nodes,type_ignores=[]),str(source),'exec'),ns)
class InfoTests(unittest.IsolatedAsyncioTestCase):
 def test_preferences_validate_and_deduplicate(self):
  self.assertEqual(ns['preferences']({'city':'taichung','topics':[' AI ','AI','開源']})['topics'],['AI','開源'])
  for d in [[],{}, {'city':'url','topics':['AI']},{'city':[],'topics':['AI']},{'city':'taipei','topics':[]},{'city':'taipei','topics':['x'*61]},{'city':'taipei','topics':['a','b','c','d','e']}]:
   with self.assertRaises(ValueError):ns['preferences'](d)
 def test_sources_are_safe_plain_text_and_deduplicated(self):
  d=[{'title':'<b>消息</b>','url':'https://example.org/a','content':'<p>摘要 &amp; 內容</p>'},{'title':'重複','url':'https://example.org/a'},{'title':'bad','url':'javascript:alert(1)'},{'title':'bad','url':'https://user:pass@example.org'}]
  result=ns['articles'](d);self.assertEqual(len(result),1);self.assertEqual(result[0]['title'],'消息');self.assertEqual(result[0]['snippet'],'摘要 & 內容');self.assertIsNone(result[0]['published_at'])
 def test_weather_nulls_do_not_become_zero(self):
  w=ns['weather_data']({'current':{'temperature_2m':25,'weather_code':63},'daily':{}},'taichung')
  self.assertEqual(w['condition'],'有雨');self.assertIsNone(w['rain_probability']);self.assertIsNone(w['low'])
  with self.assertRaises(ValueError):ns['weather_data']({'current':{'temperature_2m':float('nan')}},'taichung')
 async def test_cache_avoids_repeat_requests_and_labels_failed_refresh(self):
  cache=ns['Cached']();calls=[]
  async def load():calls.append(1);return {'value':'真實資料'}
  first=await cache.get('weather',load);second=await cache.get('weather',load,True)
  self.assertEqual(len(calls),1);self.assertEqual(first['value'],second['value'])
  cache.data['weather']['fetched_at']-=2000
  async def fail():raise OSError('offline')
  stale=await cache.get('weather',fail)
  self.assertTrue(stale['stale']);self.assertEqual(stale['value'],first['value'])
  empty=await cache.get('new',fail);self.assertIsNone(empty['value']);self.assertTrue(empty['stale'])
 async def test_concurrent_load_is_shared(self):
  cache=ns['Cached']();calls=[]
  async def load():calls.append(1);await asyncio.sleep(.01);return []
  await asyncio.gather(*(cache.get('news',load)for _ in range(5)))
  self.assertEqual(len(calls),1)
if __name__=='__main__':unittest.main()

import importlib.util,unittest
from pathlib import Path
spec=importlib.util.spec_from_file_location('bridge',Path(__file__).with_name('server.py'));m=importlib.util.module_from_spec(spec);spec.loader.exec_module(m)
class BridgeTests(unittest.TestCase):
 def test_alarm_clock_cannot_be_spoofed_by_caller(self):
  with self.assertRaises(ValueError):m.normalize_payload('/alarms',{'action':'list','clock_now':1})
 def test_clock_is_added_by_authenticated_bridge(self):
  url,p=m.normalize_payload('/alarms',{'action':'ack'});self.assertEqual(url,'http://127.0.0.1:12012/alarms');self.assertGreater(p['clock_now'],1767225600)
 def test_arbitrary_command_is_rejected(self):
  for d in [{'action':'shell','command':'id'},{'action':'ack','url':'http://example.com'},{'action':'list','command':'id'}]:
   with self.assertRaises(ValueError):m.normalize_payload('/alarms',d)
 def test_spotify_uri_cannot_be_replaced_with_arbitrary_url(self):
  with self.assertRaises(ValueError):m.normalize_payload('/control',{'action':'play','song_id':'http://example.com'})
 def test_search_and_manual_queue(self):
  url,data=m.normalize_payload('/control',{'action':'search','query':'周杰倫 晴天'});self.assertEqual(data['query'],'周杰倫 晴天')
  uri='spotify:track:'+'A'*22
  self.assertEqual(m.normalize_payload('/control',{'action':'queue','song_id':uri})[1],{'action':'queue','song_id':uri})
  for payload in [{'action':'search','query':''},{'action':'search','query':'test','url':'http://x'},{'action':'queue','song_id':'http://x'}]:
   with self.assertRaises(ValueError):m.normalize_payload('/control',payload)
if __name__=='__main__':unittest.main()

class NightmodeSpeakTests(unittest.TestCase):
 def test_native_nightmode_payload_is_fixed_and_typed(self):
  d={'action':'set','enabled':True,'dim_light':True,'lower_volume':True,'start':'02:00','stop':'08:25'}
  self.assertEqual(m.normalize_payload('/nightmode',d)[1]['action'],'nightmode_set')
  for bad in [{'start':'24:00'},{'enabled':1},{'command':'reboot'},{'stop':'02:00'}]:
   with self.assertRaises(ValueError):m.normalize_payload('/nightmode',{**d,**bad})
 def test_speech_is_data_not_shell(self):
  text='$(touch /tmp/should-not-exist)；你好'
  self.assertEqual(m.normalize_payload('/speak',{'text':text})[1],{'action':'speak','text':text})
  for data in [{'text':''},{'text':'x'*801},{'text':'你好','command':'id'}]:
   with self.assertRaises(ValueError):m.normalize_payload('/speak',data)

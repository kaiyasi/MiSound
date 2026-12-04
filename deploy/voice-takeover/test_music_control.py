"""Exercise command completion independently of a running Home Assistant."""
import ast
import asyncio
from pathlib import Path
import unittest
from types import SimpleNamespace

source=Path(__file__).parent/'custom_components/mipod_voice/media_player.py'
method=next(n for n in ast.walk(ast.parse(source.read_text())) if isinstance(n,ast.AsyncFunctionDef) and n.name=='command')
async def no_wait(_): pass
class OperationError(Exception): pass
scope={'asyncio':SimpleNamespace(sleep=no_wait),'HomeAssistantError':OperationError}
exec(compile(ast.fix_missing_locations(ast.Module(body=[method],type_ignores=[])),str(source),'exec'),scope)

class ControlTests(unittest.IsolatedAsyncioTestCase):
 async def run_command(self,action,states):
  calls=[]; published=[]; iterator=iter(states); last=states[-1]
  async def request(payload):
   calls.append(payload)
   return next(iterator,last) if payload['action']=='status' else {'accepted':True}
  instance=SimpleNamespace(request=request,coordinator=SimpleNamespace(async_set_updated_data=published.append))
  await scope['command'](instance,action)
  return calls,published
 async def test_inactive_resume_reloads_current_track(self):
  calls,_=await self.run_command('resume',[{'current':{'id':'spotify:track:example'}},{'playing':True,'play_request_id':2}])
  self.assertEqual(calls[1],{'action':'play','song_id':'spotify:track:example'})
 async def test_paused_resume_preserves_queue(self):
  calls,_=await self.run_command('resume',[{'paused':True},{'paused':True},{'playing':True}])
  self.assertEqual(calls[1],{'action':'resume'})
  self.assertEqual(sum(c['action']=='status' for c in calls),3)
 async def test_next_waits_for_new_request(self):
  _,published=await self.run_command('next',[{'playing':True,'play_request_id':1},{'playing':True,'play_request_id':1},{'playing':True,'play_request_id':2}])
  self.assertEqual(len(published),2)
 async def test_stalled_audio_is_not_success(self):
  with self.assertRaises(OperationError):
   await self.run_command('resume',[{'paused':True},{'playing':True,'audio_output':{'age_ms':6000,'peak':200,'at_ms':1}}])
 async def test_silent_pcm_is_not_success(self):
  with self.assertRaises(OperationError):
   await self.run_command('resume',[{'paused':True},{'playing':True,'audio_output':{'age_ms':0,'peak':0,'at_ms':1}}])
 async def test_new_audio_progress_confirms_playback(self):
  _,published=await self.run_command('resume',[
   {'paused':True,'audio_output':{'at_ms':1}},
   {'playing':True,'audio_output':{'age_ms':0,'peak':200,'at_ms':1}},
   {'playing':True,'audio_output':{'age_ms':0,'peak':200,'at_ms':2}}])
  self.assertEqual(len(published),2)
 async def test_accepted_without_state_change_is_failure(self):
  with self.assertRaises(OperationError):
   await self.run_command('resume',[{'paused':True}])
if __name__=='__main__': unittest.main()

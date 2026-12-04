import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.error import URLError
from .automation import normalize_light, normalize_schedule, lights, schedules, _request, speaker, normalize_speaker

class AutomationTests(unittest.TestCase):
    def test_allowed_schedule_and_rejections(self):
        row={'name':'晚間關燈','enabled':False,'kind':'weekly','date':None,'time':'22:00','weekdays':[1,3], 'event':{'type':'lights','light':'dadeng','on':False}}
        self.assertEqual(normalize_schedule({'action':'upsert','schedule':row})['schedule'],row)
        for event in ({'type':'shell','command':'x'}, {'type':'lights','light':'other','on':True},{'type':'volume','volume':True}):
            with self.assertRaises(ValueError):normalize_schedule({'action':'upsert','schedule':{**row,'event':event}})
        for p in ({'action':'enable','id':'bad','enabled':True},{'action':'delete','id':3},{'action':'enable','id':'12345678-1234-1234-1234-123456789012','enabled':1},{'action':'run'}):
            with self.assertRaises(ValueError):normalize_schedule(p)
    def test_light_allowlist(self):
        self.assertEqual(normalize_light({'light':'dadeng','on':True}),{'light':'dadeng','on':True})
        for p in ({'light':'other','on':True},{'light':'dadeng','on':1},{'light':'dadeng','on':True,'dry_run':True}):
            with self.assertRaises(ValueError):normalize_light(p)
    def test_light_calibration_requires_ha_script_acknowledgement(self):
        with patch('mipod_core.automation._request', return_value=(200, {'service_response': {'calibrated': 'on'}})) as call:
            self.assertEqual(lights({'action':'calibrate','light':'dadeng','on':True})[0], 200)
            call.assert_called_once_with('/api/services/script/mipod_dadeng_calibrate_on?return_response', {}, timeout=30)
        with patch('mipod_core.automation._request', return_value=(200, {'service_response': {}})):
            self.assertEqual(lights({'action':'calibrate','light':'dadeng','on':True})[0], 409)
        for payload in ({'action':'calibrate','light':'other','on':True}, {'action':'calibrate','light':'dadeng','on':1}, {'action':'toggle','light':'dadeng','on':True}):
            with self.assertRaises(ValueError): lights(payload)
    def test_light_unknown_and_filtered_snapshot(self):
        data=[{'entity_id':'light.mipod_dadeng','state':'on'}, {'entity_id':'input_boolean.mipod_dadeng_assumed_on','state':'on'},{'entity_id':'input_boolean.mipod_dadeng_uncertain','state':'on'}, {'entity_id':'sensor.secret','state':'hidden'}]
        with patch('mipod_core.automation._request',return_value=(200,data)):
            code,result=lights()
        self.assertEqual(code,200);self.assertTrue(result['lights'][0]['uncertain']);self.assertFalse(result['lights'][1]['available']);self.assertNotIn('hidden',json.dumps(result))
    def test_light_write_uses_existing_lock_endpoint(self):
        with patch('mipod_core.automation._request',return_value=(409,{'error':'automation_rejected'})) as call:
            self.assertEqual(lights({'light':'xuanguan','on':False})[0],409)
            call.assert_called_once_with('/api/mipod_voice/control',{'light':'xuanguan','on':False},control=True)
    def test_failed_write_not_retried(self):
        with tempfile.TemporaryDirectory() as root:
            path=Path(root)/'secret';path.write_text(json.dumps({'access_token':'test','control_token':'other'}))
            with patch.dict('os.environ',{'MIPOD_HA_ACCESS_FILE':str(path)}),patch('mipod_core.automation.urlopen',side_effect=URLError('timeout')) as call:
                self.assertEqual(_request('/api/mipod_voice/schedules',{'action':'delete'})[0],503)
                self.assertEqual(call.call_count,1)
    def test_invalid_snapshot_is_unavailable(self):
        with patch('mipod_core.automation._request',return_value=(200,{'ok':False})):
            self.assertEqual(schedules()[0],503)
if __name__=='__main__':unittest.main()

class SpeakerTests(unittest.TestCase):
    def test_invalid_volume_cannot_reach_gateway(self):
        for value in (True, -1, 101, 1.5, '50', None):
            with patch('mipod_core.automation._request') as call:
                with self.assertRaises(ValueError):speaker({'volume':value})
                call.assert_not_called()
        for payload in ({}, {'volume':30,'device':'pod-2'}, []):
            with self.assertRaises(ValueError):normalize_speaker(payload)
    def test_snapshot_filters_private_details(self):
        with patch('mipod_core.automation._request',return_value=(200,{'ok':True,'native_volume_percent':45,'alarm_active':False,'wifi_guard':{'private':'x'}})) as call:
            code,data=speaker()
            call.assert_called_once_with('/api/mipod_voice/speaker',None)
        self.assertEqual(code,200);self.assertEqual(data['volume'],45);self.assertNotIn('wifi_guard',data)
    def test_rejection_and_unknown_are_not_success(self):
        for reply in ({'ok':False}, {'ok':True,'native_volume_percent':True,'alarm_active':False}, {'ok':True,'native_volume_percent':45}):
            with patch('mipod_core.automation._request',return_value=(200,reply)) as call:
                self.assertNotEqual(speaker({'volume':35})[0],200)
                self.assertEqual(call.call_count,1)
    def test_write_returns_actual_observation(self):
        with patch('mipod_core.automation._request',return_value=(200,{'ok':True,'native_volume_percent':35,'alarm_active':False})) as call:
            self.assertEqual(speaker({'volume':35})[1]['volume'],35)
            call.assert_called_once_with('/api/mipod_voice/speaker',{'volume':35})

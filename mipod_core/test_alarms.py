import copy
import unittest
from pathlib import Path
from .alarms import normalize_alarm

SCHEDULE = dict(id='',name='測試',hour=7,minute=30,weekdays=[1,2],date=None,enabled=False,music_mode='auto',music_query='',playlist_uri='',start_volume=15,max_volume=70,fade_seconds=180,skip_dates=[])

class AlarmValidationTests(unittest.TestCase):
    def test_schedule_and_existing_fields_preserved(self):
        schedule=copy.deepcopy(SCHEDULE)
        schedule.update(id='existing-1',music_mode='playlist',playlist_uri='spotify:playlist:'+'a'*22,skip_dates=['2026-12-01'])
        self.assertEqual(normalize_alarm({'action':'upsert','schedule':schedule})['schedule'], schedule)
    def test_invalid_values_rejected(self):
        for key,value in [('hour',True),('minute',60),('start_volume',86),('max_volume',1),('fade_seconds',20),('weekdays',[True]),('weekdays',[]),('date','2026-02-30'),('enabled',1),('playlist_uri','http://example.com'),('name','\n'),('music_mode',[])]:
            with self.subTest(key=key,value=value):
                s={**SCHEDULE,key:value}
                with self.assertRaises(ValueError):normalize_alarm({'action':'upsert','schedule':s})
    def test_gateway_validator_matches_core(self):
        root=Path(__file__).resolve().parent.parent
        self.assertEqual((root/'deploy/stereo/alarm_payload.py').read_bytes(),(root/'mipod_core/alarms.py').read_bytes())

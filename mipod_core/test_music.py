import unittest
from unittest.mock import patch
from .music import music, normalize_music

ID='spotify:track:2tqF9MPNdYdJU70U0ULO23'
ROW={'id':ID,'name':'歌曲','artists':['歌手'],'album':'專輯','duration_ms':215146,'metadata':{'private':'x'}}
class MusicTests(unittest.TestCase):
    def test_invalid_payload_never_reaches_owner(self):
        for p in ({'action':'queue','song_id':'spotify:playlist:'+'a'*22},{'action':'queue','song_id':True},{'action':'search','query':'a'},{'action':'search','query':'ab\x00'},{'action':'search','query':'a'*181},{'action':'play','song_id':ID},{'action':'search','query':'歌曲','extra':1},[]):
            with patch('mipod_core.music._request') as call:
                with self.assertRaises(ValueError):music(p)
                call.assert_not_called()
    def test_search_uses_existing_owner_and_filters_metadata(self):
        with patch('mipod_core.music._request',return_value=(200,{'ok':True,'tracks':[ROW],'sources':['private']})) as call:
            code,data=music({'action':'search','query':' 歌曲 '})
        call.assert_called_once_with('/api/mipod_voice/music_search',{'query':'歌曲','mode':'title'})
        self.assertEqual(code,200);self.assertNotIn('metadata',data['tracks'][0]);self.assertNotIn('sources',data)
    def test_empty_search_valid_but_invalid_reply_unavailable(self):
        for reply in ({'ok':False,'tracks':[]},{'ok':True,'tracks':[{}]},[],{'queued':True}):
            with patch('mipod_core.music._request',return_value=(200,reply)):
                self.assertEqual(music({'action':'search','query':'歌曲'})[0],503)
        with patch('mipod_core.music._request',return_value=(200,{'ok':True,'tracks':[]})):
            self.assertEqual(music({'action':'search','query':'歌曲'}),(200,{'ok':True,'tracks':[]}))
    def test_queue_requires_matching_ack_and_never_retries(self):
        for code,reply in [(503,{}),(200,{'queued':False}),(200,{'queued':True,'song':{**ROW,'id':'spotify:track:'+'a'*22}})]:
            with patch('mipod_core.music._request',return_value=(code,reply)) as call:
                self.assertEqual(music({'action':'queue','song_id':ID})[0],503);self.assertEqual(call.call_count,1)
        with patch('mipod_core.music._request',return_value=(200,{'queued':True,'song':ROW})):
            self.assertTrue(music({'action':'queue','song_id':ID})[1]['queued'])

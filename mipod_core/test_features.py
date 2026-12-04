import unittest
from unittest.mock import patch
from .features import normalize_feature, feature, settings

class FeatureTests(unittest.TestCase):
    def test_strict_inputs(self):
        self.assertEqual(normalize_feature('chat', {'message':' hello '}), {'message':'hello'})
        for name, body in [('chat',{'message':'x','url':'x'}),('speak',{'text':'x'*801}),('chat',{'message':'\x00'}),('intelligence',{'action':'restart'}),('intelligence',{'action':'preferences','preferences':{'city':'invalid','topics':['a']}})]:
            with self.assertRaises(ValueError): normalize_feature(name,body)

    @patch('mipod_core.features._request')
    def test_chat_filters_and_no_retry(self, request):
        request.return_value=200,{'ok':True,'messages':[{'role':'assistant','content':'hello','secret':'hidden'}],'available':True,'model':'model','secret':'hidden'}
        self.assertEqual(feature('chat')[1],{'ok':True,'messages':[{'role':'assistant','content':'hello'}],'available':True,'model':'model'})
        feature('chat','POST',{'message':'hello'})
        request.assert_called_with('/api/mipod_voice/chat',{'message':'hello'},method='POST',timeout=380)
        request.return_value=502,{'secret':'hidden'}
        self.assertEqual(feature('speak','POST',{'text':'hello'}),(502,{'error':'speak_unavailable'}))
        self.assertEqual(request.call_count,3)

    @patch('mipod_core.features._request')
    def test_rejects_routes_and_queries_before_request(self, request):
        for args in [('config','GET',None,''),('speak','GET',None,''),('chat','GET',None,'topic=a'),('intelligence','GET',None,'topic=a&topic=b'),('intelligence','GET',None,'url=http://example.org')]:
            with self.assertRaises(ValueError): feature(*args)
        request.assert_not_called()

    @patch('mipod_core.features._request')
    def test_invalid_chat_contract(self, request):
        for data in [{},{'ok':True,'messages':[{'role':'system','content':'private'}],'available':True}, {'ok':True,'messages':[],'available':1}]:
            request.return_value=200,data
            self.assertEqual(feature('chat')[0],503)

    @patch('mipod_core.features._request')
    def test_settings_filters(self, request):
        request.return_value=200,{'location_name':'home','time_zone':'Asia/Taipei','version':'1','state':'RUNNING','secret':'hidden'}
        self.assertNotIn('secret',settings()[1])

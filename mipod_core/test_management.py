import unittest
from unittest.mock import patch
from .management import integration_handlers, management, normalize_management

class ManagementTests(unittest.TestCase):
    def test_strict_payload(self):
        for name,p in [('entities',{'entity_id':'light.test','on':1}),('entities',{'entity_id':'script.test','on':True}),('entities',{'entity_id':'light.test/../x','on':True}),('integrations',{'entry_id':'../x','action':'reload'}),('integrations',{'entry_id':'x','action':'delete'})]:
            with self.assertRaises(ValueError):normalize_management(name,p)
        for p in ({'entity_id':'light.test','action':'trigger'}, {'entity_id':'automation.test','action':'trigger','skip_condition':True}, {'entity_id':'automation.test','action':'delete'}):
            with self.assertRaises(ValueError):normalize_management('entities',p)

    @patch('mipod_core.management._request')
    def test_read_adds_ha_area_and_tolerates_missing_template(self,r):
        states=(200,[{'entity_id':'switch.fan','state':'off','attributes':{'friendly_name':'電扇'}},{'entity_id':'light.desk','state':'on'}])
        r.side_effect=[states,(200,b'switch.fan\t\xe5\xae\xa2\xe5\xbb\xb3\nlight.desk\t\nbad id\tx\n')]
        rows=management('entities')[1]['entities']
        self.assertEqual([(x['entity_id'],x['area']) for x in rows],[('switch.fan','客廳'),('light.desk','')])
        r.reset_mock();r.side_effect=[states,(503,{'error':'automation_unavailable'})]
        self.assertEqual({x['area'] for x in management('entities')[1]['entities']},{''})

    @patch('mipod_core.management._request')
    def test_trigger_checks_target_and_conditions_without_retry(self,r):
        payload={'entity_id':'automation.test','action':'trigger'}
        r.side_effect=[(200,[{'entity_id':'automation.test','state':'off'}]),(200,[])]
        self.assertEqual(management('entities',payload),(200,{'ok':True,'accepted':True}))
        r.assert_called_with('/api/services/automation/trigger',{'entity_id':'automation.test','skip_condition':False},method='POST',timeout=30)
        r.reset_mock();r.side_effect=[(200,[{'entity_id':'automation.test','state':'on'}]),(503,{})]
        self.assertEqual(management('entities',payload)[0],503)
        self.assertEqual(r.call_count,2)
        r.reset_mock();r.side_effect=None;r.return_value=(200,[{'entity_id':'automation.test','state':'unavailable'}])
        self.assertEqual(management('entities',payload)[0],409)
        self.assertEqual(r.call_count,1)
    @patch('mipod_core.management._request')
    def test_filter_and_write(self,r):
        r.side_effect=[(200,[{'entity_id':'light.test','state':'off','attributes':{'friendly_name':'燈','secret':'hidden'}},{'entity_id':'sensor.secret','state':'private'}]),(200,[])]
        self.assertEqual(management('entities',{'entity_id':'light.test','on':True}),(200,{'ok':True,'accepted':True}))
        r.assert_called_with('/api/services/light/turn_on',{'entity_id':'light.test'},method='POST',timeout=30)
    @patch('mipod_core.management._request')
    def test_unknown_or_missing_never_writes(self,r):
        for rows,status in [([],404),([{'entity_id':'light.test','state':'unavailable'}],409)]:
            r.reset_mock();r.return_value=200,rows
            self.assertEqual(management('entities',{'entity_id':'light.test','on':True})[0],status);self.assertEqual(r.call_count,1)
    @patch('mipod_core.management._request')
    def test_reload_unknown_never_retries(self,r):
        r.side_effect=[(200,[{'entry_id':'abc','title':'Test','domain':'test','state':'loaded','data':{'secret':'hidden'}}]),(200,{'require_restart':True})]
        self.assertEqual(management('integrations',{'entry_id':'abc','action':'reload'})[0],503);self.assertEqual(r.call_count,2)
    @patch('mipod_core.management._request')
    def test_integration_metadata_only(self,r):
        r.return_value=200,[{'entry_id':'abc','title':'Test','domain':'test','state':'loaded','data':{'token':'private'}}]
        row=management('integrations')[1]['integrations'][0]
        self.assertNotIn('data',row)
        self.assertFalse(row['supports_options'])
        r.return_value=200,[{'entry_id':'abc','supports_options':True,'supports_reconfigure':1}]
        row=management('integrations')[1]['integrations'][0]
        self.assertTrue(row['supports_options'])
        self.assertFalse(row['supports_reconfigure'])

    @patch('mipod_core.management.lights')
    @patch('mipod_core.management._request')
    def test_managed_lights_keep_shared_owner_and_internal_flags_read_only(self,r,lights):
        r.return_value=200,[{'entity_id':'light.mipod_dadeng','state':'off'},{'entity_id':'input_boolean.mipod_dadeng_assumed_on','state':'off'}]
        lights.return_value=200,{'ok':True}
        self.assertEqual(management('entities',{'entity_id':'light.mipod_dadeng','on':True})[0],200)
        lights.assert_called_once_with({'light':'dadeng','on':True})
        self.assertEqual(management('entities',{'entity_id':'input_boolean.mipod_dadeng_assumed_on','on':True})[0],409)
        self.assertEqual(r.call_count,2)

    @patch('mipod_core.management._request')
    def test_handler_discovery_filters_and_deduplicates(self, request):
        request.return_value = (200, ['z_wave', 'hue', 'hue', '../secret', {'domain': 'private'}, '', 'A'])
        self.assertEqual(integration_handlers(), (200, {'ok': True, 'handlers': ['hue', 'z_wave']}))
        request.assert_called_once_with('/api/config/config_entries/flow_handlers')
        request.return_value = (503, {})
        self.assertEqual(integration_handlers(), (503, {'error': 'integration_handlers_unavailable'}))

import unittest
from unittest.mock import Mock, patch
from .integration_flow import IntegrationFlows

class IntegrationFlowTests(unittest.TestCase):
    def setUp(self):
        self.request = Mock()
        self.flows = IntegrationFlows(self.request)
        self.form = {'type':'form', 'flow_id':'flow-1', 'data_schema':[
            {'name':'host', 'type':'string', 'required':True},
            {'name':'port', 'type':'integer'}, {'name':'enabled','type':'boolean'}]}

    @patch('mipod_core.integration_flow.integration_handlers', return_value=(200, {'handlers':['example']}))
    def test_progress_refresh_transitions_to_form_and_remains_session_bound(self, handlers):
        progress = {'type':'progress', 'flow_id':'flow-1', 'progress_action':'connecting',
                    'progress':0.4, 'description_placeholders':{'secret':'never-forward'}}
        self.request.side_effect = [(200, progress), (200, progress), (200, self.form),
                                    (200, {'type':'create_entry'})]
        code, result = self.flows.start('owner', 'add', 'example')
        self.assertEqual(code, 200)
        self.assertNotIn('progress', result)
        self.assertNotIn('description_placeholders', result)
        handle = result['handle']
        self.assertEqual(self.flows.refresh('other', handle)[0], 404)
        with self.assertRaises(ValueError): self.flows.submit('owner', handle, {})
        self.assertEqual(self.flows.refresh('owner', handle)[1]['type'], 'progress')
        self.request.assert_called_with('/api/config/config_entries/flow/flow-1', timeout=30)
        self.assertEqual(self.flows.refresh('owner', handle)[1]['type'], 'form')
        with self.assertRaises(ValueError): self.flows.refresh('owner', handle)
        self.assertEqual(self.flows.submit('owner', handle, {'host':'example.local'})[1]['type'], 'create_entry')

    @patch('mipod_core.integration_flow.integration_handlers', return_value=(200, {'handlers':['example']}))
    def test_progress_unknown_refresh_is_not_repeated_and_cancel_works(self, handlers):
        progress = {'type':'progress', 'flow_id':'flow-1', 'progress_action':'connecting'}
        self.request.side_effect = [(200, progress), (503, {}), (200, progress), (200, {})]
        handle = self.flows.start('owner', 'add', 'example')[1]['handle']
        self.assertEqual(self.flows.refresh('owner', handle)[0], 503)
        self.assertEqual(self.flows.refresh('owner', handle)[0], 404)
        handle = self.flows.start('owner', 'add', 'example')[1]['handle']
        self.assertTrue(self.flows.cancel('owner', handle)[1]['cancelled'])
        self.assertEqual(self.flows.refresh('owner', handle)[0], 404)

    @patch('mipod_core.integration_flow.integration_handlers', return_value=(200, {'handlers':['example']}))
    def test_invalid_progress_is_rejected_and_aborted(self, handlers):
        for value in ('', '../invalid', True, None, 'a' * 81):
            self.request.side_effect = [(200, {'type':'progress', 'flow_id':'flow-1',
                                            'progress_action':value}), (200, {})]
            self.assertEqual(self.flows.start('owner', 'add', 'example')[0], 422)
            self.assertFalse(self.flows.flows)

    @patch('mipod_core.integration_flow.integrations')
    def test_reconfigure_uses_existing_entry_domain_and_session_binding(self, entries):
        entries.return_value = 200, {'integrations': [
            {'entry_id': 'existing-entry', 'domain': 'example', 'supports_reconfigure': True}]}
        self.request.side_effect = [(200, self.form), (200, {'type': 'abort', 'reason': 'reconfigure_successful'})]
        code, result = self.flows.start('owner', 'reconfigure', 'existing-entry')
        self.assertEqual(code, 200)
        self.request.assert_called_once_with('/api/config/config_entries/flow',
            {'handler': 'example', 'entry_id': 'existing-entry', 'show_advanced_options': False},
            method='POST', timeout=30)
        self.assertEqual(self.flows.submit('other', result['handle'], {'host': 'new-host'})[0], 404)
        self.assertEqual(self.flows.submit('owner', result['handle'], {'host': 'new-host'})[0], 200)
        self.assertNotIn(result['handle'], self.flows.flows)

    @patch('mipod_core.integration_flow.integrations')
    def test_reconfigure_requires_observed_capability_and_valid_domain(self, entries):
        for row in ({'entry_id': 'existing-entry', 'domain': 'example', 'supports_reconfigure': False},
                    {'entry_id': 'existing-entry', 'domain': '../bad', 'supports_reconfigure': True},
                    {'entry_id': 'different', 'domain': 'example', 'supports_reconfigure': True}):
            with self.subTest(row=row):
                entries.return_value = 200, {'integrations': [row]}
                self.assertIn(self.flows.start('owner', 'reconfigure', 'existing-entry')[0], (404, 503))
        self.request.assert_not_called()

    @patch('mipod_core.integration_flow.integration_handlers', return_value=(200, {'handlers':['example']}))
    def test_number_selector_bounds_and_submission(self, handlers):
        field = {'name':'temperature','required':True,'default':0.5,'selector':{'number':{'min':0.0,'max':1.0,'step':0.1,'mode':'slider'}}}
        self.request.side_effect = [(200, {'type':'form','flow_id':'flow-1','data_schema':[field]}), (200, {'type':'create_entry'})]
        code, result = self.flows.start('owner','add','example')
        self.assertEqual(code, 200)
        self.assertEqual((result['fields'][0]['min'], result['fields'][0]['max']), (0.0, 1.0))
        handle = result['handle']
        for invalid in (-0.1, 1.1, True):
            with self.assertRaises(ValueError): self.flows.submit('owner',handle,{'temperature':invalid})
        self.assertEqual(self.flows.submit('owner',handle,{'temperature':0.35})[1]['type'], 'create_entry')

    @patch('mipod_core.integration_flow.integration_handlers', return_value=(200, {'handlers':['example']}))
    def test_invalid_number_selector_is_rejected(self, handlers):
        for config, default in [({'min':2,'max':1}, None), ({'step':0}, None), ({'min':0}, -1), ({'min':True}, None), ({'max':float('nan')}, None)]:
            with self.subTest(config=config):
                field = {'name':'value','selector':{'number':config}}
                if default is not None: field['default'] = default
                self.request.side_effect = [(200, {'type':'form','flow_id':'flow-1','data_schema':[field]}), (200,{})]
                self.assertEqual(self.flows.start('owner','add','example')[1]['error'], 'unsupported_flow')

    @patch('mipod_core.integration_flow.integration_handlers', return_value=(200, {'handlers':['example']}))
    def test_text_selector_and_password_selector(self, handlers):
        fields = [{'name':'host','required':True,'selector':{'text':{'multiline':False,'multiple':False}}},
                  {'name':'pin','required':True,'selector':{'text':{'type':'password','multiline':False,'multiple':False}}}]
        self.request.side_effect = [(200, {'type':'form','flow_id':'flow-1','data_schema':fields}), (200, {'type':'create_entry'})]
        code, result = self.flows.start('owner','add','example')
        self.assertEqual(code, 200)
        self.assertEqual(result['fields'][0]['type'], 'string')
        self.assertTrue(result['fields'][1]['sensitive'])
        self.assertEqual(self.flows.submit('owner',result['handle'],{'host':'example','pin':'1234'})[1]['type'], 'create_entry')

    @patch('mipod_core.integration_flow.integration_handlers', return_value=(200, {'handlers':['example']}))
    def test_password_default_and_complex_text_selector_rejected(self, handlers):
        for field in ({'name':'pin','default':'private','selector':{'text':{'type':'password'}}},
                      {'name':'text','selector':{'text':{'multiline':True,'type':'password'}}},
                      {'name':'text','selector':{'text':{'multiple':True,'multiline':True}}},
                      {'name':'text','selector':{'text':{'type':'email'}}}):
            with self.subTest(field=field):
                self.request.side_effect = [(200, {'type':'form','flow_id':'flow-1','data_schema':[field]}), (200,{})]
                code, result = self.flows.start('owner','add','example')
                self.assertEqual(code, 422)
                self.assertNotIn('private', str(result))

    @patch('mipod_core.integration_flow.integration_handlers', return_value=(200, {'handlers':['example']}))
    def test_multiline_and_boolean_selectors(self, handlers):
        fields = [{'name':'description','selector':{'text':{'multiline':True}},'default':'first\nsecond'},
                  {'name':'enabled','selector':{'boolean':{}},'default':False}]
        self.request.side_effect = [(200, {'type':'form','flow_id':'flow-1','data_schema':fields}), (200, {'type':'create_entry'})]
        code, data = self.flows.start('owner','add','example')
        self.assertEqual(code, 200)
        self.assertTrue(data['fields'][0]['multiline'])
        self.assertEqual(data['fields'][1]['type'], 'boolean')
        self.assertEqual(self.flows.submit('owner',data['handle'],{'description':'one\ntwo','enabled':False})[1]['type'], 'create_entry')
        self.request.assert_called_with('/api/config/config_entries/flow/flow-1', {'description':'one\ntwo','enabled':False}, method='POST', timeout=30)

    @patch('mipod_core.integration_flow.integration_handlers', return_value=(200, {'handlers':['example']}))
    def test_single_select_selector_and_submission(self, handlers):
        field = {'name':'mode', 'required':True, 'default':'manual', 'selector':{'select':{'options':['auto', {'value':'manual','label':'手動'}], 'multiple':False, 'custom_value':False, 'sort':False}}}
        self.request.side_effect = [(200, {'type':'form','flow_id':'flow-1','data_schema':[field]}), (200, {'type':'create_entry'})]
        code, data = self.flows.start('owner','add','example')
        self.assertEqual(code, 200)
        self.assertEqual(data['fields'][0]['options'], [{'value':'auto','label':'auto'}, {'value':'manual','label':'手動'}])
        handle = data['handle']
        with self.assertRaises(ValueError): self.flows.submit('owner',handle,{'mode':'other'})
        self.assertEqual(self.flows.submit('owner',handle,{'mode':'manual'})[1]['type'], 'create_entry')

    @patch('mipod_core.integration_flow.integration_handlers', return_value=(200, {'handlers':['example']}))
    def test_complex_selector_is_rejected(self, handlers):
        for config in ({'options':['one'],'multiple':'yes'}, {'options':['one'],'custom_value':True,'multiple':True}, {'options':['one'],'translation_key':'choice'}, {'options':[{'value':'a'}]}):
            with self.subTest(config=config):
                self.request.side_effect = [(200, {'type':'form','flow_id':'flow-1','data_schema':[{'name':'mode','selector':{'select':config}}]}), (200,{})]
                self.assertEqual(self.flows.start('owner','add','example')[1]['error'], 'unsupported_flow')
                self.request.assert_called_with('/api/config/config_entries/flow/flow-1', method='DELETE', timeout=10)

    @patch('mipod_core.integration_flow.integration_handlers', return_value=(200, {'handlers':['example']}))
    def test_select_with_custom_value(self, handlers):
        field = {'name':'mode','required':True,'default':'custom','selector':{'select':{'options':['auto','manual'],'custom_value':True}}}
        self.request.side_effect = [(200, {'type':'form','flow_id':'flow-1','data_schema':[field]}), (200, {'type':'create_entry'})]
        code, data = self.flows.start('owner','add','example')
        self.assertEqual((code,data['fields'][0]['type'],data['fields'][0]['default']), (200,'custom_select','custom'))
        for value in ('', 'x'*201, 12):
            with self.assertRaises(ValueError): self.flows.submit('owner',data['handle'],{'mode':value})
        self.assertEqual(self.flows.submit('owner',data['handle'],{'mode':'personal'})[1]['type'], 'create_entry')

    @patch('mipod_core.integration_flow.integration_handlers', return_value=(200, {'handlers':['example']}))
    def test_custom_select_does_not_expose_credentials(self, handlers):
        field = {'name':'api_key','selector':{'select':{'options':['example'],'custom_value':True}}}
        self.request.side_effect = [(200, {'type':'form','flow_id':'flow-1','data_schema':[field]}), (200,{})]
        self.assertEqual(self.flows.start('owner','add','example')[1]['error'], 'unsupported_flow')

    @patch('mipod_core.integration_flow.integration_handlers', return_value=(200, {'handlers':['example']}))
    def test_multiple_selection_validates_and_submits_list(self, handlers):
        field = {'name':'modes', 'required':True, 'default':['auto'], 'selector':{'select':{'options':['auto', {'value':'manual','label':'手動'}], 'multiple':True}}}
        self.request.side_effect = [(200, {'type':'form','flow_id':'flow-1','data_schema':[field]}), (200, {'type':'create_entry'})]
        code, data = self.flows.start('owner','add','example')
        self.assertEqual(code, 200)
        self.assertEqual(data['fields'][0]['default'], ['auto'])
        handle = data['handle']
        for invalid in ([], ['other'], ['auto','auto'], [1], 'auto'):
            with self.assertRaises(ValueError): self.flows.submit('owner',handle,{'modes':invalid})
        self.assertEqual(self.flows.submit('owner',handle,{'modes':['auto','manual']})[1]['type'], 'create_entry')
        self.request.assert_called_with('/api/config/config_entries/flow/flow-1', {'modes':['auto','manual']}, method='POST', timeout=30)

    @patch('mipod_core.integration_flow.integration_handlers', return_value=(200, {'handlers':['example']}))
    def test_serialized_select_default_and_choice_validation(self, handlers):
        field = {'name':'mode','type':'select','required':True,'default':'auto','options':[['auto','自動'],['manual','手動']]}
        self.request.side_effect = [(200, {'type':'form','flow_id':'flow-1','data_schema':[field]}), (200, {'type':'create_entry'})]
        code, result = self.flows.start('owner','add','example')
        self.assertEqual(code, 200)
        self.assertEqual(result['fields'][0]['default'], 'auto')
        self.assertEqual(result['fields'][0]['options'][1], {'value':'manual','label':'手動'})
        handle = result['handle']
        with self.assertRaises(ValueError): self.flows.submit('owner',handle,{'mode':'unexpected'})
        self.assertEqual(self.flows.submit('owner',handle,{'mode':'manual'})[1]['type'], 'create_entry')
        self.request.assert_called_with('/api/config/config_entries/flow/flow-1', {'mode':'manual'}, method='POST', timeout=30)

    @patch('mipod_core.integration_flow.integration_handlers', return_value=(200, {'handlers':['example']}))
    def test_select_rejects_unsupported_values_and_defaults(self, handlers):
        for options, default in [([['','Empty']], None), ([[1,'One']], None), ([['x','X'],['x','Y']], None), ([['x','X']], 'other')]:
            with self.subTest(options=options, default=default):
                field = {'name':'mode','type':'select','options':options}
                if default is not None: field['default'] = default
                self.request.side_effect = [(200, {'type':'form','flow_id':'flow-1','data_schema':[field]}), (200,{})]
                self.assertEqual(self.flows.start('owner','add','example')[1]['error'], 'unsupported_flow')
                self.request.assert_called_with('/api/config/config_entries/flow/flow-1', method='DELETE', timeout=10)

    @patch('mipod_core.integration_flow.integration_handlers', return_value=(200, {'handlers':['example']}))
    def test_menu_choices_are_owned_validated_and_continue_to_form(self, handlers):
        for choices, expected in [(['manual', 'discover'], [('manual', 'manual'), ('discover', 'discover')]),
                                  ({'manual':'Manual setup'}, [('manual', 'Manual setup')])]:
            with self.subTest(choices=choices):
                self.request.reset_mock()
                self.request.side_effect = [(200, {'type':'menu', 'flow_id':'flow-1', 'menu_options':choices}), (200, self.form)]
                code, result = self.flows.start('owner', 'add', 'example')
                self.assertEqual(code, 200)
                self.assertEqual([(x['id'], x['label']) for x in result['options']], expected)
                handle = result['handle']
                self.assertEqual(self.flows.submit('other', handle, {'next_step_id':'manual'})[0], 404)
                for invalid in ({'next_step_id':'other'}, {'next_step_id':'manual', 'extra':1}, {}):
                    with self.assertRaises(ValueError): self.flows.submit('owner', handle, invalid)
                code, form = self.flows.submit('owner', handle, {'next_step_id':'manual'})
                self.assertEqual((code, form['type'], form['handle']), (200, 'form', handle))
                self.request.assert_called_with('/api/config/config_entries/flow/flow-1', {'next_step_id':'manual'}, method='POST', timeout=30)
                self.flows.flows.clear()

    @patch('mipod_core.integration_flow.integration_handlers', return_value=(200, {'handlers':['example']}))
    def test_invalid_menu_is_aborted_and_uncertain_selection_cannot_repeat(self, handlers):
        for choices in ([], ['same', 'same'], ['invalid/step'], {'valid': ''}, [42]):
            with self.subTest(choices=choices):
                self.request.side_effect = [(200, {'type':'menu', 'flow_id':'flow-1', 'menu_options':choices}), (200, {})]
                self.assertEqual(self.flows.start('s', 'add', 'example')[1]['error'], 'unsupported_flow')
                self.request.assert_called_with('/api/config/config_entries/flow/flow-1', method='DELETE', timeout=10)
        self.request.side_effect = [(200, {'type':'menu', 'flow_id':'flow-1', 'menu_options':['manual']}), (503, {})]
        handle = self.flows.start('s', 'add', 'example')[1]['handle']
        self.assertEqual(self.flows.submit('s', handle, {'next_step_id':'manual'})[1]['error'], 'operation_unconfirmed')
        self.assertEqual(self.flows.submit('s', handle, {'next_step_id':'manual'})[0], 404)

    @patch('mipod_core.integration_flow.integration_handlers', return_value=(200, {'handlers':['example']}))
    def test_form_is_owned_validated_and_submitted_once(self, handlers):
        self.request.return_value = (200, self.form)
        code, response = self.flows.start('session-one', 'add', 'example')
        self.assertEqual(code, 200)
        handle = response['handle']
        self.assertNotIn('flow-1', str(response))
        self.assertEqual(self.flows.submit('session-two', handle, {'host':'x'})[0], 404)
        with self.assertRaises(ValueError): self.flows.submit('session-one', handle, {'host':'x', 'extra':'x'})
        self.request.return_value = (200, {'type':'create_entry'})
        self.assertEqual(self.flows.submit('session-one', handle, {'host':'x','port':80,'enabled':True}), (200, {'ok':True,'type':'create_entry'}))
        self.assertEqual(self.flows.submit('session-one', handle, {'host':'x'})[0], 404)
        self.assertEqual(self.request.call_count, 2)

    @patch('mipod_core.integration_flow.integration_handlers', return_value=(200, {'handlers':['example']}))
    def test_uncertain_submission_cannot_be_retried(self, handlers):
        self.request.return_value = (200, self.form)
        handle = self.flows.start('s', 'add', 'example')[1]['handle']
        self.request.return_value = (503, {})
        self.assertEqual(self.flows.submit('s', handle, {'host':'x'})[1]['error'], 'operation_unconfirmed')
        self.assertEqual(self.flows.submit('s', handle, {'host':'x'})[0], 404)

    @patch('mipod_core.integration_flow.integration_handlers', return_value=(200, {'handlers':['example']}))
    def test_unsupported_forms_are_rejected(self, handlers):
        self.request.return_value = (200, {'type':'external', 'flow_id':'flow-1','url':'javascript:invalid'})
        self.assertEqual(self.flows.start('s','add','example')[1]['error'], 'unsupported_flow')
        self.request.return_value = (200, {'type':'form','flow_id':'flow-1','data_schema':[{'name':'x','type':'string','selector':{'text':{}}}]})
        self.assertEqual(self.flows.start('s','add','example')[1]['error'], 'unsupported_flow')

    @patch('mipod_core.integration_flow.integrations', return_value=(200, {'integrations':[{'entry_id':'abc','supports_options':False}]}))
    def test_options_requires_capability(self, entries):
        self.assertEqual(self.flows.start('s','options','abc')[0], 404)
        self.request.assert_not_called()

    @patch('mipod_core.integration_flow.integration_handlers', return_value=(200, {'handlers':['example']}))
    def test_cancel_requires_owner_and_calls_ha_once(self, handlers):
        self.request.side_effect = [(200, self.form), (200, {'message':'Flow aborted'})]
        handle = self.flows.start('session-one', 'add', 'example')[1]['handle']
        self.assertEqual(self.flows.cancel('session-two', handle)[0], 404)
        self.assertEqual(self.flows.cancel('session-one', handle), (200, {'ok':True,'cancelled':True}))
        self.assertEqual(self.flows.cancel('session-one', handle)[0], 404)
        self.request.assert_called_with('/api/config/config_entries/flow/flow-1', method='DELETE', timeout=10)
        self.assertEqual(self.request.call_count, 2)

    @patch('mipod_core.integration_flow.integration_handlers', return_value=(200, {'handlers':['example']}))
    def test_unsupported_step_is_aborted(self, handlers):
        self.request.side_effect = [(200, {'type':'external','flow_id':'flow-1','url':'javascript:invalid'}), (200, {})]
        self.assertEqual(self.flows.start('s','add','example')[0],422)
        self.request.assert_called_with('/api/config/config_entries/flow/flow-1', method='DELETE', timeout=10)

    def external(self, state='a' * 32):
        return {'type': 'external', 'flow_id': 'flow-1',
                'url': 'https://provider.example/authorize?state=' + state}

    def test_oauth_callback_is_bound_single_use_and_refresh_continues(self):
        from urllib.parse import urlencode
        state = 'a' * 32
        result = self.flows._accept('owner', '/api/config/config_entries/flow', self.external())
        handle = result[1]['handle']
        self.assertEqual(self.flows.refresh('other', handle)[0], 404)
        with self.assertRaises(ValueError):
            self.flows.submit('owner', handle, {})
        self.request.return_value = (200, b'<script>private</script>')
        query = urlencode({'state': state, 'code': 'secret-code'})
        self.assertEqual(self.flows.oauth_callback(query), 200)
        self.assertEqual(self.flows.oauth_callback(query), 404)
        self.assertEqual(self.request.call_count, 1)
        self.request.assert_called_with('/auth/external/callback?' + query, raw=True, timeout=30)
        self.request.return_value = (200, self.external())
        self.assertEqual(self.flows.refresh('owner', handle)[0], 200)
        self.assertEqual(self.flows.oauth_callback(query), 404)
        self.request.return_value = (200, {'type': 'external_done', 'flow_id': 'flow-1'})
        self.assertEqual(self.flows.refresh('owner', handle)[1]['type'], 'external_done')
        self.request.return_value = (200, self.form)
        self.assertEqual(self.flows.refresh('owner', handle)[1]['type'], 'form')

    def test_oauth_uncertain_result_is_not_replayed(self):
        self.flows._accept('owner', '/flow', self.external())
        self.request.return_value = (503, {})
        query = 'state=' + 'a' * 32 + '&code=value'
        self.assertEqual(self.flows.oauth_callback(query), 503)
        self.assertEqual(self.flows.oauth_callback(query), 404)
        self.assertEqual(self.request.call_count, 1)

    def test_oauth_rejects_unbound_duplicate_and_ambiguous_callbacks(self):
        self.flows._accept('owner', '/flow', self.external())
        for query in ('state=x&code=y', 'state=x&state=y&code=z',
                      'state=x&code=y&error=z', 'state=x', 'state=x&code=',
                      'state=x&code=y&redirect_uri=https://evil.example'):
            self.assertIn(self.flows.oauth_callback(query), (400, 404))
        self.request.assert_not_called()
        self.request.return_value = (200, b'')
        self.assertEqual(self.flows.oauth_callback('state=' + 'a' * 32 + '&error=access_denied'), 200)

    def test_external_url_validation(self):
        from .integration_flow import _external_url
        for url in ('http://example.com', 'https://user:pass@example.com',
                    'https://example.com:bad', 'https://example.com/#fragment',
                    'https://example.com/\n', 'https://example.com/?state=short',
                    'https://example.com/?state=' + 'a'*32 + '&state=' + 'b'*32):
            self.assertIsNone(_external_url(url))
        self.assertEqual(_external_url('https://example.com/'), b'')

    @patch('mipod_core.integration_flow._request', return_value=(200, {}))
    def test_frontend_origin_is_fixed_and_validated(self, request):
        from .integration_flow import _flow_request
        with patch.dict('os.environ', {'MIPOD_PUBLIC_URL': 'https://home.example.com/'}):
            self.assertEqual(_flow_request('/flow')[0], 200)
            request.assert_called_once_with('/flow', frontend_base='https://home.example.com')
        request.reset_mock()
        for origin in ('https://example.com:bad', 'https://example.com/path',
                       'https://user@example.com', 'https://example.com\n', 'http://example.com'):
            with patch.dict('os.environ', {'MIPOD_PUBLIC_URL': origin}):
                self.assertEqual(_flow_request('/flow')[0], 503)
        request.assert_not_called()

    @patch('mipod_core.integration_flow.integration_handlers', return_value=(200, {'handlers':['example']}))
    def test_ha_serialized_defaults_and_sensitive_default(self, handlers):
        schema = [{'type':'string','name':'host','required':True,'default':'example'},
                  {'type':'integer','name':'port','required':False,'optional':True,'default':80},
                  {'type':'boolean','name':'enabled','required':False,'optional':True,'default':True}]
        self.request.return_value = (200, {'type':'form','flow_id':'flow-1','data_schema':schema})
        code, result = self.flows.start('s','add','example')
        self.assertEqual(code,200)
        self.assertEqual([f['default'] for f in result['fields']],['example',80,True])
        self.request.side_effect = [(200, {'type':'form','flow_id':'flow-2','data_schema':[{'name':'password','type':'string','default':'private'}]}), (200,{})]
        code, result = self.flows.start('s','add','example')
        self.assertEqual(code,422)
        self.assertNotIn('private', str(result))

    @patch('mipod_core.integration_flow.integration_handlers', return_value=(200, {'handlers':['example']}))
    def test_logout_cancels_only_owners_flows(self, handlers):
        self.request.side_effect = [(200,self.form),(200,self.form),(200,{})]
        one=self.flows.start('one','add','example')[1]['handle']
        two=self.flows.start('two','add','example')[1]['handle']
        self.flows.cancel_owner('one')
        self.assertNotIn(one,self.flows.flows)
        self.assertIn(two,self.flows.flows)
        self.assertEqual(self.request.call_count,3)


class TextListFlowTests(unittest.TestCase):
    @patch('mipod_core.integration_flow.integration_handlers', return_value=(200, {'handlers':['example']}))
    def test_lists_preserve_order_and_validate_before_submission(self, handlers):
        request = Mock()
        request.side_effect = [(200, {'type':'form','flow_id':'flow-1','data_schema':[
            {'name':'hosts','required':True,'default':['one.local','two.local'],
             'selector':{'text':{'multiple':True}}}]}), (200, {'type':'create_entry'})]
        flows=IntegrationFlows(request=request)
        code, result=flows.start('owner','add','example')
        self.assertEqual(code,200)
        self.assertEqual(result['fields'][0]['type'],'string_list')
        self.assertEqual(result['fields'][0]['default'],['one.local','two.local'])
        handle=result['handle']
        for value in ([], 'host', [None], [''], ['a\x00b'], ['x']*51, ['x'*4097], ['x'*4096]*5):
            with self.subTest(value_type=type(value)):
                with self.assertRaises(ValueError):flows.submit('owner',handle,{'hosts':value})
        self.assertEqual(request.call_count,1)
        self.assertEqual(flows.submit('other',handle,{'hosts':['one.local']})[0],404)
        self.assertEqual(flows.submit('owner',handle,{'hosts':['two.local','one.local']})[0],200)
        request.assert_called_with('/api/config/config_entries/flow/flow-1',{'hosts':['two.local','one.local']},method='POST',timeout=30)

    @patch('mipod_core.integration_flow.integration_handlers', return_value=(200, {'handlers':['example']}))
    def test_sensitive_lists_and_invalid_defaults_are_not_exposed(self, handlers):
        for field in (
            {'name':'passwords','selector':{'text':{'multiple':True}}},
            {'name':'codes','selector':{'text':{'multiple':True,'type':'password'}}},
            {'name':'hosts','default':['private\x00value'],'selector':{'text':{'multiple':True}}}):
            request=Mock(side_effect=[(200,{'type':'form','flow_id':'flow-1','data_schema':[field]}),(200,{})])
            code,result=IntegrationFlows(request=request).start('owner','add','example')
            self.assertEqual(code,422)
            self.assertNotIn('private',str(result))

class TemporalSelectorTests(unittest.TestCase):
    @patch('mipod_core.integration_flow.integration_handlers', return_value=(200, {'handlers':['example']}))
    def test_temporal_defaults_and_exact_submission(self, handlers):
        fields=[{'name':'day','required':True,'selector':{'date':{}},'default':'2024-02-29'},
                {'name':'clock','required':True,'selector':{'time':{}},'default':'00:00:00'},
                {'name':'when','required':True,'selector':{'datetime':{}},'default':'2026-11-04 23:59:59'}]
        request=Mock(side_effect=[(200,{'type':'form','flow_id':'flow-1','data_schema':fields}), (200,{'type':'create_entry'})])
        flows=IntegrationFlows(request);code,result=flows.start('owner','add','example')
        self.assertEqual(code,200)
        self.assertEqual([f['type'] for f in result['fields']],['date','time','datetime'])
        values={'day':'2024-02-29','clock':'00:00:00','when':'2026-11-04 23:59:59'}
        self.assertEqual(flows.submit('other',result['handle'],values)[0],404)
        for name, bad in [('day','2025-02-29'),('day','2026-04-31'),('day','0000-01-01'),('day','2026-1-01'),('day',True),('clock','24:00:00'),('clock','23:59:60'),('clock','12:30'),('clock','12:30:00+08:00'),('when','2026-11-04T12:00:00'),('when','2026-11-04 12:00:00Z'),('when','2026-11-04 12:00:00\n'),('when',{})]:
            with self.subTest(name=name,bad=bad):
                with self.assertRaises(ValueError):flows.submit('owner',result['handle'],values|{name:bad})
        self.assertEqual(request.call_count,1)
        self.assertEqual(flows.submit('owner',result['handle'],values)[1]['type'],'create_entry')
        request.assert_called_with('/api/config/config_entries/flow/flow-1',values,method='POST',timeout=30)

    @patch('mipod_core.integration_flow.integration_handlers', return_value=(200, {'handlers':['example']}))
    def test_invalid_temporal_defaults_or_selector_are_aborted(self, handlers):
        for field in [{'name':'day','selector':{'date':{}},'default':'2025-02-29'},
                      {'name':'clock','selector':{'time':{}},'default':'25:00:00'},
                      {'name':'when','selector':{'datetime':{}},'default':'2026-11-04T00:00:00'},
                      {'name':'clock','selector':{'time':{'no_second':True}}},
                      {'name':'when','selector':{'datetime':None}},
                      {'name':'day','type':'string','selector':{'date':{}}},
                      {'name':'api_key','selector':{'date':{}},'default':'2026-11-04'}]:
            with self.subTest(field=field):
                request=Mock(side_effect=[(200,{'type':'form','flow_id':'flow-1','data_schema':[field]}),(200,{})])
                flows=IntegrationFlows(request)
                self.assertEqual(flows.start('owner','add','example')[0],422)
                request.assert_called_with('/api/config/config_entries/flow/flow-1',method='DELETE',timeout=10)
                self.assertFalse(flows.flows)

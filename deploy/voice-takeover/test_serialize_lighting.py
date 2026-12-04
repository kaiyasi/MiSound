import copy
import unittest

from serialize_lighting import PULSES, serialize


def fixture():
    scripts = {}
    for slug in PULSES:
        control = f'mipod_{slug}_control'
        scripts[control] = {'mode': 'single', 'sequence': [{'action': 'original'}]}
        for state in ('on', 'off'):
            scripts[f'mipod_{slug}_calibrate_{state}'] = {'mode': 'single', 'sequence': [
                {'condition': 'state', 'entity_id': f'script.{control}', 'state': 'off'},
                {'action': f'calibrate_{state}'},
            ]}
    return {'script': scripts, 'other': {'preserved': True}}


class SerializeLightingTest(unittest.TestCase):
    def test_one_single_executor_preserves_control_and_calibration(self):
        source = fixture()
        before = copy.deepcopy(source)
        result = serialize(source)
        self.assertEqual(source, before)
        self.assertEqual(result['other'], source['other'])
        for slug, pulse in PULSES.items():
            name = f'mipod_{slug}_control'
            script = result['script'][name]
            self.assertEqual(script['mode'], 'single')
            choose = script['sequence'][0]
            self.assertEqual(choose['default'][-1], {'action': 'original'})
            for index, state in enumerate(('on', 'off')):
                branch = choose['choose'][index]
                self.assertEqual(branch['sequence'], [
                    {'condition': 'state', 'entity_id': pulse, 'state': 'off'},
                    {'action': f'calibrate_{state}'},
                    {'variables': {'_mipod_result': {'calibrated': state}}},
                    {'stop': 'calibration complete', 'response_variable': '_mipod_result'},
                ])
                wrapper = result['script'][f'mipod_{slug}_calibrate_{state}']['sequence']
                self.assertEqual(wrapper[0], {'condition': 'state', 'entity_id': pulse, 'state': 'off'})
                self.assertEqual(wrapper[2]['action'], f'script.{name}')
                self.assertEqual(wrapper[2]['data'], {'_mipod_calibration': state})
                self.assertEqual(wrapper[3]['then'][0]['target']['entity_id'],
                                 f'input_boolean.mipod_{slug}_uncertain')
                self.assertTrue(wrapper[4]['then'][0]['error'])

    def test_rejects_unexpected_source_and_repeat_transform(self):
        source = fixture()
        source['script']['mipod_dadeng_calibrate_on']['sequence'] = []
        with self.assertRaises(ValueError):
            serialize(source)
        with self.assertRaises(ValueError):
            serialize(serialize(fixture()))


if __name__ == '__main__':
    unittest.main()

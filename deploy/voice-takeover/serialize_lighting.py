"""Prepare a lighting package with one HA script executor per lamp.

This is an offline transformation. It neither contacts HA nor installs files.
"""
import copy


PULSES = {'dadeng': 'switch.poyde_tdq3_bbae_switch',
          'xuanguan': 'switch.poyde_tdq3_bf63_switch'}


def serialize(package):
    result = copy.deepcopy(package)
    scripts = result['script']
    for slug, pulse in PULSES.items():
        control_name = f'mipod_{slug}_control'
        control = scripts[control_name]
        if control.get('mode') != 'single' or not isinstance(control.get('sequence'), list):
            raise ValueError('unexpected control script')
        original = control['sequence']
        branches = []
        for state in ('on', 'off'):
            name = f'mipod_{slug}_calibrate_{state}'
            calibration = scripts[name]
            sequence = calibration.get('sequence')
            expected = {'condition': 'state', 'entity_id': f'script.{control_name}', 'state': 'off'}
            if calibration.get('mode') != 'single' or not isinstance(sequence, list) or not sequence or sequence[0] != expected:
                raise ValueError('unexpected calibration script')
            branches.append({
                'conditions': [{'condition': 'template', 'value_template':
                    "{{ _mipod_calibration | default('') == '" + state + "' }}"}],
                'sequence': [{'condition': 'state', 'entity_id': pulse, 'state': 'off'}, *sequence[1:],
                             {'variables': {'_mipod_result': {'calibrated': state}}},
                             {'stop': 'calibration complete', 'response_variable': '_mipod_result'}],
            })
            # The wrapper watches across the whole control-script run. Once the
            # call returns, the control script is no longer active, so the
            # existing external-signal automation can observe later pulses.
            changed = ("{{ not is_state('" + pulse + "', 'off') or "
                       "states['" + pulse + "'].last_changed.isoformat() != _mipod_before }}")
            calibration['sequence'] = [
                {'condition': 'state', 'entity_id': pulse, 'state': 'off'},
                {'variables': {'_mipod_before': "{{ states['" + pulse + "'].last_changed.isoformat() }}"}},
                {'action': f'script.{control_name}', 'data': {'_mipod_calibration': state},
                 'response_variable': '_mipod_response', 'continue_on_error': True},
                {'if': [{'condition': 'template', 'value_template': changed}], 'then': [
                    {'action': 'input_boolean.turn_on', 'target': {
                        'entity_id': f'input_boolean.mipod_{slug}_uncertain'}},
                    {'stop': 'pulse changed during calibration', 'error': True},
                ]},
                {'if': [{'condition': 'template', 'value_template':
                         "{{ (_mipod_response | default({})).get('calibrated') != '" + state + "' }}"}],
                 'then': [{'stop': 'calibration did not complete', 'error': True}]},
                {'variables': {'_mipod_wrapper_result': {'calibrated': state}}},
                {'stop': 'calibration complete', 'response_variable': '_mipod_wrapper_result'},
            ]
        control['sequence'] = [{'choose': branches, 'default': [
            {'condition': 'template', 'value_template': "{{ _mipod_calibration | default('') == '' }}"},
            *original,
        ]}]
    return result

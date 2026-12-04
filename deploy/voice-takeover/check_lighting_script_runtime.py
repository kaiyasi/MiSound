"""Run a candidate calibration sequence in an isolated HA instance.

Supply a transformed package as JSON on stdin inside a Home Assistant image.
Only in-memory fake services and states are used; no device is contacted.
"""
import asyncio
import json
import sys

from homeassistant.core import Context, HomeAssistant, SupportsResponse
from homeassistant.helpers.config_validation import SCRIPT_SCHEMA, _validate_in_executor
from homeassistant.helpers.script import Script


async def main():
    package = json.load(sys.stdin)
    hass = HomeAssistant('/tmp')
    calls = []
    hold = None
    started = asyncio.Event()

    async def fake_service(call):
        calls.append((call.domain, call.service))
        if hold is not None:
            started.set()
            await hold.wait()

    for domain, services in {'input_boolean': ('turn_on', 'turn_off'),
                             'persistent_notification': ('dismiss',)}.items():
        for service in services:
            hass.services.async_register(domain, service, fake_service)

    for slug, pulse in (('dadeng', 'switch.poyde_tdq3_bbae_switch'),
                        ('xuanguan', 'switch.poyde_tdq3_bf63_switch')):
        hass.states.async_set(pulse, 'off')
        source = package['script'][f'mipod_{slug}_control']['sequence']
        sequence = _validate_in_executor(hass, SCRIPT_SCHEMA, source)
        for state in ('on', 'off'):
            calls.clear()
            script = Script(hass, sequence, f'test_{slug}_{state}', 'script')
            result = await script.async_run({'_mipod_calibration': state}, context=Context())
            assert result is not None and result.service_response == {'calibrated': state}, result
            assert calls == [('input_boolean', f'turn_{state}'),
                             ('input_boolean', 'turn_off'),
                             ('persistent_notification', 'dismiss')], calls
        hass.states.async_set(pulse, 'on')
        script = Script(hass, sequence, f'test_{slug}_unsafe', 'script')
        result = await script.async_run({'_mipod_calibration': 'on'}, context=Context())
        assert result is None or result.service_response != {'calibrated': 'on'}, result
        hass.states.async_set(pulse, 'off')
        hold = asyncio.Event()
        started.clear()
        script = Script(hass, sequence, f'test_{slug}_busy', 'script', max_exceeded='SILENT')
        first = asyncio.create_task(script.async_run({'_mipod_calibration': 'on'}, context=Context()))
        await asyncio.wait_for(started.wait(), timeout=5)
        skipped = await script.async_run({'_mipod_calibration': 'on'}, context=Context())
        assert skipped is None, skipped
        hold.set()
        result = await asyncio.wait_for(first, timeout=5)
        assert result is not None and result.service_response == {'calibrated': 'on'}, result
        hold = None
    print('Four calibration responses, two pulse-on refusals and two busy refusals passed in isolated HA.')

    # Exercise the public HA calibration wrapper with isolated fake services.
    behavior = {'mode': 'ok', 'pulse': ''}

    async def fake_control(call):
        if behavior['mode'] == 'changed':
            hass.states.async_set(behavior['pulse'], 'on')
            hass.states.async_set(behavior['pulse'], 'off')
        return {} if behavior['mode'] == 'busy' else {'calibrated': call.data['_mipod_calibration']}

    for slug, pulse in (('dadeng', 'switch.poyde_tdq3_bbae_switch'),
                        ('xuanguan', 'switch.poyde_tdq3_bf63_switch')):
        behavior['pulse'] = pulse
        hass.services.async_register('script', f'mipod_{slug}_control', fake_control,
                                     supports_response=SupportsResponse.OPTIONAL)
        for state in ('on', 'off'):
            source = package['script'][f'mipod_{slug}_calibrate_{state}']['sequence']
            sequence = _validate_in_executor(hass, SCRIPT_SCHEMA, source)
            for mode in ('ok', 'changed', 'busy'):
                behavior['mode'] = mode
                calls.clear()
                script = Script(hass, sequence, f'test_wrapper_{slug}_{state}_{mode}', 'script')
                result = await script.async_run(context=Context())
                acknowledged = result is not None and result.service_response == {'calibrated': state}
                assert acknowledged == (mode == 'ok'), (slug, state, mode, result)
                assert (('input_boolean', 'turn_on') in calls) == (mode == 'changed'), (mode, calls)
    print('Four HA wrappers each passed success, changed-pulse and busy checks.')


if __name__ == '__main__':
    asyncio.run(main())

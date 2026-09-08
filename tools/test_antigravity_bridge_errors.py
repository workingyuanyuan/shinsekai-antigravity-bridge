import asyncio
import json
import unittest
from unittest.mock import patch

import httpx
import antigravity_bridge as bridge
import test_antigravity_bridge_stdin as transport_tests
from test_antigravity_bridge_stdin import RequestStub


DIALOG = {'dialog': [{'character_name': '老師', 'speech': '收到', 'sprite': '-1'}]}


class ResultTests(transport_tests.StdinTransportTests):
    async def test_cli_auth_error_is_not_dialog(self):
        result = {'status': 'ERROR', 'response': '', 'conversation_id': '',
                  'num_turns': 0, 'error': 'Eligibility check failed: TLS handshake timeout'}
        child = 'import json; print(' + repr(json.dumps({'event': 'result', 'result': result})) + ')'
        with self.assertRaises(bridge.BridgeError) as caught:
            await self.invoke('hello', child)
        self.assertTrue(caught.exception.retryable)

    async def test_nonzero_exit_rejects_even_valid_dialog(self):
        event = {'event': 'result', 'result': {'status': 'SUCCESS', 'structured_output': DIALOG}}
        child = 'import sys; print(' + repr(json.dumps(event)) + '); sys.exit(1)'
        with self.assertRaises(bridge.BridgeError):
            await self.invoke('hello', child)

    async def test_incomplete_result_rejected(self):
        with self.assertRaises(bridge.BridgeError):
            await self.invoke('hello', 'print(\'{"event":"init"}\')')

    async def test_auth_failure_after_turn_is_not_retried(self):
        event = {'event': 'result', 'result': {
            'status': 'ERROR', 'error': 'authentication timed out',
            'conversation_id': 'started', 'num_turns': 1,
        }}
        with self.assertRaises(bridge.BridgeError) as caught:
            await self.invoke('hello', 'print(' + repr(json.dumps(event)) + ')')
        self.assertFalse(caught.exception.retryable)


class EndpointTests(unittest.IsolatedAsyncioTestCase):
    async def request(self, stream):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=bridge.app),
                                     base_url='http://bridge') as client:
            return await client.post('/v1/chat/completions', json={
                'messages': [{'role': 'user', 'content': '你好'}], 'stream': stream,
            })

    async def test_errors_are_http_errors_for_both_modes(self):
        for stream in (True, False):
            for error, status in ((bridge.BridgeError('登入連線失敗'), 502),
                                  (TimeoutError(), 504), (OSError('private path'), 502)):
                with patch.object(bridge, 'run_agy_subprocess', side_effect=error):
                    response = await self.request(stream)
                self.assertEqual(response.status_code, status)
                self.assertEqual(set(response.json()), {'error'})
                self.assertNotIn('private path', response.text)
                self.assertEqual(response.headers['x-should-retry'], 'false')

    async def test_success_for_both_modes(self):
        for stream in (True, False):
            with patch.object(bridge, 'run_agy_subprocess', return_value=json.dumps(DIALOG)):
                response = await self.request(stream)
            self.assertEqual(response.status_code, 200)
            if stream:
                self.assertIn('data: [DONE]', response.text)
                events = [json.loads(line[6:]) for line in response.text.splitlines()
                          if line.startswith('data: {')]
                content = ''.join(e['choices'][0]['delta'].get('content', '') for e in events)
            else:
                content = response.json()['choices'][0]['message']['content']
            self.assertEqual(json.loads(content), DIALOG)

    async def test_retry_recovers_and_is_bounded(self):
        failure = bridge.BridgeError('temporary', retryable=True)
        for outcomes, count in (([failure, json.dumps(DIALOG)], 2),
                                ([failure, failure], 2),
                                ([bridge.BridgeError('permanent')], 1)):
            with patch.object(bridge, '_run_agy_once', side_effect=outcomes) as run:
                try:
                    result = await bridge.run_agy_subprocess('hello', 'antigravity-local', True, RequestStub())
                    self.assertEqual(json.loads(result), DIALOG)
                except bridge.BridgeError:
                    self.assertIsInstance(outcomes[-1], bridge.BridgeError)
                self.assertEqual(run.call_count, count)

    async def test_total_timeout_includes_retry(self):
        with patch.object(bridge, '_run_agy_once', side_effect=bridge.BridgeError('temporary', retryable=True)) as run, \
             patch.object(bridge, 'BRIDGE_TIMEOUT_SECONDS', 0.05):
            with self.assertRaises(TimeoutError):
                await bridge.run_agy_subprocess('hello', 'antigravity-local', True, RequestStub())
            self.assertEqual(run.call_count, 1)

    def test_fallback_rejects_diagnostics_and_invalid_dialog(self):
        for value in ({'event': 'result', 'result': {'status': 'ERROR'}},
                      {'dialog': [{'speech': 'missing fields'}]},
                      {'dialog': [{'character_name': 'AI', 'sprite': '-1',
                                   'speech': '{"event":"result","result":{"status":"ERROR"}}'}]}):
            with self.assertRaises(bridge.BridgeError):
                bridge.fallback_extract_dialog_json(json.dumps(value))
        for value in ('', 'not JSON'):
            with self.assertRaises(bridge.BridgeError):
                bridge.fallback_extract_dialog_json(value)
        self.assertEqual(json.loads(bridge.fallback_extract_dialog_json(
            '```json\n' + json.dumps(DIALOG) + '\n```')), DIALOG)


if __name__ == '__main__':
    unittest.main()

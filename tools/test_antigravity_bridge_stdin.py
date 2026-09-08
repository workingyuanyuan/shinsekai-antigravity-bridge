"""Transport regression tests using real OS pipes without a model connection.

Run: python -m unittest discover -s tools -p test_antigravity_bridge_stdin.py
"""

import asyncio
import hashlib
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import antigravity_bridge as bridge


class RequestStub:
    def __init__(self, disconnected=False):
        self.disconnected = disconnected

    async def is_disconnected(self):
        return self.disconnected


class StdinTransportTests(unittest.IsolatedAsyncioTestCase):
    async def invoke(self, prompt, child_code, request=None, timeout=5):
        spawn = asyncio.create_subprocess_exec
        processes = []
        schema_paths = []

        async def replacement(*cmd, **kwargs):
            self.assertLess(len(subprocess.list2cmdline(cmd)), 2000)
            self.assertEqual(cmd[cmd.index('-p') + 1], '')
            self.assertEqual(cmd[cmd.index('--input-format') + 1], 'stream-json')
            schema_paths.append(Path(cmd[cmd.index('--json-schema') + 1]))
            self.assertTrue(schema_paths[-1].exists())
            process = await spawn(
                sys.executable, '-c', child_code,
                hashlib.sha256(prompt.encode('utf-8')).hexdigest(), **kwargs
            )
            processes.append(process)
            return process

        with tempfile.TemporaryDirectory() as sandbox:
            with patch.object(bridge, 'get_sandbox_dir', return_value=Path(sandbox)), \
                 patch.object(bridge.asyncio, 'create_subprocess_exec', side_effect=replacement), \
                 patch.object(bridge, 'BRIDGE_TIMEOUT_SECONDS', timeout):
                try:
                    return await bridge.run_agy_subprocess(
                        prompt, 'antigravity-local', True, request or RequestStub()
                    )
                finally:
                    for process in processes:
                        self.assertIsNotNone(process.returncode)
                    for schema in schema_paths:
                        self.assertFalse(schema.exists())

    async def test_long_unicode_prompt_and_large_output_pipes(self):
        prompt = '課堂歷史 "引號" \\ 換行\n😀' * 5000
        self.assertGreater(len(prompt), 40000)
        child = '''
import hashlib, json, sys
# Fill stderr before reading stdin to exercise concurrent pipe draining.
sys.stderr.buffer.write(b'x' * 200000)
sys.stderr.buffer.flush()
lines = sys.stdin.buffer.read().splitlines()
assert len(lines) == 1
event = json.loads(lines[0])
assert event['event'] == 'user'
assert event['message']['role'] == 'user'
assert hashlib.sha256(event['message']['content'].encode('utf-8')).hexdigest() == sys.argv[1]
dialog = {'dialog': [{'character_name': 'teacher', 'speech': 'OK', 'sprite': '-1'}]}
print(json.dumps({'event': 'result', 'padding': 'x' * 100000, 'result': {'status': 'SUCCESS', 'structured_output': dialog}}))
'''
        result = json.loads(await self.invoke(prompt, child))
        self.assertEqual(result['dialog'][0]['speech'], 'OK')

    async def test_timeout_while_child_does_not_read_stdin(self):
        with self.assertRaises(TimeoutError):
            await self.invoke('課' * 200000, 'import time; time.sleep(30)', timeout=0.2)

    async def test_disconnect_while_child_does_not_read_stdin(self):
        with self.assertRaises(asyncio.CancelledError):
            await self.invoke(
                '課' * 200000, 'import time; time.sleep(30)', RequestStub(True)
            )


if __name__ == '__main__':
    unittest.main()

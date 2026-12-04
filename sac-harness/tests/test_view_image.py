import base64
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from sac_harness.agent import Agent, AgentConfig
from sac_harness.environment import FunctionEnvironment
from sac_harness.model import HTTPModel
from sac_harness.observations import ImageObservationChannel, split_observation
from sac_harness.tools import Response, view_image

MEDIA = bool(importlib.util.find_spec('PIL'))


class ViewImageTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name)

    def image(self, name='image.png'):
        from PIL import Image
        path = self.path / name
        Image.new('RGB', (12, 8), 'red').save(path)
        return path

    def test_outside_action_has_clear_error(self):
        with patch.dict(os.environ, {}, clear=True):
            with self.assertRaisesRegex(RuntimeError, 'active harness'):
                view_image('missing.png')

    @unittest.skipUnless(MEDIA, 'optional Pillow dependency')
    def test_snapshot_is_independent_of_original_and_no_stdout_required(self):
        path = self.image()
        original = path.read_bytes()
        with ImageObservationChannel(self.path) as channel, patch.dict(os.environ, channel.env):
            result = view_image(path)
            path.unlink()
            observation = channel.collect()
            self.assertTrue(result['queued'])
            self.assertEqual(result['width'], 12)
            self.assertEqual(base64.b64decode(observation['images'][0]['data_url'].split(',', 1)[1]), original)
            temporary = Path(channel.temporary.name)
        self.assertFalse(temporary.exists())
        with ImageObservationChannel(self.path) as channel:
            self.assertEqual(channel.collect(), {})

    @unittest.skipUnless(MEDIA, 'optional Pillow dependency')
    def test_limits_invalid_files_and_gif_conversion(self):
        path = self.image('image.gif')
        with ImageObservationChannel(self.path) as channel, patch.dict(os.environ, channel.env):
            self.assertEqual(view_image(path)['mime_type'], 'image/png')
            for _ in range(3):
                view_image(path)
            with self.assertRaisesRegex(ValueError, 'four images'):
                view_image(path)
            self.assertEqual(len(channel.collect()['images']), 4)
        path.write_text('not an image')
        with ImageObservationChannel(self.path) as channel, patch.dict(os.environ, channel.env):
            with self.assertRaises(OSError):
                view_image(path)
            self.assertEqual(channel.collect(), {})

    def test_incomplete_attachment_does_not_break_stdout_observation(self):
        with ImageObservationChannel(self.path) as channel:
            (Path(channel.temporary.name) / 'image-0.json').write_text('{unfinished')
            result = channel.collect()
            self.assertEqual(result['image_errors'][0]['code'], 'invalid_image_observation')
            self.assertNotIn('images', result)

    @unittest.skipUnless(MEDIA, 'optional Pillow dependency')
    def test_image_size_limit(self):
        path = self.image()
        with ImageObservationChannel(self.path) as channel, patch.dict(os.environ, channel.env):
            with patch('sac_harness.observations.MAX_IMAGE_BYTES', 1):
                with self.assertRaisesRegex(ValueError, 'attachment exceeds'):
                    view_image(path)
            self.assertEqual(channel.collect(), {})

    @unittest.skipUnless(MEDIA, 'optional Pillow dependency')
    def test_real_child_process_to_agent_and_http_payload_despite_stdout_truncation(self):
        path = self.image()
        project = str(Path(__file__).resolve().parents[1])
        def execute(command, *, timeout_s):
            with ImageObservationChannel(self.path) as channel:
                env = os.environ | channel.env | {'SAC_WORKSPACE': str(self.path)}
                env['PYTHONPATH'] = project + os.pathsep + os.environ.get('PYTHONPATH', '')
                process = subprocess.run([sys.executable, '-c', command], cwd=self.path, env=env,
                                         capture_output=True, timeout=timeout_s)
                self.assertEqual(process.returncode, 0, process.stderr)
                return {'output': process.stdout.decode()[:20], 'returncode': process.returncode,
                        'truncated': len(process.stdout) > 20, **channel.collect()}
        script = 'from sac_harness.tools import view_image; print("x" * 40000); view_image("image.png")'
        calls = [{'id': f'call_{i}', 'type': 'function', 'function': {'name': 'shell', 'arguments': json.dumps({'command': script})}} for i in range(2)]
        class Model:
            def __init__(self):
                self.requests = []
            def query(self, messages, **kwargs):
                self.requests.append(messages)
                return {'role': 'assistant', 'content': None, 'tool_calls': calls} if len(self.requests) == 1 else {'role': 'assistant', 'content': 'Seen'}
        model = Model()
        result = Agent(model, FunctionEnvironment(execute), config=AgentConfig(max_observation_chars=10)).run('Inspect', trace_dir=self.path / 'traces')
        self.assertEqual(result['termination_reason'], 'completed')
        messages = model.requests[1]
        self.assertEqual([m['role'] for m in messages[-3:]], ['tool', 'tool', 'user'])
        tool = json.loads(messages[-3]['content'])
        self.assertEqual(len(tool['output']), 10)
        self.assertTrue(tool['truncated'])
        self.assertNotIn('data_url', tool['images'][0])
        blocks = messages[-1]['content']
        images = [b for b in blocks if b['type'] == 'image_url']
        self.assertEqual(len(images), 2)
        self.assertEqual(base64.b64decode(images[0]['image_url']['url'].split(',', 1)[1]), path.read_bytes())
        class Transport:
            def request(self, *args, **kwargs):
                self.payload = json.loads(kwargs['body'])
                return Response(b'{"choices":[{"message":{"role":"assistant","content":"Seen"}}]}', 'http://model', 'application/json')
        transport = Transport()
        HTTPModel(transport=transport).query(messages, tools=[], timeout_s=1)
        self.assertEqual(transport.payload['messages'][-1]['content'], blocks)
        events = [json.loads(line) for line in Path(result['trace_path']).read_text(encoding='utf-8').splitlines()]
        request = [e for e in events if e['event'] == 'model_request'][-1]
        self.assertEqual(request['messages'][-1]['content'], blocks)

    def test_text_only_observation_preserves_contract(self):
        observation = {'output': 'hello', 'returncode': 0}
        message, blocks = split_observation(observation, 'call')
        self.assertEqual(json.loads(message['content']), observation)
        self.assertEqual(blocks, [])


if __name__ == '__main__':
    unittest.main()

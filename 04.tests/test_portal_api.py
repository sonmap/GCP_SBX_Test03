"""The two calls a portal makes: POST /provision (accept) and GET /requests/<id> (result)."""
import hashlib
import importlib.util
import json
import os
import types
import unittest
from pathlib import Path
from unittest import mock

from request_fixtures import ENV, make_request

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('provisioner_api', ROOT / '03.sandbox_deploy/03.1.request/main.py')
p = importlib.util.module_from_spec(spec)
spec.loader.exec_module(p)

REQUEST_ID = 'REQ-LOCAL-TEST-001'
PREFIX = f'requests/{REQUEST_ID}/git-000000000000'


class FakeBlob:
    def __init__(self, name, data=None, generation=7, updated=1):
        self.name, self.data, self.generation, self.updated = name, data, generation, updated

    def download_as_bytes(self):
        return self.data


class FakeBucket:
    def __init__(self, objects):
        self.objects = objects
        self.read_generations = []

    def get_blob(self, name):
        return self.objects.get(name)

    def blob(self, name, generation=None):
        self.read_generations.append(generation)
        return self.objects.get(name) or FakeBlob(name)

    def list_blobs(self, prefix=''):
        return [blob for name, blob in self.objects.items() if name.startswith(prefix)]


def storage_with(buckets):
    client = mock.Mock()
    client.bucket.side_effect = lambda name: buckets[name]
    return mock.patch.object(p.storage, 'Client', return_value=client)


def build(status, steps):
    return types.SimpleNamespace(
        id='build-1', status=types.SimpleNamespace(name=status), log_url='https://console/build-1',
        steps=[types.SimpleNamespace(id=name, status=types.SimpleNamespace(name=state)) for name, state in steps],
    )


@mock.patch.dict(os.environ, ENV)
class ApprovedRequestReadTests(unittest.TestCase):
    def setUp(self):
        self.raw = json.dumps(make_request()).encode()
        self.bucket = FakeBucket({f'approved/{REQUEST_ID}/request.json': FakeBlob('r', self.raw, generation=42)})
        self.uri = f"gs://{ENV['REQUEST_BUCKET']}/approved/{REQUEST_ID}/request.json"

    def test_generation_and_sha256_are_optional(self):
        with storage_with({ENV['REQUEST_BUCKET']: self.bucket}):
            payload, raw = p.download_approved_request(self.uri)
        self.assertEqual(payload['request_id'], REQUEST_ID)
        self.assertEqual(raw, self.raw)
        # The current generation is looked up once, then read pinned.
        self.assertEqual(self.bucket.read_generations, [42])

    def test_given_sha256_is_still_enforced(self):
        with storage_with({ENV['REQUEST_BUCKET']: self.bucket}):
            p.download_approved_request(self.uri, 42, hashlib.sha256(self.raw).hexdigest())
            with self.assertRaisesRegex(ValueError, 'sha256 mismatch'):
                p.download_approved_request(self.uri, 42, '0' * 64)

    def test_missing_json_is_reported(self):
        with storage_with({ENV['REQUEST_BUCKET']: FakeBucket({})}):
            with self.assertRaisesRegex(ValueError, 'not found'):
                p.download_approved_request(self.uri)


@mock.patch.dict(os.environ, ENV)
class RequestStatusTests(unittest.TestCase):
    def buckets(self, dispatched=True, uploaded=True):
        payload = json.dumps(make_request()).encode()
        bundles = {}
        if dispatched:
            bundles[f'{PREFIX}/dispatch.json'] = FakeBlob(
                f'{PREFIX}/dispatch.json', json.dumps({'status': 'DISPATCHED', 'build_id': 'build-1'}).encode())
            bundles[f'{PREFIX}/approved-request.json'] = FakeBlob('a', payload)
        requests = {f'approved/{REQUEST_ID}/request.json': FakeBlob('r', payload)} if uploaded else {}
        return {ENV['BUNDLE_BUCKET']: FakeBucket(bundles), ENV['REQUEST_BUCKET']: FakeBucket(requests)}

    def status(self, found_build, stages=(), **kwargs):
        with storage_with(self.buckets(**kwargs)), \
                mock.patch.object(p, 'find_build', return_value=found_build), \
                mock.patch.object(p, 'stage_states', return_value=list(stages)):
            return p.request_status(REQUEST_ID)

    def test_unknown_request(self):
        body, code = self.status(None, dispatched=False, uploaded=False)
        self.assertEqual((body['status'], code), ('NOT_FOUND', 404))

    def test_uploaded_but_not_accepted(self):
        body, code = self.status(None, dispatched=False)
        self.assertEqual((body['status'], code), ('UPLOADED', 200))

    def test_running_reports_steps_and_urls(self):
        body, _ = self.status(build('WORKING', [('terraform', 'WORKING'), ('alb', 'QUEUED')]))
        self.assertEqual(body['status'], 'RUNNING')
        self.assertEqual(body['urls'], ['https://sbx.sonmap.net/general/sbx03/'])
        self.assertEqual(body['project_id'], 'gcp-sbx-edp-sbx03')
        self.assertEqual([step['id'] for step in body['build']['steps']], ['terraform', 'alb'])
        self.assertNotIn('error', body)

    def test_success(self):
        body, _ = self.status(build('SUCCESS', [('terraform', 'SUCCESS'), ('alb', 'SUCCESS')]))
        self.assertEqual(body['status'], 'SUCCEEDED')

    def test_failure_names_the_step_and_stage(self):
        stages = [{'stage': 'group', 'state': 'ACTIVE'}, {'stage': 'workload', 'state': 'FAILED'}]
        body, _ = self.status(build('FAILURE', [('terraform', 'FAILURE'), ('alb', 'QUEUED')]), stages)
        self.assertEqual(body['status'], 'FAILED')
        self.assertEqual(body['error']['step'], 'terraform')
        self.assertEqual(body['error']['stage'], 'workload')
        self.assertEqual(body['build']['log_url'], 'https://console/build-1')


@mock.patch.dict(os.environ, ENV)
class HttpTests(unittest.TestCase):
    def setUp(self):
        self.client = p.app.test_client()

    def test_status_endpoint(self):
        with mock.patch.object(p, 'request_status', return_value=({'request_id': REQUEST_ID, 'status': 'RUNNING'}, 200)):
            response = self.client.get(f'/requests/{REQUEST_ID}')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()['status'], 'RUNNING')
        self.assertEqual(self.client.get('/requests/not-a-request').status_code, 400)

    def test_provision_needs_only_the_request_id(self):
        payload = make_request()
        with mock.patch.object(p, 'download_approved_request', return_value=(payload, b'{}')) as download, \
                mock.patch.object(p, 'load_applied_request', return_value=None), \
                mock.patch.object(p, 'assemble_bundles', return_value=('gs://b/prefix', {'bundles': {'a': 1}})), \
                mock.patch.object(p, 'start_build_once', return_value=('operations/1', False)):
            response = self.client.post('/provision', json={'request_id': REQUEST_ID})
        self.assertEqual(response.status_code, 202)
        body = response.get_json()
        self.assertEqual(body['status'], 'ACCEPTED')
        self.assertEqual(body['status_path'], f'/requests/{REQUEST_ID}')
        download.assert_called_once_with(
            f"gs://{ENV['REQUEST_BUCKET']}/approved/{REQUEST_ID}/request.json", None, None)

    def test_provision_rejects_another_object(self):
        response = self.client.post('/provision', json={
            'request_id': REQUEST_ID, 'approved_json_uri': f"gs://{ENV['REQUEST_BUCKET']}/approved/OTHER/request.json"})
        self.assertEqual(response.status_code, 400)


class DirectCallTests(unittest.TestCase):
    """The portal calls Cloud Run directly; there is no Workflow in between."""

    def test_no_workflow_in_the_request_path(self):
        self.assertFalse((ROOT / '03.sandbox_deploy/03.1.request/workflow.template.yaml').exists())
        for name in ('run-request.sh', 'request-status.sh'):
            script = (ROOT / '03.sandbox_deploy' / name).read_text(encoding='utf-8')
            self.assertNotIn('gcloud workflows', script)
            self.assertIn('print-identity-token', script)
        self.assertIn('/provision', (ROOT / '03.sandbox_deploy/run-request.sh').read_text(encoding='utf-8'))
        self.assertIn('/requests/', (ROOT / '03.sandbox_deploy/request-status.sh').read_text(encoding='utf-8'))

    def test_scripts_are_valid_bash(self):
        import subprocess
        for name in ('run-request.sh', 'request-status.sh'):
            result = subprocess.run(['bash', '-n', str(ROOT / '03.sandbox_deploy' / name)], capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)


if __name__ == '__main__':
    unittest.main()

"""Approved items are handed out. Everything else stays closed."""
import json
import os
import re
import sys
import tempfile
import threading
import time
import unittest

from eth_account import Account

_TMP = tempfile.mkdtemp(prefix='app3-approved-')
os.environ['V3_CONTRACT_ADDRESS'] = Account.create().address
os.environ['LIGHTTUBE_V2_ADDRESS'] = Account.create().address
os.environ['LIGHTTUBE_V3_ADDRESS'] = Account.create().address
os.environ['RELAY_PRIVATE_KEY'] = ''
os.environ['UPLOADS_CLOSED'] = '1'
os.environ['ORCAVAULT_AGENT_PRIVATE_KEY'] = ''
os.environ['GITHUB_TOKEN'] = ''
os.environ['LIGHTTUBE_ADMIN_KEY'] = ''
for _name in (
    'PAID_WALLETS_FILE', 'LIGHTTUBE_HIDDEN_FILE', 'LIGHTTUBE_OVERRIDES_FILE',
    'ORCAVAULT_HIDDEN_FILE', 'ORCAVAULT_HIDDEN_VAULTS_FILE', 'ORCAVAULT_VISIBILITY_FILE',
    'LIGHTTUBE_USED_TX_FILE', 'KEIKO_USED_TX_FILE', 'LCAI_UNLOCK_USED_TX_FILE',
    'ETH_USED_TX_FILE', 'ORCAMINT_USED_TX_FILE', 'LIGHTTUNES_HIDDEN_FILE',
    'LIGHTTUNES_OVERRIDES_FILE', 'LIGHTTUNES_VIEWS_FILE', 'LIGHTTUNES_USED_TX_FILE',
    'ORCAVAULT_REPORTS_FILE',
):
    os.environ[_name] = os.path.join(_TMP, _name + '.json')
for _name in (
    'LIGHTTUBE_THUMBS_DIR', 'ORCAVAULT_THUMBS_DIR', 'LIGHTTUBE_REPAIR_CACHE_DIR',
    'OV_REPAIR_CACHE_DIR', 'LT_STREAM_CACHE_DIR', 'OV_STREAM_CACHE_DIR',
    'LIGHTTUNES_THUMBS_DIR',
):
    os.environ[_name] = os.path.join(_TMP, _name)

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))
import server  # noqa: E402


_FILM = b'0123456789'
_SONG = b'song-picture'
_OTHER = b'other-picture'


class _Relay:
    address = '0x' + 'ab' * 20


class _Eth:
    def get_balance(self, _address):
        return 0


class _W3:
    eth = _Eth()

    @staticmethod
    def from_wei(_value, _unit):
        return 0.0


def _fill(rule):
    path = re.sub(r'<int:[^>]+>', '7', rule)
    path = re.sub(r'<path:[^>]+>', 'v1_7.jpg', path)
    path = re.sub(r'<[^>]+>', 'v3', path)
    return path


def _quiet(text):
    return re.sub(r'0x[0-9a-fA-F]{8,}', '0x…', text)


_ENTERED = []


@server.app.route('/api/made-up-closed', methods=['GET', 'POST'])
def _made_up_closed():
    _ENTERED.append(True)
    return 'opened', 200


class ApprovedOnlyTest(unittest.TestCase):
    def setUp(self):
        self.builds = []
        self.github = []
        os.environ['UPLOADS_CLOSED'] = '1'
        os.environ.pop('APPROVED_ITEMS_FILE', None)
        server.GITHUB_TOKEN = ''
        self._clear_remote()
        server._ensure_stream_build_started = self._fake_lt
        server._ensure_ov_stream_build_started = self._fake_ov
        server.Web3 = self._no_chain
        server.urllib.request.urlopen = self._no_net
        server.get_relay_account = lambda: _Relay()
        server.w3 = _W3()
        real_read = server._github_read_json_repo

        def _read(*args, **kwargs):
            self.github.append(args[0] if args else '')
            return real_read(*args, **kwargs)

        server._github_read_json_repo = _read
        self._github_read = real_read

    def tearDown(self):
        server.GITHUB_TOKEN = ''
        self._clear_remote()
        server._github_read_json_repo = self._github_read
        os.environ.pop('APPROVED_ITEMS_FILE', None)
        os.environ['UPLOADS_CLOSED'] = '1'

    @staticmethod
    def _clear_remote():
        server._remote_idle(timeout=3.0)
        with server._remote_guard:
            server._remote_state.clear()
            server._remote_wait.clear()

    def _fake_lt(self, version, video_id):
        self.builds.append(('lighttube', version, video_id))
        return {'status': 'building', 'progress': 0, 'total': 1, 'mime': 'video/mp4', 'bytes': 0}

    def _fake_ov(self, version, memory_id):
        self.builds.append(('orcavault', version, memory_id))
        return {'status': 'building', 'progress': 0, 'total': 1, 'mime': 'application/octet-stream', 'bytes': 0}

    @staticmethod
    def _no_chain(*_args, **_kwargs):
        raise AssertionError('chain')

    @staticmethod
    def _no_net(*_args, **_kwargs):
        raise AssertionError('network')

    def _client(self):
        return server.app.test_client()

    def _floor(self, kind):
        path = os.path.join(os.path.dirname(server.__file__), 'hidden_floor.json')
        with open(path, encoding='utf-8') as handle:
            data = json.load(handle)
        return {str(item) for item in data.get(kind, [])}

    def _holds_floor(self, body, route, closed, tube_floor, tune_floor, vault_floor):
        hidden = set(body.get('hidden') or [])
        if route.endswith('/orcavault/hidden'):
            self.assertTrue(closed <= hidden, route)
            self.assertTrue(closed <= set(body['perm_removed']), route)
            self.assertTrue(vault_floor <= set(body['hidden_vaults']), route)
        elif route.endswith('/lighttube/hidden'):
            self.assertTrue(tube_floor <= hidden, route)
        else:
            self.assertTrue(tune_floor <= hidden, route)

    def _write_approved(self, data):
        path = os.path.join(_TMP, 'approved.json')
        with open(path, 'w', encoding='utf-8') as handle:
            json.dump(data, handle)
        os.environ['APPROVED_ITEMS_FILE'] = path

    def _plant_stream(self, directory, name, suffix):
        os.makedirs(directory, exist_ok=True)
        base = os.path.join(directory, name)
        with open(base + suffix, 'wb') as handle:
            handle.write(_FILM)
        with open(base + '.meta.json', 'w', encoding='utf-8') as handle:
            json.dump({'totalChunks': 1, 'bytes': len(_FILM), 'mime': 'video/mp4'}, handle)

    def test_default_setting_is_closed(self):
        os.environ.pop('UPLOADS_CLOSED', None)
        self.assertTrue(server.uploads_closed())
        os.environ['UPLOADS_CLOSED'] = '1'

    def test_every_route_with_the_setting_on(self):
        client = self._client()
        seen = 0
        for rule in server.app.url_map.iter_rules():
            path = _fill(rule.rule)
            for method in sorted(rule.methods - {'OPTIONS'}):
                seen += 1
                resp = client.open(path, method=method, data=b'{"unused":true}')
                label = rule.endpoint + ' ' + method
                if rule.endpoint in server._OPEN_ENDPOINTS:
                    self.assertNotEqual(resp.status_code, 410, label)
                    if rule.endpoint == 'health' and method == 'GET':
                        payload = resp.get_json(silent=True) or {}
                        self.assertEqual(payload.get('status'), 'ok', label)
                    elif rule.endpoint != 'health':
                        self.assertIn(resp.status_code, (200, 404), label + ' ' + str(resp.status_code))
                else:
                    self.assertEqual(
                        resp.status_code, 410, label + ' ' + _quiet(resp.get_data(as_text=True)[:180]),
                    )
                    if method == 'HEAD':
                        self.assertEqual(resp.get_data(as_text=True), '')
                    else:
                        self.assertEqual(resp.get_data(as_text=True), server._CLOSED_TEXT, label)
        self.assertGreater(seen, 60)
        self.assertEqual(self.builds, [])
        self.assertEqual(_ENTERED, [])
        resp = client.post('/api/made-up-closed', data=b'{"unused":true}')
        self.assertEqual(resp.status_code, 410)
        self.assertEqual(_ENTERED, [])
        os.environ['UPLOADS_CLOSED'] = '0'
        resp = client.post('/api/made-up-closed', data=b'{}')
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(_ENTERED, [True])
        os.environ['UPLOADS_CLOSED'] = '1'
        _ENTERED.clear()

    def test_unknown_path_is_not_closed_text(self):
        resp = self._client().get('/api/not-a-real-route')
        self.assertEqual(resp.status_code, 404)
        self.assertNotIn(server._CLOSED_TEXT, resp.get_data(as_text=True))

    def test_program_file_lists_only_the_demo_numbers(self):
        path = os.path.join(os.path.dirname(server.__file__), 'approved_items.json')
        with open(path, encoding='utf-8') as handle:
            data = json.load(handle)
        self.assertEqual(data['lighttube'], ['v2-2', 'v3-4', 'v3-18', 'v3-20', 'v3-26'])
        self.assertEqual(data['lighttunes'], ['1', '2', '4', '5', '6'])
        self.assertEqual(data['orcavault'], [])
        for key in ('v3-2', 'v3-1', 'v3-19'):
            self.assertNotIn(key, data['lighttube'])
        for key in ('0', '3'):
            self.assertNotIn(key, data['lighttunes'])

    def test_blocked_archive_numbers_never_hand_out(self):
        self.assertTrue(server._VAULT_NEVER)
        listed = [str(number) for number in server._VAULT_NEVER]
        self._write_approved({
            'lighttube': ['v3-42'],
            'lighttunes': ['42'],
            'orcavault': listed,
        })
        for number in server._VAULT_NEVER:
            self.assertTrue(server.vault_number_is_blocked(number))
            self.assertTrue(server.vault_number_is_blocked('v3-' + str(number)))
            self.assertFalse(server.may_hand_out('orcavault', str(number)))
            self.assertFalse(server.may_hand_out('orcavault', 'v3-' + str(number)))
        self.assertFalse(server.vault_number_is_blocked(7))
        self.assertFalse(server.vault_number_is_blocked('42'))
        self.assertTrue(server.may_hand_out('lighttube', 'v3-42'))

    def test_approved_item_plays_from_the_middle(self):
        self._write_approved({
            'lighttube': ['v3-42'],
            'lighttunes': ['42'],
            'orcavault': ['v3-42'],
        })
        self._plant_stream(server.LT_STREAM_CACHE_DIR, 'lighttube-v3-42', '.mp4')
        self._plant_stream(server.OV_STREAM_CACHE_DIR, 'orcavault-v3-42', '.bin')
        client = self._client()
        for path in (
            '/api/media/stream/lighttube/v3/42',
            '/api/media/stream/orcavault/v3/42',
        ):
            resp = client.get(path, headers={'Range': 'bytes=2-5'})
            self.assertEqual(resp.status_code, 206, path)
            self.assertEqual(resp.data, b'2345')
            head = client.head(path)
            self.assertEqual(head.status_code, 200, path)
        status = client.get('/api/media/stream/lighttube/v3/42/status')
        self.assertEqual(status.status_code, 200)
        self.assertEqual(status.get_json()['status'], 'ready')
        self.assertEqual(self.builds, [])

    def test_other_numbers_do_not_play_or_build(self):
        self._write_approved({
            'lighttube': ['v3-42'],
            'lighttunes': ['42'],
            'orcavault': ['v3-42'],
        })
        self._plant_stream(server.LT_STREAM_CACHE_DIR, 'lighttube-v3-7', '.mp4')
        self._plant_stream(server.OV_STREAM_CACHE_DIR, 'orcavault-v3-7', '.bin')
        client = self._client()
        paths = [
            '/api/media/stream/lighttube/v3/7',
            '/api/media/stream/lighttube/v3/7/status',
            '/api/media/stream/orcavault/v3/7',
            '/api/media/stream/orcavault/v3/7/status',
            '/api/media/stream/lighttube/v2/42',
            '/api/media/stream/lighttube/v3/999999',
        ]
        for path in paths:
            resp = client.get(path)
            self.assertEqual(resp.status_code, 404, path)
            self.assertEqual(resp.get_data(as_text=True), server._NOT_IN_DEMO)
            head = client.head(path)
            self.assertEqual(head.status_code, 404, path)
        odd = client.get('/api/media/stream/lighttube/v3/nope')
        self.assertEqual(odd.status_code, 404)
        self.assertNotEqual(odd.status_code, 200)
        self.assertEqual(self.builds, [])

    def test_missing_or_damaged_file_approves_nothing(self):
        self._plant_stream(server.LT_STREAM_CACHE_DIR, 'lighttube-v3-42', '.mp4')
        client = self._client()
        os.environ['APPROVED_ITEMS_FILE'] = os.path.join(_TMP, 'missing-approved.json')
        resp = client.get('/api/media/stream/lighttube/v3/42', headers={'Range': 'bytes=0-3'})
        self.assertEqual(resp.status_code, 404)
        self.assertEqual(resp.get_data(as_text=True), server._NOT_IN_DEMO)
        damaged = os.path.join(_TMP, 'damaged-approved.json')
        for text in ('{', '[]', '{"lighttube":"v3-42"}', '{"lighttube":[""]}', '{"lighttube":null}'):
            with open(damaged, 'w', encoding='utf-8') as handle:
                handle.write(text)
            os.environ['APPROVED_ITEMS_FILE'] = damaged
            resp = client.get('/api/media/stream/lighttube/v3/42')
            self.assertEqual(resp.status_code, 404, text)
            self.assertEqual(resp.get_data(as_text=True), server._NOT_IN_DEMO, text)
        self.assertEqual(self.builds, [])
        self._write_approved({'lighttube': ['v3-42'], 'lighttunes': [], 'orcavault': []})
        again = client.get('/api/media/stream/lighttube/v3/42', headers={'Range': 'bytes=2-5'})
        self.assertEqual(again.status_code, 206)
        self.assertEqual(again.data, b'2345')

    def test_covers_lists_and_counts_keep_approved_only(self):
        self._write_approved({
            'lighttube': ['v3-42'],
            'lighttunes': ['42'],
            'orcavault': ['v3-42', '7-1'],
        })
        os.makedirs(server.LIGHTTUBE_THUMBS_DIR, exist_ok=True)
        os.makedirs(server.ORCAVAULT_THUMBS_DIR, exist_ok=True)
        os.makedirs(server.LIGHTTUNES_THUMBS_DIR, exist_ok=True)
        with open(os.path.join(server.LIGHTTUBE_THUMBS_DIR, 'v3_42.jpg'), 'wb') as handle:
            handle.write(_SONG)
        with open(os.path.join(server.LIGHTTUBE_THUMBS_DIR, 'v3_7.jpg'), 'wb') as handle:
            handle.write(_OTHER)
        with open(os.path.join(server.ORCAVAULT_THUMBS_DIR, '7_1.jpg'), 'wb') as handle:
            handle.write(_SONG)
        with open(os.path.join(server.ORCAVAULT_THUMBS_DIR, '8_1.jpg'), 'wb') as handle:
            handle.write(_OTHER)
        with open(os.path.join(server.LIGHTTUNES_THUMBS_DIR, 'v1_42.jpg'), 'wb') as handle:
            handle.write(_SONG)
        with open(os.path.join(server.LIGHTTUNES_THUMBS_DIR, 'v1_7.jpg'), 'wb') as handle:
            handle.write(_OTHER)
        with open(server.LIGHTTUBE_OVERRIDES_FILE, 'w', encoding='utf-8') as handle:
            json.dump({'v3-42': {'title': 'Sample'}, 'v3-7': {'title': 'Other'}}, handle)
        with open(server.LIGHTTUNES_OVERRIDES_FILE, 'w', encoding='utf-8') as handle:
            json.dump({'v1-42': {'title': 'Song'}, '7': {'title': 'Nope'}}, handle)
        with open(server.LIGHTTUNES_VIEWS_FILE, 'w', encoding='utf-8') as handle:
            json.dump({'v1-42': 4, '7': 9}, handle)
        with open(server.LIGHTTUBE_HIDDEN_FILE, 'w', encoding='utf-8') as handle:
            json.dump(['v3-42', 'v3-7'], handle)
        with open(server.LIGHTTUNES_HIDDEN_FILE, 'w', encoding='utf-8') as handle:
            json.dump(['v1-42', '7'], handle)
        with open(server.ORCAVAULT_HIDDEN_FILE, 'w', encoding='utf-8') as handle:
            json.dump(['v3-42', 'v3-7'], handle)
        with open(server.ORCAVAULT_VISIBILITY_FILE, 'w', encoding='utf-8') as handle:
            json.dump({'v3-42': {'visibility': 'public'}, 'v3-7': {'visibility': 'private'}}, handle)
        client = self._client()
        self.assertEqual(client.get('/api/lighttube/thumb/v3/42').data, _SONG)
        missed = client.get('/api/lighttube/thumb/v3/7')
        self.assertEqual(missed.status_code, 404)
        self.assertEqual(missed.get_data(as_text=True), server._NOT_IN_DEMO)
        self.assertNotEqual(missed.data, _OTHER)
        self.assertEqual(client.get('/api/orcavault/thumb/7/1').data, _SONG)
        missed = client.get('/api/orcavault/thumb/8/1')
        self.assertEqual(missed.get_data(as_text=True), server._NOT_IN_DEMO)
        self.assertEqual(client.get('/api/lighttunes/thumbnail/v1_42.jpg').data, _SONG)
        for name in ('v1_7.jpg', 'album_demo.jpg', 'foo/v1_42.jpg'):
            missed = client.get('/api/lighttunes/thumbnail/' + name)
            self.assertEqual(missed.status_code, 404, name)
            self.assertEqual(missed.get_data(as_text=True), server._NOT_IN_DEMO, name)
        tube = client.get('/api/lighttube/overrides').get_json()
        self.assertEqual(set(tube), {'v3-42'})
        self.assertEqual(tube['v3-42']['title'], 'Sample')
        tunes = client.get('/api/lighttunes/overrides').get_json()
        self.assertEqual(tunes, {'42': {'title': 'Song'}})
        views = client.get('/api/lighttunes/views').get_json()
        self.assertEqual(views['views'], {'42': 4})
        tube_floor = self._floor('lighttube')
        hidden = client.get('/api/lighttube/hidden').get_json()
        self.assertTrue(hidden['complete'])
        self.assertEqual(set(hidden['hidden']), {'v3-42', 'v3-7'} | tube_floor)
        songs = client.get('/api/lighttunes/hidden').get_json()
        self.assertTrue(songs['complete'])
        self.assertEqual(set(songs['hidden']), {'v1-42', '7'} | self._floor('lighttunes'))
        saved_visibility = {
            'v3-42': {'visibility': 'public'},
            'v3-7': {'visibility': 'private'},
        }
        before = len(self.github)
        # The live file has no archive numbers, so this request must not read a remote list.
        os.environ.pop('APPROVED_ITEMS_FILE', None)
        empty = client.get('/api/orcavault/hidden')
        closed = {str(number) for number in server._VAULT_NEVER}
        self.assertEqual(self._floor('orcavault'), closed)
        self.assertTrue(empty.get_json()['complete'])
        self.assertEqual(set(empty.get_json()['hidden']), {'v3-42', 'v3-7'} | closed)
        self.assertEqual(set(empty.get_json()['perm_removed']), closed)
        self.assertEqual(empty.get_json()['visibility_overrides'], saved_visibility)
        self.assertEqual(empty.get_json()['banned_wallets'], [])
        self.assertTrue(self._floor('orcavault_vaults') <= set(empty.get_json()['hidden_vaults']))
        self.assertEqual(len(self.github), before)
        self._write_approved({
            'lighttube': ['v3-42'],
            'lighttunes': ['42'],
            'orcavault': ['v3-42', '7-1'],
        })
        shown = client.get('/api/orcavault/hidden').get_json()
        self.assertTrue(shown['complete'])
        self.assertEqual(set(shown['hidden']), {'v3-42', 'v3-7'} | closed)
        self.assertEqual(shown['visibility_overrides'], saved_visibility)
        self.assertEqual(self.builds, [])

    def test_hidden_lists_present_missing_and_damaged(self):
        closed = {str(number) for number in server._VAULT_NEVER}
        files = {
            server.LIGHTTUBE_HIDDEN_FILE: '/api/lighttube/hidden',
            server.LIGHTTUNES_HIDDEN_FILE: '/api/lighttunes/hidden',
            server.ORCAVAULT_HIDDEN_FILE: '/api/orcavault/hidden',
        }
        client = self._client()
        tube_floor = self._floor('lighttube')
        tune_floor = self._floor('lighttunes')
        vault_floor = self._floor('orcavault_vaults')
        for path in files:
            if os.path.exists(path):
                os.remove(path)
        for path, route in files.items():
            resp = client.get(route)
            self.assertEqual(resp.status_code, 200, route)
            self.assertFalse(os.path.exists(path), route)
            body = resp.get_json()
            self.assertTrue(body['complete'], route)
            self._holds_floor(body, route, closed, tube_floor, tune_floor, vault_floor)
        for path, route in files.items():
            with open(path, 'w', encoding='utf-8') as handle:
                json.dump(['99', 'v2-3'], handle)
            resp = client.get(route)
            self.assertEqual(resp.status_code, 200, route)
            body = resp.get_json()
            self.assertTrue(body['complete'], route)
            hidden = set(body['hidden'] if 'hidden' in body else [])
            self.assertIn('99', hidden, route)
            self.assertIn('v2-3', hidden, route)
            self._holds_floor(body, route, closed, tube_floor, tune_floor, vault_floor)
            if route.endswith('/orcavault/hidden'):
                self.assertIn(str(server.orcavault_item_number('v2-3')), set(body['hidden']))
        for path, route in files.items():
            with open(path, 'w', encoding='utf-8') as handle:
                handle.write('{')
            resp = client.get(route)
            self.assertEqual(resp.status_code, 200, route)
            body = resp.get_json()
            self.assertFalse(body['complete'], route)
            self._holds_floor(body, route, closed, tube_floor, tune_floor, vault_floor)
            with open(path, encoding='utf-8') as handle:
                self.assertEqual(handle.read(), '{')
            os.remove(path)
        with open(server.ORCAVAULT_VISIBILITY_FILE, 'w', encoding='utf-8') as handle:
            json.dump(['not-a-map'], handle)
        listed = client.get('/api/orcavault/hidden')
        self.assertEqual(listed.status_code, 200)
        listed_body = listed.get_json()
        self.assertFalse(listed_body['complete'])
        self.assertEqual(listed_body['visibility_overrides'], {})
        self._holds_floor(listed_body, '/api/orcavault/hidden', closed, tube_floor, tune_floor, vault_floor)
        with open(server.ORCAVAULT_VISIBILITY_FILE, encoding='utf-8') as handle:
            self.assertEqual(json.load(handle), ['not-a-map'])
        os.remove(server.ORCAVAULT_VISIBILITY_FILE)
        server.GITHUB_TOKEN = 'present'
        try:
            for route in files.values():
                resp = client.get(route)
                self.assertEqual(resp.status_code, 200, route)
                body = resp.get_json()
                self.assertFalse(body['complete'], route)
                self._holds_floor(body, route, closed, tube_floor, tune_floor, vault_floor)
            self.assertTrue(server._remote_idle())
            self.assertGreater(len(self.github), 0)
        finally:
            server.GITHUB_TOKEN = ''

    def test_missing_floor_file_is_not_complete(self):
        path = os.path.join(os.path.dirname(server.__file__), 'hidden_floor.json')
        aside = path + '.c0d-aside'
        if os.path.isfile(aside) and not os.path.isfile(path):
            os.rename(aside, path)
        os.rename(path, aside)
        try:
            client = self._client()
            for route in (
                '/api/lighttube/hidden',
                '/api/lighttunes/hidden',
                '/api/orcavault/hidden',
            ):
                resp = client.get(route)
                self.assertEqual(resp.status_code, 200, route)
                self.assertFalse(resp.get_json()['complete'], route)
        finally:
            if os.path.isfile(aside) and not os.path.isfile(path):
                os.rename(aside, path)

    def test_two_hundred_requests_make_one_github_round(self):
        calls = []
        started_read = threading.Event()
        release_read = threading.Event()
        mode = {'block': True, 'answer': ['1']}

        def _read(*_args, **_kwargs):
            calls.append(1)
            if mode['block']:
                started_read.set()
                release_read.wait(2)
            else:
                time.sleep(0.02)
            return mode['answer']

        saved_json = server._github_read_json
        saved_repo = server._github_read_json_repo
        server._github_read_json = _read
        server._github_read_json_repo = _read
        server.GITHUB_TOKEN = 'present'
        routes = (
            '/api/lighttube/hidden',
            '/api/lighttunes/hidden',
            '/api/orcavault/hidden',
        )

        def _burst():
            errors = []
            start = threading.Event()

            def _one(index):
                try:
                    if not start.wait(2):
                        errors.append('start')
                        return
                    resp = server.app.test_client().get(routes[index % 3])
                    if resp.status_code != 200:
                        errors.append(resp.status_code)
                except Exception as exc:
                    errors.append(type(exc).__name__)

            threads = [threading.Thread(target=_one, args=(index,)) for index in range(200)]
            for thread in threads:
                thread.start()
            start.set()
            for thread in threads:
                thread.join(5)
            self.assertTrue(all(not thread.is_alive() for thread in threads))
            self.assertEqual(errors, [])

        try:
            result = {}

            def _hit():
                resp = server.app.test_client().get(routes[0])
                result['code'] = resp.status_code
                result['complete'] = resp.get_json()['complete']

            thread = threading.Thread(target=_hit)
            thread.start()
            self.assertTrue(started_read.wait(2))
            thread.join(2)
            self.assertFalse(thread.is_alive())
            self.assertFalse(release_read.is_set())
            self.assertEqual(result.get('code'), 200)
            self.assertFalse(result.get('complete'))
            release_read.set()
            self.assertTrue(server._remote_idle())
            mode['block'] = False
            self._clear_remote()
            calls.clear()
            _burst()
            self.assertTrue(server._remote_idle())
            self.assertEqual(len(calls), 4)
            later = server.app.test_client().get(routes[0]).get_json()
            self.assertTrue(later['complete'])
            self.assertTrue('1' in later['hidden'])
            calls.clear()
            _burst()
            self.assertTrue(server._remote_idle())
            self.assertEqual(len(calls), 0)
            with server._remote_guard:
                for state in server._remote_state.values():
                    state['at'] = 0.0
                    state['queued'] = False
            calls.clear()
            client = self._client()
            for route in routes:
                self.assertEqual(client.get(route).status_code, 200)
            self.assertTrue(server._remote_idle())
            self.assertEqual(len(calls), 4)
            mode['answer'] = None
            with server._remote_guard:
                for state in server._remote_state.values():
                    state['at'] = 0.0
                    state['queued'] = False
            calls.clear()
            for route in routes:
                self.assertEqual(client.get(route).status_code, 200)
            self.assertTrue(server._remote_idle())
            self.assertEqual(len(calls), 4)
            kept = client.get(routes[0]).get_json()
            self.assertFalse(kept['complete'])
            self.assertTrue('1' in kept['hidden'])
            calls.clear()
            for route in routes:
                self.assertEqual(client.get(route).status_code, 200)
            self.assertTrue(server._remote_idle())
            self.assertEqual(len(calls), 0)
        finally:
            release_read.set()
            server.GITHUB_TOKEN = ''
            server._github_read_json = saved_json
            server._github_read_json_repo = saved_repo
            self._clear_remote()

    def test_short_archive_numbers_stay_closed(self):
        self.assertIn(server.orcavault_item_number('v2-3'), server._VAULT_NEVER)
        self.assertIn(server.orcavault_item_number('v3-1'), server._VAULT_NEVER)
        self.assertIn(server.orcavault_item_number('v3-2'), server._VAULT_NEVER)
        self.assertFalse(server.vault_number_is_blocked('v3-42'))
        self.assertFalse(server.vault_number_is_blocked(7))
        listed = [str(number) for number in server._VAULT_NEVER]
        self._write_approved({
            'lighttube': ['v3-1', 'v2-3'],
            'lighttunes': [],
            'orcavault': ['v2-3', 'v3-1', 'v3-2'] + listed,
        })
        self.assertTrue(server.may_hand_out('lighttube', 'v3-1'))
        self.assertTrue(server.may_hand_out('lighttube', 'v2-3'))
        for key in ('v2-3', 'v3-1', 'v3-2'):
            self.assertTrue(server.vault_number_is_blocked(key), key)
            self.assertFalse(server.may_hand_out('orcavault', key), key)
        for number in server._VAULT_NEVER:
            self.assertFalse(server.may_hand_out('orcavault', str(number)))
        self._plant_stream(server.OV_STREAM_CACHE_DIR, 'orcavault-v2-3', '.bin')
        os.makedirs(server.ORCAVAULT_THUMBS_DIR, exist_ok=True)
        blocked = sorted(server._VAULT_NEVER)[0]
        thumb = os.path.join(server.ORCAVAULT_THUMBS_DIR, f'7_{blocked}.jpg')
        with open(thumb, 'wb') as handle:
            handle.write(_OTHER)
        client = self._client()
        paths = [
            '/api/media/stream/orcavault/v2/3',
            '/api/media/stream/orcavault/v2/3/status',
            '/api/media/stream/orcavault/v3/1',
            '/api/media/stream/orcavault/v3/1/status',
            '/api/media/stream/orcavault/v3/2',
            '/api/media/stream/orcavault/v3/2/status',
            f'/api/orcavault/thumb/7/{blocked}',
        ]
        for path in paths:
            resp = client.get(path)
            self.assertEqual(resp.status_code, 404, path)
            self.assertEqual(resp.get_data(as_text=True), server._NOT_IN_DEMO, path)
            self.assertNotEqual(resp.data, _OTHER)
            head = client.head(path)
            self.assertEqual(head.status_code, 404, path)
        self.assertEqual(self.builds, [])
        server.LIGHTTUBE_ADMIN_KEY = 'test-admin'
        os.environ['UPLOADS_CLOSED'] = '0'
        try:
            for key in ('v2-3', 'v3-1', 'v3-2'):
                resp = client.post('/api/orcavault/unhide', json={
                    'memoryId': key, 'adminKey': 'test-admin',
                })
                self.assertEqual(resp.status_code, 410, key)
                self.assertEqual(resp.get_data(as_text=True), server._CLOSED_TEXT)
        finally:
            server.LIGHTTUBE_ADMIN_KEY = ''
            os.environ['UPLOADS_CLOSED'] = '1'


if __name__ == '__main__':
    result = unittest.main(exit=False, verbosity=1)
    if not result.result.wasSuccessful():
        sys.exit(1)
    print('APPROVED ONLY OK')

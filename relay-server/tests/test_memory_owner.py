"""Owner checks for delete and visibility, with a stand-in chain."""
import inspect
import json
import os
import sys
import tempfile
import unittest

from eth_account import Account
from eth_account.messages import encode_defunct
from web3.contract.contract import ContractEvent

_TMP = tempfile.mkdtemp(prefix='app3-relay-')
_V3 = Account.create().address
os.environ['V3_CONTRACT_ADDRESS'] = _V3
os.environ['RELAY_PRIVATE_KEY'] = ''
os.environ['UPLOADS_CLOSED'] = '0'
os.environ['ORCAVAULT_AGENT_PRIVATE_KEY'] = ''
os.environ['GITHUB_TOKEN'] = ''
for _name in (
    'PAID_WALLETS_FILE', 'LIGHTTUBE_HIDDEN_FILE', 'LIGHTTUBE_OVERRIDES_FILE',
    'ORCAVAULT_HIDDEN_FILE', 'ORCAVAULT_HIDDEN_VAULTS_FILE', 'ORCAVAULT_VISIBILITY_FILE',
    'LIGHTTUBE_USED_TX_FILE', 'KEIKO_USED_TX_FILE', 'LCAI_UNLOCK_USED_TX_FILE',
    'ETH_USED_TX_FILE',
):
    os.environ[_name] = os.path.join(_TMP, _name + '.json')
for _name in (
    'LIGHTTUBE_THUMBS_DIR', 'ORCAVAULT_THUMBS_DIR', 'LIGHTTUBE_REPAIR_CACHE_DIR',
    'OV_REPAIR_CACHE_DIR', 'LT_STREAM_CACHE_DIR', 'OV_STREAM_CACHE_DIR',
):
    os.environ[_name] = os.path.join(_TMP, _name)

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))
import server  # noqa: E402


class _Chain:
    def __init__(self):
        self.down = False
        self.owners = {}
        self.calls = []

    def logs(self, address, kwargs):
        self.calls.append((address, dict(kwargs)))
        if self.down:
            raise ConnectionError('chain down')
        memory_id = (kwargs.get('argument_filters') or {}).get('memoryId')
        owner = self.owners.get((address.lower(), memory_id))
        if not owner:
            return []
        return [{'args': {'owner': owner, 'memoryId': memory_id}}]


class _FakeContract:
    def __init__(self, chain, address):
        self.chain = chain
        self.address = address
        self.events = self

    def MemoryCreated(self):
        return self

    def MemoryAdded(self):
        return self

    def get_logs(self, **kwargs):
        inspect.signature(ContractEvent.get_logs).bind(self, **kwargs)
        return self.chain.logs(self.address, kwargs)


class _FakeWeb3:
    chain = _Chain()

    def __init__(self, provider):
        self.eth = self

    @staticmethod
    def to_checksum_address(addr):
        from web3 import Web3
        return Web3.to_checksum_address(addr)

    @staticmethod
    def HTTPProvider(url):
        return url

    def contract(self, address=None, abi=None):
        return _FakeContract(self.chain, address)


def _sign(account, message):
    signed = Account.sign_message(encode_defunct(text=message), account.key)
    text = signed.signature.hex()
    return text if text.startswith('0x') else '0x' + text


class OwnerRoutesTest(unittest.TestCase):
    def setUp(self):
        self.chain = _Chain()
        _FakeWeb3.chain = self.chain
        server.Web3 = _FakeWeb3
        self.owner = Account.create()
        self.other = Account.create()
        self.client = server.app.test_client()
        self.chain.owners[(server.V3_CONTRACT_ADDRESS.lower(), 7)] = self.owner.address
        self.chain.owners[(server.ORCAVAULT_V2_ADDRESS.lower(), 4)] = self.owner.address
        open(server.ORCAVAULT_HIDDEN_FILE, 'w').close()
        open(server.ORCAVAULT_VISIBILITY_FILE, 'w').close()

    def _post(self, path, account, message, **body):
        payload = {
            'wallet': account.address,
            'signature': _sign(account, message),
            'message': message,
        }
        payload.update(body)
        return self.client.post(path, json=payload)

    def _hidden(self):
        try:
            return json.load(open(server.ORCAVAULT_HIDDEN_FILE))
        except Exception:
            return None

    def _visibility(self):
        try:
            return json.load(open(server.ORCAVAULT_VISIBILITY_FILE))
        except Exception:
            return None

    def test_owner_yes_on_both_ranges_and_both_routes(self):
        for idx, path, key in (
            (300007, '/api/orcavault/creator-delete', 'memoryId'),
            (200004, '/api/orcavault/creator-delete', 'memoryId'),
            (300007, '/api/orcavault/set-visibility', 'memoryIdx'),
            (200004, '/api/orcavault/set-visibility', 'memoryIdx'),
        ):
            if 'visibility' in path:
                message = f'Set OrcaVault memory {idx} visibility to private'
                extra = {key: str(idx), 'visibility': 'private'}
            else:
                message = f'Delete memory {idx} from OrcaVault'
                extra = {key: str(idx)}
            response = self._post(path, self.owner, message, **extra)
            self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
            self.assertTrue(self.chain.calls)
            self.assertNotIn('fromBlock', self.chain.calls[-1][1])
            self.assertEqual(self.chain.calls[-1][1].get('from_block'), 0)

    def test_other_wallet_is_refused_and_nothing_is_saved(self):
        before_hidden = self._hidden()
        before_vis = self._visibility()
        message = 'Delete memory 300007 from OrcaVault'
        response = self._post(
            '/api/orcavault/creator-delete', self.other, message, memoryId='300007')
        self.assertEqual(response.status_code, 403)
        self.assertEqual(self._hidden(), before_hidden)
        message = 'Set OrcaVault memory 300007 visibility to public'
        response = self._post(
            '/api/orcavault/set-visibility', self.other, message,
            memoryIdx='300007', visibility='public')
        self.assertEqual(response.status_code, 403)
        self.assertEqual(self._visibility(), before_vis)

    def test_unknown_memory_and_old_memory_without_archive(self):
        message = 'Delete memory 300099 from OrcaVault'
        response = self._post(
            '/api/orcavault/creator-delete', self.owner, message, memoryId='300099')
        self.assertEqual(response.status_code, 403)
        calls_after_unknown = len(self.chain.calls)
        self.assertGreater(calls_after_unknown, 0)
        message = 'Delete memory 15 from OrcaVault'
        response = self._post(
            '/api/orcavault/creator-delete', self.owner, message, memoryId='15')
        self.assertEqual(response.status_code, 403)
        self.assertEqual(len(self.chain.calls), calls_after_unknown)
        message = 'Set OrcaVault memory 15 visibility to private'
        response = self._post(
            '/api/orcavault/set-visibility', self.owner, message,
            memoryIdx='15', visibility='private')
        self.assertEqual(response.status_code, 403)
        self.assertIsNone(self._visibility())

    def test_old_numbers_are_refused_with_or_without_an_archive(self):
        calls_before = len(self.chain.calls)
        for account, archive in ((self.owner, '1'), (self.other, '2')):
            message = 'Delete memory 0 from OrcaVault'
            response = self._post(
                '/api/orcavault/creator-delete', account, message,
                memoryId='0', vaultId=archive)
            self.assertEqual(response.status_code, 403)
            response = self._post(
                '/api/orcavault/creator-delete', account, message, memoryId='0')
            self.assertEqual(response.status_code, 403)
            message = 'Set OrcaVault memory 0 visibility to private'
            response = self._post(
                '/api/orcavault/set-visibility', account, message,
                memoryIdx='0', visibility='private', vaultId=archive)
            self.assertEqual(response.status_code, 403)
            response = self._post(
                '/api/orcavault/set-visibility', account, message,
                memoryIdx='0', visibility='private')
            self.assertEqual(response.status_code, 403)
        self.assertEqual(len(self.chain.calls), calls_before)
        self.assertIsNone(self._hidden())
        self.assertIsNone(self._visibility())

    def test_signed_text_must_name_this_memory_and_this_value(self):
        message = 'Delete memory 300007 from OrcaVault'
        response = self._post(
            '/api/orcavault/creator-delete', self.owner, message, memoryId='300008')
        self.assertEqual(response.status_code, 403)
        message = 'Delete memory 3000077 from OrcaVault'
        response = self._post(
            '/api/orcavault/creator-delete', self.owner, message, memoryId='3000077')
        self.assertEqual(response.status_code, 403)
        message = 'Set OrcaVault memory 300007 visibility to public'
        response = self._post(
            '/api/orcavault/set-visibility', self.owner, message,
            memoryIdx='300007', visibility='private')
        self.assertEqual(response.status_code, 403)
        self.assertIsNone(self._hidden())
        self.assertIsNone(self._visibility())

    def test_chain_down_answers_503_and_saves_nothing(self):
        self.chain.down = True
        message = 'Delete memory 300007 from OrcaVault'
        response = self._post(
            '/api/orcavault/creator-delete', self.owner, message, memoryId='300007')
        self.assertEqual(response.status_code, 503)
        message = 'Set OrcaVault memory 200004 visibility to private'
        response = self._post(
            '/api/orcavault/set-visibility', self.owner, message,
            memoryIdx='200004', visibility='private')
        self.assertEqual(response.status_code, 503)
        self.assertIsNone(self._hidden())
        self.assertIsNone(self._visibility())

    def test_private_setting_stays_after_a_stranger_tries(self):
        message = 'Set OrcaVault memory 300007 visibility to private'
        response = self._post(
            '/api/orcavault/set-visibility', self.owner, message,
            memoryIdx='300007', visibility='private')
        self.assertEqual(response.status_code, 200)
        message = 'Set OrcaVault memory 300007 visibility to public'
        response = self._post(
            '/api/orcavault/set-visibility', self.other, message,
            memoryIdx='300007', visibility='public')
        self.assertEqual(response.status_code, 403)
        saved = self._visibility()
        self.assertEqual(saved['300007']['visibility'], 'private')
        self.assertEqual(saved['300007']['setter'], self.owner.address.lower())

    def test_real_owner_function_accepts_the_owner(self):
        self.assertTrue(server._verify_orcavault_memory_owner(0, 300007, self.owner.address))
        self.assertFalse(server._verify_orcavault_memory_owner(0, 300007, self.other.address))
        self.assertFalse(server._verify_orcavault_memory_owner(0, 300099, self.owner.address))
        self.chain.down = True
        with self.assertRaises(server._ChainUnread):
            server._verify_orcavault_memory_owner(0, 200004, self.owner.address)


if __name__ == '__main__':
    suite = unittest.defaultTestLoader.loadTestsFromTestCase(OwnerRoutesTest)
    result = unittest.TextTestRunner(verbosity=1).run(suite)
    if not result.wasSuccessful():
        raise SystemExit(1)
    print('MEMORY OWNER OK')

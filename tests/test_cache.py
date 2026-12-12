# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this file,
# You can obtain one at http://mozilla.org/MPL/2.0/.

from bmemcached.exceptions import AuthenticationNotSupported, MemcachedException
from concurrent.futures import ThreadPoolExecutor
from crashstop import cache
import pytest
import threading
import time
from unittest.mock import Mock, patch
from .hg import MyRevision
from .supersearch import MySuperSearch
from .test_signatures import get_all_versions


KEY = cache.get_key([], ['sgn'], {})
VALUE = ({'Firefox': {}}, {}, False)
OTHER = ({'Fenix': {}}, {}, False)


class FakeMemcached:
    """In-memory cache stub with failure injection and no expiry."""

    def __init__(self):
        self.data = {}
        self.reachable = True
        self.set_result = True
        # Simulate a successful add with a lost acknowledgement.
        self.add_result_lost = False
        # Block selected methods until their events are set.
        self.stuck = {}

    def cas(self, key):
        # Approximate CAS using the stored object's identity.
        return id(self.data[key])

    def add(self, key, value, time=0):
        if 'add' in self.stuck:
            self.stuck['add'].wait()
        if not self.reachable or key in self.data:
            return False
        self.data[key] = value
        return not self.add_result_lost

    def get(self, key):
        return self.data.get(key) if self.reachable else None

    def gets(self, key):
        if not self.reachable or key not in self.data:
            return None, None
        return self.data[key], self.cas(key)

    def set(self, key, value, time=0, compress_level=-1):
        if 'set' in self.stuck:
            self.stuck['set'].wait()
        if isinstance(self.set_result, Exception):
            raise self.set_result
        if not self.reachable or not self.set_result:
            return False
        self.data[key] = value
        return True

    def delete(self, key, cas=0):
        if not self.reachable or key not in self.data:
            return False
        if cas and cas != self.cas(key):
            return False
        del self.data[key]
        return True


@pytest.fixture
def memcached(monkeypatch):
    fake = FakeMemcached()
    client = cache.OneThreadClient(fake)
    monkeypatch.setattr(cache, '_CLIENT', client)
    try:
        yield fake
    finally:
        for event in fake.stuck.values():
            event.set()
        client._executor.shutdown()


def drain_cache(client):
    client._executor.submit(lambda: None).result(timeout=5)


def contents(memcached):
    """Wait for queued cache work before inspecting stored entries."""
    drain_cache(cache.get_client())
    return memcached.data


@pytest.fixture
def computed(monkeypatch):
    """Record the signatures passed to get_value."""
    calls = []

    def get_value(hg_urls, signatures, extra):
        calls.append(signatures)
        return VALUE

    monkeypatch.setattr(cache, 'get_value', get_value)
    yield calls


def test_cached_value_is_reused(memcached, computed):
    assert cache.get_sumup([], ['sgn'], {}) == VALUE
    assert cache.get_sumup([], ['sgn'], {}) == VALUE
    assert computed == [['sgn']]
    assert contents(memcached) == {KEY: VALUE}


def test_waiter_gets_the_owners_value(memcached, computed):
    memcached.data[KEY] = 'owner'
    threading.Timer(0.3, memcached.data.__setitem__, (KEY, OTHER)).start()

    assert cache.get_sumup([], ['sgn'], {}) == OTHER
    assert computed == []


def test_waiter_takes_over_when_the_owner_fails(memcached, computed):
    # Simulate the owner removing its token after a failure.
    memcached.data[KEY] = 'owner'
    threading.Timer(0.3, memcached.data.pop, (KEY,)).start()

    assert cache.get_sumup([], ['sgn'], {}) == VALUE
    assert computed == [['sgn']]
    assert contents(memcached) == {KEY: VALUE}


def test_waiter_gives_up_and_stores_the_value(memcached, computed, monkeypatch, caplog):
    monkeypatch.setattr(cache, 'MAX_WAIT', 0.3)
    memcached.data[KEY] = 'owner'

    assert cache.get_sumup([], ['sgn'], {}) == VALUE
    assert computed == [['sgn']]
    assert contents(memcached) == {KEY: VALUE}
    assert 'Gave up waiting for the cached value.' in caplog.text


@pytest.mark.parametrize(
    'set_result',
    [False, MemcachedException('Value too large', 3)],
)
def test_failed_set_removes_the_placeholder(memcached, computed, set_result):
    memcached.set_result = set_result

    assert cache.get_sumup([], ['sgn'], {}) == VALUE
    assert contents(memcached) == {}

    memcached.set_result = True
    other = cache.get_key([], ['other'], {})
    assert cache.get_sumup([], ['other'], {}) == VALUE
    assert contents(memcached) == {other: VALUE}


def test_waiter_failing_to_store_keeps_the_owners_value(memcached, monkeypatch):
    monkeypatch.setattr(cache, 'MAX_WAIT', 0.3)
    memcached.data[KEY] = 'owner'
    memcached.set_result = False

    def get_value(hg_urls, signatures, extra):
        # Simulate the owner publishing while the waiter computes.
        memcached.data[KEY] = OTHER
        return VALUE

    monkeypatch.setattr(cache, 'get_value', get_value)

    assert cache.get_sumup([], ['sgn'], {}) == VALUE
    assert contents(memcached) == {KEY: OTHER}


def test_failed_owner_removes_its_placeholder(memcached, monkeypatch):
    def get_value(hg_urls, signatures, extra):
        raise RuntimeError('Socorro is down')

    monkeypatch.setattr(cache, 'get_value', get_value)

    with pytest.raises(RuntimeError):
        cache.get_sumup([], ['sgn'], {})
    assert contents(memcached) == {}


def test_failed_owner_keeps_someone_elses_value(memcached, monkeypatch):
    def get_value(hg_urls, signatures, extra):
        # Simulate a replacement entry after our token expires.
        memcached.data[KEY] = OTHER
        raise RuntimeError('Socorro is down')

    monkeypatch.setattr(cache, 'get_value', get_value)

    with pytest.raises(RuntimeError):
        cache.get_sumup([], ['sgn'], {})
    assert contents(memcached) == {KEY: OTHER}


def test_add_whose_answer_was_lost(memcached, computed):
    memcached.add_result_lost = True

    start = time.monotonic()
    assert cache.get_sumup([], ['sgn'], {}) == VALUE
    # Do not wait on our own token.
    assert time.monotonic() - start < 1
    assert computed == [['sgn']]
    assert contents(memcached) == {KEY: VALUE}


def test_timed_out_add_that_goes_through_is_undone(memcached, computed, monkeypatch):
    monkeypatch.setattr(cache, 'CALL_TIMEOUT', 0.2)
    memcached.stuck['add'] = threading.Event()

    assert cache.get_sumup([], ['sgn'], {}) == VALUE
    assert computed == [['sgn']]
    # Let the timed-out add finish; cleanup must remove its token.
    memcached.stuck['add'].set()
    assert contents(memcached) == {}


def test_timed_out_set_that_goes_through_is_kept(memcached, computed, monkeypatch):
    monkeypatch.setattr(cache, 'CALL_TIMEOUT', 0.2)
    memcached.stuck['set'] = threading.Event()

    assert cache.get_sumup([], ['sgn'], {}) == VALUE
    memcached.stuck['set'].set()
    # Cleanup must preserve the late successful write.
    assert contents(memcached) == {KEY: VALUE}


def test_entries_from_before_the_key_version_are_ignored(memcached, computed):
    # An entry written by a worker without versioned keys.
    old_key = cache.get_hash('sgn')
    memcached.data[old_key] = 0

    start = time.monotonic()
    assert cache.get_sumup([], ['sgn'], {}) == VALUE
    assert time.monotonic() - start < 1
    assert contents(memcached) == {old_key: 0, KEY: VALUE}


@pytest.mark.parametrize('when', ['before', 'while we compute'])
def test_worker_exiting(memcached, monkeypatch, when):
    def shut_down():
        # Simulate executor shutdown during worker exit.
        cache.get_client()._executor.shutdown()

    def get_value(hg_urls, signatures, extra):
        if when == 'while we compute':
            shut_down()
        return VALUE

    monkeypatch.setattr(cache, 'get_value', get_value)
    if when == 'before':
        shut_down()

    assert cache.get_sumup([], ['sgn'], {}) == VALUE


def test_authentication_failure_pauses_cache_calls(computed, monkeypatch):
    backend = Mock(spec=cache.Client)
    for operation in (backend.add, backend.gets):
        operation.side_effect = MemcachedException('Authentication refused', 0x20)
    client = cache.OneThreadClient(backend)
    monkeypatch.setattr(cache, '_CLIENT', client)

    with client._executor:
        assert cache.get_sumup([], ['sgn'], {}) == VALUE
        drain_cache(client)
        assert [call[0] for call in backend.mock_calls] == [
            'add', 'disconnect_all', 'gets', 'disconnect_all',
        ]

        backend.reset_mock()
        assert cache.get_sumup([], ['sgn'], {}) == VALUE
        drain_cache(client)
        assert backend.mock_calls == []

    assert computed == [['sgn'], ['sgn']]


def test_unreachable_memcached(memcached, computed, caplog):
    memcached.reachable = False

    start = time.monotonic()
    assert cache.get_sumup([], ['sgn'], {}) == VALUE
    assert time.monotonic() - start < 1
    assert computed == [['sgn']]
    assert 'Memcached is unreachable, computing without the cache.' in caplog.text


def test_one_thread_client():
    class Client:
        def __init__(self):
            self.threads = set()

        def get(self, key):
            self.threads.add(threading.get_ident())
            return 2 * key

        def delete(self, key):
            raise ValueError(key)

        def disconnect_all(self):
            self.disconnected = threading.get_ident()

    backend = Client()
    client = cache.OneThreadClient(backend)
    callers = set()
    # Start all four calls from distinct request threads.
    barrier = threading.Barrier(4)

    def call(key):
        barrier.wait()
        callers.add(threading.get_ident())
        return client.get(key)

    with client._executor, ThreadPoolExecutor(max_workers=4) as pool:
        assert list(pool.map(call, range(4))) == [0, 2, 4, 6]
        assert client.delete(1) is False

    assert len(callers) == 4
    assert backend.threads == {backend.disconnected}
    assert backend.disconnected not in callers


class StuckClient:
    """Block get() until released."""

    def __init__(self):
        self.calls = []
        self.started = threading.Event()
        self.released = threading.Event()

    def get(self, key):
        self.calls.append(('get', key))
        self.started.set()
        self.released.wait()
        return 'value'

    def add(self, key, value, time=0):
        self.calls.append(('add', key))
        return True


@pytest.fixture
def stuck(monkeypatch):
    monkeypatch.setattr(cache, 'CALL_TIMEOUT', 0.2)
    return StuckClient()


def test_stuck_call_is_taken_as_unreachable(stuck):
    client = cache.OneThreadClient(stuck)

    with client._executor:
        try:
            assert client.get('a') is None
            assert client.add('b', 0) is None
            assert stuck.calls == [('get', 'a')]
        finally:
            stuck.released.set()

        with patch.object(cache, 'time', wraps=time) as clock:
            clock.monotonic.return_value = client._skip_until
            assert client.add('c', 0) is True
    assert stuck.calls == [('get', 'a'), ('add', 'c')]


def test_calls_queued_behind_a_stuck_one_are_dropped(stuck):
    client = cache.OneThreadClient(stuck)
    with client._executor:
        client._executor.submit(stuck.get, 'a')
        try:
            assert stuck.started.wait(timeout=5)
            assert client.add('b', 0) is None
        finally:
            # End the pause before queued work could run to check cancellation.
            client._skip_until = 0
            stuck.released.set()
    assert stuck.calls == [('get', 'a')]


def test_calls_queued_behind_a_connection_failure_are_dropped(monkeypatch):
    monkeypatch.setattr(cache, 'CALL_TIMEOUT', 5)
    started = threading.Event()
    queued = threading.Event()

    def fail_add(key, value):
        started.set()
        if queued.wait(timeout=2):
            raise AuthenticationNotSupported('No supported SASL mechanism', 0)
        return True

    backend = Mock(spec=cache.Client)
    backend.add.side_effect = fail_add
    client = cache.OneThreadClient(backend)
    submit = client._executor.submit

    def submit_and_signal(*args, **kwargs):
        future = submit(*args, **kwargs)
        queued.set()
        return future

    with client._executor, ThreadPoolExecutor(max_workers=1) as requests:
        first = requests.submit(client.add, 'a', 0)
        assert started.wait(timeout=2)
        with patch.object(client._executor, 'submit', submit_and_signal):
            assert client.add('b', 0) is None
        assert first.result(timeout=2) is False

    backend.add.assert_called_once_with('a', 0)


def test_calls_once_the_executor_is_shut_down():
    class Client:
        def get(self, key):
            return 'value'

    client = cache.OneThreadClient(Client())
    # Simulate executor shutdown during worker exit.
    client._executor.shutdown()
    assert client.get('a') is None


# Fixture misses query live APIs; this test also requires memcached.
@pytest.mark.integration
@patch('crashstop.signatures.get_all_versions', get_all_versions)
@patch('libmozdata.socorro.SuperSearch', MySuperSearch)
@patch('libmozdata.hgmozilla.Revision', MyRevision)
def test_cache():
    sgns = MySuperSearch.get_signatures()
    sgns = sgns['Firefox'][:5]

    revs = [
        'nightly|5c44264ed1fe',
        'nightly|9d0deb476c99',
        'beta|4a5ae6a7911d',
        'beta|55fc535ff4ce',
        'release|0be81adef007',
    ]

    data1 = cache.get_sumup(revs, sgns, {})
    time.sleep(0.5)
    data2 = cache.get_sumup(revs, sgns, {})

    assert data1 == data2

    cache.clear()

    with patch('crashstop.config.get_cache_time', lambda: 1):
        data1 = cache.get_sumup(revs, sgns, {})
    time.sleep(1.1)
    data2 = cache.get_sumup(revs, sgns, {})

    assert data1 == data2

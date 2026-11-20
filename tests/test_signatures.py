# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this file,
# You can obtain one at http://mozilla.org/MPL/2.0/.

from crashstop import config, signatures, utils
import pytest
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit
from . import common
from .hg import MyRevision
from .supersearch import MySuperSearch


def get_all_versions(products, channels):
    versions = common.get_all_versions()

    res = {}
    for prod, i in versions.items():
        if prod in products:
            res[prod] = res_prod = {}
            for chan, j in i.items():
                if chan in channels:
                    res_prod[chan] = j
    return res


def test_get_for_urls_sgns_empty():
    data = signatures.get_for_urls_sgns([], [])
    assert data == {'data': {}, 'versions': {}}


def test_fenix_crash_counts_match_the_selected_build_version(monkeypatch):
    bid1, bid2, bid3 = '20261117000000', '20261118000000', '20261119000000'
    build_versions = {bid1: '162.0a1', bid2: '162.0a1', bid3: '163.0a1'}
    reports = {
        bid1: {'null': 4},
        bid2: {'162.0a1': 2, '162.0a1-default': 5},
        bid3: {'163.0a1': 3, '162.0a1': 7},
    }
    channels = {chan: [] for chan in config.get_channels()}
    channels['nightly'] = [
        [utils.get_build_date(bid), version, True, True]
        for bid, version in build_versions.items()
    ]
    channels['nightly'].append([utils.get_build_date('20261120000000'), 'null', True, True])
    monkeypatch.setattr(signatures, 'get_all_versions', lambda *_: {'Fenix': channels})
    batches = []

    def supersearch(*, queries):
        for query in queries:
            version = query.params.get('version')
            bids = query.params['build_id']
            batches.append((query.params.get('release_channel'), version, bids))
            builds = []
            for bid in bids:
                count = sum(reports[bid].values()) if version is None else reports[bid].get(version, 0)
                if count:
                    builds.append({
                        'term': bid,
                        'count': count,
                        'facets': {
                            'install_time': [],
                            'startup_crash': [],
                            'platform_pretty_version': [],
                        },
                    })
            query.handler({'facets': {'build_id': builds}}, query.handlerdata)
        return Mock(results=[])

    real_search = signatures.socorro.SuperSearch
    search = Mock(
        side_effect=supersearch, URL=real_search.URL, WEB_URL=real_search.WEB_URL,
        get_search_date=real_search.get_search_date, get_link=real_search.get_link,
    )
    monkeypatch.setattr(signatures.socorro, 'SuperSearch', search)

    sgn = 'someMethod(Example.java)'
    data = signatures.get_for_urls_sgns([], [sgn])
    rendered, _, _ = signatures.prepare_bug_for_html(data)
    row = rendered['Fenix']['nightly'][sgn]
    assert row['raw'] == [0, 2, 3]
    assert batches == [('nightly', '162.0a1', [bid1, bid2]), ('nightly', '163.0a1', [bid3])]
    assert search.call_count == 1
    for bid, link in zip(row['buildids'], row['buildid_links']):
        params = parse_qs(urlsplit(link).query)
        assert params['version'] == [build_versions[bid]]
        assert params['build_id'] == ['=' + bid]


@pytest.mark.parametrize(
    'requested, expected',
    [
        ('nightly', {'nightly': ['nightly']}),
        ('aurora', {'beta': ['aurora']}),
        (['nightly', 'beta'], {'nightly': ['nightly'], 'beta': ['beta']}),
        (['!nightly', '!beta'], {'beta': ['aurora']}),
        ('__null__', {}),
    ],
)
def test_fenix_crash_queries_and_links_honor_release_channel(monkeypatch, requested, expected):
    night_bid, beta_bid = '20261117000000', '20261118000000'
    build_channels = {night_bid: 'nightly', beta_bid: 'beta'}
    builds = {chan: [] for chan in config.get_channels()}
    builds['nightly'] = [[utils.get_build_date(night_bid), '162.0a1', True, True]]
    builds['beta'] = [[utils.get_build_date(beta_bid), '161.0b3', True, True]]
    monkeypatch.setattr(signatures, 'get_all_versions', lambda *_: {'Fenix': builds})
    sent = {}

    def supersearch(*, queries):
        for query in queries:
            bid, = query.params['build_id']
            value = query.params['release_channel']
            sent[build_channels[bid]] = [value] if isinstance(value, str) else value
            query.handler({'facets': {'build_id': [{
                'term': bid, 'count': 1,
                'facets': {'install_time': [], 'startup_crash': [], 'platform_pretty_version': []},
            }]}}, query.handlerdata)
        return Mock(results=[])

    real_search = signatures.socorro.SuperSearch
    monkeypatch.setattr(signatures.socorro, 'SuperSearch', Mock(
        side_effect=supersearch, URL=real_search.URL, WEB_URL=real_search.WEB_URL,
        get_search_date=real_search.get_search_date, get_link=real_search.get_link,
    ))
    sgn = 'someMethod(Example.java)'
    extra = {'release_channel': requested}
    data = signatures.get_for_urls_sgns([], [sgn], extra)
    rendered, _, has_extra = signatures.prepare_bug_for_html(data, extra)

    assert sent == expected
    assert has_extra == bool(expected)
    rows = {chan: rows[sgn] for chan, rows in rendered.get('Fenix', {}).items() if sgn in rows}
    assert rows.keys() == expected.keys()
    for chan, row in rows.items():
        for url in [row['socorro_url'], *row['buildid_links']]:
            assert parse_qs(urlsplit(url).query)['release_channel'] == expected[chan]


@pytest.mark.integration
@patch('crashstop.signatures.get_all_versions', get_all_versions)
@patch('libmozdata.socorro.SuperSearch', MySuperSearch)
def test_get_for_urls_sgns_no_patch_fx(get_result):
    sgns = MySuperSearch.get_signatures()
    sgns = sgns['Firefox'][:5]
    data = signatures.get_for_urls_sgns([], sgns)

    assert data == get_result('tests/data/crashstop/signatures_nop_fx.json', data)


@pytest.mark.integration
@patch('crashstop.signatures.get_all_versions', get_all_versions)
@patch('libmozdata.socorro.SuperSearch', MySuperSearch)
@patch('libmozdata.hgmozilla.Revision', MyRevision)
def test_get_for_urls_sgns_patch_fx(get_result):
    sgns = MySuperSearch.get_signatures()
    sgns = sgns['Firefox'][:5]

    # random choices for the revs
    revs = [
        'nightly|5c44264ed1fe',
        'nightly|9d0deb476c99',
        'beta|4a5ae6a7911d',
        'beta|55fc535ff4ce',
        'release|0be81adef007',
    ]

    data = signatures.get_for_urls_sgns(revs, sgns)

    assert data == get_result('tests/data/crashstop/signatures_p_fx.json', data)


@pytest.mark.integration
@patch('crashstop.signatures.get_all_versions', get_all_versions)
@patch('libmozdata.socorro.SuperSearch', MySuperSearch)
@patch('libmozdata.hgmozilla.Revision', MyRevision)
def test_prepare_bug_for_html(get_result):
    sgns = MySuperSearch.get_signatures()
    sgns = sgns['Firefox'][:5]

    # random choices for the revs
    revs = [
        'nightly|5c44264ed1fe',
        'nightly|9d0deb476c99',
        'beta|4a5ae6a7911d',
        'beta|55fc535ff4ce',
        'release|0be81adef007',
    ]

    data = signatures.get_for_urls_sgns(revs, sgns)
    data, affected, _ = signatures.prepare_bug_for_html(data)

    data = {'data': data, 'affected': affected}

    assert data == get_result('tests/data/crashstop/signatures_prepare.json', data)


def test_prepare_bug_for_html_empty():
    data, affected, extra = signatures.prepare_bug_for_html({})

    assert data == {}
    assert affected == {}
    assert extra is False

# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this file,
# You can obtain one at http://mozilla.org/MPL/2.0/.

from crashstop import buildhub, datacollector
import functools
import json
import os.path
import pytest
from unittest.mock import Mock, patch
from .common import dumpjson


class MyResponse:

    path = 'tests/data/buildhub/buildhub.json'

    def __init__(self, err):
        self.err = err

    @property
    def headers(self):
        return {} if not self.err else {'Backoff': ''}

    def json(self):
        if not self.err:
            with open(MyResponse.path, 'r') as In:
                return json.load(In)

        return {}

    @staticmethod
    def post(err, url, data={}):
        return MyResponse(err)


@pytest.fixture()
def create_buildhub_data():
    if not os.path.isfile(MyResponse.path):
        data = buildhub.get_raw()
        dumpjson(MyResponse.path, data)

    yield None


@patch('requests.post', new=functools.partial(MyResponse.post, True))
def test_make_request_fail():
    query = buildhub.get_query()
    x = buildhub.make_request(query, 0.01, 5, lambda x: x)
    assert x is None


@patch('requests.post', new=functools.partial(MyResponse.post, False))
def test_make_request(create_buildhub_data):
    d = buildhub.get_raw()
    assert d == MyResponse(False).json()


def test_fenix_crash_query_keeps_channel_when_shared_build_loses_its_version(monkeypatch):
    bid = '20261118000000'
    versions_by_channel = {'nightly': 'null', 'beta': '162.0b3'}
    crash_queries = []

    def supersearch(*, queries):
        for query in queries:
            if query.params['_aggs.build_id'] != 'version':
                crash_queries.append(query.params)
                continue

            version = versions_by_channel.get(query.params['release_channel'])
            builds = [] if version is None else [{
                'term': bid,
                'facets': {'version': [{'term': version, 'count': 250}]},
            }]
            query.handler({'facets': {'build_id': builds}}, query.handlerdata)
        return Mock()

    monkeypatch.setattr(
        datacollector.socorro, 'SuperSearch', Mock(side_effect=supersearch, URL='mock')
    )
    monkeypatch.setattr(buildhub, 'get_info_release_rc', lambda _: {})
    monkeypatch.setattr(datacollector, 'filter_buildids', lambda *_: None)

    versions = buildhub.get_info({'aggregations': {'products': {'buckets': []}}})
    assert 'nightly' not in versions['Fenix']
    buildhub.get_bid_as_date(versions)
    datacollector.get_sgns_data(
        ['beta'], {'Fenix': versions['Fenix']}, {}, ['test signature'], {}, ['Fenix'], []
    )

    assert len(crash_queries) == 1
    assert crash_queries[0]['build_id'] == [bid]
    assert crash_queries[0]['release_channel'] == ['beta', 'aurora']
    assert crash_queries[0]['version'] == '162.0b3'


@pytest.mark.integration
@patch('requests.post', new=functools.partial(MyResponse.post, False))
def test_extract(create_buildhub_data, get_result):
    data = buildhub.get_raw()
    data, buildids, buildids_per_prod = buildhub.extract(data)
    data = {'data': data, 'buildids': buildids, 'buildids_per_prod': buildids_per_prod}
    x = get_result('tests/data/buildhub/extract.json', data)

    assert x['data'] == data['data']
    assert x['buildids'] == data['buildids']
    assert x['buildids_per_prod'] == data['buildids_per_prod']


@pytest.mark.integration
@patch('requests.post', new=functools.partial(MyResponse.post, False))
def test_get_last_versions(create_buildhub_data, get_result):
    data = buildhub.get_raw()
    data, _, _ = buildhub.extract(data)
    buildhub.get_last_versions(data)
    x = get_result('tests/data/buildhub/last_versions.json', data)

    assert x == data


@pytest.mark.integration
@patch('requests.post', new=functools.partial(MyResponse.post, False))
def test_add_unicity(create_buildhub_data, get_result):
    data = buildhub.get_raw()
    data, buildids, buildids_per_prod = buildhub.extract(data)
    buildhub.add_unicity_info(data, buildids, buildids_per_prod)
    x = get_result('tests/data/buildhub/unicity.json', data)

    assert x == data


@pytest.mark.integration
@patch('requests.post', new=functools.partial(MyResponse.post, False))
@patch('crashstop.datacollector.filter_buildids', new=lambda x, c: x)
def test_get(create_buildhub_data, get_result):
    data = buildhub.get(bid_as_date=False)
    x = get_result('tests/data/buildhub/get.json', data)

    assert x == data

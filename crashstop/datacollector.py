# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this file,
# You can obtain one at http://mozilla.org/MPL/2.0/.

from collections import defaultdict
from datetime import datetime, timezone
from dateutil.relativedelta import relativedelta
import functools
import re
from threading import Lock
from libmozdata import hgmozilla, socorro, utils as lmdutils
from libmozdata.connection import Query
from . import config, utils
from .connections import close_connection
from .logger import logger

# Some crashes have a bogus version: e.g. "null" (sent by some CI emulators)
# or a suffixed version from a fork/custom build (e.g. "155.0.1-default").
FENIX_VERSION_PAT = re.compile(r'[0-9]+\.[0-9]+(\.[0-9]+)?([ab][0-9]+)?')


def get_fenix_version(chan, versions):
    """Get the most relevant version for a Fenix buildid.

       Args:
           chan (str): the release channel
           versions (list): the version facets [{'term': ..., 'count': ...}, ...]
       Returns:
           str: the most frequent valid version or None
    """
    versions = [v for v in versions if FENIX_VERSION_PAT.fullmatch(v['term'])]
    if not versions:
        return None
    relevant = max(versions, key=lambda x: x['count'])
    # Workaround to remove "noise" in release channel.
    # Anyway all this stuff will be removed once we have
    # build data on buildhub.
    if chan != 'release' or relevant['count'] >= 200:
        return relevant['term']
    return None


def get_fenix_buildids(channels):
    # We don't have build info for Fenix on buildhub
    # so we get them from crash-stats
    date = lmdutils.get_date_ymd('today') - relativedelta(months=3)
    min_bid = date.strftime('%Y%m%d000000')
    date = date.strftime('%Y-%m-%d')

    params = {
        'product': ['Fenix'],
        'date': '>=' + date,
        'build_id': '>=' + min_bid,
        '_aggs.build_id': 'version',
        '_results_number': 0,
        '_facets': 'release_channel',
        '_facets_size': 1000,
    }

    data = {}

    def handler(chan, json, data):
        if not json['facets']['build_id']:
            return

        info = {}
        for facets in json['facets']['build_id']:
            bid = facets['term']
            version = get_fenix_version(chan, facets['facets']['version'])
            if version:
                info[str(bid)] = version

        info = sorted(info.items())
        data[chan] = [list(x) for x in info]

    queries = []
    for chan in channels:
        params = params.copy()
        params['release_channel'] = chan
        hdler = functools.partial(handler, chan)
        queries.append(
            Query(
                socorro.SuperSearch.URL, params=params, handler=hdler, handlerdata=data
            )
        )

    ss = socorro.SuperSearch(queries=queries)
    try:
        ss.wait()
    finally:
        close_connection(ss)

    return data


def get_useful_bids(buildhub_bids, socorro_bids):
    """Get the useful nightly buildids.
       The strategy is the following:
         - keep the last builds (even if the volume is pretty low)
         - remove the builds with a low volume of crashes
           (they're erroneous or have been respined)
    """
    if not buildhub_bids:
        return None

    res = []
    N = len(buildhub_bids)
    n = -1

    # first we keep the last elements: it doesn't matter
    # if they have not enough crashes since at the beginning
    # a build has almost no crashes.
    for n in range(N - 1, -1, -1):
        x = buildhub_bids[n]
        res.append(x)
        # once we've a "true" build we can break...
        if x[0] in socorro_bids:
            break

    # ... and this time add only "true" builds.
    for i in range(n - 1, -1, -1):
        x = buildhub_bids[i]
        if x[0] in socorro_bids:
            res.append(x)

    return res[::-1]


def filter_by_crashes_num(channel, json, data):
    """Keep the builds with a volume of crashes gt a threshold.
    """
    if not json['facets']['product']:
        return
    for facets in json['facets']['product']:
        prod = facets['term']
        data_prod = data[prod]
        threshold = config.get_min_total(prod, channel)
        for facet in facets['facets']['build_id']:
            # keep only the builds where crashes # is gt threshold
            if facet['count'] >= threshold:
                bid = str(facet['term'])
                data_prod.add(bid)


def get_filter_query(fn_bids, fx_bids, channel):
    min_bid = fn_bids[0][0] if fn_bids else '30000101000000'
    min_bid = min(min_bid, fx_bids[0][0]) if fx_bids else min_bid
    date = max(
        utils.get_build_date(min_bid),
        lmdutils.get_date_ymd('today') - relativedelta(days=180),
    )
    date = date.strftime('%Y-%m-%d')
    if channel == 'beta':
        channel = ['beta', 'aurora']

    return {
        'product': ['Fenix', 'Firefox'],
        'date': '>=' + date,
        'build_id': '>=' + min_bid,
        'release_channel': channel,
        '_aggs.product': 'build_id',
        '_results_number': 0,
        '_facets': 'release_channel',
        '_facets_size': 1000,
    }


def filter_buildids_helper(fn_bids, fx_bids, channel):
    """Filter the builds to keep only the relevant ones.
    """
    data = {'Firefox': set(), 'Fenix': set()}
    params = get_filter_query(fn_bids, fx_bids, channel)
    ss = socorro.SuperSearch(
        params=params,
        handler=functools.partial(filter_by_crashes_num, channel),
        handlerdata=data,
    )
    try:
        ss.wait()
    finally:
        close_connection(ss)

    fn_bids = get_useful_bids(fn_bids, data['Fenix'])
    fx_bids = get_useful_bids(fx_bids, data['Firefox'])

    return fn_bids, fx_bids


def filter_buildids(buildids, channel):
    """Filter the builds to keep only the relevant ones.
    """
    fx_bids = buildids['Firefox'][channel]

    # None is to handle the case of esr channel
    fn_bids = buildids['Fenix'].get(channel, None)

    fn_bids, fx_bids = filter_buildids_helper(fn_bids, fx_bids, channel)

    if fn_bids:
        buildids['Fenix'][channel] = fn_bids
    if fx_bids:
        buildids['Firefox'][channel] = fx_bids


def get_data_for_stats(data, sgn):
    """Init a data structure to collect stats.
    """
    nums = data[sgn]
    if isinstance(nums, tuple):
        nums = nums[0]
        L = len(nums)
        raw = [0] * L
        installs = [0] * L
        startup = [0] * L

        data[sgn] = [raw, installs, startup, nums]

        return raw, installs, startup, nums

    return nums[0], nums[1], nums[2], nums[3]


def filter_signatures_data(limit, product, platforms, sgn, bids_chan, json, data):
    """Collect the stats from the json got from Socorro.
    """
    if not json['facets']['build_id']:
        return

    data_prod = data[product]
    platforms_prod = platforms[product]

    for facets in json['facets']['build_id']:
        rawbid = facets['term']
        bid = utils.get_build_date(rawbid)
        chan = bids_chan[bid]
        dpc = data_prod[chan]
        raw, installs, startup, index = get_data_for_stats(dpc, sgn)
        if bid in index:
            n = index[bid]
            raw[n] = facets['count']
            facets = facets['facets']
            N = len(facets['install_time'])
            installs[n] = (
                max(limit, facets['cardinality_install_time']['value'])
                if N == limit
                else N
            )
            startup[n] = utils.startup_crash_rate(facets['startup_crash'])
            utils.analyze_platforms(
                platforms_prod[chan][sgn], facets['platform_pretty_version']
            )


def get_sgns_data_queries(
    data, platforms, signatures, bids_chan, extra, search_date, product, lock,
    *, channel=None, version=None,
):
    """Build the Socorro queries that collect stats for a batch of build IDs."""
    limit = 80
    base_params = {
        'build_id': [utils.get_buildid(bid) for bid in bids_chan.keys()],
        'date': search_date,
        'product': product,
        '_aggs.build_id': [
            'install_time',
            '_cardinality.install_time',
            'startup_crash',
            'platform_pretty_version',
        ],
        '_results_number': 0,
        '_facets': 'signature',
        '_facets_size': limit,
    }

    if channel:
        requested = extra.get('release_channel') if product == 'Fenix' else None
        release_channels = utils.get_release_channel_filter(channel, requested)
        if not release_channels:
            return []
        base_params['release_channel'] = release_channels
    if version is not None:
        base_params['version'] = version

    utils.update_params(base_params, extra)

    def handler(signature, json, data):
        # Different batches can update the same signature and channel.
        with lock:
            filter_signatures_data(
                limit, product, platforms, signature, bids_chan, json, data
            )

    queries = []
    for signature in signatures:
        params = base_params.copy()
        params['signature'] = '=' + signature
        hdler = functools.partial(handler, signature)
        queries.append(
            Query(
                socorro.SuperSearch.URL, params=params, handler=hdler, handlerdata=data
            )
        )

    return queries


def get_sgns_data_structure(signatures, products, channels, allbids):
    """Get the base data structure to collect stats.
    """
    data = {}

    for prod in products:
        data[prod] = data_prod = {}
        allbids_prod = allbids[prod]
        for chan in channels:
            allbids_pc = allbids_prod[chan]
            # each signature is mapped with a list of buildids
            # if there is some data for this signature (cf socorro handler)
            # then the list will be replaced by a dict to receive the numbers
            data_prod[chan] = {sgn: (allbids_pc,) for sgn in signatures}

    return data


def get_unicity_stuff(versions):
    """Sort the buildids.
    """
    allbids = {}
    unique = {}
    leftovers = []
    min_buildid = lmdutils.get_date_ymd('today')

    for prod, i in versions.items():
        allbids[prod] = allbids_prod = {}
        unique[prod] = unique_prod = {}
        for chan, j in i.items():
            allbids_prod[chan] = allbids_pc = []
            for bid, version, u, u_prod in j:
                if bid < min_buildid:
                    min_buildid = bid
                allbids_pc.append(bid)
                if u or u_prod:
                    unique_prod[bid] = chan
                else:
                    fake_chan = chan
                    if 'rc' in version:
                        # release rc are delivered in beta channel
                        fake_chan = 'beta'
                    leftovers.append([bid, prod, chan, fake_chan])

    # bids are sorted (because of models.get_versions)
    # so map bids on their index
    for prod, i in allbids.items():
        for chan, j in i.items():
            i[chan] = {bid: k for k, bid in enumerate(j)}

    return min_buildid, allbids, unique, leftovers


def get_sgns_data(channels, versions, platforms, signatures, extra, products, towait):
    """Get the crash stats from Socorro for the given signatures.
    """
    min_buildid, allbids, unique, leftovers = get_unicity_stuff(versions)
    min_date = max(min_buildid, lmdutils.get_date_ymd('today') - relativedelta(months=6))
    search_date = socorro.SuperSearch.get_search_date(min_date)
    data = get_sgns_data_structure(signatures, products, channels, allbids)
    queries_by_product = defaultdict(list)
    lock = Lock()

    # Batch build IDs that are unique within each product.
    for prod, bids in unique.items():
        if prod == 'Fenix' or not bids:
            continue
        queries_by_product[prod].extend(
            get_sgns_data_queries(
                data, platforms, signatures, bids, extra, search_date, prod, lock
            )
        )

    # handle the leftovers: normally they should be pretty rare
    # we've them when they're not unique within the same product (e.g. a nightly and a beta have the same buildid)
    for bid, prod, chan, fake in leftovers:
        if prod == 'Fenix':
            continue
        queries_by_product[prod].extend(
            get_sgns_data_queries(
                data,
                platforms,
                signatures,
                {bid: chan},
                extra,
                search_date,
                prod,
                lock,
                channel=fake,
            )
        )

    # Use the same channel and version as each Fenix build's Socorro link.
    for chan, builds in versions.get('Fenix', {}).items():
        bids_by_version = defaultdict(dict)
        for bid, version, _, _ in builds:
            bids_by_version[version][bid] = chan
        for version, bids in bids_by_version.items():
            queries_by_product['Fenix'].extend(
                get_sgns_data_queries(
                    data, platforms, signatures, bids, extra, search_date, 'Fenix', lock,
                    channel=chan, version=version,
                )
            )

    for queries in queries_by_product.values():
        if queries:
            towait.append(socorro.SuperSearch(queries=queries))

    return data


# hg answers from origin every time (Fastly sends Cache-Control: no-cache for
# these) so it gets a budget of its own rather than the global one, which is
# sized for Socorro. json-automationrelevance is what we ask for rather than
# json-rev: the latter builds a diff and takes ~18s on an older revision,
# where this one answers the same pushdate in ~2s.
HG_TIMEOUT = 15


def get_pushdate(rev, json, data):
    """Get the pushdate of rev, if the patch has not been backed out.

       json-automationrelevance answers with the whole push, so the changeset
       we asked about has to be picked out of it. It leaves backedoutby out
       when there is no backout, where json-rev set it to '': both are falsy.
    """
    for changeset in json.get('changesets') or []:
        if not changeset.get('node', '').startswith(rev):
            continue

        if not changeset.get('backedoutby'):
            pushdate = changeset['pushdate'][0]
            data.append(
                lmdutils.as_utc(datetime.fromtimestamp(pushdate, timezone.utc))
            )
        return

    logger.warning('No changeset matching {}'.format(rev))


def get_pushdates(chan_rev):
    """Get the pushdates of the given channel/revision.
    """
    data = {}
    queries = []

    for chan, revs in chan_rev.items():
        if chan.startswith('esr'):
            if 'esr' not in data:
                data['esr'] = pd = []
            else:
                pd = data['esr']
        else:
            data[chan] = pd = []

        for rev in revs:
            url = '{}/json-automationrelevance/{}'.format(
                hgmozilla.Mercurial.get_repo_url(chan), rev
            )
            queries.append(Query(
                url,
                {'backouts': 1},
                functools.partial(get_pushdate, rev),
                pd
            ))

    if queries:
        return hgmozilla.Revision(queries=queries, timeout=HG_TIMEOUT), data
    return None, data

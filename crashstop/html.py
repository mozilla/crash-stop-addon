# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this file,
# You can obtain one at http://mozilla.org/MPL/2.0/.

from flask import request, render_template
import json
from . import cache, config


def sumup():
    # cache.clear()
    sgns = request.args.getlist('s')
    hgurls = request.args.getlist('h')
    addon_version = request.args.get('v', '')
    extra = dict(request.args)
    release_channels = request.args.getlist('release_channel')
    if len(release_channels) > 1:
        extra['release_channel'] = release_channels
    for x in 'shv':
        if x in extra:
            del extra[x]

    if addon_version and addon_version < '0.4.0':
        return render_template('useless.html', addon_version=addon_version)

    data, affected, has_extra = cache.get_sumup(hgurls, sgns, extra)

    return render_template(
        'sumup.html',
        data=data,
        affected=affected,
        has_extra=has_extra,
        products=config.get_products(),
        addon_version=addon_version,
        enumerate=enumerate,
        zip=zip,
        jsonify=json.dumps,
    )

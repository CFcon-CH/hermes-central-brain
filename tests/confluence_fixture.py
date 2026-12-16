import json
from central_brain.transport import ConnectionNeedsAttention, ConnectorError, ServiceBinding

SITE = 'https://example.atlassian.net'


def reply(data, *, alias='example'):
    return json.dumps({'account': alias, 'response': {'successful': True, 'data': data}})


def user(account='account-1', site=SITE):
    return reply({'type': 'known', 'accountId': account, '_links': {'base': site + '/wiki'}})


class FixtureReader:
    """In-memory operation fixture for adapter/algorithm tests, not a host transport."""

    def __init__(self, dispatch, *, alias=None):
        self.dispatch = dispatch
        self.alias = alias

    def read(self, operation, args, *, site=None):
        try:
            data = json.loads(self.dispatch('fixture__' + operation, args | {'connector_alias': self.alias},
                                            'fixture'))['response']['data']
        except (KeyError, ValueError, TypeError):
            raise ConnectorError('read_unavailable') from None
        if site is not None and data['_links']['base'].removesuffix('/wiki') != site:
            raise ConnectionNeedsAttention('connection_site_mismatch')
        return data

    def identity(self):
        data = self.read('GET_CURRENT_USER', {})
        return ServiceBinding('codex', data['accountId'], data['_links']['base'].removesuffix('/wiki'), 'fixture-cloud')

"""Map synthetic REST traffic to the existing in-memory Confluence state fixtures."""
import json
from urllib.parse import parse_qsl, urlsplit


def service_fixture(dispatch, scopes, wire_error, *, alias='fixture', account='publisher'):
    def send(method, url, *, headers, body, deadline):
        parsed = urlsplit(url)
        path = parsed.path
        if path.endswith('/oauth/token'):
            assert method == 'POST' and 'Authorization' not in headers
            grant = {'access_token': 'fixture', 'expires_in': 900, 'token_type': 'Bearer'}
            return grant if scopes is None else grant | {'scope': ' '.join(scopes)}
        if path.endswith('/_edge/tenant_info'):
            assert method == 'GET' and 'Authorization' not in headers
            return {'cloudId': 'fixture-cloud'}
        assert parsed.hostname == 'api.atlassian.com' and headers['Authorization'] == 'Bearer fixture'
        parts = path.split('/')
        params = dict(parse_qsl(parsed.query)) | {'connector_alias': alias}
        if method == 'POST' and parts[-1] == 'pages':
            payload = json.loads(body)
            op, params = 'CREATE_PAGE', params | payload | {'body': {'storage': payload['body']}}
        elif method == 'PUT':
            op, params = 'UPDATE_PAGE', params | json.loads(body)
        elif method == 'POST':
            op, params = 'ADD_CONTENT_LABEL', params | {'id': parts[-2], 'labels': json.loads(body)}
        elif parts[-1] == 'labels':
            op, params = 'GET_LABELS_FOR_PAGE', params | {'id': parts[-2]}
        elif parts[-1] in ('current', 'spaces', 'search'):
            op = {'current': 'GET_CURRENT_USER', 'spaces': 'GET_SPACES', 'search': 'CQL_SEARCH'}[parts[-1]]
        else:
            op = {'pages': 'GET_PAGE_BY_ID', 'spaces': 'GET_SPACE_BY_ID'}[parts[-2]]
            params['id'] = parts[-1]
        if 'version' in params:
            params['version'] = int(params['version']) if isinstance(params['version'], str) else params['version']
        try:
            wrapped = json.loads(dispatch('fixture__' + op, params, 'fixture'))
            result = wrapped['response']['data']
        except (ValueError, KeyError):
            raise wire_error(500) from None
        if op == 'GET_PAGE_BY_ID':
            result = {'authorId': account, 'version': {'number': 1}} | result
            result = result | {'version': {'authorId': account} | result['version']}
        return result

    return send

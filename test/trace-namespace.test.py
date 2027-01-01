#!/usr/bin/env python3
"""Synthetic SDK, real loopback HTTP and export namespace regressions."""
import contextlib
import http.client
import importlib.util
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from urllib.error import HTTPError
from unittest.mock import patch
from urllib.parse import quote, urlencode

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from core import query  # noqa: E402
from core.storage.indexer import Indexer  # noqa: E402
from core.storage.sqlite_store import TraceStore  # noqa: E402
from server.main import Handler, make_server  # noqa: E402

spec = importlib.util.spec_from_file_location('namespace_export', ROOT / 'scripts/export-span.py')
assert spec is not None and spec.loader is not None
export = importlib.util.module_from_spec(spec)
spec.loader.exec_module(export)
TS = '2026-11-12T00:00:00Z'
END = '2026-11-12T00:00:10Z'

class ClosingHandler(Handler):
    def finish(self):
        try:
            super().finish()
        finally:
            self.state.store.close()

class NamespaceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=os.environ.get('TMPDIR'))
        self.directory = Path(self.temp.name)
        self.store = TraceStore(self.directory / 'test.db')
        self.server = make_server(self.store, Indexer(self.store, []), host='127.0.0.1', port=0, token='synthetic-token')
        self.server.RequestHandlerClass = ClosingHandler
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.server.shutdown()
        self.thread.join(5)
        self.server.server_close()
        self.store.close()
        self.temp.cleanup()

    def insert(self, table, **values):
        conn = self.store._conn()
        conn.execute(f"INSERT INTO {table} ({','.join(values)}) VALUES ({','.join('?' for _ in values)})", tuple(values.values()))
        conn.commit()

    def span(self, agent='a', session='same', trace='a', span='own', **kw):
        values = dict(adapter_id=agent, session_id=session, trace_id=trace, span_id=span,
                      kind='llm', name=span, status='ok', start_ts=TS, end_ts=END,
                      ended=1, synthetic=0, input_tokens=3, input_json=json.dumps(agent + '-payload'))
        values.update(kw)
        self.insert('spans', **values)

    def event(self, agent, session, name, trace='a', resource=None):
        payload = dict(type='event', event_id=name, ts=TS, adapter_id=agent,
                       session_id=session, trace_id=trace, event={'name': name}, resource=resource)
        self.insert('events', event_id=name, type='event', ts=TS, adapter_id=agent,
                    session_id=session, trace_id=trace, payload=json.dumps(payload))

    def get(self, path):
        conn = http.client.HTTPConnection('127.0.0.1', self.server.server_port, timeout=5)
        try:
            conn.request('GET', path, headers={'Authorization': 'Bearer synthetic-token'})
            response = conn.getresponse()
            return response.status, json.loads(response.read())
        finally:
            conn.close()

    def test_ambiguous_trace_and_foreign_span_fail_closed(self):
        self.span()
        self.span(agent='b', span='foreign', input_tokens=900)
        for path in ['/api/traces/a', '/api/traces/a?summary=1', '/api/traces/a/spans/foreign']:
            self.assertEqual(self.get(path)[0], 409)
        for fn, args in [(query.get_trace, ('a',)), (query.get_span, ('a', 'foreign'))]:
            with self.assertRaises(query.AmbiguousTraceError):
                fn(self.store, *args)
            for agent, session in [('missing', 'same'), ('a', 'missing'), ('', 'same')]:
                self.assertIsNone(fn(self.store, *args, agent=agent, session=session))
        self.assertEqual(self.get('/api/traces/a/spans/foreign?agent=a&session=same')[0], 404)
        self.assertEqual(self.get('/api/traces/a?agent=a&session=missing')[0], 404)
        for summary in (False, True):
            data = query.get_trace(self.store, 'a', agent='a', session='same', summary=summary)
            assert data is not None
            self.assertEqual((data['adapter_id'], data['session_id']), ('a', 'same'))
            self.assertEqual([s['span_id'] for s in data['spans']], ['own'])
            status, http = self.get('/api/traces/a?' + urlencode(dict(agent='a', session='same', summary=int(summary))))
            self.assertEqual(status, 200)
            self.assertEqual(http, data)
        self.span(session='other', span='other')
        self.assertEqual(self.get('/api/traces/a?agent=a')[0], 409)
        self.assertEqual(self.get('/api/traces/a?agent=a&session=other')[1]['spans'][0]['span_id'], 'other')

    def test_sessionless_selector_is_distinct_from_absent_and_empty_session(self):
        self.span(session=None, span='own')
        self.span(session='', span='own', input_tokens=300)
        self.span(agent='b', session=None, span='own', input_tokens=900)
        status, data = self.get('/api/traces')
        self.assertEqual(status, 200)
        self.assertEqual({(t['adapter_id'], t['session_id']) for t in data['traces']},
                         {('a', None), ('a', ''), ('b', None)})
        path = '/api/traces/a'
        self.assertEqual(self.get(path + '?agent=a')[0], 409)
        for suffix in ('', '&summary=1'):
            status, trace = self.get(path + '?agent=a&sessionless=1' + suffix)
            self.assertEqual(status, 200)
            self.assertEqual((trace['adapter_id'], trace['session_id']), ('a', None))
            self.assertEqual(trace['spans'][0]['tokens']['input'], 3)
        for selectors, session, tokens in [('sessionless=1', None, 3), ('session=', '', 300)]:
            status, span = self.get(path + '/spans/own?agent=a&' + selectors)
            self.assertEqual(status, 200)
            self.assertEqual((span['session_id'], span['tokens']['input']), (session, tokens))
        self.assertEqual(self.get(path + '?sessionless=1')[0], 409)
        self.assertEqual(self.get(path + '?agent=a&sessionless=1&session=')[0], 404)

    def test_trace_details_order_spans_by_instant(self):
        times = [
            ('untimed', None, None),
            ('later', '2026-11-12T00:00:00.0002Z', None),
            ('first', '2026-11-12T01:00:00.0001+01:00', '2026-11-12T00:00:01.000Z'),
            ('tied', '2026-11-12T00:00:00.000100Z', None),
            ('end-only', None, '2026-11-11T23:00:00.000150-01:00'),
        ]
        for span_id, start, end in times:
            self.span(session=None, span=span_id, start_ts=start, end_ts=end)
        for mode in ('summary=0', 'summary=1'):
            with self.subTest(mode=mode):
                status, trace = self.get('/api/traces/a?sessionless=1&' + mode)
                self.assertEqual(status, 200)
                spans = trace['spans']
                self.assertEqual([s['span_id'] for s in spans],
                                 ['first', 'tied', 'end-only', 'later', 'untimed'])
                self.assertEqual({s['span_id']: (s['start'], s['end']) for s in spans},
                                 {sid: (start, end) for sid, start, end in times})

    def test_trace_adapter_choices_are_independent_of_filters_and_page(self):
        self.span(agent='b')
        self.span(agent='a', span='first')
        self.span(agent='a', span='second')
        for filters, total, page_size in (
            ('limit=1', 2, 1),
            ('agent=a&status=ok', 1, 1),
            ('agent=a&status=error', 0, 0),
            ('offset=20', 2, 0),
            ('since=2026-11-13', 0, 0),
        ):
            with self.subTest(filters=filters):
                code, data = self.get('/api/traces?include_adapters=1&' + filters)
                self.assertEqual(code, 200)
                self.assertEqual(data['total'], total)
                self.assertEqual(len(data['traces']), page_size)
                self.assertEqual(data['available_adapters'], ['a', 'b'])
        code, data = self.get('/api/traces')
        self.assertEqual(code, 200)
        self.assertNotIn('available_adapters', data)

    def test_trace_status_counts_only_observed_spans_in_list_and_detail(self):
        cases = (
            ('closed', 'ok', 1, 'ok', 0),
            ('open', 'running', 0, 'incomplete', 1),
            ('failed', 'error', 1, 'error', 0),
        )
        for trace_id, status, ended, _, _ in cases:
            self.span(trace=trace_id, span=trace_id, kind='task', synthetic=1,
                      status='running', ended=0, end_ts=None)
            self.span(trace=trace_id, parent_span_id=trace_id, status=status,
                      ended=ended, end_ts=END if ended else None)
        self.store.refresh_projections()
        code, listing = self.get('/api/traces')
        self.assertEqual(code, 200)
        listed = {trace['trace_id']: (trace['status'], trace['unclosed'])
                  for trace in listing['traces']}
        self.assertEqual(listed, {trace_id: (expected, unclosed)
                                  for trace_id, _, _, expected, unclosed in cases})
        for trace_id, _, _, expected, _ in cases:
            with self.subTest(trace=trace_id):
                code, detail = self.get('/api/traces/' + trace_id)
                self.assertEqual(code, 200)
                self.assertEqual(detail['status'], expected)
                root = next(span for span in detail['spans'] if span['span_id'] == trace_id)
                self.assertTrue(root['synthetic'])
                self.assertFalse(root['ended'])

    def test_metadata_payload_workspace_duration_scoping(self):
        self.span()
        self.span(agent='b', span='foreign')
        self.span(agent='b', trace='different', span='nested', start_ts='2026-11-12T00:00:05Z')
        self.span(session='other', trace='different2', span='other', start_ts='2026-11-12T00:00:05Z')
        self.event('b', 'same', 'foreign-event', resource={'git': {'root': 'foreign'}})
        self.event('a', 'other', 'other-event', resource={'git': {'root': 'other'}})
        self.event('a', 'same', 'own-event', resource={'git': {'root': 'own'}})
        data = query.get_trace(self.store, 'a', agent='a', session='same')
        assert data is not None
        self.assertEqual(data['workspace'], {'git': {'root': 'own'}})
        self.assertEqual([e['name'] for e in data['events']], ['own-event'])
        self.assertEqual(data['tokens']['input'], 3)
        self.assertFalse(data['spans'][0]['duration_suspect'])
        span = query.get_span(self.store, 'a', 'own', agent='a', session='same')
        assert span is not None
        self.assertEqual(span['input'], 'a-payload')
        self.assertFalse(span['duration_suspect'])

    def test_trace_workspace_preserves_empty_session_namespace(self):
        ts = '2026-11-12T00:00:00.000Z'
        base = dict(v=2, ts=ts, observed_at=ts)
        for suffix, session in (('empty', ''), ('absent', None)):
            self.assertTrue(self.store.ingest(dict(
                base, type='span_start', event_id='start-' + suffix, adapter_id='a',
                session_id=session, trace_id='a', span_id='own', span={'kind': 'llm', 'name': 'own'},
            )))
        workspace = {'cwd': '/synthetic/checkout', 'git': {'root': '/synthetic/checkout'}}
        for suffix, adapter, session, resource in (
            ('foreign-adapter', 'b', '', {'git': {'root': '/synthetic/foreign-adapter'}}),
            ('foreign-session', 'a', 'other', {'git': {'root': '/synthetic/foreign-session'}}),
            ('sessionless', 'a', None, {'git': {'root': '/synthetic/sessionless'}}),
            ('own', 'a', '', workspace),
        ):
            self.assertTrue(self.store.ingest(dict(
                base, type='event', event_id='session-start-' + suffix, adapter_id=adapter,
                session_id=session, trace_id=None, event={'name': 'session_start'}, resource=resource,
            )))
        for selector, session, expected in (('session=', '', workspace), ('sessionless=1', None, None)):
            with self.subTest(selector=selector):
                status, trace = self.get('/api/traces/a?agent=a&' + selector)
                self.assertEqual(status, 200)
                self.assertEqual(trace['session_id'], session)
                self.assertEqual(trace['events'], [])
                self.assertEqual(trace['workspace'], expected)

    def test_resume_gap_flags_compare_actual_instants_in_trace_and_span_views(self):
        for span, begin, finish in (
            ('inside', '2026-11-12T08:00:00.1+08:00', '2026-11-12T00:00:02Z'),
            ('boundary', '2026-11-12T00:00:02Z', '2026-11-12T00:00:04Z'),
            ('non-first', '2026-11-12T00:00:04Z', '2026-11-12T00:00:06Z'),
        ):
            self.span(span=span, start_ts=begin, end_ts=finish)
        for trace, span, start in (
            ('resume', 'first', '2026-11-12T00:00:01Z'),
            ('adjacent', 'first', '2026-11-12T01:00:04+01:00'),
            ('earlier', 'first', '2026-11-12T08:00:00.1+08:00'),
            ('earlier', 'second', '2026-11-12T00:00:05Z'),
        ):
            self.span(trace=trace, span=span, start_ts=start, end_ts=None, ended=0)
        code, trace = self.get('/api/traces/a')
        self.assertEqual(code, 200)
        for span in trace['spans']:
            with self.subTest(span=span['span_id']):
                expected = span['span_id'] == 'inside'
                code, detail = self.get('/api/traces/a/spans/' + span['span_id'])
                self.assertEqual(code, 200)
                self.assertEqual((span['duration_suspect'], detail['duration_suspect']),
                                 (expected, expected))
        self.assertEqual({span['span_id'] for span in trace['spans']},
                         {'inside', 'boundary', 'non-first'})

    def test_resume_gap_flags_distinguish_empty_and_missing_session(self):
        for session, selector, expected in (('', 'session=', True),
                                            (None, 'sessionless=1', False)):
            self.span(session=session)
            self.span(session=session, trace='next', start_ts='2026-11-12T00:00:05Z')
            with self.subTest(session=session):
                code, trace = self.get('/api/traces/a?agent=a&' + selector)
                self.assertEqual(code, 200)
                code, span = self.get('/api/traces/a/spans/own?agent=a&' + selector)
                self.assertEqual(code, 200)
                self.assertEqual((trace['spans'][0]['duration_suspect'], span['duration_suspect']),
                                 (expected, expected))

    def test_literal_once_decode_unique_legacy_and_export(self):
        trace, span, agent, session = '雪/spans/%2F', 'p/%2F', '适配器/%2F+', 'same/%2F+'
        self.span(agent=agent, session=session, trace=trace, span=span)
        route = '/api/traces/' + quote(trace, safe='')
        selectors = urlencode(dict(agent=agent, session=session))
        for suffix in ('?summary=1&' + selectors, '?' + selectors):
            self.assertEqual(self.get(route + suffix)[1]['adapter_id'], agent)
        path = route + '/spans/' + quote(span, safe='')
        self.assertEqual(self.get(path + '?' + selectors)[1]['session_id'], session)
        self.assertEqual(self.get(path)[0], 200)
        (self.directory / 'server.token').write_text('synthetic-token')
        with patch.dict(os.environ, {'AGENTTRACE_PLATFORM_DIR': str(self.directory)}):
            for scoped in (False, True):
                output = self.directory / ('scoped.json' if scoped else 'legacy.json')
                args = ['--trace', trace, '--span', span, '--port', str(self.server.server_port), '--output', str(output)]
                if scoped:
                    args += ['--agent', agent, '--session', session]
                with contextlib.redirect_stdout(io.StringIO()):
                    self.assertEqual(export.main(args), 0)
                self.assertEqual(json.loads(output.read_text())['adapter_id'], agent)
                self.assertEqual(output.stat().st_mode & 0o777, 0o600)
            self.span(agent='foreign', session=session, trace=trace, span='foreign')
            with self.assertRaises(HTTPError) as raised:
                export.fetch_span(trace, span, self.server.server_port)
            self.assertEqual(raised.exception.code, 409)
            raised.exception.close()
            self.assertEqual(export.fetch_span(trace, span, self.server.server_port, agent=agent, session=session)['span_id'], span)

    def test_export_rejects_context_and_id_mismatch(self):
        (self.directory / 'server.token').write_text('synthetic-token')
        base = dict(trace_id='a', span_id='own', adapter_id='a', session_id='same')
        for field in ('trace_id', 'span_id', 'adapter_id', 'session_id'):
            class Response(io.StringIO):
                status = 200
            response = Response(json.dumps({**base, field: 'foreign'}))
            with patch.dict(os.environ, {'AGENTTRACE_PLATFORM_DIR': str(self.directory)}), patch.object(export.urllib.request.OpenerDirector, 'open', return_value=response):
                with self.assertRaises(ValueError):
                    export.fetch_span('a', 'own', self.server.server_port, agent='a', session='same')

if __name__ == '__main__':
    unittest.main()

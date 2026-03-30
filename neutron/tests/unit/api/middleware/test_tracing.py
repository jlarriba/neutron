# Copyright 2024 OpenStack Foundation
# All Rights Reserved.
#
#    Licensed under the Apache License, Version 2.0 (the "License"); you may
#    not use this file except in compliance with the License. You may obtain
#    a copy of the License at
#
#         http://www.apache.org/licenses/LICENSE-2.0
#
#    Unless required by applicable law or agreed to in writing, software
#    distributed under the License is distributed on an "AS IS" BASIS, WITHOUT
#    WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied. See the
#    License for the specific language governing permissions and limitations
#    under the License.

from unittest import mock

from oslo_config import cfg
import webob

from neutron.common import tracing
from neutron.tests import base

CONF = cfg.CONF


def _simple_app(environ, start_response):
    """A minimal WSGI app that returns 200 OK."""
    start_response('200 OK', [('Content-Type', 'text/plain')])
    return [b'OK']


def _error_app(environ, start_response):
    """A minimal WSGI app that returns 500 Internal Server Error."""
    start_response('500 Internal Server Error',
                   [('Content-Type', 'text/plain')])
    return [b'Error']


def _make_middleware(app=None, enabled=False):
    """Create a TracingMiddleware with a stub application."""
    tracing.register_opts(CONF)
    CONF.set_override('enabled', enabled, group='tracing')

    from neutron.api.middleware import tracing as tracing_mw

    if app is None:
        app = _simple_app
    middleware = tracing_mw.TracingMiddleware(app)
    return middleware


class TestTracingMiddlewareDisabled(base.BaseTestCase):
    def setUp(self):
        super(TestTracingMiddlewareDisabled, self).setUp()
        self.middleware = _make_middleware(enabled=False)

    def test_tracing_not_enabled(self):
        self.assertFalse(self.middleware._tracing_enabled)

    def test_call_passthrough(self):
        req = webob.Request.blank('/v2.0/networks')
        resp = req.get_response(self.middleware)
        self.assertEqual(200, resp.status_int)
        self.assertEqual(b'OK', resp.body)

    def test_factory_returns_filter(self):
        from neutron.api.middleware import tracing as tracing_mw
        filter_func = tracing_mw.TracingMiddleware.factory({})
        app = _simple_app
        middleware = filter_func(app)
        self.assertIsInstance(middleware, tracing_mw.TracingMiddleware)


class TestTracingMiddlewareEnabled(base.BaseTestCase):
    def setUp(self):
        super(TestTracingMiddlewareEnabled, self).setUp()
        tracing.register_opts(CONF)
        CONF.set_override('enabled', True, group='tracing')

        # Mock the OTEL imports and tracer
        self.mock_tracer = mock.MagicMock()
        self.mock_span = mock.MagicMock()
        self.mock_tracer.start_span.return_value = self.mock_span
        self.mock_propagator = mock.MagicMock()
        self.mock_propagator.extract.return_value = mock.MagicMock()
        self.mock_propagator.inject.return_value = None

        patcher_trace = mock.patch(
            'opentelemetry.trace.get_tracer',
            return_value=self.mock_tracer)
        patcher_propagator = mock.patch(
            'opentelemetry.propagate.get_global_textmap',
            return_value=self.mock_propagator)
        patcher_trace.start()
        patcher_propagator.start()
        self.addCleanup(patcher_trace.stop)
        self.addCleanup(patcher_propagator.stop)

        from neutron.api.middleware import tracing as tracing_mw
        self.middleware = tracing_mw.TracingMiddleware(_simple_app)

    def test_tracing_enabled(self):
        self.assertTrue(self.middleware._tracing_enabled)

    @mock.patch('opentelemetry.context.detach')
    @mock.patch('opentelemetry.context.attach')
    @mock.patch('opentelemetry.trace.set_span_in_context')
    def test_call_creates_span(self, mock_set_span, mock_attach,
                               mock_detach):
        mock_attach.return_value = mock.MagicMock()
        mock_set_span.return_value = mock.MagicMock()

        req = webob.Request.blank('/v2.0/networks')
        req.method = 'GET'
        resp = req.get_response(self.middleware)

        self.assertEqual(200, resp.status_int)
        self.mock_tracer.start_span.assert_called_once()
        call_args = self.mock_tracer.start_span.call_args
        self.assertEqual('HTTP GET /v2.0/networks', call_args[0][0])
        self.mock_span.end.assert_called_once()

    @mock.patch('opentelemetry.context.detach')
    @mock.patch('opentelemetry.context.attach')
    @mock.patch('opentelemetry.trace.set_span_in_context')
    def test_call_sets_http_attributes(self, mock_set_span, mock_attach,
                                       mock_detach):
        mock_attach.return_value = mock.MagicMock()
        mock_set_span.return_value = mock.MagicMock()

        req = webob.Request.blank('/v2.0/networks')
        req.method = 'POST'
        req.user_agent = 'python-neutronclient'
        req.get_response(self.middleware)

        # Verify span attributes were set
        calls = self.mock_span.set_attribute.call_args_list
        attrs = {c[0][0]: c[0][1] for c in calls}
        self.assertEqual('POST', attrs['http.method'])
        self.assertIn('http.url', attrs)
        self.assertEqual('/v2.0/networks', attrs['http.route'])
        self.assertEqual('python-neutronclient', attrs['http.user_agent'])

    @mock.patch('opentelemetry.context.detach')
    @mock.patch('opentelemetry.context.attach')
    @mock.patch('opentelemetry.trace.set_span_in_context')
    def test_call_sets_openstack_attributes(self, mock_set_span, mock_attach,
                                            mock_detach):
        mock_attach.return_value = mock.MagicMock()
        mock_set_span.return_value = mock.MagicMock()

        req = webob.Request.blank('/v2.0/networks')
        req.headers['X-Openstack-Request-ID'] = 'req-abc-123'
        req.headers['X-Project-Id'] = 'project-456'
        req.headers['X-User-Id'] = 'user-789'
        req.get_response(self.middleware)

        calls = self.mock_span.set_attribute.call_args_list
        attrs = {c[0][0]: c[0][1] for c in calls}
        self.assertEqual('req-abc-123', attrs['openstack.request_id'])
        self.assertEqual('project-456', attrs['openstack.project_id'])
        self.assertEqual('user-789', attrs['openstack.user_id'])

    @mock.patch('opentelemetry.context.detach')
    @mock.patch('opentelemetry.context.attach')
    @mock.patch('opentelemetry.trace.set_span_in_context')
    def test_call_extracts_traceparent(self, mock_set_span, mock_attach,
                                       mock_detach):
        mock_attach.return_value = mock.MagicMock()
        mock_set_span.return_value = mock.MagicMock()

        req = webob.Request.blank('/v2.0/networks')
        traceparent = (
            '00-0af7651916cd43dd8448eb211c80319c-b7ad6b7169203331-01'
        )
        req.headers['traceparent'] = traceparent
        req.get_response(self.middleware)

        # Verify propagator.extract was called with the traceparent
        extract_call = self.mock_propagator.extract.call_args
        carrier = extract_call[1]['carrier']
        self.assertEqual(traceparent, carrier['traceparent'])

    @mock.patch('opentelemetry.context.detach')
    @mock.patch('opentelemetry.context.attach')
    @mock.patch('opentelemetry.trace.set_span_in_context')
    def test_call_sets_status_code(self, mock_set_span, mock_attach,
                                   mock_detach):
        mock_attach.return_value = mock.MagicMock()
        mock_set_span.return_value = mock.MagicMock()

        req = webob.Request.blank('/v2.0/networks')
        resp = req.get_response(self.middleware)

        self.mock_span.set_attribute.assert_any_call(
            'http.status_code', 200)
        self.mock_span.end.assert_called_once()
        self.assertEqual(200, resp.status_int)

    @mock.patch('opentelemetry.context.detach')
    @mock.patch('opentelemetry.context.attach')
    @mock.patch('opentelemetry.trace.set_span_in_context')
    def test_call_error_status(self, mock_set_span, mock_attach,
                               mock_detach):
        from opentelemetry.trace import StatusCode

        mock_attach.return_value = mock.MagicMock()
        mock_set_span.return_value = mock.MagicMock()

        # Use error app
        from neutron.api.middleware import tracing as tracing_mw
        middleware = tracing_mw.TracingMiddleware(_error_app)

        req = webob.Request.blank('/v2.0/networks')
        req.get_response(middleware)

        self.mock_span.set_status.assert_called_once_with(
            StatusCode.ERROR, 'HTTP 500')

    @mock.patch('opentelemetry.context.detach')
    @mock.patch('opentelemetry.context.attach')
    @mock.patch('opentelemetry.trace.set_span_in_context')
    def test_call_no_error_for_4xx(self, mock_set_span, mock_attach,
                                    mock_detach):
        mock_attach.return_value = mock.MagicMock()
        mock_set_span.return_value = mock.MagicMock()

        def _not_found_app(environ, start_response):
            start_response('404 Not Found',
                           [('Content-Type', 'text/plain')])
            return [b'Not Found']

        from neutron.api.middleware import tracing as tracing_mw
        middleware = tracing_mw.TracingMiddleware(_not_found_app)

        req = webob.Request.blank('/v2.0/networks')
        req.get_response(middleware)

        self.mock_span.set_status.assert_not_called()

    @mock.patch('opentelemetry.context.detach')
    @mock.patch('opentelemetry.context.attach')
    @mock.patch('opentelemetry.trace.set_span_in_context')
    def test_call_injects_traceparent(self, mock_set_span, mock_attach,
                                      mock_detach):
        mock_attach.return_value = mock.MagicMock()
        mock_set_span.return_value = mock.MagicMock()

        def inject_side_effect(carrier):
            carrier['traceparent'] = '00-trace-span-01'

        self.mock_propagator.inject.side_effect = inject_side_effect

        req = webob.Request.blank('/v2.0/networks')
        resp = req.get_response(self.middleware)

        self.assertEqual('00-trace-span-01',
                         resp.headers.get('traceparent'))

    @mock.patch('opentelemetry.context.detach')
    @mock.patch('opentelemetry.context.attach')
    @mock.patch('opentelemetry.trace.set_span_in_context')
    def test_span_always_ends(self, mock_set_span, mock_attach,
                              mock_detach):
        """Verify span.end() is called even when the app succeeds."""
        mock_attach.return_value = mock.MagicMock()
        mock_set_span.return_value = mock.MagicMock()

        req = webob.Request.blank('/v2.0/networks')
        req.get_response(self.middleware)

        self.mock_span.end.assert_called_once()
        mock_detach.assert_called_once()

"""Tests for host night-alert push notifications (Web Push)."""
import base64
import json
import os
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

os.environ['PYTEST_RUNNING'] = '1'
sys.path.insert(0, os.path.abspath(os.path.dirname(__file__)))
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..')))

import pytest
import mafia
from mafia import app, rooms
from test_session_and_live import setup_game, join  # noqa: E402


@pytest.fixture(autouse=True)
def clean():
    app.config['TESTING'] = True
    rooms.clear()
    yield
    rooms.clear()


def b64u(b):
    return base64.urlsafe_b64encode(b).decode().rstrip('=')


def unb64u(s):
    return base64.urlsafe_b64decode(s + '=' * (-len(s) % 4))


def fake_sub(endpoint='https://web.push.apple.com/abc'):
    return {'endpoint': endpoint, 'keys': {'p256dh': b64u(b'\x04' + b'k' * 64), 'auth': b64u(b'a' * 16)}}


class Sent(list):
    """Captured pushes. The server sends on a background thread (while holding the room
    lock), so tests call flush() to wait for those threads before asserting."""
    threads = None

    def flush(self):
        while self.threads:
            self.threads.pop(0).join(5)
        return self


@pytest.fixture
def sent(monkeypatch):
    calls = Sent()
    calls.threads = []
    real_thread = threading.Thread

    def make_thread(target, daemon=None):
        t = real_thread(target=target, daemon=True)
        calls.threads.append(t)
        return t

    monkeypatch.setattr(mafia.threading, 'Thread', make_thread)
    monkeypatch.setattr(mafia, 'webpush', lambda **kw: calls.append(kw))
    return calls


def test_key_endpoint_returns_stable_p256_public_key():
    d = app.test_client().get('/api/push/key').get_json()
    assert d['enabled'] is True
    raw = unb64u(d['publicKey'])
    assert len(raw) == 65 and raw[0] == 4
    assert app.test_client().get('/api/push/key').get_json()['publicKey'] == d['publicKey']


def test_service_worker_is_served_from_root():
    rv = app.test_client().get('/sw.js')
    assert rv.status_code == 200
    assert 'javascript' in rv.headers['Content-Type']
    assert b"addEventListener('push'" in rv.data


def test_only_host_can_subscribe():
    host, cl = setup_game({'M': 'Mafia', 'D': 'Doctor', 'V': 'Villager'})
    rv = cl['M'].post('/api/rooms/r1/push-subscribe', json={'subscription': fake_sub()})
    assert rv.status_code == 403
    rv = host.post('/api/rooms/r1/push-subscribe', json={'subscription': {'endpoint': 'http://evil/x'}})
    assert rv.status_code == 400
    rev = rooms['r1']['rev']
    rv = host.post('/api/rooms/r1/push-subscribe', json={'subscription': fake_sub()})
    assert rv.get_json() == {'success': True, 'devices': 1}
    assert rooms['r1']['rev'] == rev  # subscribing does not make every phone refetch
    # same device again -> still one; unsubscribe removes it
    host.post('/api/rooms/r1/push-subscribe', json={'subscription': fake_sub()})
    assert len(rooms['r1']['push_subs']) == 1
    host.post('/api/rooms/r1/push-subscribe', json={'subscription': fake_sub(), 'unsubscribe': True})
    assert rooms['r1']['push_subs'] == {}


def test_night_actions_push_to_host_only(sent):
    host, cl = setup_game({'M': 'Mafia', 'D': 'Doctor', 'C': 'Cop', 'V': 'Villager'})
    host.post('/api/rooms/r1/push-subscribe', json={'subscription': fake_sub()})
    host.post('/api/rooms/r1/start-game')

    cl['M'].post('/api/rooms/r1/action', data={'action_type': 'mafia_final', 'target': 'V'})
    assert len(sent.flush()) == 1
    p = json.loads(sent[0]['data'])
    assert p['title'] == '✓ Mafia is done' and p['body'] == 'Next: Cop'
    assert p['url'] == '/host/r1'
    assert sent[0]['subscription_info']['endpoint'] == 'https://web.push.apple.com/abc'
    assert sent[0]['vapid_claims']['sub'].startswith('https://')

    # rejected action -> no push
    cl['D'].post('/api/rooms/r1/action', data={'action_type': 'doctor_save', 'target': 'V'})
    assert len(sent.flush()) == 1

    cl['C'].post('/api/rooms/r1/action', data={'action_type': 'cop_check', 'target': 'M'})
    cl['D'].post('/api/rooms/r1/action', data={'action_type': 'doctor_save', 'target': ''})
    sent.flush()
    # the doctor was the last role -> one notification that the day started, with the news
    titles = [json.loads(c['data'])['title'] for c in sent]
    assert titles == ['✓ Mafia is done', '✓ Cop is done', '☀ Day has started']
    assert json.loads(sent[-1]['data'])['body'] == 'Doctor finished. V was killed. Wake the town.'
    assert rooms['r1']['phase'] == 'day'

    # host actions never push
    host.post('/api/rooms/r1/start-day')
    host.post('/api/rooms/r1/start-night')
    assert len(sent.flush()) == 3


def test_game_over_push_when_the_night_ends_the_game(sent):
    host, cl = setup_game({'M': 'Mafia', 'V': 'Villager', 'W': 'Villager'})
    host.post('/api/rooms/r1/push-subscribe', json={'subscription': fake_sub()})
    host.post('/api/rooms/r1/start-game')
    cl['M'].post('/api/rooms/r1/action', data={'action_type': 'mafia_final', 'target': 'V'})
    p = json.loads(sent.flush()[-1]['data'])
    assert p['title'] == '☀ Game over - Mafia win'
    assert p['body'] == 'Mafia finished. V was killed. Wake the town.'
    assert rooms['r1']['phase'] == 'finished'


def test_no_subscription_no_push(sent):
    host, cl = setup_game({'M': 'Mafia', 'V': 'Villager', 'W': 'Villager'})
    host.post('/api/rooms/r1/start-game')
    cl['M'].post('/api/rooms/r1/action', data={'action_type': 'mafia_final', 'target': 'V'})
    assert sent.flush() == []


def test_expired_subscription_is_dropped(sent, monkeypatch):
    class Resp:
        status_code = 410

    def gone(**kw):
        raise mafia.WebPushException('gone', response=Resp())

    monkeypatch.setattr(mafia, 'webpush', gone)
    host, cl = setup_game({'M': 'Mafia', 'V': 'Villager', 'W': 'Villager'})
    host.post('/api/rooms/r1/push-subscribe', json={'subscription': fake_sub()})
    assert host.post('/api/rooms/r1/push-test').get_json()['devices'] == 1
    sent.flush()
    assert rooms['r1']['push_subs'] == {}


def test_real_push_is_signed_and_decryptable():
    """End to end: the real webpush() call reaches a local push service, with a valid VAPID
    signature and a payload the browser's keys can decrypt."""
    import http_ece
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives import serialization, hashes
    from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature

    got = {}
    done = threading.Event()

    class H(BaseHTTPRequestHandler):
        def do_POST(self):
            got['headers'] = dict(self.headers)
            got['body'] = self.rfile.read(int(self.headers['Content-Length']))
            self.send_response(201)
            self.end_headers()
            done.set()

        def log_message(self, *a):
            pass

    srv = HTTPServer(('127.0.0.1', 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        browser_key = ec.generate_private_key(ec.SECP256R1())
        browser_pub = browser_key.public_key().public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
        auth = os.urandom(16)
        host, cl = setup_game({'M': 'Mafia', 'D': 'Doctor', 'V': 'Villager', 'W': 'Villager'})
        # bypass the https-only check for the local test push service
        endpoint = f'http://127.0.0.1:{srv.server_port}/push/1'
        rooms['r1']['push_subs'] = {endpoint: {
            'sub': {'endpoint': endpoint, 'keys': {'p256dh': b64u(browser_pub), 'auth': b64u(auth)}},
            'subject': 'https://mafia.example'}}
        host.post('/api/rooms/r1/start-game')
        cl['M'].post('/api/rooms/r1/action', data={'action_type': 'mafia_final', 'target': 'V'})
        assert done.wait(10), 'push never arrived'
    finally:
        srv.shutdown()

    h = {k.lower(): v for k, v in got['headers'].items()}
    assert h['urgency'] == 'high' and h['content-encoding'] == 'aes128gcm'
    # VAPID: "vapid t=<jwt>, k=<server public key>" signed with ES256
    auth_hdr = h['authorization']
    t = auth_hdr.split('t=')[1].split(',')[0].strip()
    k = auth_hdr.split('k=')[1].strip()
    assert k == app.test_client().get('/api/push/key').get_json()['publicKey']
    head, claims, sig = t.split('.')
    c = json.loads(unb64u(claims))
    assert c['sub'] == 'https://mafia.example' and c['aud'].startswith('http://127.0.0.1')
    pub = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), unb64u(k))
    raw = unb64u(sig)
    der = encode_dss_signature(int.from_bytes(raw[:32], 'big'), int.from_bytes(raw[32:], 'big'))
    pub.verify(der, f'{head}.{claims}'.encode(), ec.ECDSA(hashes.SHA256()))  # raises if invalid

    plain = http_ece.decrypt(got['body'], private_key=browser_key, auth_secret=auth, version='aes128gcm')
    p = json.loads(plain)
    assert p['title'] == '✓ Mafia is done' and p['url'] == '/host/r1'

"""ACE Music V1 Flash over its local HTTP service (``acemusic service start``).

Protocol (ACE-Music docs/API.md, checked against a live 0.3.2 service):

    GET  /api/identity             -> {"service": "acemusic", "version": "..."}
    GET  /api/info                 -> {"readiness": "ready"|"warming"|"failed"|"cold", "busy": ...}
    POST /api/sessions             -> {"id": "<32 hex>", "status": "...", ...}   (only caption is required)
    GET  /api/sessions/{id}        -> {"status": "queued"|"running"|"complete"|"failed"|"stopped", ...}
    GET  /api/sessions/{id}/wav    -> 48 kHz stereo WAV bytes

No auth; the service answers only a loopback Host. The model weights are under the ACE Music v1 Flash
Community License, which asks for a visible "ACE Music" link to https://acemusic.ai where songs are made.
"""
from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.request
from typing import Callable

from .contract import (Capabilities, Engine, EngineError, EngineStatus, HealthCheck, Limits,
                       RenderRequest, RenderResult, inspect_wav)

DEFAULT_URL = 'http://127.0.0.1:23765'
POLL_SECONDS = 2.0
DONE, FAILED = 'complete', ('failed', 'stopped')


class AceFlashEngine(Engine):
    id = 'ace_flash'
    label = 'ACE Music V1 Flash'
    kind = 'local'
    requirements = ('ACE Music V1 Flash installed and running (acemusic service start)',)

    def __init__(self, base_url: str | None = None, timeout: float = 10.0):
        super().__init__()
        self.base_url = (base_url or os.environ.get('ACE_FLASH_URL') or DEFAULT_URL).rstrip('/')
        self.timeout = timeout
        self.poll_seconds = POLL_SECONDS

    @property
    def limits(self) -> Limits:
        return Limits(min_seconds=10, max_seconds=600, recommended_seconds=180)

    @property
    def capabilities(self) -> Capabilities:
        return Capabilities(instrumental=True, vocal_language=True,
                            repaint=False, continuation=False, batch=False)

    def _call(self, method: str, path: str, body: dict | None = None,
              timeout: float | None = None, raw: bool = False):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(self.base_url + path, data=data, method=method,
                                     headers={'Content-Type': 'application/json'})
        try:
            with urllib.request.urlopen(req, timeout=timeout or self.timeout) as resp:
                payload = resp.read()
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode('utf-8', 'replace')[:300]
            raise EngineError(f'ACE Music answered {exc.code}: {detail}', engine_id=self.id) from exc
        except (urllib.error.URLError, OSError) as exc:
            raise EngineError(f'ACE Music is not reachable at {self.base_url} ({exc})',
                              engine_id=self.id) from exc
        return payload if raw else json.loads(payload or b'{}')

    def health(self) -> EngineStatus:
        started = time.monotonic()
        ms = lambda: int((time.monotonic() - started) * 1000)  # noqa: E731
        extra = {'base_url': self.base_url}
        try:
            info = self._call('GET', '/api/info', timeout=4.0)
        except EngineError as exc:
            return EngineStatus(self.id, 'unavailable',
                                f'{exc}. Start it with: acemusic service start',
                                [HealthCheck('http', False, str(exc))], latency_ms=ms(), extra=extra)
        readiness = info.get('readiness', '')
        extra['precision'] = info.get('flash_precision', '')
        if readiness != 'ready':
            return EngineStatus(self.id, 'unavailable', f'ACE Music is {readiness or "not ready"}',
                                [HealthCheck('models', False, readiness)], latency_ms=ms(), extra=extra)
        state = 'busy' if info.get('busy') else 'ready'
        return EngineStatus(self.id, state, 'ACE Music V1 Flash is ready',
                            [HealthCheck('models', True, 'ready')], latency_ms=ms(), extra=extra)

    def _render(self, request: RenderRequest,
                on_progress: Callable[[int], None] | None = None,
                on_process: Callable | None = None) -> RenderResult:
        body = {'caption': request.caption,
                'lyrics': '' if request.instrumental else request.lyrics,
                'duration': request.duration_seconds,
                'seed': request.seed}
        if request.bpm:
            body['bpm'] = request.bpm
        if request.keyscale:
            body['keyscale'] = request.keyscale
        if request.vocal_language and request.vocal_language != 'auto' and not request.instrumental:
            body['language'] = request.vocal_language
        song = self._call('POST', '/api/sessions', body)
        song_id = song['id']
        deadline = time.monotonic() + request.timeout_seconds
        while True:
            status = self._call('GET', f'/api/sessions/{song_id}').get('status')
            if status == DONE:
                break
            if status in FAILED:
                raise EngineError(f'ACE Music song {song_id} ended as {status}', engine_id=self.id)
            if time.monotonic() > deadline:
                self._call('POST', f'/api/sessions/{song_id}/stop', {})
                raise EngineError('ACE Music took too long; the song was stopped', engine_id=self.id)
            time.sleep(self.poll_seconds)
        wav = self._call('GET', f'/api/sessions/{song_id}/wav', timeout=120, raw=True)
        inspect_wav(wav)
        return RenderResult(wav=wav, metadata={'engine_id': self.id, 'ace_song_id': song_id,
                                               'seed': request.seed, 'base_url': self.base_url})

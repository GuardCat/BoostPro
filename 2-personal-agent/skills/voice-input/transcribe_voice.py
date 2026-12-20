"""Short voice-note STT adapter. Python stdlib; secrets never printed.
Output contract: a UTF-8 transcript.txt under Hermes's output directory.
"""
import argparse
import hashlib
import json
import mimetypes
import os
from pathlib import Path
import sys
import time
import urllib.error
import urllib.request


class VoiceError(Exception):
    pass


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def request(url, key, data=None, content_type=None, deepgram=False):
    headers = {'Authorization': ('Token ' if deepgram else '') + key}
    if content_type:
        headers['Content-Type'] = content_type
    req = urllib.request.Request(url, data=data, headers=headers)
    try:
        with urllib.request.build_opener(NoRedirect).open(req, timeout=40) as response:
            return json.load(response)
    except urllib.error.HTTPError as exc:
        # Never expose response bodies, request headers or URLs containing data.
        raise VoiceError('provider_http_' + str(exc.code)) from None
    except (urllib.error.URLError, TimeoutError, OSError):
        raise VoiceError('provider_network_error') from None
    except (ValueError, UnicodeError):
        raise VoiceError('provider_invalid_json') from None


def load_key(provider, key_file):
    name = 'DEEPGRAM_API_KEY' if provider == 'deepgram' else 'ASSEMBLYAI_API_KEY'
    if key_file:
        try:
            lines = Path(key_file).read_text(encoding='utf-8-sig').splitlines()
        except OSError:
            raise VoiceError('key_file_unreadable') from None
        entries = {}
        for line in lines:
            line = line.strip()
            if line and not line.startswith('#') and '=' in line:
                k, v = line.split('=', 1)
                entries[k.strip()] = v.strip().strip('\"').strip("'")
        value = entries.get(name, '')
    else:
        value = os.environ.get(name, '')
    if not value.strip():
        raise VoiceError('key_missing')
    return value.strip()


def transcribe(provider, key, audio, output_dir, language='ru', wait=90):
    if not audio.is_file():
        raise VoiceError('audio_missing')
    size = audio.stat().st_size
    if not 0 < size <= 2 * 1024 * 1024:
        raise VoiceError('audio_size_outside_limit')
    output_dir.mkdir(parents=True, exist_ok=True)
    transcript = output_dir / 'transcript.txt'
    if transcript.exists():
        raise VoiceError('output_exists_use_fresh_directory')
    raw = audio.read_bytes()
    if provider == 'deepgram':
        url = 'https://api.deepgram.com/v1/listen?model=nova-3&language=' + language + '&smart_format=true'
        result = request(url, key, raw, mimetypes.guess_type(audio.name)[0] or 'application/octet-stream', True)
        try:
            text = result['results']['channels'][0]['alternatives'][0]['transcript']
        except (KeyError, IndexError, TypeError):
            raise VoiceError('transcript_missing') from None
    else:
        base = 'https://api.assemblyai.com/v2/'
        receipt = output_dir / 'assemblyai-job.json'
        digest = hashlib.sha256(raw).hexdigest()
        if receipt.exists():
            try:
                job = json.loads(receipt.read_text(encoding='utf-8'))
                if job['audio_sha256'] != digest:
                    raise VoiceError('receipt_audio_mismatch')
                job_id = job['job_id']
            except (ValueError, KeyError, TypeError):
                raise VoiceError('receipt_invalid') from None
        else:
            uploaded = request(base + 'upload', key, raw, 'application/octet-stream')
            if not isinstance(uploaded.get('upload_url'), str):
                raise VoiceError('upload_url_missing')
            # Universal-2 supports Russian; avoid a changing preview-model name.
            payload = {'audio_url': uploaded['upload_url'], 'speech_models': ['universal-2'], 'language_code': language}
            created = request(base + 'transcript', key, json.dumps(payload).encode(), 'application/json')
            job_id = created.get('id')
            if not isinstance(job_id, str) or not job_id:
                raise VoiceError('job_id_missing')
            receipt.write_text(json.dumps({'job_id': job_id, 'audio_sha256': digest}), encoding='utf-8')
        if not isinstance(job_id, str) or not all(c.isalnum() or c == '-' for c in job_id):
            raise VoiceError('job_id_invalid')
        deadline = time.monotonic() + wait
        while True:
            result = request(base + 'transcript/' + job_id, key)
            if result.get('status') == 'completed':
                text = result.get('text')
                break
            if result.get('status') == 'error':
                raise VoiceError('provider_job_failed')
            if result.get('status') not in ('queued', 'processing'):
                raise VoiceError('provider_status_unknown')
            if time.monotonic() >= deadline:
                raise VoiceError('provider_wait_timeout_check_existing_job')
            time.sleep(2)
    if not isinstance(text, str) or not text.strip():
        raise VoiceError('empty_transcript')
    transcript.write_text(text.strip() + '\n', encoding='utf-8')
    return transcript


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--provider', choices=['deepgram', 'assemblyai'], required=True)
    parser.add_argument('--key-file')
    parser.add_argument('--input')
    parser.add_argument('--output-dir')
    parser.add_argument('--language', choices=['ru', 'en'], default='ru')
    parser.add_argument('--check', action='store_true')
    args = parser.parse_args()
    try:
        key = load_key(args.provider, args.key_file)
        if args.check:
            print(json.dumps({'provider': args.provider, 'key_present': True, 'network_tested': False}))
            return 0
        if not args.input or not args.output_dir:
            raise VoiceError('input_and_output_required')
        transcribe(args.provider, key, Path(args.input), Path(args.output_dir), args.language)
        print(json.dumps({'provider': args.provider, 'transcript_written': True}))
        return 0
    except VoiceError as exc:
        print(json.dumps({'error': str(exc)}), file=sys.stderr)
        return 1
    except Exception:
        print(json.dumps({'error': 'adapter_error_check_local_setup'}), file=sys.stderr)
        return 1


if __name__ == '__main__':
    sys.exit(main())

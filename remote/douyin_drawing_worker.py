"""Run Codex on the always-on remote host and hand each PNG back to the bot."""

from pathlib import Path
import json
import shlex
import subprocess
import sys
import tempfile
import time

from douyin_comment_drawing import CHARACTERS, JOB_ID, drawing_cast, reference_filename, render


HOME = Path(__file__).resolve().parent
CODEX = HOME / 'cli/node_modules/.bin/codex'
SSH = ['ssh', '-T', '-o', 'BatchMode=yes', '-o', 'IdentitiesOnly=yes', '-o', 'ConnectTimeout=8',
       '-o', 'StrictHostKeyChecking=yes', '-o', f'UserKnownHostsFile={HOME / ".ssh/known_hosts"}',
       '-i', str(HOME / '.ssh/bot_ed25519')]


def render_drawing(destination, character, subject):
    references = tuple((key, HOME / 'character-refs' / reference_filename(key, subject))
                       for key in drawing_cast(subject, character))
    render(destination, CODEX, HOME / 'codex', character=character, references=references, subject=subject)


def remote(host, *command, data=b'', timeout=15):
    result = subprocess.run([*SSH, host, shlex.join(command)], input=data, capture_output=True,
                            timeout=timeout, check=True)
    return result.stdout.decode('utf-8', 'replace').strip()


def work(host):
    key = remote(host, 'next')
    if not key:
        return False
    if not JOB_ID.fullmatch(key):
        raise RuntimeError('Bad drawing ID from bot')
    if remote(host, 'needs-image', key) == 'yes':
        raw = remote(host, 'reserve', key)
        if not raw:
            return False
        request = json.loads(raw)
        if not request.get('limited'):
            character = request.get('character')
            if character not in CHARACTERS and character != 'general':
                raise RuntimeError('Bad character from drawing queue')
            try:
                with tempfile.TemporaryDirectory(prefix='douyin-drawing-') as directory:
                    destination = Path(directory) / f'{key}.png'
                    render_drawing(destination, character, request['subject'])
                    remote(host, 'upload', key, data=destination.read_bytes(), timeout=45)
            except (OSError, RuntimeError, subprocess.SubprocessError) as error:
                remote(host, 'retry', key)
                print(f'{key} image attempt failed ({type(error).__name__}).', flush=True)
                return True
    result = remote(host, 'send', key, timeout=150)
    print(result.splitlines()[-1] if result else 'No reply status.', flush=True)
    return True


def main():
    host = sys.argv[1]
    if '--ping' in sys.argv:
        print(remote(host, 'ping'))
        return
    if '--render-test' in sys.argv:
        render(HOME / 'codex-live-test.png', CODEX, HOME / 'codex')
        print('Codex image generation passed.', flush=True)
        return
    if '--reference-test' in sys.argv:
        character = sys.argv[-1]
        if character not in CHARACTERS:
            raise ValueError('Unsupported drawing character')
        render(HOME / f'reference-test-{character}.png', CODEX, HOME / 'codex', character=character,
               reference=HOME / 'character-refs' / f'{character}.jpg')
        print('Codex reference image generation passed.', flush=True)
        return
    if '--request-test' in sys.argv:
        render(HOME / 'request-test.png', CODEX, HOME / 'codex', character='general',
               subject='一只穿橙黄色雨衣、站在水洼里的水獭')
        print('Codex general drawing passed.', flush=True)
        return
    if '--cast-test' in sys.argv:
        subject = '你打败claude的画'
        assert drawing_cast(subject) == ('gemini', 'claude')
        render_drawing(HOME / 'gemini-claude-test.png', 'general', subject)
        print('Gemini and Claude two-reference rendering passed.', flush=True)
        return
    poll = 20
    while True:
        try:
            poll = 4 if work(host) else 20
        except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as error:
            print(f'Could not reach the Douyin drawing bridge ({type(error).__name__}).', flush=True)
            poll = min(120, poll * 2)
        time.sleep(poll)


if __name__ == '__main__':
    main()

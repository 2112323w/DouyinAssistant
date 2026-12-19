"""The only commands available to the remote drawing worker's SSH key."""

import io
from contextlib import closing
import json
import os
import shlex
import sys
import tempfile

from PIL import Image

import douyin_comment_drawing as drawing
import qq_comment_drawing as qq


MAX_PNG_BYTES = 20_000_000


def upload(key, *, qq_job=False):
    if qq_job:
        target = qq.image_path(key)
        job = qq.lookup(key)
        pending = job is not None and job['state'] == 'rendering'
    else:
        target = drawing.job_image(key)
        with closing(drawing.open_queue()) as database:
            job = database.execute("SELECT id FROM drawings WHERE id = ? AND state = 'queued'", (key,)).fetchone()
        pending = job is not None
    if not pending or target.exists():
        raise ValueError('The requested drawing is not awaiting an image')
    data = sys.stdin.buffer.read(MAX_PNG_BYTES + 1)
    if not data.startswith(drawing.PNG_SIGNATURE) or len(data) > MAX_PNG_BYTES:
        raise ValueError('Expected one PNG image')
    with Image.open(io.BytesIO(data)) as image:
        if image.format != 'PNG' or max(image.size) > 4096 or min(image.size) < 128:
            raise ValueError('Unsupported picture dimensions')
        image.verify()
    target.parent.mkdir(mode=0o700, exist_ok=True)
    with tempfile.NamedTemporaryFile(prefix='incoming-', dir=target.parent, delete=False) as pending:
        pending.write(data)
    try:
        os.link(pending.name, target)
    finally:
        os.unlink(pending.name)


def main():
    argv = shlex.split(os.environ.get('SSH_ORIGINAL_COMMAND', ''))
    if argv == ['ping']:
        print('drawing bridge ready')
        return
    if argv == ['next']:
        douyin_job = drawing.next_job() if drawing.ENABLED.is_file() else None
        qq_job = qq.next_job()
        if douyin_job and qq_job:
            with closing(drawing.open_queue()) as database:
                current = database.execute('SELECT state, created FROM drawings WHERE id = ?', (douyin_job['id'],)).fetchone()
            if (current is None or current['state'] == 'limited' or drawing.job_image(douyin_job['id']).is_file()
                    or qq_job['created'] < current['created']):
                douyin_job = None
        if job := douyin_job or qq_job:
            print(job['id'])
        return
    if len(argv) != 2 or not drawing.JOB_ID.fullmatch(argv[1]):
        raise ValueError('Unsupported drawing command')
    mode, key = argv
    if qq.lookup(key) is not None:
        if mode == 'needs-image':
            print('no' if qq.image_path(key).is_file() else 'yes')
        elif mode == 'reserve':
            if request := qq.reserve(key):
                print(json.dumps(request, ensure_ascii=True))
        elif mode == 'upload':
            upload(key, qq_job=True)
            qq.mark_ready(key)
        elif mode == 'retry':
            qq.retry(key)
        elif mode == 'send':
            qq.mark_ready(key)
            print('QQ drawing handed to the QQ reply service.')
        else:
            raise ValueError('Unsupported QQ drawing command')
        return
    if not drawing.ENABLED.is_file():
        return
    if mode == 'needs-image':
        print('no' if drawing.job_image(key).is_file() else 'yes')
    elif mode == 'character':
        with closing(drawing.open_queue()) as database:
            job = database.execute("SELECT character FROM drawings WHERE id = ? AND state = 'queued'", (key,)).fetchone()
        if job is not None and job['character'] in drawing.CHARACTERS:
            print(job['character'])
    elif mode == 'reserve':
        request = drawing.reserve(key)
        if request is not None:
            print(json.dumps(request, ensure_ascii=True))
    elif mode == 'upload':
        upload(key)
    elif mode == 'retry':
        drawing.retry(key)
    elif mode == 'send':
        print(drawing.deliver(key))
    else:
        raise ValueError('Unsupported drawing command')


if __name__ == '__main__':
    main()



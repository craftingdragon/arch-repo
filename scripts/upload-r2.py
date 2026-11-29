"""Upload missing publication objects and prune obsolete R2 package objects."""
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile

from reuse import sha

STAGING = Path('r2')
INDEX = Path('r2-index.json')
PENDING = Path('r2-pending.json')
ARCHIVE = '.pkg.tar.zst'
PACKAGE_KEY = re.compile(r'sha256/[0-9a-f]{64}/[A-Za-z0-9@._+:\-]+\.pkg\.tar\.zst(?:\.sig)?')
DELETE_BATCH_SIZE = 1000


def upload_plan(aws, bucket, index):
    def needs_upload(entry):
        key, size = entry
        result = subprocess.run(
            [*aws, 's3api', 'head-object', '--bucket', bucket, '--key', key,
             '--query', 'ContentLength', '--output', 'text'],
            capture_output=True, text=True,
        )
        if result.returncode:
            if '(404)' in result.stderr and 'HeadObject' in result.stderr:
                return True
            raise RuntimeError(f'Cannot check R2 object {key}: {result.stderr.strip()}')
        if result.stdout.strip() != str(size):
            # The adjacent pacman signature is keyed by its package digest.
            # A fresh signature from the same key can have a different size.
            if key.endswith('.sig') and key.removesuffix('.sig') in index:
                return True
            raise RuntimeError(f'Unexpected size for R2 object {key}')
        return False

    with ThreadPoolExecutor(max_workers=8) as pool:
        return [key for key, missing in zip(index, pool.map(needs_upload, index.items()))
                if missing]


def recover_archives(keys, archive_path, index):
    if not keys:
        return
    with tarfile.open(archive_path, mode='r:') as artifact:
        for key in keys:
            _, digest, name = key.split('/')
            member = artifact.getmember(f'./{name}')
            if not member.isfile() or member.size != index[key]:
                raise ValueError(f'Invalid recovery archive for {key}')
            path = STAGING / key
            path.parent.mkdir(parents=True, exist_ok=True)
            with artifact.extractfile(member) as source, path.open('xb') as target:
                shutil.copyfileobj(source, target)
            if sha(path) != digest:
                raise ValueError(f'Recovery archive checksum mismatch for {key}')


def validate_index(index):
    if not isinstance(index, dict):
        raise ValueError('R2 index must be a mapping of object keys to sizes')
    for key, size in index.items():
        if not PACKAGE_KEY.fullmatch(key) or type(size) is not int or size <= 0:
            raise ValueError(f'Invalid R2 object in index: {key}')


def r2_connection():
    endpoint = f"https://{os.environ['CLOUDFLARE_ACCOUNT_ID']}.r2.cloudflarestorage.com"
    aws = ['aws', '--endpoint-url', endpoint]
    bucket = os.environ['R2_BUCKET']
    if not bucket or not os.environ['CLOUDFLARE_ACCOUNT_ID']:
        raise ValueError('R2 account and bucket are required')
    return aws, bucket


def print_summary(summary):
    print(summary, flush=True)
    if summary_path := os.environ.get('GITHUB_STEP_SUMMARY'):
        with open(summary_path, 'a') as stream:
            print(summary, file=stream)


def cleanup():
    deleted_count = deleted_bytes = 0
    status = ' (partial, cleanup failed)'
    try:
        aws, bucket = r2_connection()
        index = json.loads(INDEX.read_text())
        validate_index(index)
        if not index:
            raise ValueError('Cannot clean up R2 with an empty publication index')
        listing = subprocess.check_output(
            [*aws, 's3api', 'list-objects-v2', '--bucket', bucket, '--prefix', 'sha256/',
             '--output', 'json'],
            text=True,
        )
        objects = {}
        for entry in json.loads(listing).get('Contents', []):
            key, size = entry['Key'], entry['Size']
            if PACKAGE_KEY.fullmatch(key):
                if type(size) is not int or size < 0:
                    raise ValueError(f'Invalid listed R2 object size for {key}')
                objects[key] = size
        missing = index.keys() - objects.keys()
        if missing:
            raise RuntimeError(f'R2 listing is missing {len(missing):,} publication objects, '
                               f'including {min(missing)}')

        obsolete = sorted(objects.keys() - index.keys())
        with tempfile.TemporaryDirectory() as tmp:
            request = Path(tmp) / 'delete.json'
            for start in range(0, len(obsolete), DELETE_BATCH_SIZE):
                batch = obsolete[start:start + DELETE_BATCH_SIZE]
                request.write_text(json.dumps({'Objects': [{'Key': key} for key in batch]}))
                response = subprocess.check_output(
                    [*aws, 's3api', 'delete-objects', '--bucket', bucket,
                     '--delete', f'file://{request}', '--output', 'json'],
                    text=True,
                )
                result = json.loads(response)
                confirmed = {entry['Key'] for entry in result.get('Deleted', [])}
                deleted = confirmed.intersection(batch)
                deleted_count += len(deleted)
                deleted_bytes += sum(objects[key] for key in deleted)
                if errors := result.get('Errors'):
                    raise RuntimeError(f'R2 failed to delete objects: {json.dumps(errors)}')
                if confirmed != set(batch):
                    raise RuntimeError('R2 delete response did not confirm the requested keys')
        status = ''
    finally:
        noun = 'object' if deleted_count == 1 else 'objects'
        print_summary(f'R2 cleanup deleted {deleted_count:,} {noun} totaling '
                      f'{deleted_bytes:,} bytes{status}.')


def main(mode):
    if mode == 'cleanup':
        cleanup()
        return
    aws, bucket = r2_connection()
    index = json.loads(INDEX.read_text())
    validate_index(index)
    if mode == 'plan':
        pending = upload_plan(aws, bucket, index)
        PENDING.write_text(json.dumps(pending))
        recovery = any(key.endswith(ARCHIVE) and not (STAGING / key).is_file()
                       for key in pending)
        with open(os.environ['GITHUB_OUTPUT'], 'a') as stream:
            print(f'recovery={str(recovery).lower()}', file=stream)
        return
    if mode != 'upload':
        raise ValueError('Expected plan, upload, or cleanup')
    pending = json.loads(PENDING.read_text())
    recover_archives([key for key in pending if key.endswith(ARCHIVE)
                      and not (STAGING / key).is_file()], 'recovery/packages.tar', index)
    for key in pending:
        path = STAGING / key
        if path.is_symlink() or not path.is_file() or path.stat().st_size != index[key]:
            raise ValueError(f'Missing or invalid staged R2 object {key}')

    def upload(key):
        subprocess.run(
            [*aws, 's3', 'cp', str(STAGING / key), f's3://{bucket}/{key}',
             '--cache-control', 'public,max-age=31536000,immutable', '--no-progress'],
            check=True,
        )

    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(upload, pending))
    archives = [key for key in pending if key.endswith(ARCHIVE)]
    summary = (f'R2 uploaded {len(pending)}/{len(index)} objects, '
               f'{sum(index[key] for key in archives):,} bytes of package archives')
    print_summary(summary)


if __name__ == '__main__':
    main(sys.argv[1])

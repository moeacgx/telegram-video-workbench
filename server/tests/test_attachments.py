"""Immutable, content-addressed attachment files."""
from __future__ import annotations

import hashlib
import os
import stat

import pytest

from app.attachments import AttachmentError, AttachmentStore, IntegrityError, sniff

PNG = b'\x89PNG\r\n\x1a\n' + b'\x00' * 40
JPEG = b'\xff\xd8\xff\xe0' + b'\x00' * 40
WEBP = b'RIFF' + b'\x00\x00\x00\x00' + b'WEBP' + b'\x00' * 40


@pytest.fixture
def store(tmp_path):
    return AttachmentStore(tmp_path / 'attachments', max_bytes=1024)


@pytest.mark.parametrize('data,kind', [(PNG, 'image/png'), (JPEG, 'image/jpeg'), (WEBP, 'image/webp')])
def test_sniffs_the_three_allowed_types(data, kind):
    assert sniff(data) == kind


@pytest.mark.parametrize('data', [b'', b'GIF89a' + b'\x00' * 20, b'%PDF-1.7', b'<svg/>'])
def test_refuses_anything_else(data):
    assert sniff(data) is None


def test_stores_by_content_and_returns_the_checksum(store):
    stored = store.put(PNG, 'image/png', None)
    assert stored.sha256 == hashlib.sha256(PNG).hexdigest()
    assert stored.key == f'{stored.sha256[:2]}/{stored.sha256}'
    assert store.path(stored.key).read_bytes() == PNG


def test_stored_file_is_read_only(store):
    stored = store.put(PNG, None, None)
    mode = store.path(stored.key).stat().st_mode
    assert not mode & stat.S_IWRITE


def test_same_bytes_twice_is_idempotent_and_never_rewrites(store):
    first = store.put(PNG, 'image/png', None)
    mtime = store.path(first.key).stat().st_mtime_ns
    second = store.put(PNG, 'image/png', first.sha256)
    assert second.key == first.key
    assert store.path(second.key).stat().st_mtime_ns == mtime


def test_declared_type_must_match_the_bytes(store):
    with pytest.raises(AttachmentError, match='不符'):
        store.put(PNG, 'image/jpeg', None)


def test_claimed_checksum_must_match(store):
    with pytest.raises(AttachmentError, match='SHA-256'):
        store.put(PNG, None, '0' * 64)


def test_size_cap_is_enforced(store):
    with pytest.raises(AttachmentError, match='上限'):
        store.put(PNG + b'\x00' * 2048, None, None)


def test_empty_upload_is_refused(store):
    with pytest.raises(AttachmentError, match='为空'):
        store.put(b'', None, None)


def test_a_tampered_file_is_reported_not_reused(store):
    stored = store.put(PNG, None, None)
    path = store.path(stored.key)
    os.chmod(path, stat.S_IWRITE)
    path.write_bytes(JPEG)
    with pytest.raises(IntegrityError, match='校验值不符'):
        store.verify(stored.key, stored.sha256)
    with pytest.raises(IntegrityError):  # a re-upload of the original must not silently accept the altered file
        store.put(PNG, None, None)


def test_a_missing_file_is_reported(store):
    with pytest.raises(IntegrityError, match='缺失'):
        store.verify('ab/' + 'a' * 64, 'a' * 64)


@pytest.mark.parametrize('key', ['../../etc/passwd', '/etc/passwd', 'aa/../../../x', 'aa/../../../../../../x'])
def test_paths_cannot_escape_the_store(store, key):
    with pytest.raises(IntegrityError, match='越界'):
        store.path(key)


def test_percent_encoding_is_just_a_file_name_inside_the_store(store):
    # '%2f' is not a separator once decoded by the filesystem: it stays a single name under the root.
    resolved = store.path('aa/../..%2f..%2fsecret')
    assert resolved == (store.root.resolve() / '..%2f..%2fsecret')

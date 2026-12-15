"""Credential-path validation under synthetic filesystem and ACL failures."""
import errno
import os
from pathlib import Path, PureWindowsPath
import stat
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

from central_brain import credential_file as local
from central_brain.transport import ConnectionNeedsAttention


class CredentialFileTests(TestCase):
    def test_windows_file_dispatch_and_anonymous_native_rejection(self):
        with (TemporaryDirectory() as directory, patch.object(local, '_WINDOWS', True),
              patch.object(local, '_windows_path') as drive, patch.object(local, '_windows_acl') as acl):
            path = Path(directory).resolve() / 'fixture'
            path.write_bytes(b'fixture:value\nsecret:fixture')
            file = local.CredentialFile(path)
            self.assertEqual(file.read().client, 'value')
            drive.assert_called_with(path)
            acl.assert_called_once()
            acl.side_effect = OSError('synthetic private data')
            with self.assertRaisesRegex(local._CredentialFileError, '^credentials_invalid$') as caught:
                file.read()
            self.assertEqual(caught.exception._reason, 'acl_unavailable')
            self.assertTrue(caught.exception.__suppress_context__)

    def test_stat_failure_takes_precedence_over_volume_check(self):
        platforms = (('_WINDOWS', '_windows_path'), ('_DARWIN', '_darwin_local'), ('_LINUX', '_linux_local'))
        with TemporaryDirectory() as directory:
            for platform, probe in platforms:
                path = Path(directory).resolve() / platform
                file = local.CredentialFile(path)
                with (self.subTest(platform=platform),
                      patch.multiple(local, _WINDOWS=platform == '_WINDOWS',
                                     _DARWIN=platform == '_DARWIN', _LINUX=platform == '_LINUX'),
                      patch.object(local, probe, side_effect=ValueError) as check):
                    with self.assertRaises(local._CredentialFileError) as missing:
                        file.stat()
                    self.assertEqual(missing.exception._reason, 'stat_unavailable')
                    with (patch.object(type(path), 'lstat', side_effect=PermissionError),
                          self.assertRaises(local._CredentialFileError) as denied):
                        file.stat()
                    self.assertEqual(denied.exception._reason, 'stat_unavailable')
                    check.assert_not_called()
                    path.touch()
                    with self.assertRaises(local._CredentialFileError) as unsupported:
                        file.stat()
                    self.assertEqual(unsupported.exception._reason, 'local_volume')
                    check.assert_called_once_with(path)

    def test_reads_bounded_local_file_and_rejects_repository_and_large_files(self):
        with TemporaryDirectory() as directory, patch.object(local, '_windows_path'), patch.object(local, '_windows_acl'):
            root = Path(directory).resolve()
            file = root / 'fixture'
            file.write_bytes(b'fixture:value\nsecret:fixture')
            file.chmod(0o600)
            self.assertEqual(local.CredentialFile(file).read().client, 'value')
            info = file.stat()
            private = SimpleNamespace(st_uid=info.st_uid, st_mode=stat.S_IFREG | 0o600,
                                      st_size=info.st_size, st_nlink=1)
            lstat = type(file).lstat
            with (patch.object(local, '_WINDOWS', False), patch.object(local, '_DARWIN', False),
                  patch.object(local, '_LINUX', False),
                  patch.object(local, '_stamp', return_value=(0,)),
                  patch.object(os, 'geteuid', return_value=info.st_uid, create=True),
                  patch.object(type(file), 'lstat', lambda path: private if path == file else lstat(path))):
                self.assertEqual(local.CredentialFile(file).read().client, 'value')
            (root / '.git').touch()
            with self.assertRaisesRegex(local._CredentialFileError, '^credentials_invalid$') as rejected:
                local.CredentialFile(file).stat()
            self.assertEqual(rejected.exception._reason, 'repository_ancestor')
            (root / '.git').unlink()
            fresh = root / 'other'
            self.assertFalse(local._exists(fresh))
            with self.assertRaisesRegex(local._CredentialFileError, '^credentials_invalid$') as missing:
                local.CredentialFile(fresh).stat()
            self.assertEqual(missing.exception._reason, 'stat_unavailable')
            (root / 'HEAD').touch()
            (root / 'objects').mkdir()
            (root / 'refs').mkdir()
            with self.assertRaisesRegex(ConnectionNeedsAttention, '^credentials_invalid$'):
                local.CredentialFile(file).stat()
            with self.assertRaisesRegex(ConnectionNeedsAttention, '^credentials_invalid$'):
                local.CredentialFile(Path('relative')).read()

    def test_reparse_directory_and_inode_changes_fail_closed(self):
        with TemporaryDirectory() as directory, patch.object(local, '_windows_path'), patch.object(local, '_windows_acl'):
            path = Path(directory).resolve() / 'fixture'
            path.write_bytes(b'fixture:value\nsecret:fixture')
            path.chmod(0o600)
            file = local.CredentialFile(path)
            observed = file.stat()
            for path_stamps, handle_stamps in (([observed], [()]), ([observed, ()], [observed]),
                                              ([observed] * 2, [observed, ()])):
                with (patch.object(local.CredentialFile, 'stat', side_effect=path_stamps),
                      patch.object(local, '_stamp', side_effect=handle_stamps),
                      self.assertRaisesRegex(ConnectionNeedsAttention, '^credentials_invalid$')):
                    file.read()
            with patch.object(local, 'CREDENTIAL_LIMIT', 1), self.assertRaises(ConnectionNeedsAttention):
                file.read()
            with patch.object(local.CredentialFile, 'stat', return_value=observed), \
                    patch.object(local, 'CREDENTIAL_LIMIT', 1), self.assertRaises(ConnectionNeedsAttention):
                file.read()
            self.assertIsNotNone(file.stat())
            with self.assertRaises(ConnectionNeedsAttention):
                local.CredentialFile(path.parent).stat()
            original = Path.lstat
            for changes in ({'st_mode': stat.S_IFLNK}, {'st_file_attributes': 0x400}, {'st_nlink': 2}):
                def lstat(candidate, changes=changes):
                    if candidate == path:
                        info = original(candidate)
                        return SimpleNamespace(**({'st_mode': info.st_mode, 'st_nlink': info.st_nlink} | changes))
                    return original(candidate)
                with patch.object(type(path), 'lstat', lstat), self.assertRaises(ConnectionNeedsAttention):
                    file.stat()

    def test_posix_rejects_unshared_owner_or_group_access(self):
        with TemporaryDirectory() as directory, patch.object(local, '_WINDOWS', False):
            path = Path(directory).resolve() / 'fixture'
            path.write_bytes(b'fixture:value\nsecret:fixture')
            info = path.stat()
            with (patch.object(os, 'geteuid', return_value=info.st_uid + 1, create=True),
                  self.assertRaises(ConnectionNeedsAttention)):
                local.CredentialFile(path).stat()
            path.chmod(0o666)
            with (patch.object(os, 'geteuid', return_value=info.st_uid, create=True),
                  self.assertRaises(ConnectionNeedsAttention)):
                local.CredentialFile(path).stat()

    def test_windows_rejects_network_drives_and_alternate_streams(self):
        device = SimpleNamespace(DRIVE_FIXED=3, GetDriveType=Mock(return_value=3))
        with patch.dict(sys.modules, win32file=device):
            local._windows_path(PureWindowsPath('X:/fixture'))
            for value in ('//fixture/share/synthetic', 'X:/fixture:alternate'):
                with self.assertRaises(ValueError):
                    local._windows_path(PureWindowsPath(value))
            device.GetDriveType.return_value = 4
            with self.assertRaises(ValueError):
                local._windows_path(PureWindowsPath('X:/fixture'))

    def test_darwin_requires_a_local_mount_with_active_ownership(self):
        for symbol in ('statfs$INODE64', 'statfs'):
            function = Mock()
            lib = SimpleNamespace(**{symbol: function})
            with patch('ctypes.CDLL', return_value=lib):
                for flags, code in ((0x1000, 0), (0, 0), (0x201000, 0), (0x1000, -1)):
                    def statfs(_path, pointer, flags=flags, code=code):
                        pointer._obj.flags = flags
                        return code
                    function.side_effect = statfs
                    if code == 0 and flags == 0x1000:
                        local._darwin_local(Path('fixture'))
                    else:
                        with self.assertRaises(ValueError):
                            local._darwin_local(Path('fixture'))

    def test_darwin_refuses_extended_acls_and_unverifiable_acl_reads(self):
        symbols = SimpleNamespace(acl_get_fd_np=Mock(return_value=0), acl_free=Mock())
        with patch('ctypes.CDLL', return_value=symbols), patch('ctypes.get_errno') as code:
            code.return_value = errno.ENOENT
            local._darwin_acl(0)
            code.return_value = errno.EACCES
            with self.assertRaises(ValueError):
                local._darwin_acl(0)
            symbols.acl_get_fd_np.return_value = 1
            with self.assertRaises(ValueError):
                local._darwin_acl(0)
            symbols.acl_free.assert_called_once()

        with TemporaryDirectory() as directory:
            path = Path(directory).resolve() / 'fixture'
            path.write_bytes(b'fixture:value\nsecret:fixture')
            with (patch.object(local, '_WINDOWS', False), patch.object(local, '_DARWIN', True),
                  patch.object(local.CredentialFile, 'stat', return_value=(0,)),
                  patch.object(local, '_stamp', return_value=(0,)), patch.object(local, '_darwin_acl') as acl):
                self.assertEqual(local.CredentialFile(path).read().secret, 'fixture')
            acl.assert_called_once()

    def test_linux_refuses_network_and_unrecognized_filesystems(self):
        method = Mock()
        with patch('ctypes.CDLL', return_value=SimpleNamespace(statfs=method)):
            for code, fs in ((0, 0xEF53), (0, 0x6969), (-1, 0xEF53)):
                def statfs(_, stats, code=code, fs=fs):
                    stats[0] = fs
                    return code
                method.side_effect = statfs
                if code == 0 and fs == 0xEF53:
                    local._linux_local(Path('fixture'))
                else:
                    with self.assertRaises(ValueError):
                        local._linux_local(Path('fixture'))

    def test_windows_acl_checks_actual_owner_and_each_access_rule(self):
        acl = Mock()
        descriptor = Mock()
        descriptor.GetSecurityDescriptorDacl.return_value = acl
        descriptor.GetSecurityDescriptorOwner.return_value = 'owner'
        security = SimpleNamespace(OpenProcessToken=Mock(), TOKEN_QUERY=1, GetTokenInformation=Mock(return_value=('owner', 0)),
                                   TokenUser=1, GetSecurityInfo=Mock(return_value=descriptor), SE_FILE_OBJECT=1,
                                   OWNER_SECURITY_INFORMATION=1, DACL_SECURITY_INFORMATION=2,
                                   ACCESS_ALLOWED_ACE_TYPE=0, ACCESS_DENIED_ACE_TYPE=1,
                                   ConvertStringSidToSid={'S-1-5-32-544': 'administrators', 'S-1-5-18': 'system'}.__getitem__)
        others = {'win32security': security, 'win32api': SimpleNamespace(GetCurrentProcess=Mock()),
                  'msvcrt': SimpleNamespace(get_osfhandle=Mock(return_value=1))}
        with patch.dict(sys.modules, others):
            acl.GetAceCount.return_value = 2
            acl.GetAce.side_effect = lambda index: (((1, 0), 1, 'group'), ((0, 0), 1, 'owner'))[index]
            local._windows_acl(0)
            descriptor.GetSecurityDescriptorOwner.return_value = 'administrators'
            acl.GetAceCount.return_value = 3
            acl.GetAce.side_effect = lambda i: ((0, 0x10), 1, ('owner', 'administrators', 'system')[i])
            local._windows_acl(0)
            for access in (((0, 0), 1, 'group'), ((3, 0), 1, 'owner')):
                acl.GetAce.side_effect = None
                acl.GetAce.return_value = access
                with self.assertRaises(local._CredentialFileError) as caught:
                    local._windows_acl(0)
                self.assertEqual(caught.exception._reason, 'windows_dacl')
            for owner, dacl in (('other', acl), ('system', acl), ('owner', None)):
                descriptor.GetSecurityDescriptorOwner.return_value = owner
                descriptor.GetSecurityDescriptorDacl.return_value = dacl
                with self.assertRaises(local._CredentialFileError) as caught:
                    local._windows_acl(0)
                self.assertEqual(caught.exception._reason, 'windows_owner' if dacl is not None else 'windows_null_dacl')

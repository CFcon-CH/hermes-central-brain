"""Open only locally provisioned owner-restricted files; never emit a file name."""
from dataclasses import dataclass, field
import errno
import os
from pathlib import Path
import stat
import sys


from .service_account import CREDENTIAL_LIMIT, parse_credentials
from .transport import ConnectionNeedsAttention

_WINDOWS = os.name == 'nt'
_DARWIN = sys.platform == 'darwin'
_LINUX = sys.platform.startswith('linux')
# statfs magic values for local regular-file Linux filesystems. Unknown and
# filesystem-in-userspace mounts are refused rather than assumed local.
_LOCAL_LINUX = frozenset({0xEF53, 0x9123683E, 0x58465342, 0x2FC12FC1, 0x01021994, 0x794C7630,
                          0xF2F52010, 0x3153464A, 0x52654973})


class _CredentialFileError(ConnectionNeedsAttention):
    def __init__(self, reason):
        super().__init__('credentials_invalid')
        self._reason = reason  # Fixed sub-reason for offline tests, never surfaced by setup.


def _darwin_local(path):
    # Darwin exposes MNT_LOCAL in statfs (not its portable statvfs flags).
    import ctypes as c

    class Mount(c.Structure):
        _fields_ = [('block_size', c.c_uint32), ('io_size', c.c_int32), ('counts', c.c_uint64 * 5),
                    ('fsid', c.c_int32 * 2), ('owner', c.c_uint32), ('kind', c.c_uint32),
                    ('flags', c.c_uint32), ('subtype', c.c_uint32), ('names', c.c_char * (16 + 1024 * 2)),
                    ('reserved', c.c_uint32 * 8)]

    mount = Mount()
    lib = c.CDLL(None)
    statfs = getattr(lib, 'statfs$INODE64', None) or lib.statfs
    statfs.argtypes = (c.c_char_p, c.POINTER(Mount))
    if statfs(os.fsencode(path), c.byref(mount)) != 0 or mount.flags & 0x201000 != 0x1000:
        raise ValueError


def _linux_local(path):
    import ctypes as c

    # The first field is Linux's native filesystem-type word; reserve space for
    # the remaining statfs fields on both 32-bit and 64-bit hosts.
    stats = (c.c_long * 64)()
    statfs = c.CDLL(None).statfs
    statfs.argtypes = (c.c_char_p, c.POINTER(c.c_long))
    if statfs(os.fsencode(path), stats) != 0 or stats[0] & 0xFFFFFFFF not in _LOCAL_LINUX:
        raise ValueError


def _darwin_acl(fd):
    import ctypes as c

    lib = c.CDLL(None, use_errno=True)
    get_acl = lib.acl_get_fd_np
    get_acl.argtypes = (c.c_int, c.c_int)
    get_acl.restype = c.c_void_p
    acl = get_acl(fd, 0x100)  # ACL_TYPE_EXTENDED; macOS ACLs are independent of mode bits.
    if acl:
        lib.acl_free(c.c_void_p(acl))
        raise ValueError
    if c.get_errno() != errno.ENOENT:
        raise ValueError


def _windows_path(path):
    from win32file import DRIVE_FIXED, GetDriveType

    if len(path.drive) != 2 or any(':' in part for part in path.parts[1:]) or GetDriveType(path.anchor) != DRIVE_FIXED:
        raise ValueError


def _windows_acl(fd):
    from msvcrt import get_osfhandle
    import win32api
    import win32security as security

    token = security.OpenProcessToken(win32api.GetCurrentProcess(), security.TOKEN_QUERY)
    try:
        sid, _ = security.GetTokenInformation(token, security.TokenUser)
    finally:
        token.Close()
    flags = security.OWNER_SECURITY_INFORMATION | security.DACL_SECURITY_INFORMATION
    descriptor = security.GetSecurityInfo(get_osfhandle(fd), security.SE_FILE_OBJECT, flags)
    administrators = security.ConvertStringSidToSid('S-1-5-32-544')
    if descriptor.GetSecurityDescriptorOwner() not in (sid, administrators):
        raise _CredentialFileError('windows_owner') from None
    acl = descriptor.GetSecurityDescriptorDacl()
    if acl is None:
        raise _CredentialFileError('windows_null_dacl') from None
    allowed = (sid, administrators, security.ConvertStringSidToSid('S-1-5-18'))
    for index in range(acl.GetAceCount()):
        ace = acl.GetAce(index)
        kind, _ = ace[0]
        if kind == security.ACCESS_DENIED_ACE_TYPE:
            continue
        if kind != security.ACCESS_ALLOWED_ACE_TYPE or ace[-1] not in allowed:
            raise _CredentialFileError('windows_dacl') from None


def _stamp(info):
    # Windows stat and fstat expose different ctime semantics; compare file birth time there.
    change = getattr(info, 'st_birthtime_ns', info.st_ctime_ns) if _WINDOWS else info.st_ctime_ns
    return (info.st_dev, info.st_ino, info.st_size, info.st_mode, info.st_mtime_ns, change)


def _exists(path):
    try:
        path.lstat()
        return True
    except FileNotFoundError:
        return False


@dataclass(frozen=True)
class CredentialFile:
    path: Path = field(repr=False)

    def stat(self):
        try:
            return self._stat()
        except _CredentialFileError:
            raise
        except Exception:  # noqa: BLE001 -- Native errors may include the credential path.
            raise _CredentialFileError('stat_unavailable') from None

    def _stat(self):
        path = self.path
        if not path.is_absolute() or '..' in path.parts or str(path).startswith(('//', '\\\\')):
            raise _CredentialFileError('path_format') from None
        for ancestor in (*reversed(path.parents), path):
            info = ancestor.lstat()
            if stat.S_ISLNK(info.st_mode) or getattr(info, 'st_file_attributes', 0) & 0x400:
                raise _CredentialFileError('link_or_reparse_point') from None
            if ancestor != path and (_exists(ancestor / '.git') or _exists(ancestor / 'HEAD')
                                     and _exists(ancestor / 'objects') and _exists(ancestor / 'refs')):
                raise _CredentialFileError('repository_ancestor') from None
        info = path.lstat()
        try:
            if _WINDOWS:
                _windows_path(path)
            elif _DARWIN:
                _darwin_local(path)
            elif _LINUX:
                _linux_local(path)
        except Exception:  # noqa: BLE001 -- Do not expose a native error or path.
            raise _CredentialFileError('local_volume') from None
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > CREDENTIAL_LIMIT:
            raise _CredentialFileError('file_type_link_count_or_size') from None
        if not _WINDOWS and (info.st_uid != os.geteuid() or info.st_mode & 0o077):
            raise _CredentialFileError('posix_mode_or_owner') from None
        return _stamp(info)

    def read(self):
        reason = 'open_unavailable'
        try:
            before = self.stat()
            fd = os.open(self.path, os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_BINARY', 0)
                         | getattr(os, 'O_NONBLOCK', 0))
            with os.fdopen(fd, 'rb') as stream:
                reason = 'file_changed'
                if before != _stamp(os.fstat(stream.fileno())) or before != self.stat():
                    raise ValueError
                reason = 'acl_unavailable'
                if _WINDOWS:
                    _windows_acl(stream.fileno())
                elif _DARWIN:
                    _darwin_acl(stream.fileno())
                reason = 'read_unavailable'
                raw = stream.read(CREDENTIAL_LIMIT + 1)
                if len(raw) > CREDENTIAL_LIMIT or before != _stamp(os.fstat(stream.fileno())):
                    raise ValueError
            reason = 'credential_format'
            return parse_credentials(raw)
        except _CredentialFileError:
            raise
        except Exception:  # noqa: BLE001 -- No native descriptors, paths or parser context cross this boundary.
            raise _CredentialFileError(reason) from None

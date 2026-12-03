# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Windows read seal, continuous no-write upgrade, handle-bound publication."""
import ctypes as C
from ctypes import wintypes as W
from pathlib import Path
import hashlib,os,tempfile

class _Handle:
    def _api(self):
        if os.name!='nt':raise RuntimeError('File sealing supports Windows only.')
        self.kernel=C.WinDLL('kernel32',use_last_error=True)
        signatures={
            'CreateFileW':([W.LPCWSTR,W.DWORD,W.DWORD,C.c_void_p,W.DWORD,W.DWORD,W.HANDLE],W.HANDLE),
            'ReOpenFile':([W.HANDLE,W.DWORD,W.DWORD,W.DWORD],W.HANDLE),
            'GetFileInformationByHandleEx':([W.HANDLE,C.c_int,C.c_void_p,W.DWORD],W.BOOL),
            'SetFileInformationByHandle':([W.HANDLE,C.c_int,C.c_void_p,W.DWORD],W.BOOL),
            'SetFilePointerEx':([W.HANDLE,C.c_longlong,C.c_void_p,W.DWORD],W.BOOL),
            'GetFileSizeEx':([W.HANDLE,C.POINTER(C.c_longlong)],W.BOOL),
            'ReadFile':([W.HANDLE,C.c_void_p,W.DWORD,C.POINTER(W.DWORD),C.c_void_p],W.BOOL),
            'CloseHandle':([W.HANDLE],W.BOOL)}
        for name,(args,result) in signatures.items():
            function=getattr(self.kernel,name);function.argtypes=args;function.restype=result
    @staticmethod
    def _invalid(handle):return handle in (None,C.c_void_p(-1).value)
    def _identity(self,handle):
        class FileID(C.Structure):_fields_=[('VolumeSerialNumber',C.c_ulonglong),('FileId',C.c_ubyte*16)]
        value=FileID()
        if not self.kernel.GetFileInformationByHandleEx(handle,18,C.byref(value),C.sizeof(value)):raise C.WinError(C.get_last_error())
        return value.VolumeSerialNumber,bytes(value.FileId)
    def _open(self,path,access,share):
        self._api();self.handle=self.kernel.CreateFileW(str(path),access,share,None,3,0,None)
        if self._invalid(self.handle):self.handle=None;raise C.WinError(C.get_last_error())
        try:self.identity=self._identity(self.handle)
        except BaseException:self.close();raise
    @classmethod
    def _adopt(cls,handle):
        value=cls.__new__(cls);value._api();value.handle=handle
        try:value.identity=value._identity(handle)
        except BaseException:value.close();raise
        return value
    def matches(self,path):
        handle=self.kernel.CreateFileW(str(path),0x80000000,1|2|4,None,3,0,None)
        if self._invalid(handle):return False
        try:return self._identity(handle)==self.identity
        finally:self.kernel.CloseHandle(handle)
    def size(self):
        value=C.c_longlong()
        if not self.kernel.GetFileSizeEx(self.handle,C.byref(value)):raise C.WinError(C.get_last_error())
        return value.value
    def sha256(self,check=lambda:None):
        if self.handle is None:raise ValueError('Sealed file is closed.')
        if not self.kernel.SetFilePointerEx(self.handle,0,None,0):raise C.WinError(C.get_last_error())
        digest=hashlib.sha256();buffer=C.create_string_buffer(1024*1024)
        while True:
            check();count=W.DWORD()
            if not self.kernel.ReadFile(self.handle,buffer,len(buffer),C.byref(count),None):raise C.WinError(C.get_last_error())
            if not count.value:break
            digest.update(buffer.raw[:count.value])
        check();return digest.hexdigest()
    def close(self):
        if self.handle is not None:
            handle=self.handle;self.handle=None
            if not self.kernel.CloseHandle(handle):raise C.WinError(C.get_last_error())
    def __enter__(self):return self
    def __exit__(self,*args):self.close()

class OwnedFile(_Handle):
    def __init__(self,path):self._open(path,0x80000000|0x00010000,1|4)
    def discard(self):
        if self.handle is None:return
        class Disposition(C.Structure):_fields_=[('DeleteFile',C.c_ubyte)]
        value=Disposition(1)
        if not self.kernel.SetFileInformationByHandle(self.handle,4,C.byref(value),C.sizeof(value)):raise C.WinError(C.get_last_error())
    def publish(self,path):
        """No-overwrite rename of THIS object, not of a mutable source path."""
        text=str(Path(path).absolute());length=len(text.encode('utf-16-le'))//2
        class Rename(C.Structure):
            _fields_=[('Flags',W.DWORD),('RootDirectory',W.HANDLE),('FileNameLength',W.DWORD),('FileName',W.WCHAR*(length+1))]
        value=Rename(0,None,len(text.encode('utf-16-le')),text)
        if not self.kernel.SetFileInformationByHandle(self.handle,3,C.byref(value),C.sizeof(value)):raise C.WinError(C.get_last_error())

class ReadSeal(_Handle):
    """READ access only permits CRT readers, while share READ denies writes/deletes."""
    def __init__(self,path):self._open(path,0x80000000,1)
    def upgrade(self):
        # The read anchor keeps writes denied after releasing the stricter seal.
        # ReOpenFile binds the DELETE-bearing handle to the same file object.
        anchor=self.kernel.ReOpenFile(self.handle,0x80000000,1|4,0)
        if self._invalid(anchor):raise C.WinError(C.get_last_error())
        try:
            self.close()
            handle=self.kernel.ReOpenFile(anchor,0x80000000|0x00010000,1|4,0)
            if self._invalid(handle):raise C.WinError(C.get_last_error())
            lease=OwnedFile._adopt(handle)
            if lease.identity!=self.identity:lease.close();raise RuntimeError('Same-object upgrade identity changed.')
            return lease
        finally:self.kernel.CloseHandle(anchor)

class OwnedScratch:
    """Remove only the empty owned directory; preserve unexpected replacements."""
    def __init__(self,parent,prefix='verified-sd-'):
        self.path=Path(tempfile.mkdtemp(prefix=prefix,dir=parent));self.unexpected_contents_retained=False
    def __enter__(self):return self.path
    def __exit__(self,*args):
        try:self.path.rmdir()
        except FileNotFoundError:pass
        except OSError:self.unexpected_contents_retained=True

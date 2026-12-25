"""Windows SMB browsing and Linux network mount discovery."""
import os, re, ctypes as ct
from pathlib import Path
from urllib.parse import unquote

WINDOWS=os.name=='nt'
def split_unc(value):
    if value.lower().startswith('smb://'):
        value='//'+unquote(value[6:])
    value=value.replace('/','\\')
    if not value.startswith('\\\\'):return None
    pieces=value[2:].rstrip('\\').split('\\')
    if not re.fullmatch(r'[\w.-]+',pieces[0]) or pieces[0] in ('.','..'):
        raise ValueError(r'Укажите имя или IP сервера, например \\192.168.31.44')
    if any(not p or p in ('.','..') or ':' in p for p in pieces[1:]):
        raise ValueError('Проверьте имя общей папки и вложенный путь')
    return '\\\\'+pieces[0],pieces[1:]

def normalize(value):
    parsed=split_unc(value)
    if not parsed:return value
    server,parts=parsed
    if not WINDOWS:raise ValueError('В Linux выберите подключённую папку через кнопку «Сеть»')
    if not parts:raise ValueError('Укажите общую папку. Откройте «Обзор» и нажмите «Перейти» для выбора папки на сервере.')
    return '\\'.join([server]+parts)

DWORD=ct.c_uint32
STR=ct.c_wchar_p
class Share(ct.Structure):
    _fields_=[('name',STR),('kind',DWORD),('remark',STR)]

def shares(server,lib=None):
    lib=lib or ct.WinDLL('netapi32.dll')
    enum=lib.NetShareEnum
    out=ct.POINTER(DWORD)
    enum.argtypes=[STR,DWORD,ct.POINTER(ct.c_void_p),DWORD,out,out,out]
    enum.restype=DWORD
    lib.NetApiBufferFree.argtypes=[ct.c_void_p]
    lib.NetApiBufferFree.restype=DWORD
    result=set()
    resume=DWORD()
    while True:
        ptr,count,total=ct.c_void_p(),DWORD(),DWORD()
        code=enum(server,1,ct.byref(ptr),0xffffffff,ct.byref(count),ct.byref(total),ct.byref(resume))
        try:
            if code not in (0,234):
                raise OSError('Windows %d · %s. Попробуйте «Войти» или укажите полный путь %s\\ИмяПапки.'%(code,ct.FormatError(code).strip(),server))
            data=ct.cast(ptr,ct.POINTER(Share))
            for i in range(count.value):
                s=data[i]
                if s.kind & 0xff == 0 and s.name and not s.name.endswith('$'):
                    result.add(s.name)
        finally:
            if ptr.value:lib.NetApiBufferFree(ptr)
        if code==0:break
        if not count.value:raise OSError('Не удалось получить продолжение списка папок')
    return sorted(result,key=str.casefold)

class Resource(ct.Structure):
    _fields_=[('scope',DWORD),('kind',DWORD),('display',DWORD),('usage',DWORD),
              ('local',STR),('remote',STR),('comment',STR),('provider',STR)]
def login(path):
    parsed=split_unc(path)
    if not WINDOWS or not parsed:raise ValueError(r'Введите адрес вида \\сервер или \\сервер\папка')
    server,parts=parsed
    resource=Resource(kind=1 if parts else 0,remote=server+'\\'+(parts[0] if parts else 'IPC$'))
    connect=ct.WinDLL('mpr.dll').WNetAddConnection2W
    connect.argtypes=[ct.POINTER(Resource),STR,STR,DWORD]
    connect.restype=DWORD
    code=connect(ct.byref(resource),None,None,0x08|0x10)
    if code==1219:raise ValueError('Windows уже подключена к этому серверу с другой учётной записью. Проверьте подключения в Проводнике.')
    if code==1223:raise ValueError('Вход отменён')
    if code:raise ct.WinError(code)
    return {}

def mounts():
    result={}
    def decode(s):
        return re.sub(r'\\([0-7]{3})',lambda m:chr(int(m[1],8)),s)
    with open('/proc/self/mountinfo',errors='surrogateescape') as f:
        for row in f:
            before,after=row.split(' - ',1)
            kind,source=after.split()[:2]
            if kind in ('cifs','smb3','nfs','nfs4','fuse.sshfs','fuse.gvfsd-fuse'):
                fields=before.split()
                result[decode(fields[4])]=[kind,decode(source),decode(fields[3])]
    return result

def mount_guard(path):
    if WINDOWS:return None
    choices=[(p,s) for p,s in mounts().items() if Path(p)==path or Path(p) in path.parents]
    if not choices:return None
    root,sig=max(choices,key=lambda x:len(x[0]))
    if sig[0]=='fuse.gvfsd-fuse' and path!=Path(root):
        root=str(Path(root)/path.relative_to(root).parts[0])
    return [root,sig]

def verify_mounts(guards):
    for expected in guards:
        if expected:
            root=Path(expected[0])
            if mount_guard(root)!=expected or not root.is_dir():
                raise OSError('Сетевой ресурс отключён или изменён · '+str(root))

def network_view(value):
    if value=='@network':
        if WINDOWS:
            return dict(path='',parent='@',entries=[],note=r'Введите \\сервер или \\сервер\папка и нажмите «Перейти».')
        rows=[]
        for path,sig in mounts().items():
            if sig[0]=='fuse.gvfsd-fuse':
                rows.extend([[x.name,True,str(x)] for x in Path(path).iterdir() if x.is_dir()])
            else:rows.append([sig[1]+'  ·  '+path,True,path])
        return dict(path='',parent='',entries=rows,note='Подключённые сетевые папки Linux' if rows else 'Подключите ресурс в файловом менеджере Linux через smb://сервер/папка и снова нажмите «Сеть».')
    parsed=split_unc(value)
    if not parsed:return None
    server,parts=parsed
    if not WINDOWS:raise ValueError('В Linux подключите ресурс в файловом менеджере и нажмите «Сеть».')
    if parts:return None
    names=shares(server)
    return dict(path=server,parent='@',sep='\\',selectable=False,entries=[[n,True] for n in names],
                note='Выберите общую папку' if names else 'Видимых папок нет. Укажите полный путь или нажмите «Войти».')

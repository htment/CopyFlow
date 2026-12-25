"""Staged copies via Robocopy or local rsync."""
import shutil, signal, os, stat, subprocess, threading, re, hashlib, contextlib
from pathlib import Path

def engine():
    if os.name=='nt':
        return 'Robocopy' if executable().is_file() else 'CopyFlow Fast'
    return 'rsync' if shutil.which('rsync') else 'CopyFlow Fast'

def executable():
    return Path(os.environ['SystemRoot'])/'System32/robocopy.exe'

def arguments(src,stage,size):
    if os.name!='nt':
        return [shutil.which('rsync'),'-t','--partial','--inplace','--no-whole-file',
                '--ignore-times','--progress','--',str(src),str(stage/src.name)]
    args=[str(executable()),str(src.parent),str(stage),src.name,
          '/COPY:DT','/R:0','/W:0','/NJH','/NJS','/NDL','/XJ','/Z']
    if size>=64<<20:args.append('/J')
    return args

def process_io(proc):
    if os.name!='nt':return None
    import ctypes as ct
    from ctypes import wintypes as w
    counters=(ct.c_uint64*6)()
    fn=ct.WinDLL('kernel32',use_last_error=True).GetProcessIoCounters
    fn.argtypes=[w.HANDLE,ct.c_void_p]
    fn.restype=w.BOOL
    def read():
        if fn(int(proc._handle),ct.byref(counters)):
            return counters[3],counters[4]
    return read

def run_tool(job,f,args):
    job.guard()
    name=job.transport
    job.activity(f,name+' · запуск')
    proc=subprocess.Popen(args,stdout=subprocess.PIPE,stderr=subprocess.STDOUT,
                          stdin=subprocess.DEVNULL,start_new_session=os.name!='nt',
                          env=None if os.name=='nt' else dict(os.environ,LC_ALL='C'),
                          creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
    try:release=bind_child(proc)
    except Exception:
        proc.kill();proc.wait();proc.stdout.close()
        raise
    def terminate():
        with contextlib.suppress(OSError):
            if os.name=='nt':proc.kill()
            else:os.killpg(proc.pid,signal.SIGKILL)
    done=threading.Event()
    job.activity(f,name+' · ожидание прогресса')
    job.say(f'{name} PID {proc.pid} | {f["name"]}')
    def cancel():
        import time
        try:sample=process_io(proc)
        except Exception:sample=None
        last=0
        while not done.wait(.1):
            if job.stop.is_set():
                job.activity(f,name+' · ОС завершает процесс')
                terminate()
                return
            if sample and time.monotonic()-last>=1:
                last=time.monotonic()
                try:
                    value=sample()
                    if value:job.io_sample(f,*value)
                except Exception:sample=None
    watcher=threading.Thread(target=cancel,daemon=True)
    watcher.start()
    tail=b''
    line=b''
    try:
        with proc.stdout as output:
            while True:
                chunk=output.read1(4096)
                if not chunk:break
                tail=(tail+chunk)[-1600:]
                line+=chunk.replace(b'\0',b'')
                for m in re.finditer(rb'(?<![\d.])(\d{1,3}(?:[.,]\d+)?)\s*%',line):
                    pct=float(m[1].replace(b',',b'.'))
                    if 0<=pct<=100:
                        job.progress(f,int(f['size']*pct/100))
                line=line.rsplit(b'%',1)[-1][-40:]
        code=proc.wait()
    finally:
        done.set()
        if proc.poll() is None:terminate();proc.wait()
        watcher.join()
        if release:release()
    job.say(f'{name} PID {proc.pid} завершён | код {code}')
    job.guard()
    if (code!=0 if name=='rsync' else code<0 or code>=8 or code & 4):
        msg=tail.decode('oem' if os.name=='nt' else 'utf8','replace').strip()
        raise OSError(f'{name} {code} · {msg[-420:]}')
    return code

def regular(info):
    return stat.S_ISREG(info.st_mode) and not (getattr(info,'st_file_attributes',0)&0x400)

def fingerprint(info):
    return info.st_size,info.st_mtime_ns,info.st_ctime_ns,info.st_ino,info.st_dev

def transfer(job,f,src,dst):
    job.guard()
    name=job.transport
    job.activity(f,'Подготовка '+name)
    source=src.stat()
    size=source.st_size
    if size!=f['size'] or not regular(source) or src.resolve()!=src:raise ValueError('Источник изменился')
    if dst.parent.resolve()!=dst.parent:raise ValueError('Путь назначения изменён')
    job.activity(f,'Сведения о назначении')
    try:old=None if f.get('missing') and not job.c['replace'] else dst.lstat()
    except FileNotFoundError:old=None
    if old:
        if not regular(old):raise ValueError('Недопустимое назначение')
        if size==old.st_size and source.st_mtime_ns==old.st_mtime_ns:
            job.update(f,'Пропуск · размер и дата',size)
            return
        if not job.c['replace']:raise ValueError('Файл существует. Замена выключена')
    key=hashlib.sha256(repr((name,job.c['id'],str(src),str(dst),fingerprint(source))).encode('utf8','surrogatepass')).hexdigest()[:32]
    stage=dst.parent/('.copyflow-rc-'+key)
    tmp=stage/src.name
    job.activity(f,'Рабочая папка '+name)
    try:stage.mkdir()
    except FileExistsError:
        if stage.resolve()!=stage or not stage.is_dir():raise ValueError('Недопустимый рабочий каталог')
        try:part=tmp.lstat()
        except FileNotFoundError:part=None
        if part and (not regular(part) or tmp.stat().st_nlink!=1):raise ValueError('Недопустимый временный файл')
    job.update(f,name,0)
    code=run_tool(job,f,arguments(src,stage,size))
    job.activity(f,'Проверка размера после '+name)
    result=tmp.lstat()
    if not regular(result) or result.st_size!=size:raise OSError(name+' не завершил запись файла')
    if name=='Robocopy' and not code & 1 and result.st_mtime_ns!=source.st_mtime_ns:
        raise OSError('Robocopy пропустил файл с другой датой')
    if fingerprint(src.stat())!=fingerprint(source):raise ValueError('Источник изменён во время копирования')
    job.guard()
    job.activity(f,'Переименование')
    if old:
        if fingerprint(dst.lstat())!=fingerprint(old):raise ValueError('Назначение изменилось')
        os.replace(tmp,dst)
    elif os.name=='nt':os.rename(tmp,dst)
    else:job.publish_new(tmp,dst)
    with contextlib.suppress(OSError):stage.rmdir()
    job.progress(f,size)
    job.update(f,'Готово · '+name,size)

def bind_child(proc):
    """Keep the handle open until child exit. Windows closes it on parent exit."""
    if os.name!='nt':return None
    import ctypes as ct
    from ctypes import wintypes as w
    class Limits(ct.Structure):
        _fields_=[('process',ct.c_int64),('job',ct.c_int64),('flags',w.DWORD),
                  ('minimum',ct.c_size_t),('maximum',ct.c_size_t),('active',w.DWORD),
                  ('affinity',ct.c_size_t),('priority',w.DWORD),('schedule',w.DWORD)]
    class Extended(ct.Structure):
        _fields_=[('limits',Limits),('io',ct.c_uint64*6),('sizes',ct.c_size_t*4)]
    dll=ct.WinDLL('kernel32',use_last_error=True)
    dll.CreateJobObjectW.restype=w.HANDLE
    dll.CreateJobObjectW.argtypes=[ct.c_void_p,w.LPCWSTR]
    dll.SetInformationJobObject.argtypes=[w.HANDLE,ct.c_int,ct.c_void_p,w.DWORD]
    dll.AssignProcessToJobObject.argtypes=[w.HANDLE,w.HANDLE]
    dll.CloseHandle.argtypes=[w.HANDLE]
    handle=dll.CreateJobObjectW(None,None)
    if not handle:raise ct.WinError(ct.get_last_error())
    config=Extended()
    config.limits.flags=0x2000
    if not dll.SetInformationJobObject(handle,9,ct.byref(config),ct.sizeof(config)) or not dll.AssignProcessToJobObject(handle,int(proc._handle)):
        error=ct.get_last_error()
        dll.CloseHandle(handle)
        if proc.poll() is None:raise ct.WinError(error)
        return None
    return lambda:dll.CloseHandle(handle)

"""Replace only the CopyFlow instance associated with this user's lock."""
import json, os, re, signal, time, subprocess, http.client
from pathlib import Path

def endpoint(home):
    try:
        match=re.fullmatch(r'http://127\.0\.0\.1:(\d{1,5})/#([0-9a-f]{48})',(home/'url').read_text().strip())
        if match:return int(match[1]),match[2]
    except OSError:pass
    return None

def request_shutdown(target):
    port,key=target
    client=http.client.HTTPConnection('127.0.0.1',port,timeout=2)
    try:
        client.request('POST','/',body=b'{"action":"shutdown"}',headers={'X-Key':key})
        reply=client.getresponse()
        return reply.status==200 and json.loads(reply.read(4096)).get('stopping') is True
    except (OSError,http.client.HTTPException,ValueError):return False
    finally:client.close()

def force_windows(port):
    # Match the listener, account, executable and script. Keep a process handle
    # open from validation through termination so a reused PID cannot be targeted.
    ps=r'''
$ErrorActionPreference='Stop'
$items=@(Get-NetTCPConnection -LocalAddress '127.0.0.1' -LocalPort PORT_NUMBER -State Listen)
if ($items.Count -ne 1) { exit 2 }
$processId=$items[0].OwningProcess
$proc=Get-Process -Id $processId
$null=$proc.Handle
$row=Get-CimInstance Win32_Process -Filter "ProcessId=$processId"
if ($row.Name -notmatch '^python(w|3(\.\d+)?)?\.exe$') { exit 3 }
if ($row.CommandLine -notmatch '^\s*(?:"[^"]+"|\S+)\s+(?:"(?:[^"]*[\\/])?copyflow\.py"|(?:\S*[\\/])?copyflow\.py)\s*$') { exit 4 }
$owner=Invoke-CimMethod -InputObject $row -MethodName GetOwnerSid
if ($owner.Sid -ne [System.Security.Principal.WindowsIdentity]::GetCurrent().User.Value) {exit 5}
if ($proc.HasExited) {exit 0}
$proc.Kill()
if (-not $proc.WaitForExit(4000)) {exit 6}
'''.replace('PORT_NUMBER',str(int(port)))
    exe=Path(os.environ['SystemRoot'])/'System32/WindowsPowerShell/v1.0/powershell.exe'
    subprocess.run([str(exe),'-NoProfile','-NonInteractive','-Command',ps],check=True,timeout=15)

def force_linux(lock):
    st=os.fstat(lock.fileno())
    for line in Path('/proc/locks').read_text().splitlines():
        fields=line.split()
        if fields[1:4]!=['FLOCK','ADVISORY','WRITE']:continue
        major,minor,ino=fields[5].split(':')
        if (int(major,16),int(minor,16),int(ino))!=(os.major(st.st_dev),os.minor(st.st_dev),st.st_ino):continue
        pid=int(fields[4])
        root=Path('/proc')/str(pid)
        if pid<=1 or pid==os.getpid() or root.stat().st_uid!=os.getuid():continue
        handle=os.pidfd_open(pid) if hasattr(os,'pidfd_open') and hasattr(signal,'pidfd_send_signal') else None
        try:
            args=(root/'cmdline').read_bytes().split(b'\0')
            if len(args)<2 or Path(os.fsdecode(args[1])).name!='copyflow.py':continue
            if not (root/'exe').resolve().name.startswith('python'):continue
            if handle is None:os.kill(pid,signal.SIGTERM)
            else:signal.pidfd_send_signal(handle,signal.SIGKILL)
            return
        finally:
            if handle is not None:os.close(handle)
    raise RuntimeError('Не удалось подтвердить владельца блокировки CopyFlow')

def obtain(lock,acquire,home):
    def attempt():
        try:acquire(lock);return True
        except (PermissionError,BlockingIOError):return False
        except OSError as e:
            if getattr(e,'winerror',None) in (32,33,36) or e.errno==36:return False
            raise
    def wait(seconds):
        until=time.monotonic()+seconds
        while time.monotonic()<until:
            if attempt():return True
            time.sleep(.15)
        return attempt()
    if attempt():return
    print('CopyFlow | Останавливаю предыдущий экземпляр…',flush=True)
    old=endpoint(home)
    if old and request_shutdown(old):
        if wait(7):return
    if wait(.4):return
    if not old or endpoint(home)!=old:raise RuntimeError('Адрес экземпляра изменился. Повторите запуск.')
    print('CopyFlow | Проверяю владельца и завершаю старый процесс…',flush=True)
    try:
        if os.name=='nt':force_windows(old[0])
        else:force_linux(lock)
    except (OSError,subprocess.SubprocessError,RuntimeError) as e:
        if wait(1):return
        code=getattr(e,'returncode',None)
        raise RuntimeError('Не удалось безопасно завершить старую копию. Закройте её консоль. Код '+str(code or type(e).__name__)) from None
    if not wait(6):raise RuntimeError('Блокировка ещё занята. Новый сервер не запущен.')

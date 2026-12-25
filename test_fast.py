import os,sys,subprocess,tempfile,time,hashlib
from pathlib import Path
from unittest.mock import patch
if len(sys.argv)==1:
    with tempfile.TemporaryDirectory() as tmp:
        env=dict(os.environ,HOME=tmp,USERPROFILE=tmp,COPYFLOW_TEST_HOME=tmp)
        subprocess.run([sys.executable,__file__,'test'],env=env,check=True)
    sys.exit()
if os.environ.get('COPYFLOW_TEST_HOME')!=str(Path.home()):raise SystemExit('Run without arguments')
import copyflow as cf
import fastcopy
root=Path.home()
src=root/'Источник с пробелами'
src.mkdir()
big=src/'Debian 11.vmdk'
big.write_bytes(os.urandom(12*1024**2+61))
(src/'empty').touch()
def job(where):
    c=dict(name='Тест',src=str(src),dst=str(root/where),threads=1,block=1,ahead=2,tries=0,cache=True,replace=False,fast=True)
    return cf.jobs[cf.command(dict(action='save',config=c))['id']]
def run(j):
    j.start()
    limit=time.monotonic()+25
    while j.busy and time.monotonic()<limit:time.sleep(.02)
    assert not j.busy,j.status
    return j.status
def match(where):
    for f in src.iterdir():assert f.read_bytes()==(root/where/f.name).read_bytes()
j=job('native')
j.transport='CopyFlow Fast'
j.c['direct']=True
orig=j.update
def stop(f,state,pos=None):
    orig(f,state,pos)
    if state=='Копирование' and pos>=3<<20:j.stop.set()
with patch.object(j,'update',stop):assert run(j)=='Пауза'
assert run(j)=='Завершено' and j.resumed>=3<<20
assert j.files and j.written+j.resumed==big.stat().st_size
match('native')
j=job('auto')
assert run(j)=='Завершено',j.logs
match('auto')
if os.name!='nt':
    j=job('staged')
    j.transport='rsync'
    def args(a,b,n):
        return [sys.executable,'-c',"import sys,shutil;print(' 50%',flush=True);shutil.copy2(sys.argv[1],sys.argv[2]);print(' 100%')",str(a),str(b/a.name)]
    with patch.object(fastcopy,'arguments',args):
        assert run(j)=='Завершено'
        match('staged')
    old=root/'staged'/big.name
    old.write_bytes(b'keep')
    j.c['replace']=True
    with patch.object(fastcopy,'arguments',return_value=[sys.executable,'-c','raise SystemExit(23)']):
        assert run(j)=='Есть ошибки'
        assert old.read_bytes()==b'keep'
    with patch.object(fastcopy,'arguments',return_value=[sys.executable,'-c','import time;time.sleep(30)']):
        j.start()
        time.sleep(.4)
        j.stop.set()
        time.sleep(.6)
        assert not j.busy and j.status=='Пауза'
print('PASS')
